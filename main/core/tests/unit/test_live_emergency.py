"""M2 全局应急开关单元测试（服务层 + 引擎同步回调）。"""
from core.services import live_service


class _FakeEngine:
    def __init__(self):
        self.halt = None

    def set_global_halt(self, halted):
        self.halt = halted


def test_emergency_defaults_off(db_session):
    state = live_service.get_emergency(db_session)
    assert state["halt_new_positions"] is False


def test_pause_and_resume_syncs_running_engines(db_session):
    engine = _FakeEngine()
    engines = {1: engine}
    state = live_service.set_global_halt(
        db_session, True, "盘中异常", "tester", engines)
    assert state["halt_new_positions"] is True
    assert state["reason"] == "盘中异常"
    assert engine.halt is True

    state = live_service.set_global_halt(
        db_session, False, "恢复", "tester", engines)
    assert state["halt_new_positions"] is False
    assert engine.halt is False


def test_liquidate_requires_explicit_confirm(db_session):
    class _Probe:
        def emergency_liquidate_all(self, **kwargs):
            raise AssertionError("confirm 未过不应触达引擎")

    ok, error = live_service.liquidate_all(
        db_session, "yes", "test", {1: _Probe()}, dry_run=True)
    assert ok is False
    assert error[0] == 400


def test_liquidate_calls_engine(db_session):
    class _LiquidEngine:
        def __init__(self):
            self.reason = None
            self.operator = None
            self.dry_run = None

        def emergency_liquidate_all(self, reason=None, operator=None,
                                    dry_run=False):
            self.reason = reason
            self.operator = operator
            self.dry_run = dry_run
            return {"submitted": 2, "blocked": 1, "deferred": 0,
                    "errors": 0, "details": []}

    engine = _LiquidEngine()
    ok, data = live_service.liquidate_all(
        db_session, "LIQUIDATE", "风控事件", {7: engine}, "tester")
    assert ok is True
    assert engine.reason == "风控事件"
    assert engine.operator == "tester"
    assert engine.dry_run is False
    assert data["results"][0]["session_id"] == 7
    assert data["results"][0]["submitted"] == 2
    assert data["results"][0]["blocked"] == 1


def test_liquidate_passes_dry_run_flag(db_session):
    class _LiquidEngine:
        def __init__(self):
            self.dry_run = None

        def emergency_liquidate_all(self, reason=None, operator=None,
                                    dry_run=False):
            self.dry_run = dry_run
            return {"submitted": 1, "blocked": 0, "deferred": 0,
                    "errors": 0, "details": []}

    engine = _LiquidEngine()
    ok, data = live_service.liquidate_all(
        db_session, "LIQUIDATE", None, {3: engine}, dry_run=True)
    assert ok is True
    assert engine.dry_run is True
    assert data["dry_run"] is True
    assert data["results"][0]["submitted"] == 1


def test_liquidate_passes_counter_available_mode(db_session):
    class _LiquidEngine:
        def __init__(self):
            self.clear_mode = None

        def emergency_liquidate_all(self, reason=None, operator=None,
                                    dry_run=False, clear_mode="rules"):
            self.clear_mode = clear_mode
            return {"submitted": 3, "blocked": 0, "deferred": 0,
                    "errors": 0, "skipped": 2, "details": []}

    engine = _LiquidEngine()
    ok, data = live_service.liquidate_all(
        db_session, "LIQUIDATE", "柜台清仓", {3: engine}, "tester",
        clear_mode="counter_available")
    assert ok is True
    assert engine.clear_mode == "counter_available"
    assert data["clear_mode"] == "counter_available"
    assert data["results"][0]["skipped"] == 2


def test_liquidate_rejects_unknown_clear_mode(db_session):
    """非法 clear_mode 必须显式 400，不得静默回退按 rules 档执行。"""
    called = []

    class _LiquidEngine:
        def emergency_liquidate_all(self, **kwargs):
            called.append(kwargs)
            return {"submitted": 0, "blocked": 0, "deferred": 0,
                    "errors": 0, "skipped": 0, "details": []}

    ok, err = live_service.liquidate_all(
        db_session, "LIQUIDATE", "typo", {3: _LiquidEngine()},
        clear_mode="counter_availble")
    assert ok is False
    assert err[0] == 400
    assert "clear_mode" in err[1]
    assert called == []
