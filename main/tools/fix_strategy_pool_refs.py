"""校正旧库里 strategies.stock_pool_id 的错位引用（1.0.13~1.0.15 封装版遗留）。

背景（P1-1，2026-12-21）：
  业务种子导出/导入漏映射 strategies.stock_pool_id，导致全新安装的库里
  该字段保留源码库池 id，在目标库里指向了语义错误的池（如中证500策略
  指向沪深300池）。portfolio_strategies.stock_pool_id 当时已正确重映射。
  错位不影响历史回测结果（params_snapshot 已冻结正确成分），但会让
  「重新发起回测」实时读库时取错策略级股票池。本次导出已修复映射并重导种子，
  本脚本用于修正那些已经安装的旧库，无需重装即可安全重跑。

修正口径（2026-12-21 收敛）：
  只修正「当前 stock_pool_id ∈ 已知源码池 id（SEED_POOL_CODE）」且池 code
  与所属组合池 code 语义不一致的行。模型允许 strategies.stock_pool_id 为空
  或指向本策略独立池；对非源码池 id 的差异只告警不写入，绝不把合法独立池
  当成错位改掉。天然幂等：已修正的行 code 一致 → 跳过。

保护：
  - 默认 dry-run，只打印将要修改的行；加 --apply 才真正写库。
  - --apply 前用 VACUUM INTO 生成一致性快照备份（含 WAL 已提交内容，
    不是裸文件复制），备份路径 <db>.bak.<时间戳>；--no-backup 可关闭。
  - BEGIN IMMEDIATE 先拿写锁，锁被占用立即报错（提示先退出平台）。
  - 单事务原子提交；写入后校验 foreign_key_check=0。
  - 只 UPDATE strategies.stock_pool_id，不碰回测结果/组合层/池表。

用法（仓库根）：
  # 预览（不写库）
  main\\.venv\\Scripts\\python.exe main\\tools\\fix_strategy_pool_refs.py
  # 修正打包版真实库
  main\\.venv\\Scripts\\python.exe main\\tools\\fix_strategy_pool_refs.py \\
      --db "D:/创懿基金量化投资平台/data/dev.db" --apply

  目标库可传任意 sqlite 路径；默认指向打包版安装目录 data/dev.db。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# 源码池 id -> 正确池 code（来自 business_pool_map）。既是错位特征判据，
# 也是自动修正的收敛边界：只有这些 id 才允许自动改，其余只告警。
SEED_POOL_CODE = {
    577: "000905", 578: "000906", 579: "000852", 580: "000510",
    584: "000300", 586: "399370", 587: "399371", 628: "399303",
}


def _tables(con: sqlite3.Connection) -> set[str]:
    return {r[0] for r in con.execute(
        "select name from sqlite_master where type='table'")}


def _pool_codes(con: sqlite3.Connection) -> dict[int, str]:
    return {pid: (code or "") for pid, code in
            con.execute("select id, code from stock_pools")}


def _journal_mode(db: Path) -> str:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    finally:
        con.close()


def analyze(db: Path) -> tuple[list[dict], list[str], list[str]]:
    """只读分析，返回 (待修正行, 仅告警说明, 阻塞性问题)。"""
    problems: list[str] = []
    warnings: list[str] = []
    if not db.exists():
        return [], [], [f"数据库不存在: {db}"]
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        need = {"strategies", "portfolio_strategies", "stock_pools"}
        missing = need - _tables(con)
        if missing:
            return [], [], [f"缺表: {sorted(missing)}"]

        codes = _pool_codes(con)
        # 组合策略 id -> (名称, 正确的池 id)
        ps = {i: (n, pid) for i, n, pid in con.execute(
            "select id, name, stock_pool_id from portfolio_strategies")}

        plan: list[dict] = []
        rows = con.execute(
            "select id, portfolio_id, name, stock_pool_id "
            "from strategies order by id").fetchall()
        for sid, pid, name, spid in rows:
            if spid is None:
                continue  # 空引用表示继承组合级，不动
            ps_row = ps.get(pid)
            if not ps_row:
                problems.append(f"strategy {sid} 找不到所属组合 portfolio_id={pid}")
                continue
            ps_name, ps_pool = ps_row
            if ps_pool is None:
                problems.append(f"strategy {sid} 所属组合 {ps_name} 池为空，无法定基准")
                continue
            cur_code = codes.get(spid, "")
            target_code = codes.get(ps_pool, "")
            if not target_code:
                problems.append(f"组合 {ps_name} 的池 id={ps_pool} 在 stock_pools 中不存在")
                continue
            if cur_code == target_code:
                continue  # 已一致（含已修正的行）→ 幂等跳过
            if spid not in SEED_POOL_CODE:
                # 合法的策略级独立池：模型允许非空独立池，不自动改。
                warnings.append(
                    f"strategy {sid}({name}) 使用独立池 id={spid}({cur_code or '未找到池'})，"
                    f"与所属组合池 {target_code} 不同；非已知源码池 id，按合法独立池保留")
                continue
            plan.append({
                "strategy_id": sid,
                "name": name,
                "portfolio": ps_name,
                "from_id": spid, "from_code": cur_code or "(未找到池)",
                "to_id": ps_pool, "to_code": target_code,
                "hint": "源码池id(错位特征吻合)",
            })
        return plan, warnings, problems
    finally:
        con.close()


def apply_fix(db: Path, plan: list[dict], backup: bool) -> Path | None:
    bak: Path | None = None
    # 先连接再备份：VACUUM INTO 读一致性快照（含已提交 WAL），必须在事务外执行。
    con = sqlite3.connect(str(db), timeout=30)
    try:
        if backup:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bak = db.with_name(db.name + f".bak.{stamp}")
            if bak.exists():
                raise RuntimeError(f"备份文件已存在，不覆盖: {bak}")
            con.execute("VACUUM INTO ?", (str(bak),))
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("BEGIN IMMEDIATE")
        for row in plan:
            con.execute(
                "UPDATE strategies SET stock_pool_id=? WHERE id=?",
                (row["to_id"], row["strategy_id"]))
        # 一致性校验：foreign_key_check 必须为 0
        fk = con.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            con.execute("ROLLBACK")
            raise RuntimeError(f"写入后 foreign_key_check 非空，已回滚: {fk[:5]}")
        con.execute("COMMIT")
    except Exception:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()
    return bak


def main() -> int:
    default_db = REPO.parent / "创懿基金量化投资平台" / "data" / "dev.db"
    parser = argparse.ArgumentParser(description="校正旧库 strategies.stock_pool_id 错位")
    parser.add_argument("--db", default=str(default_db), help="目标 sqlite 库路径")
    parser.add_argument("--apply", action="store_true", help="真正写入（默认仅预览）")
    parser.add_argument("--no-backup", action="store_true", help="写入前不备份（不推荐）")
    args = parser.parse_args()

    db = Path(args.db)
    print(f"目标库: {db}")
    plan, warnings, problems = analyze(db)
    if problems:
        print("\n[阻塞] 发现问题，未做任何修改:")
        for p in problems:
            print("  -", p)
        return 2
    if warnings:
        print(f"\n[告警] {len(warnings)} 条独立池配置与组合池不同，未自动修正：")
        for w in warnings:
            print("  -", w)

    if not plan:
        print("\n没有错位行，无需修正（幂等：可能已修复过）。")
        return 0

    print(f"\n检测到 {len(plan)} 条错位策略引用：")
    print(f"  {'策略':<26} {'当前(错)':<28} -> {'应为(对)':<28} 提示")
    for r in plan:
        print(f"  {r['name'][:24]:<26} {str(r['from_id'])+'('+r['from_code']+')':<28} "
              f"-> {str(r['to_id'])+'('+r['to_code']+')':<28} {r['hint']}")

    if not args.apply:
        print("\n[dry-run] 以上为预览，未写库。确认无误后加 --apply 执行。")
        return 0

    if _journal_mode(db) == "wal":
        print("\n[提示] 库为 WAL 模式：备份使用 VACUUM INTO 一致性快照；"
              "写入前请先退出平台进程，避免锁争用。")
    bak = apply_fix(db, plan, backup=not args.no_backup)
    print(f"\n[已写入] {len(plan)} 条修正完成。")
    if bak:
        print(f"备份（VACUUM INTO 一致性快照）: {bak}")

    # 写入后复核
    plan2, warnings2, problems2 = analyze(db)
    if problems2:
        print("[复核异常]", problems2)
        return 3
    if plan2:
        print(f"[复核异常] 仍有 {len(plan2)} 条错位，请检查。")
        return 3
    print("[复核通过] 所有已知错位引用 code 语义已对齐，foreign_key_check=0。")
    print("提示：历史回测结果本身正确，无需重跑；后续新发起的回测现在会取到正确股票池。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
