"""缠论实盘：交易引擎探测 + 账户持仓核对（fail-closed 下单前校验）。

全部用桩 dispatcher（绝不触真实柜台/通道）；时间与配置注入，台账进程内。
覆盖：探活台账（在线/离线/失败原因/离线起点）、持仓读取失败≠空仓、
重复买入/无仓加仓/无仓卖出/超可卖、执行链拦截留痕与放行。
"""
from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'probe.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _isolated_probe(monkeypatch):
    """台账进程内隔离：每个用例从「未探测」开始，配置按用例注入。

    账户默认「显式允许共用平台账户」，让这些用例聚焦探活/持仓/规则本身；
    账户锁定闸由 test_chan_account_binding 专项覆盖。
    """
    from core.chan import chan_broker
    from core.chan import chan_engine_probe as probe

    chan_cfg = {"preflight_enabled": True, "preflight_position_check": True,
                "default_engine": "tdx_tq", "execution_mode": "live",
                "account": {"allow_shared_platform": True}}
    probe.reset()
    monkeypatch.setattr(probe, "_chan_cfg", lambda: chan_cfg)
    monkeypatch.setattr(chan_broker, "_chan_cfg", lambda: chan_cfg)
    yield probe
    probe.reset()


class FakeChannel:
    """桩通道：heartbeat / query_positions 行为按用例给定。"""

    def __init__(self, online=True, positions=None, probe_error=None,
                 hb_raises=False, pos_raises=False, assets=None,
                 asset_raises=False):
        self._online = online
        self._positions = positions
        self.last_probe_error = probe_error
        self.last_error = ""
        self._hb_raises = hb_raises
        self._pos_raises = pos_raises
        self._assets = assets
        self._asset_raises = asset_raises
        self.hb_calls = 0
        self.pos_calls = 0

    def heartbeat(self):
        self.hb_calls += 1
        if self._hb_raises:
            raise RuntimeError("TQ 内部异常")
        return self._online

    def query_positions(self):
        self.pos_calls += 1
        if self._pos_raises:
            raise RuntimeError("读取持仓失败：账户句柄不存在")
        return self._positions

    def get_asset(self):
        if self._asset_raises:
            raise RuntimeError("资产查询失败：账户未登录")
        return self._assets


def _pos(code="000001", volume=1000, available=1000, cost=10.0):
    return {"instrument": code, "volume": volume, "available": available,
            "cost": cost}


# ---------------- ① 探活台账 ----------------

def test_probe_offline_carries_readable_reason(_isolated_probe):
    probe = _isolated_probe
    ch = FakeChannel(online=False, probe_error="refused")
    st = probe.probe("iquant", "live", dispatcher=ch)
    assert st["online"] is False
    assert "桥端口无监听" in st["last_error"]
    assert st["last_failure_at"] and st["offline_since"] == st["last_failure_at"]
    assert st["last_heartbeat_at"] is None


def test_probe_online_clears_offline_since(_isolated_probe):
    probe = _isolated_probe
    probe.probe("iquant", "live", dispatcher=FakeChannel(online=False,
                                                         probe_error="timeout"))
    st = probe.probe("iquant", "live", dispatcher=FakeChannel(online=True))
    assert st["online"] is True
    assert st["offline_since"] is None and st["last_error"] is None
    assert st["last_heartbeat_at"] is not None


def test_probe_swallows_channel_exceptions(_isolated_probe):
    """通道抛异常不得冒到页面/下单链：记离线 + 可读原因。"""
    st = _isolated_probe.probe("tdx_tq", "live",
                               dispatcher=FakeChannel(hb_raises=True))
    assert st["online"] is False
    assert "引擎探测失败" in st["last_error"]


def test_probe_uses_channel_last_error_when_no_bridge_code(_isolated_probe):
    ch = FakeChannel(online=False)
    ch.last_error = "连接通达信失败，请确认客户端已启动并登录资金账号"
    st = _isolated_probe.probe("tdx_tq", "live", dispatcher=ch)
    assert "请确认客户端已启动并登录资金账号" in st["last_error"]


# ---------------- ② 账户持仓快照 ----------------

def test_positions_read_failure_is_unknown_not_empty(_isolated_probe):
    snap = _isolated_probe.position_snapshot(
        "tdx_tq", "live", dispatcher=FakeChannel(pos_raises=True))
    assert snap["ok"] is False and snap["count"] is None
    assert "账户句柄不存在" in snap["error"]


def test_positions_none_is_unknown(_isolated_probe):
    """通道返回 None（THS 读表失败）≠ 空仓。"""
    snap = _isolated_probe.position_snapshot(
        "ths_ui", "live", dispatcher=FakeChannel(positions=None))
    assert snap["ok"] is False and snap["rows"] == []


def test_positions_failure_keeps_last_success(_isolated_probe):
    probe = _isolated_probe
    probe.position_snapshot("tdx_tq", "live",
                            dispatcher=FakeChannel(positions=[_pos()]))
    snap = probe.position_snapshot("tdx_tq", "live",
                                   dispatcher=FakeChannel(pos_raises=True))
    assert snap["ok"] is False
    assert snap["count"] == 1 and snap["last_ok_at"]   # 上次成功读数保留
    assert snap["error"]


def test_positions_normalized_and_zero_volume_dropped(_isolated_probe):
    snap = _isolated_probe.position_snapshot("tdx_tq", "live", dispatcher=FakeChannel(
        positions=[_pos(volume=1000, available=0), _pos("600519", volume=0)]))
    assert snap["ok"] is True and snap["count"] == 1
    assert snap["rows"][0] == {"code": "000001", "volume": 1000,
                              "available": 0, "cost": 10.0}


class _FlakyBridge(FakeChannel):
    """桥：首次探活在线，回读空持仓后再探活失败（桥在两次调用间死掉）。"""

    def __init__(self):
        super().__init__(positions=[])
        self.calls = 0

    def heartbeat(self):
        self.calls += 1
        return self.calls == 1


def test_empty_bridge_positions_recheck_heartbeat(_isolated_probe):
    """桥的空 /positions 与「查询失败」同为 []：补一次 /ping 判真伪（执行前真实序列）。"""
    probe = _isolated_probe
    ch = _FlakyBridge()
    assert probe.probe("iquant", "live", dispatcher=ch)["online"] is True
    snap = probe.position_snapshot("iquant", "live", dispatcher=ch)
    assert snap["ok"] is False and "不可信" in snap["error"]


def test_empty_tdx_positions_is_trusted(_isolated_probe):
    """TDX 读失败会抛异常，空表即真空仓 → 不额外探活。"""
    ch = FakeChannel(positions=[])
    snap = _isolated_probe.position_snapshot("tdx_tq", "live", dispatcher=ch)
    assert snap["ok"] is True and snap["count"] == 0
    assert ch.hb_calls == 0


# ---------------- ②b 账户资产快照（总资产/可用） ----------------

def test_assets_snapshot_normalizes_fields(_isolated_probe):
    snap = _isolated_probe.asset_snapshot("tdx_tq", "live", dispatcher=FakeChannel(
        assets={"total_asset": 123456.78, "available": 2345.67,
                "market_value": 121111.11}))
    assert snap["ok"] is True
    assert snap["total_asset"] == 123456.78 and snap["available"] == 2345.67
    assert snap["at"] and snap["error"] is None


def test_assets_read_failure_is_unknown_not_zero(_isolated_probe):
    """读不到资产 ≠ 零资产：ok=False + 原因，绝不返回 0 冒充。"""
    snap = _isolated_probe.asset_snapshot(
        "tdx_tq", "live", dispatcher=FakeChannel(asset_raises=True))
    assert snap["ok"] is False
    assert snap["total_asset"] is None and snap["available"] is None
    assert "账户未登录" in snap["error"]


def test_assets_failure_keeps_last_success(_isolated_probe):
    probe = _isolated_probe
    probe.asset_snapshot("tdx_tq", "live",
                         dispatcher=FakeChannel(assets={"total_asset": 100000.0,
                                                        "available": 50000.0}))
    snap = probe.asset_snapshot("tdx_tq", "live",
                                dispatcher=FakeChannel(asset_raises=True))
    assert snap["ok"] is False and snap["total_asset"] == 100000.0
    assert snap["last_ok_at"] is not None and snap["error"]


def test_status_includes_cached_assets(_isolated_probe):
    probe = _isolated_probe
    probe.asset_snapshot("tdx_tq", "live",
                         dispatcher=FakeChannel(assets={"total_asset": 88888.0,
                                                        "available": 6666.0}))
    row = next(e for e in probe.status("live")["engines"]
               if e["engine"] == "tdx_tq")
    assert row["assets"]["ok"] is True and row["assets"]["total_asset"] == 88888.0
    assert row["assets"]["available"] == 6666.0


# ---------------- ③ 下单前 fail-closed 校验 ----------------

def test_preflight_blocks_engine_offline(_isolated_probe):
    pf = _isolated_probe.preflight("iquant", "live", "000001", "OPEN", 100,
                                   dispatcher=FakeChannel(online=False,
                                                          probe_error="refused"))
    assert pf["ok"] is False and pf["rule"] == "engine_offline"
    assert "桥端口无监听" in pf["error"] and "已拒绝下单" in pf["error"]


def test_preflight_blocks_unknown_positions(_isolated_probe):
    pf = _isolated_probe.preflight("tdx_tq", "live", "000001", "CLOSE", 100,
                                   dispatcher=FakeChannel(pos_raises=True))
    assert pf["ok"] is False and pf["rule"] == "positions_unknown"
    assert "无法核对" in pf["error"]


def test_preflight_blocks_duplicate_buy(_isolated_probe):
    pf = _isolated_probe.preflight("tdx_tq", "live", "000001", "OPEN", 500,
                                   dispatcher=FakeChannel(positions=[_pos()]))
    assert pf["ok"] is False and pf["rule"] == "duplicate_buy"
    assert "重复买入" in pf["error"]


def test_preflight_blocks_add_without_position(_isolated_probe):
    pf = _isolated_probe.preflight("tdx_tq", "live", "600519", "ADD", 100,
                                   dispatcher=FakeChannel(positions=[_pos()]))
    assert pf["ok"] is False and pf["rule"] == "no_position_to_add"


def test_preflight_blocks_sell_when_t1_locked(_isolated_probe):
    pf = _isolated_probe.preflight("tdx_tq", "live", "000001", "REDUCE", 100,
                                   dispatcher=FakeChannel(
                                       positions=[_pos(available=0)]))
    assert pf["ok"] is False and pf["rule"] == "no_sellable_position"
    assert "T+1" in pf["error"]


def test_preflight_blocks_sell_over_available(_isolated_probe):
    pf = _isolated_probe.preflight("tdx_tq", "live", "000001", "CLOSE", 1000,
                                   dispatcher=FakeChannel(
                                       positions=[_pos(volume=1000, available=300)]))
    assert pf["ok"] is False and pf["rule"] == "sell_exceeds_available"
    assert "可卖 300 股" in pf["error"]


def test_preflight_allows_valid_open_and_sell(_isolated_probe):
    probe = _isolated_probe
    ok_open = probe.preflight("tdx_tq", "live", "000001", "OPEN", 500,
                              dispatcher=FakeChannel(positions=[]))
    assert ok_open["ok"] is True and ok_open["rule"] is None
    ok_sell = probe.preflight("tdx_tq", "live", "000001", "CLOSE", 300,
                              dispatcher=FakeChannel(positions=[_pos(volume=1000,
                                                                     available=500)]))
    assert ok_sell["ok"] is True
    ok_add = probe.preflight("tdx_tq", "live", "000001", "ADD", 100,
                             dispatcher=FakeChannel(positions=[_pos()]))
    assert ok_add["ok"] is True


def test_preflight_skips_positions_when_disabled(_isolated_probe, monkeypatch):
    """关掉持仓核对 → 只探活，不再读账户（回退开关）。"""
    probe = _isolated_probe
    monkeypatch.setattr(probe, "_chan_cfg", lambda: {
        "preflight_enabled": True, "preflight_position_check": False})
    ch = FakeChannel(positions=[_pos()])
    pf = probe.preflight("tdx_tq", "live", "000001", "OPEN", 500, dispatcher=ch)
    assert pf["ok"] is True and pf["detail"].get("position_check") == "disabled"
    assert ch.pos_calls == 0 and ch.hb_calls == 1


# ---------------- ④ 只读视图 ----------------

def test_status_never_probes(monkeypatch, _isolated_probe):
    probe = _isolated_probe

    def _boom(*a, **k):
        raise AssertionError("status 端点不得新发探针/构造通道")

    monkeypatch.setattr(probe, "_build_dispatcher", _boom)
    out = probe.status("live")
    assert out["mode"] == "live" and out["default_engine"] == "tdx_tq"
    assert out["preflight"] == {"enabled": True, "position_check": True}
    row = next(e for e in out["engines"] if e["engine"] == "tdx_tq")
    assert row["online"] is None          # 未探测 → 未知
    assert row["positions"]["ok"] is False and row["positions"]["count"] is None
    from core.chan.chan_execution_service import ALLOWED_ENGINES
    assert sorted(ALLOWED_ENGINES) == sorted(e["engine"] for e in out["engines"])


def test_probe_with_positions_returns_combined_state(_isolated_probe):
    """显式探测端点：探活 + 资产/持仓快照合并成一个状态（前端一张卡片）。"""
    import core.chan.chan_engine_probe as mod
    orig = (mod.probe, mod.position_snapshot, mod.asset_snapshot,
            mod._build_dispatcher)
    try:
        mod._build_dispatcher = lambda *a, **k: object()
        mod.probe = lambda *a, **k: {"engine": "tdx_tq", "mode": "live", "online": True}
        mod.position_snapshot = lambda *a, **k: {"ok": True, "count": 0, "rows": []}
        mod.asset_snapshot = lambda *a, **k: {"ok": True, "total_asset": 123456.78}
        data = mod.probe_with_positions("tdx_tq", "live")
    finally:
        (mod.probe, mod.position_snapshot, mod.asset_snapshot,
         mod._build_dispatcher) = orig
    assert data["online"] is True and data["positions"]["ok"] is True
    assert data["assets"]["total_asset"] == 123456.78
    assert data["mode"] == "live"


# ---------------- ⑤ 执行链接入（拦截留痕 / 放行） ----------------

def _seed_approved(db, *, signal_type="OPEN", code="000001", qty=500):
    from core.models import ChanOrderSheet
    snap = {
        "quantity": qty, "entry_price": 10.0, "execution_mode": "live",
        "discipline_input": {"trade_date": "2025-06-30"},
        "discipline_computed": {"entry_price": 10.0, "quantity": qty},
    }
    r = ChanOrderSheet(
        trade_date=date(2025, 6, 30), code=code, name="平安银行",
        signal_name="CHAN_B2" if signal_type in ("OPEN", "ADD") else "SL",
        signal_type=signal_type, status="approved", engine="tdx_tq",
        snapshot=json.dumps(snap, ensure_ascii=False),
    )
    db.add(r)
    db.commit()
    return r


@pytest.fixture
def _gate_ok(monkeypatch):
    """纪律闸复核放行（数量与命令单一致=500），聚焦执行前校验本身。"""
    from core.chan import chan_discipline_service as discipline

    monkeypatch.setattr(discipline, "evaluate",
                        lambda db, payload, exclude_id=None, test_bypass=False: {
                            "ok": True, "computed": {"quantity": 500}})


def _patch_exec(monkeypatch, dispatcher):
    import core.chan.chan_execution_service as exec_svc
    monkeypatch.setattr(exec_svc, "make_dispatcher", lambda *a, **k: dispatcher)


def test_execute_live_blocks_offline_and_writes_note(db, monkeypatch, _gate_ok):
    from core.chan.chan_execution_service import execute_sheet
    r = _seed_approved(db)
    _patch_exec(monkeypatch, FakeChannel(online=False, probe_error="refused"))
    out = execute_sheet(r.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is False and out["rule"] == "engine_offline"
    db.refresh(r)
    assert r.status == "approved"                       # 未提交任何委托
    assert "执行前校验拦截" in str(r.note or "")
    assert "桥端口无监听" in str(r.note or "")


def test_execute_live_blocks_duplicate_buy(db, monkeypatch, _gate_ok):
    from core.chan.chan_execution_service import execute_sheet
    r = _seed_approved(db, qty=500)
    _patch_exec(monkeypatch, FakeChannel(positions=[_pos(volume=1000,
                                                         available=1000)]))
    out = execute_sheet(r.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is False and out["rule"] == "duplicate_buy"
    db.refresh(r)
    assert r.status == "approved" and "重复买入" in str(r.note or "")


class _PlacingChannel(FakeChannel):
    def __init__(self, positions):
        super().__init__(positions=positions)
        self.placed = []

    def place_order(self, order, price_type=None):
        self.placed.append(order)
        return None


def test_execute_live_passes_preflight_then_places(db, monkeypatch, _gate_ok):
    from core.chan.chan_execution_service import execute_sheet
    r = _seed_approved(db, qty=500)
    ch = _PlacingChannel(positions=[])
    _patch_exec(monkeypatch, ch)
    out = execute_sheet(r.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is True and out["status"] == "submitted", out
    assert len(ch.placed) == 1 and ch.placed[0].quantity == 500
    db.refresh(r)
    assert r.status == "submitted"
    assert "执行前校验拦截" not in str(r.note or "")


def test_execute_simulation_skips_preflight(db, monkeypatch, _gate_ok):
    """仿真不下真单，不探活、不读真账户（也不受开关影响）。"""
    from core.chan.chan_execution_service import execute_sheet
    r = _seed_approved(db, qty=500)
    ch = _PlacingChannel(positions=[_pos()])
    ch._online = False                      # 通道“离线”也不影响仿真
    _patch_exec(monkeypatch, ch)
    out = execute_sheet(r.id, db, engine="tdx_tq", mode="simulation")
    assert out["ok"] is True
    assert ch.hb_calls == 0 and ch.pos_calls == 0


# ---------------- ⑥ 股数只认纪律，不认可用资金 ----------------

def test_quantity_comes_from_discipline_not_available_cash(db, monkeypatch):
    """源码版委托按策略资金算股数：纪律算 5000 股就下 5000 股，
    执行链不查账户可用资金（桩通道根本没有资金接口，仍能下单）。"""
    from core.chan.chan_execution_service import execute_sheet
    from core.chan import chan_discipline_service as discipline

    r = _seed_approved(db, qty=5000)
    monkeypatch.setattr(discipline, "evaluate",
                        lambda db, payload, exclude_id=None, test_bypass=False:
                        {"ok": True, "computed": {"quantity": 5000}})
    ch = _PlacingChannel(positions=[])
    assert not hasattr(ch, "query_asset") and not hasattr(ch, "query_cash")
    _patch_exec(monkeypatch, ch)
    out = execute_sheet(r.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is True, out
    assert [o.quantity for o in ch.placed] == [5000]


def test_chan_execution_has_no_cash_gate_reference():
    """静态证据：缠论执行/守护链不引用主链现金闸（另一条线在改的地方）。"""
    import inspect
    import core.chan.chan_execution_service as exec_svc
    import core.chan.chan_order_worker as worker

    src = inspect.getsource(exec_svc) + inspect.getsource(worker)
    for token in ("_buy_available_cash", "insufficient_cash", "available_cash"):
        assert token not in src, f"缠论执行链不应引用 {token}"
