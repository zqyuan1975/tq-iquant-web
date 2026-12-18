"""业务种子（组合策略 + 已完成回测）导出/导入测试（临时库，不接触生产数据）。"""
from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path

import pytest

from core.business.seed_export import export_business_seed
from core.business.seed_import import (
    business_tables_empty,
    import_business_seed,
)

DDL = [
    "create table alembic_version(version_num varchar(32) primary key)",
    "create table formulas(id integer primary key, name text, content text)",
    "create table formula_signals(id integer primary key, formula_id int, signal_name text, "
    "signal_type text, trigger_value real)",
    "create table stock_pools(id integer primary key, code text unique, name text, source text, "
    "created_at text, updated_at text)",
    "create table portfolio_strategies(id integer primary key, name text, stock_pool_id int, "
    "initial_capital real, status text)",
    "create table strategies(id integer primary key, portfolio_id int, name text, "
    "capital_ratio real, formula_id int)",
    "create table portfolio_pools(id integer primary key, portfolio_id int, pool_id int)",
    "create table backtest_records(id integer primary key, portfolio_strategy_id int, "
    "name text, status text)",
    "create table backtest_evaluations(id integer primary key, backtest_record_id int, "
    "annual_return real)",
    "create table backtest_daily_snapshots(id integer primary key, backtest_record_id int, "
    "snap_date text, total_value real)",
    "create table backtest_trades(id integer primary key, backtest_record_id int, "
    "strategy_id int, stock_code text)",
    "create table backtest_decision_events(id integer primary key, backtest_record_id int, "
    "gate text)",
    "create table backtest_crisis_alphas(id integer primary key, backtest_record_id int, "
    "status text)",
    "create table backtest_market_regime_analyses(id integer primary key, backtest_record_id int, "
    "status text)",
    "create table backtest_persistence_analyses(id integer primary key, backtest_record_id int, "
    "status text)",
    "create table backtest_robustness_analyses(id integer primary key, backtest_record_id int, "
    "status text)",
    "create table backtest_run_groups(id integer primary key, name text)",
    "create table live_orders(id integer primary key, secret text)",
]


def _make_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    for stmt in DDL:
        con.execute(stmt)
    con.execute("insert into alembic_version values('f6d7e8f9a0b1')")
    return con


def _seed_source(path: Path) -> None:
    con = _make_db(path)
    con.executemany("insert into stock_pools(id,code,name,source) values(?,?,?,?)", [
        (577, "000905", "中证500成分股", "tq_index"),
        (628, "399303", "国证2000成分股", "tq_index"),
        (5, "SEL_GROWTH", "选股池", "tq_index"),
    ])
    con.executemany("insert into portfolio_strategies values(?,?,?,?,?)", [
        (1, "中证500绝对收益", 577, 12000000, "active"),
        (5, "微盘动量", 628, 12000000, "active"),
    ])
    con.execute("insert into formulas values(1,'创懿动量模型','content')")
    con.execute("insert into formula_signals values(1,1,'OPEN','open',0.5)")
    con.executemany("insert into strategies(id,portfolio_id,name,capital_ratio,formula_id) values(?,?,?,?,?)", [
        (1, 1, "策略A", 1.0, 1), (2, 5, "策略B", 1.0, 1)])
    con.executemany("insert into portfolio_pools values(?,?,?)", [(29, 1, 577), (16, 5, 628)])
    con.executemany("insert into backtest_records values(?,?,?,?)", [
        (1, 1, "回测1", "completed"), (5, 5, "回测5", "completed"),
        (7, 5, "回测7", "running"),
    ])
    con.executemany("insert into backtest_evaluations values(?,?,?)", [
        (1, 1, 0.4), (2, 5, 0.48)])
    con.executemany("insert into backtest_daily_snapshots values(?,?,?,?)", [
        (1, 1, "2026-01-01", 100.0), (2, 5, "2026-01-01", 100.0)])
    con.executemany("insert into backtest_trades values(?,?,?,?)", [
        (1, 1, 1, "000001.SZ"), (2, 5, 2, "000002.SZ")])
    con.executemany("insert into backtest_decision_events values(?,?,?)", [
        (1, 1, "OPEN"), (2, 5, "OPEN")])
    for t in ("backtest_crisis_alphas", "backtest_market_regime_analyses",
              "backtest_persistence_analyses", "backtest_robustness_analyses"):
        con.execute(f"insert into {t} values(1,1,'ok')")
    con.execute("insert into backtest_run_groups values(1,'组1')")
    con.execute("insert into live_orders values(1,'实盘密钥')")
    con.commit()
    con.close()


def _export(tmp_path: Path) -> Path:
    src = tmp_path / "src.db"
    _seed_source(src)
    out = tmp_path / "business_seed.sqlite3.gz"
    stats = export_business_seed(src, out)
    assert stats["record_ids"] == [1, 5]
    assert stats["counts"]["backtest_records"] == 2
    return out


def test_export_only_business_scope(tmp_path: Path):
    out = _export(tmp_path)
    raw = tmp_path / "raw.sqlite3"
    with gzip.open(out, "rb") as fin, raw.open("wb") as fout:
        fout.write(fin.read())
    con = sqlite3.connect(str(raw))
    tables = {r[0] for r in con.execute(
        "select name from sqlite_master where type='table'")}
    assert "live_orders" not in tables
    assert "stock_pools" not in tables  # 池只留 id→code 映射，不整表随业务种子
    assert {"portfolio_strategies", "backtest_records", "backtest_trades"} <= tables
    assert con.execute("select count(*) from backtest_records").fetchone()[0] == 2
    assert con.execute("select count(*) from backtest_trades").fetchone()[0] == 2
    assert con.execute("select count(*) from portfolio_strategies").fetchone()[0] == 2
    con.close()


def test_import_remaps_pool_ids_by_code(tmp_path: Path):
    out = _export(tmp_path)
    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    # 目标库池 id 与源码库错位：code 000905 在目标库是 id=11，399303 是 id=12。
    con.execute("delete from stock_pools")
    con.executemany("insert into stock_pools(id,code,name,source) values(?,?,?,?)", [
        (11, "000905", "中证500成分股", "tq_index"),
        (12, "399303", "国证2000成分股", "tq_index"),
    ])
    con.commit()
    con.close()

    assert business_tables_empty(dst)
    result = import_business_seed(dst, out)
    assert result["status"] == "imported"
    con = sqlite3.connect(str(dst))
    ps = dict(con.execute("select id, stock_pool_id from portfolio_strategies"))
    assert ps == {1: 11, 5: 12}
    pools = dict(con.execute("select id, pool_id from portfolio_pools"))
    assert pools == {29: 11, 16: 12}
    assert con.execute("select count(*) from backtest_records").fetchone()[0] == 2
    assert con.execute("select count(*) from backtest_trades").fetchone()[0] == 2
    con.close()


def test_import_creates_missing_pools(tmp_path: Path):
    """选股种子被跳过时，业务种子按自带池元数据补建池后仍可导入（schema 组合兜底）。"""
    out = _export(tmp_path)
    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.execute("delete from stock_pools")  # 目标库无任何池（模拟选股种子跳过）
    con.commit()
    con.close()
    result = import_business_seed(dst, out)
    assert result["status"] == "imported"
    con = sqlite3.connect(str(dst))
    pools = {r[0]: r[1] for r in con.execute("select code, id from stock_pools")}
    assert set(pools) == {"000905", "399303"}
    ps = dict(con.execute("select id, stock_pool_id from portfolio_strategies"))
    assert ps[1] == pools["000905"] and ps[5] == pools["399303"]
    assert con.execute("select count(*) from backtest_records").fetchone()[0] == 2
    con.close()


def test_skip_when_business_data_exists(tmp_path: Path):
    out = _export(tmp_path)
    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.execute("insert into stock_pools(id,code,name,source) values(11,'000905','x','tq_index')")
    con.execute("insert into portfolio_strategies values(99,'用户自建',11,1000000,'active')")
    con.commit()
    con.close()
    assert not business_tables_empty(dst)
    # 钩子层（ensure_business_seed_imported）用 business_tables_empty 判定后跳过，
    # 不调用 import_business_seed，保证已有数据不覆盖；这里验证判定与数据未被改写。
    con = sqlite3.connect(str(dst))
    assert con.execute("select count(*) from portfolio_strategies").fetchone()[0] == 1
    assert con.execute("select name from portfolio_strategies").fetchone()[0] == "用户自建"
    con.close()


def test_schema_mismatch_skips(tmp_path: Path):
    out = _export(tmp_path)
    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.execute("delete from alembic_version")
    con.execute("insert into alembic_version values('older_head')")
    con.commit()
    con.close()
    result = import_business_seed(dst, out)
    assert result["status"] == "skipped"
    assert result["reason"] == "schema_version_mismatch"
    con = sqlite3.connect(str(dst))
    assert con.execute("select count(*) from backtest_records").fetchone()[0] == 0
    con.close()
