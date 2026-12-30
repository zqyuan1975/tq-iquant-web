"""停止态持仓展示口径（2026-12-30）。

运行态经柜台持仓对照（镜面覆盖 + 连续确认清仓 + 15:35 盘后强制）把虚拟账本
修正为柜台真实口径，但这些修正只改内存账本并落审计，不回写 live_trades。
停止后若无引擎可读，旧实现从 live_trades 全量重放会把已清仓的历史买入
重新显示成幽灵仓（会话 #3 实测 9 行）。

口径：
1. 运行态每次柜台对照成功、以及停止会话时，把当前虚拟持仓快照落运行时目录；
2. 停止态优先显示最后一次快照，与停止前运行态逐字一致；
3. 快照缺失时降级重放，并排除 external_deal / bridge_unmatched 补记留痕流水
   （与 order_machine.backfill_order(..., apply=False) 同口径）。
"""
import json
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from core.models import LiveOrder, LiveSession, LiveTrade
from core.services import live_service as svc


def _trade(order_id, ttype, qty, code="000629.SZ", sid=18, ts=None):
    return SimpleNamespace(
        live_session_id=3, live_order_id=order_id,
        portfolio_strategy_id=1, strategy_id=sid, stock_code=code,
        trade_type=ttype, price=Decimal("2.46"), quantity=qty,
        amount=Decimal("2.46") * qty, commission=Decimal("0"),
        stamp_duty=Decimal("0"),
        trade_time=ts or datetime(2026, 12, 28, 13, 31, 59),
    )


def _add_trade(db, order_id, ttype, qty, *, code="000629.SZ", sid=18,
               order_type="limit", signal_name="BUY", error_message=None,
               ts=None):
    db.add(LiveOrder(
        live_session_id=3, portfolio_strategy_id=1, strategy_id=1,
        order_type=order_type, stock_code=code, trade_type=ttype.lower(),
        quantity=qty, price=Decimal("2.46"), status="filled",
        signal_name=signal_name, error_message=error_message,
        bar_time=ts or datetime(2026, 12, 28, 13, 31),
    ))
    db.flush()
    db.add(LiveTrade(
        live_session_id=3, live_order_id=order_id,
        portfolio_strategy_id=1, strategy_id=sid, stock_code=code,
        trade_type=ttype.upper(), price=Decimal("2.46"), quantity=qty,
        amount=Decimal("2.46") * qty, commission=Decimal("0"),
        stamp_duty=Decimal("0"),
        trade_time=ts or datetime(2026, 12, 28, 13, 31, 59),
    ))


def test_replay_excludes_external_deal_orders():
    """排除 apply=False 补记订单后，只重放真正记账的流水。"""
    trades = [_trade(1, "buy", 100), _trade(2, "sell", 100, sid=1)]
    assert len(svc.aggregate_positions_from_trades(trades)) == 1
    rows = svc.aggregate_positions_from_trades(trades, excluded_order_ids={2})
    assert len(rows) == 1 and rows[0]["quantity"] == 100
    rows = svc.aggregate_positions_from_trades(trades, excluded_order_ids={1, 2})
    assert rows == []


def test_snapshot_roundtrip_and_corrupt_ignore(monkeypatch, tmp_path):
    monkeypatch.setattr(svc, "runtime_dir", lambda: tmp_path)
    payload = [{"portfolio_id": 1, "strategy_id": 18,
                "stock_code": "000629.SZ", "quantity": 100,
                "avg_cost": 2.46, "market_value": 246.0,
                "highest_price": 2.46}]
    assert svc.load_session_position_snapshot(3) is None
    svc.save_session_position_snapshot(3, payload)
    loaded = svc.load_session_position_snapshot(3)
    assert loaded == payload
    path = svc._session_position_snapshot_path(3)
    path.write_text("{broken json", encoding="utf-8")
    assert svc.load_session_position_snapshot(3) is None


def test_stopped_session_prefers_snapshot_over_trade_replay(
        db_session, monkeypatch, tmp_path):
    """有快照时停止态直接显示快照（含 0 行），不重放出历史幽灵仓。"""
    monkeypatch.setattr(svc, "runtime_dir", lambda: tmp_path)
    db_session.add(LiveSession(id=3, name="s3", mode="live",
                               engine="tdx", status="stopped"))
    _add_trade(db_session, 82, "BUY", 100)
    db_session.commit()

    svc.save_session_position_snapshot(3, [])
    assert svc.session_positions(db_session, 3, None) == []

    svc.save_session_position_snapshot(3, [
        {"portfolio_id": 1, "strategy_id": 18, "stock_code": "000629.SZ",
         "quantity": 100, "avg_cost": 2.46, "market_value": 246.0,
         "highest_price": 2.46},
    ])
    rows = svc.session_positions(db_session, 3, None)
    assert len(rows) == 1
    assert rows[0]["stock_code"] == "000629.SZ"
    assert rows[0]["quantity"] == 100
    assert rows[0]["source"] == "strategy"


def test_stopped_session_without_snapshot_excludes_external_deals(
        db_session, monkeypatch, tmp_path):
    """快照缺失降级重放时，external_deal / bridge_unmatched 补记不参与记账。"""
    monkeypatch.setattr(svc, "runtime_dir", lambda: tmp_path)
    db_session.add(LiveSession(id=3, name="s3", mode="live",
                               engine="tdx", status="stopped"))
    _add_trade(db_session, 82, "BUY", 100)
    _add_trade(
        db_session, 90, "SELL", 100, sid=1,
        order_type="external", signal_name="external_deal",
        error_message="bridge_unmatched:柜台成交无对应平台委托（人工/外部下单）",
        ts=datetime(2026, 12, 30, 10, 2, 44),
    )
    db_session.commit()
    rows = svc.session_positions(db_session, 3, None)
    assert len(rows) == 1 and rows[0]["quantity"] == 100
    # 不适用 external 过滤的普通成交仍能正常扣减
    _add_trade(db_session, 91, "SELL", 100, sid=18,
               ts=datetime(2026, 12, 30, 10, 3, 0))
    db_session.commit()
    assert svc.session_positions(db_session, 3, None) == []


def test_stop_session_writes_final_snapshot(db_session, monkeypatch, tmp_path):
    """停止会话时落最后一次运行态持仓快照，供停止态展示。"""
    monkeypatch.setattr(svc, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(svc, "stop_minute_download", lambda sid: None)
    db_session.add(LiveSession(id=3, name="s3", mode="live",
                               engine="tdx", status="running"))
    db_session.commit()
    fake_engine = SimpleNamespace(portfolios=[])
    out = svc.stop_session(db_session, 3, {3: fake_engine})
    assert out is fake_engine
    assert svc.load_session_position_snapshot(3) == []
