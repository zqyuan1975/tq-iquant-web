"""P1-3（2026-12-24）：提前轮「量类公式」回退（默认关闭）。

背景：14:50 提前轮只把日线 close 换成 14:50 价，volume/amount/high/low 仍是当日
累计到 14:51 的残缺值；引用 VOL/AMOUNT/HHV/LLV 的公式拿它判定不可信。

- 关闭（默认）：orders 原样返回、零事件（与改前逐字段一致）；
- 开启：这类策略本提前轮不出单，每策略每交易日落一条
  advance_close_volume_untrusted 事件说明「量类口径不可信、回退到 15:05 收盘
  落定轮次按完整日线判定」；
- 非量类公式 / 非提前轮 bar：不受影响。
"""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.engine import live_engine as le
from core.engine.event import BarEvent
from core.engine.live_engine import LiveEngine
from core.models import Base, Formula
from tq_iquant_shared.constants import SignalType, TradeType

NOW = datetime(2026, 12, 24, 14, 52)


def _db_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _portfolio(strategies):
    return SimpleNamespace(portfolio_id=1, strategies=strategies)


def _ctx(sid=1, formula_name="vol_sig"):
    return SimpleNamespace(strategy_id=sid, formula_name=formula_name)


def _order(sid=1, code="600000.SH", qty=1000):
    return SimpleNamespace(
        strategy_id=sid, stock_code=code, quantity=qty,
        trade_type=TradeType.BUY, signal_type=SignalType.OPEN,
        signal_name="open_sig")


def _engine(factory, *, enabled, formula_ids=None):
    eng = LiveEngine.__new__(LiveEngine)
    eng.ctx = SimpleNamespace(session_id=1, db_session_factory=factory)
    eng._engine_key = "tdx"
    eng._formula_id_by_strategy = formula_ids or {}
    eng._formula_text_cache = {}
    eng._advance_volume_formula_noted = set()
    eng.events = []
    eng.risks = []
    eng._recorder = SimpleNamespace(record=lambda **kw: eng.events.append(kw))
    eng._emit = lambda kind, payload: eng.risks.append((kind, payload))
    eng._advance_volume_formula_fallback_enabled = lambda: enabled
    return eng


def _bar(advance=True):
    return BarEvent(
        stocks={"600000.SH": {"open": Decimal("9.3"), "high": Decimal("9.4"),
                              "low": Decimal("9.2"), "close": Decimal("9.35"),
                              "volume": 500}},
        bar_time=datetime(2026, 12, 24, 15, 0), period="1d",
        advance_close=advance,
    )


def _add_formula(factory, content="OPEN_SIG:VOL>REF(VOL,1)*2;"):
    db = factory()
    f = Formula(name="vol_sig", content=content)
    db.add(f)
    db.commit()
    fid = int(f.id)
    db.close()
    return fid


def test_disabled_switch_keeps_orders_untouched():
    """关闭（默认）：orders 原样返回、零事件（逐字段一致）。"""
    factory = _db_factory()
    fid = _add_formula(factory)
    eng = _engine(factory, enabled=False, formula_ids={1: fid})
    port = _portfolio([_ctx()])
    orders = [_order()]

    out = eng._defer_advance_close_volume_formula_orders(port, _bar(), orders)

    assert out is orders and len(out) == 1
    assert eng.events == [] and eng.risks == []


def test_enabled_defers_volume_formula_orders_to_close():
    """开启：量类公式本提前轮不出单，落一条明确事件（回退收盘时点判定）。"""
    factory = _db_factory()
    fid = _add_formula(factory)
    eng = _engine(factory, enabled=True, formula_ids={1: fid})
    port = _portfolio([_ctx()])
    vol_order = _order(code="600000.SH", qty=1000)

    out = eng._defer_advance_close_volume_formula_orders(
        port, _bar(), [vol_order])

    assert out == []                       # 本提前轮不出单
    assert len(eng.events) == 1
    ev = eng.events[0]
    assert ev["gate"] == "advance_close_volume_untrusted"
    assert ev["action"] == "skip"
    assert "VOL/AMOUNT/HHV/LLV" in ev["message"]
    assert "回退到 15:05" in ev["message"]
    assert ev["requested_qty"] == 1000 and ev["final_qty"] == 0
    assert len(eng.risks) == 1 and eng.risks[0][1]["rule"] == "volume_columns_partial"

    # 同策略同日只落一条事件（避免每根/每轮刷屏），仍继续剥单
    out2 = eng._defer_advance_close_volume_formula_orders(
        port, _bar(), [_order(code="600001.SH", qty=200)])
    assert out2 == []
    assert len(eng.events) == 1


def test_enabled_keeps_non_volume_formula_and_mixed_orders():
    """开启：非量类公式（以及同一组合里其它策略的单）不受影响。"""
    factory = _db_factory()
    fid_vol = _add_formula(factory)                                  # 1: 含 VOL
    fid_price = _add_formula(factory, "OPEN_SIG:CLOSE>MA(CLOSE,5);")  # 2: 纯价格
    eng = _engine(factory, enabled=True,
                  formula_ids={1: fid_vol, 2: fid_price})
    port = _portfolio([
        SimpleNamespace(strategy_id=1, formula_name="vol_sig"),
        SimpleNamespace(strategy_id=2, formula_name="ma_sig"),
    ])
    vol_order = _order(sid=1, code="600000.SH")
    price_order = _order(sid=2, code="600519.SH")

    out = eng._defer_advance_close_volume_formula_orders(
        port, _bar(), [vol_order, price_order])

    assert out == [price_order]            # 只剥量类公式的单
    assert len(eng.events) == 1
    assert eng.events[0]["strategy_id"] == 1


def test_non_advance_bar_untouched():
    """非提前轮 bar（普通 1d/分钟）完全不走量类回退。"""
    factory = _db_factory()
    fid = _add_formula(factory)
    eng = _engine(factory, enabled=True, formula_ids={1: fid})
    orders = [_order()]
    out = eng._defer_advance_close_volume_formula_orders(
        _portfolio([_ctx()]), _bar(advance=False), orders)
    assert out is orders
    assert eng.events == []


def test_volume_formula_regex():
    """公式文本识别：量价列命中，纯价格/其它标识符不误伤。"""
    for text in ("HHV(H,20)>REF(HHV(H,20),1)",
                 "AMOUNT/10000>5000",
                 "V:VOL;",
                 "LLV(L,10)"):
        assert le._VOLUME_FORMULA_RE.search(text), text
    for text in ("CLOSE>MA(CLOSE,5)",
                 "OPEN_SIG:REF(CLOSE,1)<CLOSE",
                 "VOLATILITY>0.02"):
        assert not le._VOLUME_FORMULA_RE.search(text), text
