from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, Formula, FormulaSignal, LiveSession, LiveSessionPortfolio,
    PortfolioStrategy, StockPool, StockPoolStock, Strategy,
)
from core.services import live_service


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _seed_empty_pool(db, execution_mode="alert"):
    db.add(LiveSession(id=9, name="e", mode="simulation", status="stopped",
                       engine="tdx", execution_mode=execution_mode))
    pool = StockPool(code="E", name="e")
    db.add(pool)
    db.flush()
    f = Formula(id=9, name="momentum", content="C")
    db.add(f)
    db.flush()
    db.add(FormulaSignal(formula_id=9, signal_name="buy",
                         signal_type="OPEN", trigger_value=1))
    port = PortfolioStrategy(id=9, name="e", stock_pool_id=pool.id,
                             initial_capital=Decimal("100000"))
    db.add(port)
    db.add(LiveSessionPortfolio(session_id=9, portfolio_strategy_id=9))
    db.add(Strategy(id=9, portfolio_id=9, name="e1", formula_id=9,
                    period="1d", role="master", signal_frequency="1d"))
    db.commit()


def _seed(db, execution_mode="alert"):
    db.add(LiveSession(id=1, name="s", mode="simulation", status="stopped",
                       engine="tdx", execution_mode=execution_mode))
    pool = StockPool(code="P", name="p")
    db.add(pool)
    db.flush()
    db.add(StockPoolStock(pool_id=pool.id, stock_code="000001.SZ"))
    f = Formula(id=1, name="momentum", content="C")
    db.add(f)
    db.flush()
    db.add(FormulaSignal(formula_id=1, signal_name="buy",
                         signal_type="OPEN", trigger_value=1))
    port = PortfolioStrategy(id=1, name="p", stock_pool_id=pool.id,
                             initial_capital=Decimal("100000"))
    db.add(port)
    db.add(LiveSessionPortfolio(session_id=1, portfolio_strategy_id=1))
    db.add(Strategy(id=1, portfolio_id=1, name="s1", formula_id=1,
                    period="1d", role="master", signal_frequency="1w",
                    signal_at="09:00", signal_weekday=1,
                    signal_data_end="completed"))
    db.commit()


def test_create_session_defaults_to_alert():
    db = _db()
    row = live_service.create_session(db, {"name": "s", "engine": "tdx"}, "simulation")
    assert row["execution_mode"] == "alert"


def test_preflight_rejects_builtin():
    db = _db()
    _seed(db)
    db.query(Formula).filter_by(id=1).update({"engine": "builtin"})
    db.commit()
    status, msg = live_service.preflight_signal_config(db, 1, "alert")
    assert status == 503
    assert "通达信导入公式" in msg


def test_preflight_rejects_auto_custom_frequency():
    db = _db()
    _seed(db)
    status, msg = live_service.preflight_signal_config(db, 1, "auto")
    assert status == 503
    assert "P2" in msg


def test_preflight_alert_passes_with_fake_tq(monkeypatch):
    db = _db()
    _seed(db)
    monkeypatch.setattr(live_service, "_preflight_tq_alert", lambda: None)
    monkeypatch.setattr(live_service, "_smoke_formula_outputs",
                        lambda *a, **kw: None)
    assert live_service.preflight_signal_config(db, 1, "alert") is None


def test_preflight_alert_returns_503_when_formula_smoke_raises(monkeypatch):
    db = _db()
    _seed(db)
    monkeypatch.setattr(live_service, "_preflight_tq_alert", lambda: None)

    def boom(*args, **kwargs):
        raise RuntimeError("tq disconnected")

    monkeypatch.setattr(live_service.TQFormula, "compute", boom)
    status, msg = live_service.preflight_signal_config(db, 1, "alert")
    assert status == 503
    assert "momentum" in msg
    assert "试算失败" in msg


# ---------------- 外部文件公式（engine=external）随实盘启动 ----------------

def _seed_external(db, execution_mode="alert", engine="external"):
    """外部信号绑定：engine=external 公式 + 1m 专用子策略。

    与 XB-1 口径一致：external 公式不参与 TQ 计算，只作为预警文件绑定的载体；
    策略 period=1m、无 signal_frequency（默认跟随 period）。
    """
    db.add(LiveSession(id=11, name="x", mode="simulation", status="stopped",
                       engine="tdx", execution_mode=execution_mode))
    pool = StockPool(code="X", name="x")
    db.add(pool)
    db.flush()
    db.add(StockPoolStock(pool_id=pool.id, stock_code="000001.SZ"))
    f = Formula(id=11, name="extbuy", content="", engine=engine)
    db.add(f)
    db.flush()
    db.add(FormulaSignal(formula_id=11, signal_name="BUY",
                         signal_type="OPEN", trigger_value=1))
    port = PortfolioStrategy(id=11, name="x", stock_pool_id=pool.id,
                             initial_capital=Decimal("100000"))
    db.add(port)
    db.add(LiveSessionPortfolio(session_id=11, portfolio_strategy_id=11))
    db.add(Strategy(id=11, portfolio_id=11, name="x1", formula_id=11,
                    period="1m", role="independent"))
    db.commit()


def test_preflight_allows_external_formula_alert(monkeypatch):
    """alert 启动：external 公式放行，且不做 TQ 试算（compute 一次都不该被调）。"""
    db = _db()
    _seed_external(db)
    monkeypatch.setattr(live_service, "_preflight_tq_alert", lambda: None)
    calls = {"n": 0}

    def boom(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("external formula must not be TQ-computed")

    monkeypatch.setattr(live_service.TQFormula, "compute", boom)
    assert live_service.preflight_signal_config(db, 11, "alert") is None
    assert calls["n"] == 0


def test_preflight_allows_external_formula_auto():
    db = _db()
    _seed_external(db, execution_mode="auto")
    assert live_service.preflight_signal_config(db, 11, "auto") is None


def test_preflight_rejects_builtin_with_engine_detail():
    """非外部/非 tq 的 engine（builtin）仍被拒，文案区分来源并带 engine 值。"""
    db = _db()
    _seed_external(db, engine="builtin")
    status, msg = live_service.preflight_signal_config(db, 11, "alert")
    assert status == 503
    assert "通达信导入公式或外部文件公式" in msg
    assert "engine=builtin" in msg


def test_start_session_with_external_binding_starts(monkeypatch):
    """external 公式 + 绑定策略 → 会话可启动，绑定清单可见（绑定生效）。"""
    factory = _factory()
    db = factory()
    _seed_external(db)

    class FakeDispatcher:
        channel = "alert"
        supports_remark = False
        supports_batch_quote = True

        def __init__(self, **kwargs):
            self.last_error = ""

        def heartbeat(self):
            return True

        def query_calendar(self):
            return []

        def query_quote(self, code, period="1m", count=10):
            return []

        def close(self):
            pass

    monkeypatch.setattr(live_service, "AlertDataDispatcher", FakeDispatcher)
    monkeypatch.setattr(live_service, "_preflight_tq_alert", lambda: None)
    engine, session, error = live_service.start_session(
        db, 11, {}, "simulation", db_session_factory=factory)
    assert error is None
    assert engine is not None
    bindings = live_service.session_external_bindings(db, 11)
    assert len(bindings) == 1
    assert bindings[0]["formula_name"] == "extbuy"
    assert bindings[0]["strategy_id"] == 11
    db.close()



def test_start_session_rejects_empty_stock_pool_alert():
    factory = _factory()
    db = factory()
    _seed_empty_pool(db, execution_mode="alert")
    engine, session, error = live_service.start_session(
        db, 9, {}, "simulation", db_session_factory=factory)
    assert engine is None
    assert error is not None
    assert error[0] == 503
    assert "股票池为空" in error[1]
    assert session.status == "stopped"
    db.close()


def test_start_session_rejects_empty_stock_pool_auto():
    factory = _factory()
    db = factory()
    _seed_empty_pool(db, execution_mode="auto")
    engine, session, error = live_service.start_session(
        db, 9, {}, "simulation", db_session_factory=factory)
    assert engine is None
    assert error is not None
    assert error[0] == 503
    assert "股票池为空" in error[1]
    db.close()


def test_start_session_non_empty_pool_proceeds(monkeypatch):
    factory = _factory()
    db = factory()
    _seed(db)

    class FakeDispatcher:
        channel = "alert"
        supports_remark = False
        supports_batch_quote = True

        def __init__(self, **kwargs):
            self.last_error = ""

        def heartbeat(self):
            return True

        def query_calendar(self):
            return []

        def query_quote(self, code, period="1m", count=10):
            return []

        def close(self):
            pass

    monkeypatch.setattr(live_service, "AlertDataDispatcher", FakeDispatcher)
    monkeypatch.setattr(live_service, "_preflight_tq_alert", lambda: None)
    monkeypatch.setattr(live_service, "_smoke_formula_outputs",
                        lambda *a, **kw: None)
    engine, session, error = live_service.start_session(
        db, 1, {}, "simulation", db_session_factory=factory)
    assert error is None
    assert engine is not None
    assert engine.execution_mode == "alert"
    db.close()


# ---------------- THS 文件交接层：OCR 启动闸仅 direct 模式 ----------------

class _FakeThsDispatcher:
    channel = "ths_ui"
    supports_remark = False

    def __init__(self, **kwargs):
        self.execute_mode = kwargs.get("execute_mode", "file_builtin")
        self.file_handoff_enabled = self.execute_mode == "file_builtin"
        self._work_dir = kwargs.get("work_dir", "data/ths")
        self.last_error = ""

    def heartbeat(self):
        return True

    def query_calendar(self):
        return []

    def query_quote(self, code, period="1m", count=10):
        return []

    def query_positions(self):
        return []

    def close(self):
        pass


def _seed_ths_session(db):
    # auto 模式：build_engine 才走 make_dispatcher（alert 固定 AlertDataDispatcher）；
    # 策略频率对齐 period 过 auto preflight。
    _seed(db)
    db.query(LiveSession).filter_by(id=1).update(
        {"engine": "ths", "execution_mode": "auto"})
    db.query(Strategy).filter_by(id=1).update({"signal_frequency": "1d"})
    db.commit()


def _patch_ths_cfg(monkeypatch):
    """隔离本机 config.yaml（真机 captcha_ocr=True 会穿透 OCR 闸）。"""
    monkeypatch.setattr(live_service, "load_config",
                        lambda: {"ths_ui": {"enabled": True, "captcha_ocr": False}})


def test_start_session_ths_file_mode_allows_missing_ocr(monkeypatch, tmp_path):
    """file_builtin 模式：OCR 未启用不阻断启动（守卫在执行器，失败落 rejected 回执）。"""
    factory = _factory()
    db = factory()
    _seed_ths_session(db)
    _patch_ths_cfg(monkeypatch)
    monkeypatch.setattr(live_service, "make_dispatcher",
                        lambda *a, **kw: _FakeThsDispatcher(
                            execute_mode="file_builtin", work_dir=str(tmp_path)))
    monkeypatch.setattr(live_service, "_preflight_tq_alert", lambda: None)
    monkeypatch.setattr(live_service, "_smoke_formula_outputs",
                        lambda *a, **kw: None)
    engine, session, error = live_service.start_session(
        db, 1, {}, "simulation", db_session_factory=factory)
    assert error is None
    assert engine is not None
    assert engine._file_handoff is not None
    db.close()


def test_start_session_ths_direct_mode_still_requires_ocr(monkeypatch, tmp_path):
    """direct 模式回归：OCR 未启用仍 503 拒启动。"""
    factory = _factory()
    db = factory()
    _seed_ths_session(db)
    _patch_ths_cfg(monkeypatch)
    monkeypatch.setattr(live_service, "make_dispatcher",
                        lambda *a, **kw: _FakeThsDispatcher(
                            execute_mode="direct", work_dir=str(tmp_path)))
    engine, session, error = live_service.start_session(
        db, 1, {}, "simulation", db_session_factory=factory)
    assert engine is None
    assert error is not None
    assert error[0] == 503
    assert "验证码 OCR" in error[1]
    db.close()
