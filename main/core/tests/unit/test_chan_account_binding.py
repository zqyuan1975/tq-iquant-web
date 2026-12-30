"""缠论专用账户绑定（与平台共用同一套引擎、但账户可不同）。

关键不变量（用户 2026-12-01 口径）：
1. 下单 / 探测 / 持仓核对 / 生命周期守护走**同一个**建连工厂 → 不可能「读 A 账户
   的持仓、往 B 账户下单」；
2. 账户「是否与平台同一账户」按三态判定（same/different/unknown），
   ``shared_with_platform`` 只由三态推导（页面必须提示持仓数字是谁的）；
3. 账户切换后，已提交命令单不再自动回填/追价（防跨账户串单）；
4. 互斥按「引擎/鼠键占用」判，与账户无关（账户不同不构成并行理由）。
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'acct.db'}")
    from core.models import Base, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    from core.chan import chan_engine_probe as probe
    probe.reset()
    yield
    probe.reset()


def _cfg(monkeypatch, account=None):
    """注入 chan 配置（含 account 绑定）。"""
    from core.chan import chan_broker
    chan = {"default_engine": "tdx_tq", "execution_mode": "live",
            "preflight_enabled": True, "preflight_position_check": True,
            "account": {"allow_shared_platform": True}}
    if account is not None:
        chan["account"].update(account)
    monkeypatch.setattr(chan_broker, "_chan_cfg", lambda: chan)
    return chan


# ---------------- ① 账户解析 ----------------

def test_tdx_falls_back_to_platform_account(monkeypatch):
    """未配置 chan.account → 用平台配置；因缠论侧为空，三态只能判 unknown。"""
    _cfg(monkeypatch)
    from core.services import live_service
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    from core.chan import chan_broker
    b = chan_broker.binding("tdx_tq", "live")
    assert b["source"] == "platform"
    # 任一方为空 → unknown（不再用「配置来源」直接断言共用）
    assert b["shared_with_platform"] is None
    assert b["platform_scope"]["state"] == "unknown"
    assert b["platform_scope"]["platform_value"] == "******1234"
    assert b["platform_scope"]["chan_value"] == ""
    assert b["account"] == "8899001234"
    assert b["label"] == "******1234"                # 脱敏，不把账号打到前端
    assert b["key"] == "tdx:8899001234"


def test_tdx_uses_chan_account_when_configured(monkeypatch):
    _cfg(monkeypatch, {"tdx": "6611223344", "account_type": "credit"})
    from core.services import live_service
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    from core.chan import chan_broker
    b = chan_broker.binding("tdx_tq", "live")
    assert b["source"] == "chan" and b["shared_with_platform"] is False
    assert b["platform_scope"]["state"] == "different"
    assert b["account"] == "6611223344" and b["account_type"] == "credit"
    assert b["key"] == "tdx:6611223344"


def test_iquant_binding_is_mode_specific(monkeypatch):
    """QMT：live 与 simulation 是两条桥（不同账户），缠论专属桥按模式取。"""
    _cfg(monkeypatch, {"iquant_live_url": "http://127.0.0.1:8795"})
    from core.services import live_service
    monkeypatch.setattr(live_service, "iquant_config", lambda: {
        "simulation": "http://127.0.0.1:8790", "live": "http://127.0.0.1:8791",
        "request_timeout_seconds": 15.0, "slow_response_seconds": 5.0,
        "slow_warn_interval_seconds": 300.0})
    from core.chan import chan_broker
    live = chan_broker.binding("iquant", "live")
    sim = chan_broker.binding("iquant", "simulation")
    assert live["url"] == "http://127.0.0.1:8795" and live["source"] == "chan"
    assert live["platform_scope"]["state"] == "different"
    # 仿真桥缠论侧未配 → 任一方为空，只能 unknown（不再直接标共用）
    assert sim["url"] == "http://127.0.0.1:8790" and sim["shared_with_platform"] is None
    assert sim["platform_scope"]["state"] == "unknown"


def test_ths_binding_uses_window_title(monkeypatch):
    _cfg(monkeypatch, {"ths_window_title": "缠论专用-同花顺"})
    from core.services import live_service
    monkeypatch.setattr(live_service, "ths_ui_config", lambda: {
        "window_title": "网上股票交易系统5.0", "client_exe_path": "",
        "captcha_ocr": False, "execute_mode": "direct",
        "execute_interval_seconds": 5, "work_dir": "data/ths",
        "price_mode": "approval"})
    from core.chan import chan_broker
    b = chan_broker.binding("ths_ui", "live")
    assert b["account"] == "缠论专用-同花顺" and b["source"] == "chan"
    assert b["key"] == "ths:缠论专用-同花顺"


def test_unknown_engine_raises(monkeypatch):
    _cfg(monkeypatch)
    from core.chan import chan_broker
    with pytest.raises(RuntimeError):
        chan_broker.binding("no_such_engine", "live")


# ---------------- ② 下单/探测/守护同一工厂 ----------------

def test_all_entries_share_one_factory():
    """下单、探测、守护必须是同一个建连函数（否则会读 A 账户、下 B 账户）。"""
    from core.chan import chan_broker, chan_execution_service, chan_engine_probe
    from core.chan import chan_order_worker
    assert chan_execution_service.make_dispatcher is chan_broker.make_dispatcher
    assert chan_order_worker.make_dispatcher is chan_broker.make_dispatcher
    # 探测内部构造也走同一工厂
    src = chan_engine_probe._build_dispatcher.__code__.co_names
    assert "chan_broker" in src


def test_make_dispatcher_uses_chan_account(monkeypatch):
    _cfg(monkeypatch, {"tdx": "6611223344"})
    from core.services import live_service
    from core.chan import chan_broker

    class Recorder:
        def __init__(self, **kw):
            self.kw = kw

    monkeypatch.setattr(live_service, "TdxTqDispatcher", Recorder)
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    d = chan_broker.make_dispatcher("tdx_tq", "live")
    assert d.kw["account"] == "6611223344"


def test_make_dispatcher_shared_account_keeps_popup_switch(monkeypatch):
    """账户与平台共用时，chan.tdx_popup.auto_send=false 仍必须生效。

    不能因为回退平台账户就委托平台工厂：平台工厂读
    ``tq_trade.auto_confirm_dialog``（默认 true），会把「人工点发送」绕过成
    程序自动点『发送』。参数仍取同一份 tq_trade 配置，不产生漂移。
    """
    _cfg(monkeypatch)
    from core.services import live_service
    from core.chan import chan_broker
    # 2026-12-30 起 popup_cfg 默认 auto_send=True（batch_auto 一次『全部发送』），
    # 本例专测「共用账户时显式设 false 不被平台工厂绕过」，故显式注入 false。
    monkeypatch.setattr(
        chan_broker, "_chan_cfg",
        lambda: {"default_engine": "tdx_tq", "execution_mode": "live",
                 "preflight_enabled": True, "preflight_position_check": True,
                 "account": {"allow_shared_platform": True},
                 "tdx_popup": {"enabled": True, "auto_send": False}})

    class Recorder:
        def __init__(self, **kw):
            self.kw = kw

    monkeypatch.setattr(live_service, "TdxTqDispatcher", Recorder)
    monkeypatch.setattr(live_service, "make_dispatcher",
                        lambda *a, **k: pytest.fail("共用账户也不得绕过弹窗开关"))
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    d = chan_broker.make_dispatcher("tdx_tq", "live")
    assert isinstance(d, Recorder)
    assert d.kw["account"] == "8899001234"        # 账户仍取平台配置
    assert d.kw["manual_send"] is True            # 走弹窗填单
    assert d.kw["auto_confirm_dialog"] is False   # auto_send=false 不被绕过
    assert d.session_id == 0


# ---------------- ③ 账户切换防串单 ----------------

def test_account_key_changes_with_account(monkeypatch):
    from core.services import live_service
    from core.chan import chan_broker
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    _cfg(monkeypatch)
    old = chan_broker.account_key("tdx_tq", "live")
    _cfg(monkeypatch, {"tdx": "6611223344"})
    new = chan_broker.account_key("tdx_tq", "live")
    assert old and new and old != new


def test_worker_skips_sheet_when_account_switched(db, monkeypatch):
    """提交后账户被换掉 → 停止自动回填/追价并在命令单写明，不跨账户认领委托。"""
    from core.chan import chan_broker
    from core.chan import chan_order_worker as w
    from core.models import ChanOrderSheet

    r = ChanOrderSheet(
        trade_date=date(2026, 12, 1), code="000001", name="平安银行",
        signal_name="CHAN_B2", signal_type="OPEN",
        status="submitted", engine="tdx_tq",
        snapshot=json.dumps({"execution_mode": "live",
                             "account_key": "tdx:OLD8888"}, ensure_ascii=False),
        submitted_at=datetime.utcnow())
    db.add(r)
    db.commit()

    Session = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(w, "SessionLocal", Session)
    # 时段闸（9:25–11:35 / 12:55–15:05）是生产行为，不改；本用例只验账户切换闸，
    # 固定为交易时段运行，避免用例随墙钟红/绿。
    monkeypatch.setattr(w, "in_live_session", lambda now=None: True)
    monkeypatch.setattr(chan_broker, "account_key",
                        lambda eng, mode="live": "tdx:NEW6666")
    touched = []
    monkeypatch.setattr(w, "dispatcher_for",
                        lambda eng, mode: touched.append(eng) or object())

    w._cycle()
    assert touched == []                       # 没碰任何柜台查询/撤单/追价
    db.expire_all()
    row = db.get(ChanOrderSheet, r.id)
    assert row.status == "submitted"           # 状态不动，交人工核对
    assert "账户已切换" in str(row.note or "")


def test_worker_processes_when_account_key_matches(db, monkeypatch):
    from core.chan import chan_broker
    from core.chan import chan_order_worker as w
    from core.models import ChanOrderSheet

    r = ChanOrderSheet(
        trade_date=date(2026, 12, 1), code="000001", name="平安银行",
        signal_name="CHAN_B2", signal_type="OPEN",
        status="submitted", engine="tdx_tq",
        snapshot=json.dumps({"execution_mode": "live",
                             "account_key": "tdx:SAME"}, ensure_ascii=False),
        submitted_at=datetime.utcnow())
    db.add(r)
    db.commit()

    Session = sessionmaker(bind=db.get_bind())
    monkeypatch.setattr(w, "SessionLocal", Session)
    # 同上：时段闸固定为交易时段（闸本身是生产行为，不在测试里放宽）。
    monkeypatch.setattr(w, "in_live_session", lambda now=None: True)
    monkeypatch.setattr(chan_broker, "account_key", lambda eng, mode="live": "tdx:SAME")
    seen = []
    monkeypatch.setattr(w, "dispatcher_for", lambda eng, mode: seen.append(eng) or object())
    monkeypatch.setattr(w, "process_sheet", lambda db, row, d: "waiting")

    w._cycle()
    assert seen == ["tdx_tq"]                  # 账户一致 → 正常推进


# ---------------- ④ 互斥按引擎/鼠键档，不按账户 ----------------

def test_mutex_tier_ignores_account(monkeypatch):
    """不同账户不构成并行理由：档位只看引擎（键鼠 vs 桥）。"""
    from core.services import trade_mutex
    assert trade_mutex.tier_of("tdx_tq") == trade_mutex.TIER_KEYBOARD
    assert trade_mutex.tier_of("ths_ui") == trade_mutex.TIER_KEYBOARD
    assert trade_mutex.tier_of("iquant") == trade_mutex.TIER_BRIDGE
    assert trade_mutex.tier_of("goldminer") == trade_mutex.TIER_BRIDGE


def test_chan_execute_blocked_by_platform_session(db, monkeypatch):
    """平台会话在跑 → 缠论执行被拦（并留痕），反之见 test_chan_mutex。"""
    from core.chan import chan_execution_service as exec_svc
    from core.chan import chan_engine_probe as probe
    from core.models import ChanOrderSheet

    _cfg(monkeypatch)
    monkeypatch.setattr(exec_svc, "make_dispatcher",
                        lambda *a, **k: pytest.fail("被互斥拦截时不得建连"))
    from core.chan import chan_discipline_service as discipline
    monkeypatch.setattr(discipline, "evaluate",
                        lambda db, payload, exclude_id=None:
                        {"ok": True, "computed": {"quantity": 500}})
    from core.services import trade_mutex
    monkeypatch.setattr(trade_mutex, "live_session_conflict",
                        lambda db, tier, eng: {"message": "平台实盘会话 #9 正在运行"})

    r = ChanOrderSheet(
        trade_date=date(2026, 12, 1), code="000001", name="平安银行",
        signal_name="CHAN_B2", signal_type="OPEN",
        status="approved", engine="tdx_tq",
        snapshot=json.dumps({"quantity": 500, "entry_price": 10.0,
                             "execution_mode": "live",
                             "discipline_input": {"trade_date": "2026-12-01"},
                             "discipline_computed": {"entry_price": 10.0, "quantity": 500}},
                            ensure_ascii=False))
    db.add(r)
    db.commit()

    out = exec_svc.execute_sheet(r.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is False and "平台实盘会话 #9" in out["error"]
    db.refresh(r)
    assert r.status == "approved" and "交易互斥拦截" in str(r.note or "")
    probe.reset()


# ---------------- ⑤ 持仓核对读的是缠论自己的账户 ----------------
def test_preflight_reads_chan_account_not_platform(monkeypatch):
    """账不同：缠论账户无该持仓 → OPEN 放行；若误读平台账户（有仓）就会误拦。"""
    from core.services import live_service
    from core.chan import chan_broker, chan_engine_probe as probe

    _cfg(monkeypatch, {"tdx": "6611223344"})
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    assert chan_broker.binding("tdx_tq", "live")["account"] == "6611223344"

    class ChanAcct:
        last_probe_error = None
        last_error = ""

        def heartbeat(self):
            return True

        def query_positions(self):
            return []                           # 缠论账户空仓

    pf = probe.preflight("tdx_tq", "live", "000001", "OPEN", 500,
                         dispatcher=ChanAcct())
    assert pf["ok"] is True
    acc = pf["detail"]["account"]
    assert acc["source"] == "chan" and acc["shared_with_platform"] is False
    assert acc["label"] == "******3344"        # 展示脱敏，但来源明确是缠论账户


# ---------------- ⑥ 账户显式锁定（未锁定即拒绝实盘） ----------------

def _no_lock(monkeypatch):
    """未锁定 + 不允许共用（默认配置口径）。"""
    _cfg(monkeypatch, {"allow_shared_platform": False})


def test_unlocked_account_blocks_live_execution(db, monkeypatch):
    """未锁定账户 → 不静默用平台默认账号下单，直接 account_unlocked 拦住。"""
    from core.chan import chan_execution_service as exec_svc
    from core.chan import chan_discipline_service as discipline
    from core.models import ChanOrderSheet

    _no_lock(monkeypatch)
    monkeypatch.setattr(exec_svc, "make_dispatcher",
                        lambda *a, **k: pytest.fail("未锁定账户不得建连下单"))
    monkeypatch.setattr(discipline, "evaluate",
                        lambda db, payload, exclude_id=None, **_kwargs:
                        {"ok": True, "computed": {"quantity": 500}})
    r = ChanOrderSheet(
        trade_date=date(2026, 12, 1), code="000001", name="平安银行",
        signal_name="CHAN_B2", signal_type="OPEN", status="approved",
        engine="tdx_tq",
        snapshot=json.dumps({"quantity": 500, "entry_price": 10.0,
                             "execution_mode": "live",
                             "discipline_input": {"trade_date": "2026-12-01"},
                             "discipline_computed": {"entry_price": 10.0,
                                                     "quantity": 500}},
                            ensure_ascii=False))
    db.add(r)
    db.commit()

    out = exec_svc.execute_sheet(r.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is False and out["rule"] == "account_unlocked"
    assert "未锁定" in out["error"] and "缠论账户" in out["error"]
    db.refresh(r)
    assert r.status == "approved"
    assert "账户未锁定" in str(r.note or "")


def test_unlocked_binding_reports_locked_false(monkeypatch):
    _no_lock(monkeypatch)
    from core.chan import chan_broker
    b = chan_broker.binding("tdx_tq", "live")
    assert b["locked"] is False and b["source"] == "platform"


# ---------------- ⑥b 「与平台是否同一账户」三态判定（2026-12-01） ----------------

def _set_tdx_pair(monkeypatch, chan_value, plat_value):
    """同时注入缠论侧 chan.account.tdx 与平台侧 tq_trade.account。"""
    from core.services import live_service
    chan = _cfg(monkeypatch, {"tdx": chan_value})
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": plat_value, "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    return chan


@pytest.mark.parametrize(
    "chan_value,plat_value,state,shared,basis_keyword",
    [
        ("6611223344", "6611223344", "same", True, "相同"),
        ("6611223344", "8899001234", "different", False, "不同"),
        ("6611223344", "", "unknown", None, "平台账户 为空"),
        ("", "8899001234", "unknown", None, "缠论账户 为空"),
        ("", "", "unknown", None, "缠论账户 为空"),
    ],
)
def test_platform_scope_three_states(monkeypatch, chan_value, plat_value, state,
                                     shared, basis_keyword):
    """五种组合：同、不同、平台空、缠论空、都空；shared 只由三态推导。"""
    _set_tdx_pair(monkeypatch, chan_value, plat_value)
    from core.chan import chan_broker
    b = chan_broker.binding("tdx_tq", "live")
    scope = b["platform_scope"]
    assert scope["state"] == state
    assert scope["shared"] is shared
    assert b["shared_with_platform"] is shared          # 不允许独立判断
    assert scope["platform_configured"] is bool(plat_value)
    assert scope["chan_configured"] is bool(chan_value)
    assert basis_keyword in scope["basis"]              # 依据写清是哪个字段/是否相等
    assert scope["consequence"]
    # 资金账号必须脱敏（整串不回传前端）
    for raw, shown in ((plat_value, scope["platform_value"]),
                       (chan_value, scope["chan_value"])):
        if raw:
            assert raw not in shown and shown.endswith(raw[-4:])


def test_scope_consistent_across_bind_query_and_preflight(monkeypatch):
    """绑定返回 / 等价查询（engine-status 的 account）/ preflight 三处同一口径。"""
    _set_tdx_pair(monkeypatch, "6611223344", "8899001234")
    from core.chan import chan_broker, chan_engine_probe as probe

    bound = chan_broker.binding("tdx_tq", "live")
    monkeypatch.setattr(chan_broker, "verify_account",
                        lambda *a, **k: {"ok": True, "engine": "tdx_tq",
                                         "channel": "tdx", "account": "6611223344",
                                         "account_type": "stock", "error": None})
    monkeypatch.setattr(chan_broker, "_write_account_config", lambda k, v: True)
    bind_out = chan_broker.bind_account("tdx_tq", "6611223344", "live")
    assert bind_out["platform_scope"] == bound["platform_scope"]
    assert bind_out["shared_with_platform"] is False

    queried = next(e["account"] for e in probe.status("live")["engines"]
                   if e["engine"] == "tdx_tq")
    assert queried["platform_scope"] == bound["platform_scope"]
    assert queried["shared_with_platform"] is False

    class Acct:
        last_probe_error = None
        last_error = ""

        def heartbeat(self):
            return True

        def query_positions(self):
            return [{"instrument": "000001.SZ", "volume": 1000,
                     "available": 1000, "cost": 10.0}]

    pf = probe.preflight("tdx_tq", "live", "000001", "OPEN", 500,
                         dispatcher=Acct())
    assert pf["ok"] is False and pf["rule"] == "duplicate_buy"
    assert "（账户已隔离）" in pf["error"]
    assert pf["detail"]["account"]["platform_scope"] == bound["platform_scope"]


def test_preflight_wording_marks_unknown_scope(monkeypatch):
    """任一方为空 → preflight 文案必须是「无法判定」，不能写成共用/专属。"""
    _set_tdx_pair(monkeypatch, "", "8899001234")
    from core.chan import chan_engine_probe as probe

    class Acct:
        last_probe_error = None
        last_error = ""

        def heartbeat(self):
            return True

        def query_positions(self):
            return [{"instrument": "000001.SZ", "volume": 1000,
                     "available": 1000, "cost": 10.0}]

    pf = probe.preflight("tdx_tq", "live", "000001", "OPEN", 500,
                         dispatcher=Acct())
    assert pf["rule"] == "duplicate_buy"
    assert "（是否与平台共用无法判定）" in pf["error"]
    assert pf["detail"]["account"]["platform_scope"]["state"] == "unknown"


def _seed_live_sheet(db):
    from core.models import ChanOrderSheet
    r = ChanOrderSheet(
        trade_date=date(2026, 12, 1), code="000001", name="平安银行",
        signal_name="CHAN_B2", signal_type="OPEN", status="approved",
        engine="tdx_tq",
        snapshot=json.dumps({"quantity": 500, "entry_price": 10.0,
                             "execution_mode": "live",
                             "discipline_input": {"trade_date": "2026-12-01"},
                             "discipline_computed": {"entry_price": 10.0,
                                                     "quantity": 500}},
                            ensure_ascii=False))
    db.add(r)
    db.commit()
    return r


class _TdxStub:
    """桩通达信：在线、账户空仓、下单成功。"""

    last_probe_error = None
    last_error = ""

    def __init__(self):
        self.placed = []

    def heartbeat(self):
        return True

    def query_positions(self):
        return []

    def place_order(self, order, price_type=None):
        self.placed.append(order)
        return None


def test_locked_account_allows_execution(db, monkeypatch):
    """未锁定拒绝 → 锁定后放行（同一链路，唯一差别是账户锁定状态）。"""
    from core.chan import chan_execution_service as exec_svc
    from core.chan import chan_discipline_service as discipline

    _cfg(monkeypatch, {"tdx": "6611223344"})
    monkeypatch.setattr(discipline, "evaluate",
                        lambda db, payload, exclude_id=None, **_kwargs:
                        {"ok": True, "computed": {"quantity": 500}})
    stub = _TdxStub()
    monkeypatch.setattr(exec_svc, "make_dispatcher", lambda *a, **k: stub)

    r = _seed_live_sheet(db)
    out = exec_svc.execute_sheet(r.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is True, out
    assert len(stub.placed) == 1 and stub.placed[0].quantity == 500
    db.refresh(r)
    snap = json.loads(r.snapshot)
    assert snap["account_key"] == "tdx:6611223344"       # 提交即绑定账户指纹
    assert snap["account_label"] == "******3344"
    assert snap["account_source"] == "chan"


def test_locked_binding_reports_locked_true(monkeypatch):
    _cfg(monkeypatch, {"tdx": "6611223344"})
    from core.chan import chan_broker
    b = chan_broker.binding("tdx_tq", "live")
    assert b["locked"] is True and b["source"] == "chan"


def test_allow_shared_platform_is_explicit_escape_hatch(monkeypatch):
    """确认要共用平台账户时必须显式开启，否则一律拦。"""
    from core.chan import chan_engine_probe as probe
    _cfg(monkeypatch, {"allow_shared_platform": True})

    class Ch:
        last_probe_error = None
        last_error = ""

        def heartbeat(self):
            return True

        def query_positions(self):
            return []

    pf = probe.preflight("tdx_tq", "live", "000001", "OPEN", 500, dispatcher=Ch())
    assert pf["ok"] is True                       # 显式放行（detail 里仍标注账户归属）
    assert pf["detail"]["account"]["shared_with_platform"] is None
    assert pf["detail"]["account"]["platform_scope"]["state"] == "unknown"


def test_lock_key_per_engine():
    from core.chan import chan_broker
    assert chan_broker.lock_key("tdx_tq") == "tdx"
    assert chan_broker.lock_key("ths_ui") == "ths_window_title"
    assert chan_broker.lock_key("iquant", "live") == "iquant_live_url"
    assert chan_broker.lock_key("iquant", "simulation") == "iquant_simulation_url"
    assert chan_broker.lock_key("goldminer") == "goldminer_url"


# ---------------- ⑦ 拉取账户 ----------------

def test_list_accounts_bridge_reports_self_declared_account(monkeypatch):
    """桥档：桥 /ping 自报 account → 作为候选（桥=账户，选桥即选账户）。"""
    from core.services import live_service
    from core.chan import chan_broker
    _no_lock(monkeypatch)
    monkeypatch.setattr(live_service, "iquant_config", lambda: {
        "simulation": "http://127.0.0.1:8790", "live": "http://127.0.0.1:8791",
        "request_timeout_seconds": 15.0, "slow_response_seconds": 5.0,
        "slow_warn_interval_seconds": 300.0})
    accts = {"http://127.0.0.1:8790": {"account": "410038214257",
                                       "account_type": "STOCK", "reachable": True},
             "http://127.0.0.1:8791": {"account": "410009993017",
                                       "account_type": "CREDIT", "reachable": True}}
    monkeypatch.setattr(chan_broker, "_http_ping", lambda url, timeout=2.0: accts[url])
    out = chan_broker.list_accounts("iquant", "live")
    got = {c["url"]: c for c in out["candidates"]}
    assert got["http://127.0.0.1:8791"]["account"] == "410009993017"
    assert got["http://127.0.0.1:8791"]["account_type"] == "CREDIT"
    assert all(c["engine"] == "iquant" for c in out["candidates"])
    assert "chan.account.iquant_live_url" in out["note"]


def test_list_accounts_ths_enumerates_windows(monkeypatch):
    from core.services import live_service
    from core.chan import chan_broker
    _no_lock(monkeypatch)
    monkeypatch.setattr(live_service, "ths_ui_config", lambda: {
        "window_title": "网上股票交易系统5.0", "client_exe_path": "",
        "captcha_ocr": False, "execute_mode": "direct",
        "execute_interval_seconds": 5, "work_dir": "data/ths",
        "price_mode": "approval"})
    out = chan_broker.list_accounts("ths_ui", "live")
    # 没装 pywinauto/无窗口时至少回配置标题，不静默空列表
    assert any(c["account"] == "网上股票交易系统5.0" for c in out["candidates"])


def test_list_accounts_tdx_verifies_known_accounts(monkeypatch):
    from core.services import live_service
    from core.chan import chan_broker
    _cfg(monkeypatch, {"tdx": "6611223344"})
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})

    class D:
        last_error = ""

        def heartbeat(self):
            return True

    monkeypatch.setattr(chan_broker, "make_dispatcher", lambda *a, **k: D())
    out = chan_broker.list_accounts("tdx_tq", "live")
    accts = [c["account"] for c in out["candidates"]]
    assert accts == ["6611223344", "8899001234"]
    assert out["candidates"][0]["selected"] is True
    assert all(c["reachable"] is True for c in out["candidates"])


def test_list_accounts_unknown_engine():
    from core.chan import chan_broker
    with pytest.raises(RuntimeError):
        chan_broker.list_accounts("nope", "live")


# ---------------- ⑧ 锁定写入配置（定点改写，保留注释） ----------------

def test_bind_account_writes_config_surgically(tmp_path, monkeypatch):
    from core import config as cfg_mod
    from core.chan import chan_broker
    path = tmp_path / "config.yaml"
    path.write_text(
        "chan:\n"
        "  # 账户区（注释必须保留）\n"
        "  account:\n"
        "    tdx: ''        # 通达信\n"
        "    allow_shared_platform: false\n"
        "  order_poll_seconds: 5\n"
        "goldminer:\n"
        "  base_url: http://127.0.0.1:7801\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "get_config_path", lambda: path)
    monkeypatch.setattr(chan_broker, "verify_account",
                        lambda e, a, m="live": {"ok": True, "account": a,
                                                "account_type": "", "error": None})

    chan_broker.bind_account("tdx_tq", "6611223344")
    text = path.read_text(encoding="utf-8")
    assert "tdx: '6611223344'" in text
    assert "# 账户区（注释必须保留）" in text          # 注释没被整份 dump 抹掉
    assert "order_poll_seconds: 5" in text and "goldminer:" in text
    # 只在 account 块内改，没动其它键
    assert text.count("tdx: '6611223344'") == 1


def test_bind_account_inserts_missing_key(tmp_path, monkeypatch):
    from core import config as cfg_mod
    from core.chan import chan_broker
    path = tmp_path / "config.yaml"
    path.write_text("chan:\n  account:\n    tdx: ''\ngoldminer:\n  base_url: x\n",
                    encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "get_config_path", lambda: path)
    monkeypatch.setattr(chan_broker, "verify_account",
                        lambda e, a, m="live": {"ok": True, "account": a, "error": None})
    chan_broker.bind_account("ths_ui", "缠论专用-同花顺")
    text = path.read_text(encoding="utf-8")
    assert "ths_window_title: '缠论专用-同花顺'" in text
    assert "tdx: ''" in text


def test_bind_account_refuses_to_write_when_verify_fails(tmp_path, monkeypatch):
    """校验通过才写盘：连不上就不写配置（不留「配好了但执行才报错」的坑）。"""
    from core import config as cfg_mod
    from core.chan import chan_broker
    path = tmp_path / "config.yaml"
    original = "chan:\n  account:\n    tdx: ''\n"
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "get_config_path", lambda: path)
    monkeypatch.setattr(chan_broker, "verify_account",
                        lambda e, a, m="live": {"ok": False, "account": a,
                                                "error": "账号未通过柜台校验"})
    with pytest.raises(ValueError) as ei:
        chan_broker.bind_account("tdx_tq", "6611223344")
    assert "未写入配置" in str(ei.value) and "柜台校验" in str(ei.value)
    assert path.read_text(encoding="utf-8") == original     # 一字未动


def test_verify_account_tdx_uses_given_account(monkeypatch):
    """校验用的是「用户手里这个账号」，不是配置里那个。"""
    from core.services import live_service
    from core.chan import chan_broker
    seen = {}

    class D:
        last_error = ""

        def __init__(self, **kw):
            seen.update(kw)

        def heartbeat(self):
            return seen.get("account") == "6611223344"

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr(live_service, "TdxTqDispatcher", D)
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    ok = chan_broker.verify_account("tdx_tq", "6611223344")
    assert ok["ok"] is True and seen["account"] == "6611223344"
    assert "closed" not in seen                 # tdx 绝不 close（会退订主链行情）
    bad = chan_broker.verify_account("tdx_tq", "9999999999")
    assert bad["ok"] is False and bad["error"]


def test_verify_account_bridge_pings_url(monkeypatch):
    from core.chan import chan_broker
    monkeypatch.setattr(chan_broker, "_http_ping", lambda url, timeout=2.0: {
        "reachable": url.endswith("8791"), "account": "410009993017",
        "account_type": "CREDIT", "error": None})
    ok = chan_broker.verify_account("iquant", "http://127.0.0.1:8791")
    assert ok["ok"] is True and ok["account_name"] == "410009993017"
    bad = chan_broker.verify_account("iquant", "http://127.0.0.1:8790")
    assert bad["ok"] is False


def test_lock_takes_effect_without_restart(tmp_path, monkeypatch):
    """写盘即生效：同一进程下一次 binding()/执行链就解析到新账户，无需重启。"""
    import yaml

    from core import config as cfg_mod
    from core.chan import chan_broker
    from core.services import live_service

    path = tmp_path / "config.yaml"
    path.write_text("chan:\n  account:\n    tdx: ''\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "get_config_path", lambda: path)
    # 让 broker 的 load_config 真读这份临时文件（模拟进程内每次读盘）
    monkeypatch.setattr(chan_broker, "load_config", lambda: cfg_mod._deep_merge(
        cfg_mod._defaults(), yaml.safe_load(path.read_text(encoding="utf-8")) or {}))
    monkeypatch.setattr(live_service, "tq_trade_config", lambda: {
        "account": "8899001234", "account_type": "stock", "price_mode": "my",
        "client_path": "", "auto_confirm_dialog": True, "confirm_timeout": 12.0})
    monkeypatch.setattr(chan_broker, "verify_account",
                        lambda e, a, m="live": {"ok": True, "account": a, "error": None})

    before = chan_broker.binding("tdx_tq", "live")
    assert before["locked"] is False
    chan_broker.bind_account("tdx_tq", "6611223344")
    after = chan_broker.binding("tdx_tq", "live")     # 同一个进程，没有重启
    assert after["locked"] is True and after["account"] == "6611223344"
    assert chan_broker.account_key("tdx_tq", "live") == "tdx:6611223344"
