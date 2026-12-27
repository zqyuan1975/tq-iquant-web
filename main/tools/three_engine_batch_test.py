# -*- coding: utf-8 -*-
"""三引擎 50 只个股批量报单实测：预警信号文件生成器（只读检查 + 显式写文件）。

配套方案：``docs/plans/0026-三引擎批量报单实测方案.md``。
标的基线：``.tmp_probe/pool50.json``（2026-12-25 中证500 成分过滤后的 50 只，
每只 100 股、单笔 ≤ 5000 元）。三个交易引擎会话（#1 iquant / #2 goldminer /
#3 tdx）与会话 #3 的外部信号绑定均保留在库中；上次 50 笔全被
``market_data_stalled 277s`` 误拦（live_external_signals 50 行 gate_blocked），
未产生委托，因此名单与会话仍可复用。

用法（周一盘中 09:15–11:30 / 13:00–15:05，会话启动后执行）：
    python tools/three_engine_batch_test.py --check
    python tools/three_engine_batch_test.py --at 09:40 --write
    python tools/three_engine_batch_test.py --at 09:40 --write --refresh-prices

默认 dry-run，只打印将写入的内容摘要，不碰磁盘、不写库、不下单。
``--write`` 仅生成 GBK/CRLF 的 7 列通达信条件预警文本（文件不存在则创建目录）；
时间戳用当日上海时间分钟，天然晚于持久化游标（2026-12-25T14:51:00），不会被
``read_new_signals`` 去重吞掉。轮询每 5s 读取，手动导入可参考 ``--import-json``。

安全边界（0026 §4.1）：单笔 100 股 × 价格 ≤ 5000 元，超限标的直接跳过、
不缩量不改价；三轮共用同一份名单保证可比。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

MAIN = Path(__file__).resolve().parents[1]
ROOT = MAIN.parent
if str(MAIN) not in sys.path:
    sys.path.insert(0, str(MAIN))

from core.engine.live.external_signal_source import preview_signal_text  # noqa: E402
from core.engine.live.timing import now_shanghai  # noqa: E402

DEFAULT_POOL = ROOT / ".tmp_probe" / "pool50.json"
DEFAULT_OUT = Path(r"D:\tq_test\batch_signal.txt")
DEFAULT_DB = MAIN / "data" / "dev.db"
DEFAULT_CURSOR = ROOT / "data" / "external_signal_cursors" / "session_3.json"
DEFAULT_FORMULA = "批量测试-外部买入"
MAX_SINGLE_AMOUNT = 5000.0
QTY = 100


def load_pool(path: Path) -> list[dict]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for r in rows:
        code = str(r.get("code") or "").strip()
        price = float(r.get("price") or 0)
        if len(code) != 6 or not code.isdigit() or price <= 0:
            continue
        if price * QTY > MAX_SINGLE_AMOUNT:
            print("SKIP %s %s：100 股 × %.2f = %.0f > 5000" % (
                code, r.get("name", ""), price, price * QTY))
            continue
        out.append({
            "code": code,
            "name": str(r.get("name") or "").strip(),
            "price": price,
            "pc": float(r.get("pc") or price),
        })
    return out


def refresh_prices(rows: list[dict]) -> list[dict]:
    """可选：从 TQ 取最新 1d 收盘作为委托参考价（会短时占 P2 通道，盘中慎用）。"""
    from core.tq.data import TQData

    codes = [r["code"] + (".SH" if r["code"].startswith(("5", "6", "9"))
                          else ".SZ" if r["code"].startswith(("0", "2", "3"))
                          else ".BJ") for r in rows]
    raw = TQData().get_history_raw(
        stocks=codes, periods=["1d"], count=5, dividend_type="none")
    closes = (raw.get("1d") or {}).get("Close")
    if closes is None or closes.empty:
        print("WARN TQ 收盘行情为空，沿用 pool50 静态参考价")
        return rows
    latest = closes.dropna(how="all").iloc[-1]
    for r, c in zip(rows, codes):
        if c in latest.index:
            v = float(latest[c])
            if v > 0 and v * QTY <= MAX_SINGLE_AMOUNT:
                r["price"] = v
                r["pc"] = v  # 无昨收对照时 pct 置 0，仅作展示列
    return rows


def build_lines(rows: list[dict], stamp: datetime, formula: str) -> list[str]:
    """通达信条件预警 7 列 + 行尾 TAB（GBK/CRLF，与真机样本一致）。"""
    stamp_s = stamp.strftime("%Y-%m-%d %H:%M")
    lines = []
    for r in rows:
        pct = ((r["price"] / r["pc"] - 1.0) * 100.0) if r["pc"] > 0 else 0.0
        volume = int(round(r["price"] * QTY * 10))  # 展示列：手数近似，不参与交易
        lines.append("\t".join([
            r["code"], r["name"], stamp_s, "%.2f" % r["price"],
            "%+.2f%%" % pct, str(volume), formula,
        ]) + "\t")
    return lines


def check_state(db_path: Path, cursor_path: Path, out_path: Path) -> None:
    print("== 三引擎批量报单测试存活状态 ==")
    if db_path.exists():
        con = sqlite3.connect("file:%s?mode=ro" % db_path.as_posix(), uri=True)
        for r in con.execute(
                "select id, name, engine, status, signal_file_path, "
                "execution_mode from live_sessions order by id"):
            print("  SESSION", r)
        print("  external_signals:", con.execute(
            "select status, count(*) from live_external_signals group by status"
        ).fetchall())
        print("  orders:", con.execute("select count(*) from live_orders").fetchone()[0],
              "slots:", con.execute(
                  "select count(*) from live_external_signal_slots").fetchone()[0])
        con.close()
    else:
        print("  DB 不存在：", db_path)
    print("  signal_file exists:", out_path.exists(), out_path)
    print("  cursor:", cursor_path.exists(),
          json.loads(cursor_path.read_text(encoding="utf-8")) if cursor_path.exists() else None)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pool", type=Path, default=DEFAULT_POOL)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--cursor", type=Path, default=DEFAULT_CURSOR)
    ap.add_argument("--formula", default=DEFAULT_FORMULA)
    ap.add_argument("--at", default="", help="信号时间 HH:MM（默认当前上海时间分钟）")
    ap.add_argument("--refresh-prices", action="store_true",
                    help="从 TQ 拉最新收盘作参考价（盘中会短时占 P2 通道）")
    ap.add_argument("--write", action="store_true", help="写入信号文件（默认仅 dry-run）")
    ap.add_argument("--import-json", type=Path, default=None,
                    help="同时导出手动导入用的 JSON（content 全文）")
    ap.add_argument("--check", action="store_true", help="只读核查三引擎会话与台账状态")
    args = ap.parse_args()

    if args.check:
        check_state(args.db, args.cursor, args.out)
        if not args.write:
            return 0

    rows = load_pool(args.pool)
    if not rows:
        print("ERROR: 名单为空", args.pool, file=sys.stderr)
        return 2
    if args.refresh_prices:
        rows = refresh_prices(rows)
    stamp = now_shanghai().replace(second=0, microsecond=0)
    if args.at:
        hh, mm = [int(x) for x in args.at.split(":")]
        stamp = stamp.replace(hour=hh, minute=mm)
    lines = build_lines(rows, stamp, args.formula)

    # 用平台同一套解析器自检：确保 50 行全部 ok、公式名匹配、当日新鲜
    parsed = preview_signal_text("\n".join(lines), {args.formula}, now=stamp)
    ok = sum(1 for p in parsed if p["status"] == "ok")
    print("STAMP=%s COUNT=%d PARSE_OK=%d FORMULA=%s" % (
        stamp.strftime("%Y-%m-%d %H:%M"), len(lines), ok, args.formula))
    for line in lines[:3]:
        print("  ", line.rstrip("\t"))
    if ok != len(lines):
        print("ERROR: 解析自检未全通过，拒绝写文件", file=sys.stderr)
        return 3

    if args.write:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        # GBK + CRLF：通达信条件预警原生编码；覆盖写避免旧批次被重复消费
        args.out.write_bytes(("\r\n".join(lines) + "\r\n").encode("gbk"))
        print("WROTE", args.out, args.out.stat().st_size, "bytes")
    if args.import_json:
        args.import_json.write_text(
            json.dumps({"content": "\n".join(lines)}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        print("WROTE", args.import_json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
