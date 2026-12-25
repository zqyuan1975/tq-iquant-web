"""三通道启动冒烟：iquant / goldminer / tdx × 时点股票池开/关（回归 2026-12-25 全 500）。

背景：``build_engine`` 里只有 ``pool_pit_enabled=True`` 才走的分支漏了
``portfolio_pool_ids`` 的 import，三条实盘会话启动全部 500，而既有用例没有一条
走这条分支（组合都没开时点股票池），pytest 全绿。

本文件把「通道 × PIT 开关」这个矩阵钉成冒烟用例：每条都真走
``live_service.build_engine`` 与 ``POST /sessions/{id}/start``，断言不抛异常且
``code=0``。

隔离口径（不碰真实环境）：
- 三个引擎全部用假 dispatcher（``monkeypatch`` 替换 ``live_service`` 里的
  ``HttpBridgeDispatcher`` / ``TdxTqDispatcher``）：``heartbeat()`` 直接 True、
  行情返回空 —— 不连真实终端、不连桥、不发任何真实 HTTP 请求；
- 不依赖本机账户配置：桥通道的账户键由假 dispatcher 的 ``last_ping`` 给出，
  tdx 侧即便降级也只是启动横幅警告（没有其它运行中会话时不会 409）；
- 库是 tmp 文件 SQLite（每用例独立），不写生产库；用例结束清空注册表并 stop。

为什么 PIT 开的那条要断言 ``pool_pit_enabled`` 真的落到了组合上：``build_engine``
里「加载时间线」包了 ``try/except Exception``，只看「没抛异常」会被吞掉；断言分支
真的生效，才能保证它内部引用的名字（如 ``portfolio_pool_ids``）确实被执行到。
"""
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.main import app
from core.db import get_db
from core.models import (
    Base, StockPool, StockPoolStock, Formula, FormulaSignal,
    PortfolioStrategy, Strategy, StockPoolMembership,
)
import core.api.live as live_api
from core.services import live_service as live_svc


#: 参测通道（会话 ``engine``）→ 期望的 dispatcher 通道标识
_ENGINE_CHANNEL = {
    "iquant": "iquant_bridge",
    "goldminer": "goldminer_bridge",
    "tdx": "tdx_tq",
}


class _FakeBridgeDispatcher:
    """iquant / goldminer 桥通道替身：不出网（heartbeat 直通，行情空）。"""

    supports_batch_quote = False

    def __init__(self, base_url="", channel=None, **_kw):
        self.base_url = base_url
        self.channel = channel or "iquant_bridge"
        # 账户键由桥 /ping 给出（真实实现缓存 last_ping）→ 用例不依赖 config 账户
        self.last_ping = {"ok": True, "account": "SMOKE-BRIDGE-0001"}

    def heartbeat(self):
        return True

    def query_quote(self, code, period="1m", count=10):
        return []

    def query_calendar(self):
        return []

    def query_positions(self):
        return []


class _FakeTdxDispatcher:
    """通达信 TQ 通道替身：不碰真实客户端（heartbeat 直通，行情空）。"""

    channel = "tdx_tq"
    supports_batch_quote = False

    def __init__(self, **_kw):
        self.session_id = None

    def heartbeat(self):
        return True

    def query_quote(self, code, period="1m", count=10):
        return []

    def query_calendar(self):
        return []

    def query_positions(self):
        return []


@pytest.fixture(autouse=True)
def fake_dispatchers(monkeypatch):
    """三个通道全部换成假 dispatcher（``/start`` 经 make_dispatcher 构造）。"""
    monkeypatch.setattr(live_svc, "HttpBridgeDispatcher", _FakeBridgeDispatcher)
    monkeypatch.setattr(live_svc, "TdxTqDispatcher", _FakeTdxDispatcher)
    # live_api 侧的同名 re-export（旧 _build_engine 路径）一并替换，避免任何真实桥
    monkeypatch.setattr(live_api, "HttpBridgeDispatcher", _FakeBridgeDispatcher)


@pytest.fixture(autouse=True)
def _isolate_stop_audit(tmp_path, monkeypatch):
    """stop 审计重定向到临时目录（不污染真实 logs/stop_audit.jsonl）。"""
    monkeypatch.setattr(live_api, "_stop_audit_path",
                        lambda: tmp_path / "stop_audit.jsonl")


@pytest.fixture
def client(tmp_path):
    """tmp 文件 SQLite（每用例独立连接）+ TestClient，覆盖 get_db。"""
    engine = create_engine(
        "sqlite:///%s" % (tmp_path / "smoke.db").as_posix(),
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    live_api.SessionLocal = Session
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c, Session
    app.dependency_overrides.clear()
    live_api._ENGINES.clear()
    import core.db as db_mod
    live_api.SessionLocal = db_mod.SessionLocal


def _seed(db, pit_enabled: bool):
    """最小依赖链：StockPool(+成分股) → 组合 → 策略 → 公式/信号；按需开时点池。"""
    pool = StockPool(code="SMOKE", name="smoke_pool")
    db.add(pool)
    db.flush()
    db.add(StockPoolStock(pool_id=pool.id, stock_code="600000.SH"))
    formula = Formula(name="smoke_formula", content="REF(CLOSE,1)")
    db.add(formula)
    db.flush()
    db.add(FormulaSignal(
        formula_id=formula.id, signal_name="smoke_sig",
        signal_type="OPEN", trigger_value=1,
    ))
    ps = PortfolioStrategy(
        name="smoke_portfolio", stock_pool_id=pool.id,
        initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
        pool_pit_enabled=bool(pit_enabled),
    )
    db.add(ps)
    db.flush()
    db.add(Strategy(
        portfolio_id=ps.id, name="s1", formula_id=formula.id,
        period="1m", role="master",
        capital_ratio=Decimal("0.6"), max_positions=5,
        stop_loss_ratio=Decimal("0.05"), take_profit_ratio=Decimal("0.2"),
        trailing_stop_ratio=Decimal("0"),
    ))
    if pit_enabled:
        # 时点成分区间：让 build_engine 里的「历史成分并集」SQL 与时间线
        # 加载都真的产出结果（不是空跑过场）。
        db.add(StockPoolMembership(
            pool_id=pool.id, stock_code="600000.SH",
            effective_from=date(2024, 1, 2), source="manual",
        ))
    db.commit()
    return ps.id


def _create_session(c, portfolio_ids, engine):
    payload = {
        "name": "smoke-%s" % engine, "portfolio_ids": list(portfolio_ids),
        "mode": "simulation", "execution_mode": "auto", "engine": engine,
    }
    resp = c.post("/api/live/sessions", json=payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 0, body
    return body["data"]["id"]


@pytest.mark.parametrize("pit_enabled", [False, True], ids=["pit_off", "pit_on"])
@pytest.mark.parametrize("engine_key", list(_ENGINE_CHANNEL))
def test_build_engine_smoke(client, engine_key, pit_enabled):
    """build_engine 直连：三通道 × PIT 开/关都能组出可用引擎（不抛异常）。"""
    c, Session = client
    db = Session()
    try:
        ps_id = _seed(db, pit_enabled)
        sid = _create_session(c, [ps_id], engine_key)
        engine = live_svc.build_engine(sid, db, "simulation", engine=engine_key)
        assert engine is not None
        assert engine.portfolios, "组合未装配"
        assert engine.dispatcher.channel == _ENGINE_CHANNEL[engine_key]
        port = engine.portfolios[0]
        # PIT 分支必须真的生效（不是被 try/except 吞掉后静默回退）
        assert bool(port.pool_pit_enabled) is pit_enabled
        if pit_enabled:
            assert port.pool_timeline is not None
    finally:
        db.close()


@pytest.mark.parametrize("pit_enabled", [False, True], ids=["pit_off", "pit_on"])
@pytest.mark.parametrize("engine_key", list(_ENGINE_CHANNEL))
def test_start_session_smoke(client, engine_key, pit_enabled):
    """POST /start：三通道 × PIT 开/关都返回 code=0 且进入 running。"""
    c, Session = client
    db = Session()
    try:
        ps_id = _seed(db, pit_enabled)
        sid = _create_session(c, [ps_id], engine_key)
    finally:
        db.close()

    resp = c.post("/api/live/sessions/%d/start" % sid)
    body = resp.json()
    try:
        assert resp.status_code == 200, body
        assert body["code"] == 0, body
        assert body["data"]["status"] == "running", body
        engine = live_api._ENGINES[sid]
        assert engine.dispatcher.channel == _ENGINE_CHANNEL[engine_key]
        assert bool(engine.portfolios[0].pool_pit_enabled) is pit_enabled
    finally:
        c.post("/api/live/sessions/%d/stop" % sid)
