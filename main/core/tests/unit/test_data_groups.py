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
