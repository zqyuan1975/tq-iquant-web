"""校正脚本 fix_strategy_pool_refs 的单元测试。

覆盖：错位识别 / code 语义对齐 / dry-run 无副作用 / 写入 + 幂等 / FK 校验 /
合法独立池仅告警 / VACUUM INTO 一致性备份。用最小 schema 的临时库，不依赖真实数据。
"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

# 脚本无包结构（main/tools），按文件路径加载
_SCRIPT = Path(__file__).resolve().parents[3] / "tools" / "fix_strategy_pool_refs.py"
_spec = importlib.util.spec_from_file_location("fix_strategy_pool_refs", _SCRIPT)
fx = importlib.util.module_from_spec(_spec)
sys.modules["fix_strategy_pool_refs"] = fx
_spec.loader.exec_module(fx)


DDL = """
create table stock_pools(id integer primary key, code text);
create table portfolio_strategies(id integer primary key, name text, stock_pool_id int);
create table strategies(
  id integer primary key, portfolio_id int, name text, stock_pool_id int,
  foreign key(portfolio_id) references portfolio_strategies(id),
  foreign key(stock_pool_id) references stock_pools(id));
"""


def _make_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(DDL)
    # 正确池：571=000905(中证500), 577=000300(沪深300)
    # 错位值：577 在源码库指中证500，但在本库 id577=000300 → 语义错位
    con.executemany("insert into stock_pools(id,code) values(?,?)",
                    [(571, "000905"), (577, "000300"), (620, "399303")])
    con.execute("insert into portfolio_strategies values(1,'中证500组合',571)")
    con.execute("insert into portfolio_strategies values(2,'沪深300组合',577)")
    # strategy1 应指571却错指577；strategy2 已正确指577
    con.execute("insert into strategies values(1,1,'中证500策略',577)")
    con.execute("insert into strategies values(2,2,'沪深300策略',577)")
    con.commit()
    con.close()


def test_analyze_detects_only_misaligned(tmp_path: Path):
    db = tmp_path / "d.db"
    _make_db(db)
    plan, warnings, problems = fx.analyze(db)
    assert problems == [] and warnings == []
    assert len(plan) == 1
    assert plan[0]["strategy_id"] == 1
    assert plan[0]["from_id"] == 577 and plan[0]["from_code"] == "000300"
    assert plan[0]["to_id"] == 571 and plan[0]["to_code"] == "000905"


def test_apply_fix_and_idempotent(tmp_path: Path):
    db = tmp_path / "d.db"
    _make_db(db)
    plan, _, _ = fx.analyze(db)
    bak = fx.apply_fix(db, plan, backup=True)
    assert bak is not None and bak.exists()

    con = sqlite3.connect(str(db))
    assert con.execute(
        "select stock_pool_id from strategies where id=1").fetchone()[0] == 571
    assert con.execute(
        "select stock_pool_id from strategies where id=2").fetchone()[0] == 577  # 未动
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.close()

    # 幂等：再次 analyze 应无错位
    plan2, _, problems2 = fx.analyze(db)
    assert problems2 == [] and plan2 == []


def test_missing_db_is_blocking(tmp_path: Path):
    plan, warnings, problems = fx.analyze(tmp_path / "none.db")
    assert plan == [] and problems and "不存在" in problems[0]


def test_no_false_fix_when_pool_codes_equal(tmp_path: Path):
    """即使 id 属于源码集合，只要 code 与组合池一致就不改（避免误伤）。"""
    db = tmp_path / "d.db"
    _make_db(db)
    con = sqlite3.connect(str(db))
    # 组合2 的池改成 571(code 000905)，策略2 也指 571 → code 一致，不应改
    con.execute("update portfolio_strategies set stock_pool_id=571 where id=2")
    con.execute("update strategies set stock_pool_id=571 where id=2")
    con.commit()
    con.close()
    plan, _, _ = fx.analyze(db)
    assert all(r["strategy_id"] != 2 for r in plan)


def test_legal_independent_pool_is_warned_not_fixed(tmp_path: Path):
    """策略级独立池（非源码池 id）与组合池 code 不同时只告警，绝不自动改。"""
    db = tmp_path / "d.db"
    _make_db(db)
    con = sqlite3.connect(str(db))
    con.execute("insert into strategies values(3,1,'独立池策略',620)")
    con.commit()
    con.close()

    plan, warnings, problems = fx.analyze(db)
    assert problems == []
    assert [r["strategy_id"] for r in plan] == [1]
    assert any("3" in w and "620" in w for w in warnings)

    fx.apply_fix(db, plan, backup=False)
    con = sqlite3.connect(str(db))
    assert con.execute(
        "select stock_pool_id from strategies where id=3").fetchone()[0] == 620
    con.close()


def test_backup_is_consistent_snapshot(tmp_path: Path):
    """备份必须是 VACUUM INTO 一致性快照，而非裸 copy2（WAL 未提交内容会丢）。"""
    db = tmp_path / "d.db"
    _make_db(db)
    plan, _, _ = fx.analyze(db)
    bak = fx.apply_fix(db, plan, backup=True)

    con = sqlite3.connect(str(bak))
    assert con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    # 快照保留写入前的值（错位行尚未修正）
    assert con.execute(
        "select stock_pool_id from strategies where id=1").fetchone()[0] == 577
    con.close()
    assert not Path(str(bak) + "-wal").exists()
