"""账户级聚合风控（D1/D2）单元测试。

用最小 fake portfolio（只暴露 portfolio_id + risk_equity）驱动
AccountRiskService，不构造完整 LiveEngine；notify 由 conftest 强制关闭。
"""
from datetime import datetime
from decimal import Decimal

import pytest

from core.engine.live.account_risk import (
    AccountRiskService,
    DEFAULT_DAILY_LOSS_LIMIT,
    DEFAULT_MAX_DRAWDOWN,
)
from core.engine.live.context import EngineContext


class _FakePortfolio:
    def __init__(self, portfolio_id: int, value):
        self.portfolio_id = portfolio_id
        self.value = Decimal(str(value))

    def risk_equity(self):
        return self.value


def _make(value, *, enabled=True, max_drawdown="0.10",
          daily_loss_limit="0.05", state=None, extra_values=()):
    ports = [_FakePortfolio(1, value)]
    for idx, extra in enumerate(extra_values, start=2):
        ports.append(_FakePortfolio(idx, extra))
    ctx = EngineContext(
        session_id=9, portfolios=ports, dispatcher=None,
        db_session_factory=lambda: (_ for _ in ()).throw(RuntimeError("no db")),
    )
    events = []
    svc = AccountRiskService(ctx, lambda kind, payload: events.append(
        (kind, payload)), {
        "enabled": enabled,
        "max_drawdown": max_drawdown,
        "daily_loss_limit": daily_loss_limit,
        "state": state,
    })
    return svc, ports, events


def _bar(hour, day=18):
    return datetime(2026, 11, day, hour, 0)


def test_disabled_service_is_noop():
    svc, ports, events = _make(100, enabled=False)
    svc.on_bar(_bar(10))
    assert svc.halted is False
    assert events == []
    assert svc.peak_value == Decimal("0")


def test_defaults_when_threshold_missing():
    svc, _, _ = _make(100, max_drawdown=None, daily_loss_limit=None)
    assert svc.max_drawdown == DEFAULT_MAX_DRAWDOWN
    assert svc.daily_loss_limit == DEFAULT_DAILY_LOSS_LIMIT


def test_warn_levels_fire_once_per_day():
    svc, ports, events = _make(100, max_drawdown="0.10")
    svc.on_bar(_bar(10))  # peak=100
    ports[0].value = Decimal("94")  # dd=6% → 60% 分档
    svc.on_bar(_bar(11))
    ports[0].value = Decimal("95")  # 仍 5% → 不新增
    svc.on_bar(_bar(12))
    ports[0].value = Decimal("92")  # dd=8% → 80% 分档
    svc.on_bar(_bar(13))
    levels = [p["level"] for k, p in events if p.get("rule") == "account_max_drawdown"]
    assert levels == ["60", "80"]
    assert svc.breaker_active is False


def test_breaker_triggers_and_halts():
    svc, ports, events = _make(100, max_drawdown="0.10")
    svc.on_bar(_bar(10))
    ports[0].value = Decimal("89")  # dd=11% ≥ 10%
    svc.on_bar(_bar(11))
    assert svc.breaker_active is True
    assert svc.halted is True
    assert svc.triggers == 1
    levels = [p["level"] for k, p in events if p.get("rule") == "account_max_drawdown"]
    assert "100" in levels


def test_breaker_recovers_next_trading_day():
    svc, ports, _ = _make(100, max_drawdown="0.10")
    svc.on_bar(_bar(10))
    ports[0].value = Decimal("89")
    svc.on_bar(_bar(11))
    assert svc.halted is True
    ports[0].value = Decimal("100")
    svc.on_bar(_bar(10, day=19))
    assert svc.breaker_active is False
    assert svc.halted is False


def test_manual_recovery_after_three_triggers():
    svc, ports, _ = _make(100, max_drawdown="0.10")
    for day in (18, 19, 20):
        ports[0].value = Decimal("100")
        svc.on_bar(_bar(10, day=day))
        ports[0].value = Decimal("89")
        svc.on_bar(_bar(11, day=day))
    assert svc.triggers >= 3
    assert svc.manual_recovery is True
    ports[0].value = Decimal("100")
    svc.on_bar(_bar(10, day=21))
    # 手动恢复后不再次日自动解除
    assert svc.breaker_active is True
    svc.recover(reason="人工确认")
    assert svc.breaker_active is False
    assert svc.manual_recovery is False
    assert svc.triggers == 0


def test_daily_loss_pauses_then_resets_next_day():
    svc, ports, events = _make(100, max_drawdown="0.50",
                               daily_loss_limit="0.05")
    svc.on_bar(_bar(10, day=18))
    svc.on_bar(_bar(14, day=18))  # 昨收 = 100
    ports[0].value = Decimal("94")  # -6% ≥ 5%
    svc.on_bar(_bar(10, day=19))
    assert svc.daily_pause_active is True
    assert svc.halted is True
    kinds = [p["rule"] for k, p in events]
    assert "account_daily_loss" in kinds
    ports[0].value = Decimal("100")
    svc.on_bar(_bar(10, day=20))
    assert svc.daily_pause_active is False
    assert svc.halted is False


def test_state_payload_roundtrip():
    svc, ports, _ = _make(100, max_drawdown="0.10")
    svc.on_bar(_bar(10))
    ports[0].value = Decimal("89")
    svc.on_bar(_bar(11))
    raw = svc.state_payload()

    restored, _, _ = _make(100, max_drawdown="0.10", state=raw)
    assert restored.peak_value == svc.peak_value
    assert restored.breaker_active is True
    assert restored.triggers == svc.triggers
    assert restored.peak_value == Decimal("100")


def test_multi_portfolio_aggregation():
    svc, ports, _ = _make(60, max_drawdown="0.10",
                          extra_values=[Decimal("40")])
    svc.on_bar(_bar(10))
    assert svc.peak_value == Decimal("100")
    ports[0].value = Decimal("50")
    ports[1].value = Decimal("39")  # 合计 89 → dd 11% 触发
    svc.on_bar(_bar(11))
    assert svc.breaker_active is True


# ---------------------------------------------------------------------------
# 「留空=不设」：显式清空的阈值不再回落默认值，也不触发该条熔断（2026-12-24）
# ---------------------------------------------------------------------------
def _make_cleared(value, cleared, *, max_drawdown="0.10",
                  daily_loss_limit="0.05"):
    ports = [_FakePortfolio(1, value)]
    ctx = EngineContext(
        session_id=9, portfolios=ports, dispatcher=None,
        db_session_factory=lambda: (_ for _ in ()).throw(RuntimeError("no db")),
    )
    events = []
    svc = AccountRiskService(ctx, lambda kind, payload: events.append(
        (kind, payload)), {
        "enabled": True,
        "max_drawdown": max_drawdown,
        "daily_loss_limit": daily_loss_limit,
        "cleared": cleared,
    })
    return svc, ports, events


def test_cleared_threshold_is_none_and_never_triggers():
    """cleared 清单命中 → 阈值 None（不设），回撤/日亏再大也不熔断。"""
    svc, ports, events = _make_cleared(
        100, ["max_drawdown", "daily_loss_limit"])
    assert svc.max_drawdown is None and svc.daily_loss_limit is None
    svc.on_bar(_bar(10))
    ports[0].value = Decimal("50")  # -50%
    svc.on_bar(_bar(11))
    svc.on_bar(_bar(10, day=19))
    ports[0].value = Decimal("20")
    svc.on_bar(_bar(11, day=19))
    assert svc.breaker_active is False
    assert svc.daily_pause_active is False
    assert svc.halted is False
    assert events == []


def test_cleared_only_one_line_keeps_other():
    """只清空回撤线：日亏线照常生效。"""
    svc, ports, _ = _make_cleared(100, ["max_drawdown"], max_drawdown="0.01")
    assert svc.max_drawdown is None
    assert svc.daily_loss_limit == Decimal("0.05")
    svc.on_bar(_bar(10, day=18))
    svc.on_bar(_bar(14, day=18))
    ports[0].value = Decimal("94")  # -6% ≥ 日亏 5%
    svc.on_bar(_bar(10, day=19))
    assert svc.daily_pause_active is True


def test_apply_config_three_states_and_state_roundtrip():
    """apply_config：不传=不改；None=清空；数值=更新。清空标记随状态持久化。"""
    svc, _, _ = _make(100, max_drawdown="0.10")
    svc.apply_config(max_drawdown=None)
    assert svc.max_drawdown is None
    svc.apply_config(daily_loss_limit="0.20")
    assert svc.daily_loss_limit == Decimal("0.20")
    svc.apply_config()  # 不传 = 保持
    assert svc.max_drawdown is None and svc.daily_loss_limit == Decimal("0.20")
    raw = svc.state_payload()
    restored, _, _ = _make(100, max_drawdown="0.10", state=raw)
    # 清空标记随状态回读：即使调用方按旧配置构造，也保持「不设」
    assert restored.max_drawdown is None
    assert restored.daily_loss_limit == Decimal("0.05")
    # 重新设置数值 → 清空标记移除
    restored.apply_config(max_drawdown="0.12")
    assert restored.max_drawdown == Decimal("0.12")
    assert "max_drawdown" not in restored._cleared


# ---------------------------------------------------------------------------
# update_account_risk 三态：键缺失=不改 / 显式 null=清空写 NULL + cleared 标记
# ---------------------------------------------------------------------------
def _mk_session(db):
    from core.models import LiveSession
    row = LiveSession(name="s", mode="simulation", engine="tdx",
                      status="stopped", execution_mode="alert")
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_update_account_risk_missing_key_keeps_value(db_session):
    from core.services import live_service as svc
    row = _mk_session(db_session)
    ok_flag, _ = svc.update_account_risk(
        db_session, row.id, {"enabled": True, "max_drawdown": 0.2}, {})
    assert ok_flag is True
    db_session.refresh(row)
    assert row.account_max_drawdown == Decimal("0.200000")
    # 只改开关：键缺失的阈值保持原值（不退化为「清空」）
    ok_flag, _ = svc.update_account_risk(
        db_session, row.id, {"enabled": False}, {})
    assert ok_flag is True
    db_session.refresh(row)
    assert row.account_max_drawdown == Decimal("0.200000")
    assert row.account_daily_loss_limit is None


def test_update_account_risk_explicit_null_clears_and_marks(db_session):
    from core.services import live_service as svc
    row = _mk_session(db_session)
    svc.update_account_risk(
        db_session, row.id,
        {"enabled": True, "max_drawdown": 0.2, "daily_loss_limit": 0.08}, {})
    # 显式 null → 写 NULL，并在 state JSON 记 cleared（下次启动按不设解释）
    ok_flag, data = svc.update_account_risk(
        db_session, row.id, {"max_drawdown": None}, {})
    assert ok_flag is True
    db_session.refresh(row)
    assert row.account_max_drawdown is None
    assert row.account_daily_loss_limit == Decimal("0.080000")
    assert svc._account_risk_cleared(row.account_risk_state) == {"max_drawdown"}
    assert data["max_drawdown"] is None
    # 启动配置：清空的阈值不下发（引擎侧保持 None=不设），其余照旧
    cfg = svc._account_risk_threshold_config(row, {})
    assert "max_drawdown" not in cfg
    assert cfg["daily_loss_limit"] == Decimal("0.080000")
    # 重新设置数值 → cleared 标记移除、配置重新下发
    svc.update_account_risk(db_session, row.id, {"max_drawdown": 0.15}, {})
    db_session.refresh(row)
    assert svc._account_risk_cleared(row.account_risk_state) == set()
    assert svc._account_risk_threshold_config(row, {})["max_drawdown"] == Decimal("0.150000")


def test_update_account_risk_invalid_value_still_400(db_session):
    from core.services import live_service as svc
    row = _mk_session(db_session)
    ok_flag, error = svc.update_account_risk(
        db_session, row.id, {"max_drawdown": 0}, {})
    assert ok_flag is False and error[0] == 400


def test_update_account_risk_stopped_returns_full_state_fields(db_session):
    """未运行会话：PUT 返回也补齐内存态字段（前端状态表不再整片空白）。"""
    from core.services import live_service as svc
    row = _mk_session(db_session)
    ok_flag, data = svc.update_account_risk(
        db_session, row.id, {"enabled": True}, {})
    assert ok_flag is True
    for key in ("triggers", "peak_value", "breaker_trigger_date",
                "prev_close_value", "breaker_active", "daily_pause_active",
                "manual_recovery", "halted"):
        assert key in data
    assert data["triggers"] == 0
    assert data["running"] is False

