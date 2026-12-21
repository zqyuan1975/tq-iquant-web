"""数据组表清单回归（2026-12-21 P2）。

复盘结果库（chan_review_run/signal）与组合多池关联表（portfolio_pools）
必须纳入数据组，否则升级处置「未勾选即清空」覆盖不到、安装器组统计也看不到。
"""
from __future__ import annotations


def test_chan_tables_cover_review_store():
    from core.data_groups import CHAN_TABLES, GROUP_IDS, group_by_id

    assert "chan_review_run" in CHAN_TABLES
    assert "chan_review_signal" in CHAN_TABLES
    chan = group_by_id("chan")
    assert "chan_review_run" in chan["tables"]
    assert "chan_review_signal" in chan["tables"]


def test_live_deps_cover_portfolio_pools():
    from core.data_groups import LIVE_DEPS_TABLES, group_by_id

    assert "portfolio_pools" in LIVE_DEPS_TABLES
    deps = group_by_id("live_deps")
    assert "portfolio_pools" in deps["tables"]


def test_installer_db_probe_groups_match_runtime_lists():
    """安装器探针的离线清单必须与运行时清单一字不差（防再次漂移）。

    db_probe.py 跑在旧版 exe 里不能 import 新版模块，只能手抄一份；
    没有一致性闸门时，新增表只改运行时侧会让安装器统计/清理口径漏表。
    """
    import importlib.util
    from pathlib import Path

    from core.data_groups import GROUPS as RUNTIME_GROUPS

    probe_path = Path(__file__).resolve().parents[4] / "packaging" / "db_probe.py"
    spec = importlib.util.spec_from_file_location("db_probe_under_test", probe_path)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    installer = {gid: set(tables) for gid, _label, tables, _key, _files in probe.GROUPS}

    assert set(installer) == {g["id"] for g in RUNTIME_GROUPS}
    for group in RUNTIME_GROUPS:
        assert installer[group["id"]] == set(group["tables"]), (
            f"数据组 {group['id']} 两份清单不一致："
            f"安装器缺 {sorted(set(group['tables']) - installer[group['id']])}，"
            f"多 {sorted(installer[group['id']] - set(group['tables']))}"
        )
