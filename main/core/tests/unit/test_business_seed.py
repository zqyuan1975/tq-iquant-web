"""业务种子（组合策略 + 已完成回测）导出/导入测试（临时库，不接触生产数据）。"""
from __future__ import annotations

import gzip
import logging
import sqlite3
from pathlib import Path

import pytest

from core.business import seed_import as si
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
    "create table stock_pool_stocks(id integer primary key, pool_id int, stock_code text, "
    "stock_name text)",
    "create table stock_pool_memberships(id integer primary key, pool_id int, stock_code text, "
    "effective_from text, effective_to text, source text, note text)",
    "create table portfolio_strategies(id integer primary key, name text, stock_pool_id int, "
    "initial_capital real, status text)",
    "create table strategies(id integer primary key, portfolio_id int, name text, "
    "capital_ratio real, formula_id int, stock_pool_id int)",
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
    # 策略级独立池：源码库 id 577/628，需与组合级一起按 code 重映射（2026-12-21 P1）
    con.executemany("insert into strategies(id,portfolio_id,name,capital_ratio,formula_id,stock_pool_id) values(?,?,?,?,?,?)", [
        (1, 1, "策略A", 1.0, 1, 577), (2, 5, "策略B", 1.0, 1, 628)])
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
    # 策略级独立池同样必须按 code 重映射（2026-12-21 P1 回归）。
    # 策略1 属组合1（池 577→000905），目标库 000905 的 id=11。
    st = dict(con.execute("select id, stock_pool_id from strategies"))
    assert st.get(1) == 11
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


def _selection_seed_with_components(tmp_path: Path) -> Path:
    """迷你选股种子：源码池 577 带一条成分，用于降级回填回归。"""
    raw = tmp_path / "selection_raw.sqlite3"
    con = sqlite3.connect(str(raw))
    con.execute("create table stock_pool_stocks(id integer primary key, pool_id int, "
                "stock_code text, stock_name text)")
    con.execute("create table stock_pool_memberships(id integer primary key, pool_id int, "
                "stock_code text, effective_from text, effective_to text, source text, note text)")
    con.execute("insert into stock_pool_stocks values(1,577,'000001.SZ','平安银行')")
    con.execute("insert into stock_pool_memberships values"
                "(1,577,'000001.SZ','2026-01-01',NULL,'test','')")
    con.commit()
    con.close()
    gz = tmp_path / "selection_seed.sqlite3.gz"
    with gzip.open(gz, "wb") as fout:
        fout.write(raw.read_bytes())
    return gz


def test_import_backfills_components_for_created_pools(tmp_path: Path, monkeypatch):
    """补建空壳池后必须按选股种子回填成分（P2-4b 死代码回归）。

    两个 bug 叠加曾让本路径完全无效：DETACH ... IF EXISTS 语法错使函数首句抛异常；
    回填又发生在 biz_pool_map 重算之前，新建池 target_id 全 NULL。
    """
    out = _export(tmp_path)
    monkeypatch.setattr(
        "core.selection.seed_import.default_seed_path",
        lambda: _selection_seed_with_components(tmp_path))
    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.execute("delete from stock_pools")
    con.commit()
    con.close()

    result = import_business_seed(dst, out)
    assert result["status"] == "imported"
    con = sqlite3.connect(str(dst))
    new_id = con.execute("select id from stock_pools where code='000905'").fetchone()[0]
    assert con.execute("select count(*) from stock_pool_stocks").fetchone()[0] > 0
    assert con.execute("select count(*) from stock_pool_memberships").fetchone()[0] > 0
    assert con.execute("select pool_id from stock_pool_stocks").fetchone()[0] == new_id
    assert con.execute("select pool_id from stock_pool_memberships").fetchone()[0] == new_id
    con.close()


def test_backfill_detaches_and_cleans_temp_dir(tmp_path: Path, monkeypatch, caplog):
    """降级回填不得在事务内 DETACH，也不得遗留 GB 级临时解压文件。

    曾有 bug：主连接处于 BEGIN IMMEDIATE 事务中，DETACH 附加库被 SQLite 拒绝
    （database sel_bf is locked），异常被 best-effort 吞掉后误报「回填失败」，
    且文件仍被 ATTACH 占用导致 rmtree 失败、遗留 1.2 GB 临时目录（2026-12-21）。
    """
    out = _export(tmp_path)
    monkeypatch.setattr(
        "core.selection.seed_import.default_seed_path",
        lambda: _selection_seed_with_components(tmp_path))
    made_dirs: list[Path] = []
    real_mkdtemp = si.tempfile.mkdtemp

    def tracking_mkdtemp(*args, **kwargs):
        p = Path(real_mkdtemp(*args, **kwargs))
        made_dirs.append(p)
        return str(p)

    monkeypatch.setattr(si.tempfile, "mkdtemp", tracking_mkdtemp)

    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.execute("delete from stock_pools")
    con.commit()
    con.close()

    with caplog.at_level(logging.WARNING):
        result = import_business_seed(dst, out)
    assert result["status"] == "imported"
    assert "补建池成分回填失败" not in caplog.text, caplog.text
    backfill_dirs = [p for p in made_dirs if p.name.startswith("biz_pool_bf_")]
    assert backfill_dirs, "未触发降级回填临时目录"
    assert all(not p.exists() for p in backfill_dirs), [str(p) for p in backfill_dirs]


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


def test_residual_child_rows_make_db_nonempty(tmp_path: Path):
    """主表清空但子表有残留时不得误判为空库（2026-12-21 P3 回归）。

    此前只检查 3 张主表，残留 chan_review_* 会被判为全新库再次导入，遇到
    唯一键冲突整批回滚、每次启动重试。
    """
    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.execute("create table chan_review_run(id integer primary key, fingerprint text)")
    con.execute("insert into chan_review_run values(1,'fp')")
    con.commit()
    con.close()
    assert not business_tables_empty(dst)  # 主表都空，但子表残留 → 已有数据


def test_schema_skip_result_has_no_rows_key(tmp_path: Path):
    """schema 不一致的 skipped 结果不含 rows，ensure 不得直接访问 rows（P3 回归）。"""
    out = _export(tmp_path)
    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.execute("delete from alembic_version")
    con.execute("insert into alembic_version values('older_head')")
    con.commit()
    con.close()
    result = import_business_seed(dst, out)
    assert result["status"] == "skipped"
    assert "rows" not in result  # ensure 已按 status 防护，不再 KeyError


def test_ensure_respects_backtest_group_unchecked(tmp_path, monkeypatch):
    """未勾选「回测与策略」组时业务种子跳过（2026-12-21 P2 回归）。"""
    import json
    from core.business import seed_import as bi
    from core import base_data

    out = _export(tmp_path)
    dst = tmp_path / "dst.db"
    con = _make_db(dst)
    con.commit()
    con.close()
    # install-manifest.json 在 <root> 下（= db.parent.parent），构造 backtest.checked=false
    manifest = dst.parent.parent / "install-manifest.json"
    manifest.write_text(json.dumps({"groups": [
        {"id": "backtest", "checked": False},
        {"id": "selection", "checked": True},
    ]}), encoding="utf-8")

    class _Engine:
        class url:
            database = str(dst)

    monkeypatch.setattr("core.db.engine", _Engine())
    monkeypatch.setattr(base_data, "seed_import_suppressed", lambda p: False)
    result = bi.ensure_business_seed_imported(out)
    assert result["status"] == "skipped"
    assert result["reason"] == "group_unchecked_at_install"


def test_data_group_checked_finds_manifest_at_install_root(tmp_path, monkeypatch):
    """数据根回落到 LOCALAPPDATA 时，仍能从安装根找到清单（C 回归）。"""
    import json
    import sys

    from core import base_data

    install_root = tmp_path / "install"
    install_root.mkdir()
    (install_root / "install-manifest.json").write_text(json.dumps({"groups": [
        {"id": "backtest", "checked": False},
    ]}), encoding="utf-8")
    local_db = tmp_path / "LOCALAPPDATA" / "创懿基金量化投资平台" / "data" / "dev.db"
    local_db.parent.mkdir(parents=True)
    assert base_data.data_group_checked(local_db, "backtest") is True  # 无候选清单 → 不阻断

    # 候选 1：TQ_APP_ROOT 显式指向安装根
    monkeypatch.setenv("TQ_APP_ROOT", str(install_root))
    assert base_data.data_group_checked(local_db, "backtest") is False
    monkeypatch.delenv("TQ_APP_ROOT")

    # 候选 2：打包版 exe 同级（源码 Python 解释器不作为安装根）
    fake_exe = install_root / "tq-iquant.exe"
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    assert base_data.data_group_checked(local_db, "backtest") is False
