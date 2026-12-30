"""缠论实盘三引擎与平台主链报单口径同步（2026-12-30）。

不变量：
1. 缠论 TDX 建连（校验 / 执行）与平台 make_dispatcher 同源传 ``batch_auto``
   及合并窗口，绝不回落到构造器默认的 ``serial`` 逐行档；
2. ``chan.tdx_popup.auto_send`` 默认 True = 队列完整后点一次底栏『全部发送』
   二次确认；False 时退回「只填单、人点发送」；
3. QMT / 掘金桥按 /ping price_types 逐价型核验：有显式价传 limit，
   无价绝不发两桥都不支持的 ``price_type="market"``。
"""
from __future__ import annotations

import pytest


_PLAT_TQ = {
    "account": "11297321", "account_type": "stock", "price_mode": "my",
    "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0,
    "tdx_push_mode": "batch_auto", "tdx_batch_quiet_seconds": 1.5,
    "tdx_batch_max_wait_seconds": 30.0,
}


class _CaptureTdx:
    seen = []

    def __init__(self, **kwargs):
        _CaptureTdx.seen.append(kwargs)

    def heartbeat(self):
        return True


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _CaptureTdx.seen = []
    from core.chan import chan_broker
    monkeypatch.setattr(chan_broker, "_chan_cfg",
                        lambda: {"default_engine": "tdx_tq", "execution_mode": "live",
                                 "account": {"allow_shared_platform": True,
                                             "tdx": "11297321"}})
    from core.services import live_service
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: dict(_PLAT_TQ))
    monkeypatch.setattr(live_service, "TdxTqDispatcher", _CaptureTdx)
    yield
    _CaptureTdx.seen = []


def test_popup_cfg_default_matches_batch_auto():
    from core.chan import chan_broker
    cfg = chan_broker.popup_cfg()
    assert cfg["enabled"] is True
    assert cfg["auto_send"] is True
    assert cfg["confirm_timeout"] == 30.0


def test_popup_cfg_false_keeps_manual_send(monkeypatch):
    from core.chan import chan_broker
    monkeypatch.setattr(chan_broker, "_chan_cfg",
                        lambda: {"tdx_popup": {"enabled": True, "auto_send": False}})
    assert chan_broker.popup_cfg()["auto_send"] is False


def test_tdx_dispatcher_forwards_batch_auto_and_window():
    """执行建连：与平台主链同档，且开启一次『全部发送』。"""
    from core.chan import chan_broker
    chan_broker.make_dispatcher("tdx_tq", mode="live", session_id=3)
    assert len(_CaptureTdx.seen) == 1
    kw = _CaptureTdx.seen[0]
    assert kw["push_mode"] == "batch_auto"
    assert kw["batch_quiet"] == 1.5
    assert kw["batch_max_wait"] == 30.0
    assert kw["batch_auto_flush"] is True
    # _batch_enabled() 要求 auto_confirm_dialog 且 not manual_send：
    # auto_send=True 必须关闭 manual_send，才能真正走批量『全部发送』链路
    assert kw["manual_send"] is False
    assert kw["auto_confirm_dialog"] is True
    assert kw["confirm_timeout"] == 30.0


def test_tdx_verify_account_uses_same_kwargs():
    """账户校验与执行同源，不产生模式漂移。"""
    from core.chan import chan_broker
    ver = chan_broker.verify_account("tdx_tq", "11297321", mode="live")
    assert ver["ok"] is True
    from core.chan.chan_broker import _tdx_dispatch_kwargs
    assert _CaptureTdx.seen[-1]["push_mode"] == "batch_auto"
    expected = dict(_tdx_dispatch_kwargs(
        _PLAT_TQ, chan_broker.popup_cfg(), True, _PLAT_TQ["account_type"]),
        account="11297321")
    assert _CaptureTdx.seen[-1] == expected


def test_tdx_auto_send_false_keeps_manual_click(monkeypatch):
    from core.chan import chan_broker
    monkeypatch.setattr(chan_broker, "_chan_cfg",
                        lambda: {"tdx_popup": {"enabled": True, "auto_send": False}})
    chan_broker.make_dispatcher("tdx_tq", mode="live")
    kw = _CaptureTdx.seen[-1]
    assert kw["push_mode"] == "batch_auto"
    assert kw["manual_send"] is True
    assert kw["auto_confirm_dialog"] is False


def test_bridge_price_types_respect_ping_contract():
    """QMT/掘金有价→limit，无价→不传（绝不发 market）；TDX/THS 不传。"""
    from core.chan import chan_execution_service as exec_svc

    class _Bridge:
        def __init__(self, declared):
            self.declared = declared
            self.calls = []

        def supports_price_type(self, price_type="limit"):
            return price_type in self.declared

    qmt = _Bridge(["opponent", "limit", "market_best5"])
    gm = _Bridge(["limit"])
    tdx = object()

    assert exec_svc._bridge_order_kwargs(qmt, 10.5) == {"price_type": "limit"}
    assert exec_svc._bridge_order_kwargs(gm, 10.5) == {"price_type": "limit"}
    assert exec_svc._bridge_order_kwargs(qmt, None) == {}
    assert exec_svc._bridge_order_kwargs(gm, None) == {}
    assert exec_svc._bridge_order_kwargs(tdx, 10.5) == {}
    assert exec_svc._supports_price_type(qmt, "market") is False
    assert exec_svc._supports_price_type(gm, "market") is False
