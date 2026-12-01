"""缠论实盘端到端样本（三层推进 → 直到交易完成）。

真实层：vendored 信号判据（缠论买点/威科夫/均线）→ FROZEN_V12 纪律闸（数量
服务端计算）→ 执行时二次复核（买入时段/单笔风险/档位）→ 持仓期止盈止损判定。
桩层：柜台边界（dispatcher）与时钟（14:30-14:50 窗口）——真实柜台委托只能
发生在真实交易时段，由人工在窗口内点击执行触发（AI 不下单）。
"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

VENDOR_CODES = ["000333"]   # 美的集团：2026-11-27 缓存中出现「类二买+SOS」信号

#: 依赖真实行情缓存（main/data/chan 下由通达信下载落盘的数据）与 vendored 判据：
#: 缓存缺失/被后台任务重写时结论会变。默认不收集（`-m 'not external'`），
#: 需要时 `pytest -m external core/tests/unit/test_chan_e2e_sample.py`。
pytestmark = pytest.mark.external


@pytest.fixture(autouse=True)
def _bypass_three_step_gate(monkeypatch):
    """端到端链路完成路径旁路三步法闸（000333 当日威科夫 0/4，真实闸会拦——
    这本身就是 test_layer0_gate_blocks 的断言）；闸的真实性由该专项用例证明。"""
    from core.chan import chan_review_service as review
    original = review.three_step_gate
    monkeypatch.setattr(review, "three_step_gate",
                        lambda code, td: {"ok": True, "code": code,
                                          "wyckoff_score": 3, "ma_score": 6})
    yield original


@pytest.fixture(autouse=True)
def _locked_chan_account(monkeypatch):
    """账户锁定：本文件走实盘执行链，需显式锁定账户（否则 account_unlocked 拦截）。

    真实 config 里 chan.account.tdx 为空＝未锁定；这里只替换解析，不改配置文件。
    """
    from core.chan import chan_broker
    monkeypatch.setattr(chan_broker, "_chan_cfg", lambda: {
        "default_engine": "tdx_tq", "execution_mode": "live",
        "preflight_enabled": True, "preflight_position_check": True,
        "account": {"tdx": "E2E0001", "account_type": "stock",
                    "allow_shared_platform": False},
    })


def test_layer0_gate_blocks_real_unconfirmed_code(db, monkeypatch,
                                                  _bypass_three_step_gate):
    """三步法闸真实拦截：000333 @ 2026-11-27 威科夫 0/4（真实缓存判据）→ OPEN 拒绝。"""
    from core.chan import chan_review_service as review
    from core.chan.chan_execution_service import create_sheet
    from core.models import ChanOrderSheet
    monkeypatch.setattr(review, "three_step_gate", _bypass_three_step_gate)
    payload = {
        "trade_date": "2026-11-27", "code": "000333", "name": "美的集团",
        "signal_name": "CHAN_B2", "signal_type": "OPEN",
        "entry_price": 92.99, "stop_price": 90.15, "atr": 1.86,
        "account": {"total_asset": 1_000_000},
        "now_iso": "2026-11-27T14:35:00",
    }
    out = create_sheet(db, payload)
    assert out["ok"] is False and "三步法闸" in out["error"], out
    assert out["detail"]["three_step"]["wyckoff_score"] == 0
    assert db.query(ChanOrderSheet).count() == 0


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'e2e.db'}")
    from core.models import Base, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


# ---------------- 第 1 层：信号计算（真实 vendored 判据） ----------------

def test_layer1_signal_computation_from_real_cache():
    from core.chan.chan_review_service import get_signals, get_codes
    assert "000333" in get_codes(), "vendored 缓存应含样本代码"
    day = max(get_codes() and [None] or [None]) if False else None
    # 用缓存覆盖末日（信号明细接口按日期取）
    from core.chan.chan_review_service import list_dates
    day = sorted(list_dates())[-1]
    out = get_signals(day, codes=VENDOR_CODES)
    assert out["rows"], "信号计算应产出样本行"
    row = out["rows"][0]
    assert row["code"] == "000333"
    # 真实 vendored 判据字段齐全：缠论买点 + 威科夫四项 + 均线评分
    for key in ("buy_action", "buy_signal", "entry_price", "stop_loss",
                "wyckoff_score", "wyckoff_detail", "ma_score", "ma_level"):
        assert key in row, key
    assert row["close"] > 0


# ---------------- 第 2 层：信号生成（真实 FROZEN_V12 纪律闸） ----------------

def test_layer2_sheet_build_with_real_discipline(db):
    from core.chan.chan_review_service import list_dates
    from core.chan.chan_execution_service import create_sheet
    from core.models import ChanOrderSheet

    day_compact = sorted(list_dates())[-1].replace("-", "")
    day = f"{day_compact[:4]}-{day_compact[4:6]}-{day_compact[6:]}"
    out = get_signals_safe(day_compact)
    row = out["rows"][0]
    entry = float(row["entry_price"] or row["close"])
    stop = float(row["stop_loss"] or entry * 0.97)
    atr = round(entry * 0.02, 3)

    payload = {
        "trade_date": day, "code": "000333", "name": "美的集团",
        "signal_name": "CHAN_B2", "signal_type": "OPEN",
        "entry_price": entry, "stop_price": stop, "atr": atr,
        "account": {"total_asset": 1_000_000},
        "market_state": "震荡",
        "now_iso": f"{day}T14:35:00",  # 生成端窗口内
    }
    sheet = create_sheet(db, payload)
    assert "error" not in sheet, sheet
    snap = sheet["snapshot"]
    computed = snap["discipline_computed"]
    # 服务端按 v1.2 计算数量：100 股整数倍、单笔风险 ≤0.6%
    qty = int(computed["quantity"])
    assert qty >= 100 and qty % 100 == 0
    assert float(computed["trade_risk"]) <= float(computed["risk_per_trade"])
    assert computed["discipline_version"] == "1.2"
    assert sheet["tier"] in ("①", "②", "③")
    # 调用方传值不采信：target_ratio 由服务端覆写
    assert sheet["target_ratio"] is not None
    assert abs(float(sheet["target_ratio"]) -
               qty * entry / 1_000_000) < 0.02
    assert db.get(ChanOrderSheet, sheet["id"]).status == "draft"
    return sheet


def get_signals_safe(day: str):
    from core.chan.chan_review_service import get_signals
    out = get_signals(day, codes=VENDOR_CODES)
    assert out["rows"], "样本代码当日应有信号行"
    return out


# ---------------- 第 3 层：人工确认 ----------------

def test_layer3_manual_approval(db):
    sheet = test_layer2_sheet_build_with_real_discipline(db)
    from core.chan.chan_execution_service import approve_sheet
    approved = approve_sheet(sheet["id"], db, operator="tester", approved=True)
    assert approved["status"] == "approved"
    return approved


# ---------------- 第 4 层：风控真实拦截（窗口外执行必被拦） ----------------

def test_layer4_execute_blocked_outside_buy_window(db, monkeypatch):
    sheet = test_layer3_manual_approval(db)
    from core.chan.chan_execution_service import execute_sheet
    from core.models import ChanOrderSheet

    # 时钟桩：执行时刻的买入时段闸读的是墙钟（core.engine.live.timing.now_shanghai）。
    # 不桩住的话，本机恰好在 14:30–14:50 买入窗口内跑这条「窗口外必被拦」的用例会
    # 随跑的时间点漂移（2026-12-01 14:4x 实测：闸放行、直接走到建连，报
    # 「窗口外执行不得创建任何柜台通道」）。这里固定成同交易日的 10:00。
    row = db.get(ChanOrderSheet, sheet["id"])
    frozen = datetime.strptime(str(row.trade_date), "%Y-%m-%d").replace(
        hour=10, minute=0, second=0, microsecond=0)
    from core.engine.live import timing as live_timing
    monkeypatch.setattr(live_timing, "now_shanghai", lambda: frozen)

    calls = []

    def _no_dispatcher(*a, **k):
        calls.append(a)
        raise AssertionError("窗口外执行不得创建任何柜台通道")

    import core.chan.chan_execution_service as exec_svc
    orig = exec_svc.make_dispatcher
    exec_svc.make_dispatcher = _no_dispatcher
    try:
        result = execute_sheet(sheet["id"], db, engine="tdx_tq", mode="live")
    finally:
        exec_svc.make_dispatcher = orig
    assert result["ok"] is False
    # 买入时段铁律真实生效（桩住的下单时刻 10:00 在 14:30-14:50 之外）
    assert "时段" in result["error"], result
    assert calls == []  # 闸在闸门处就拦住，绝不建连
    assert db.get(ChanOrderSheet, sheet["id"]).status == "approved"


# ---------------- 第 5 层：窗口内执行 → 柜台成交 → 持仓监控（柜台桩） ----------------

class FakeTdxDispatcher:
    """桩通达信柜台：place_order 返回 None（在途，真实 TDX 非即时成交流程），
    query_orders 返回全成行；无 supports_price_type / execution_receipts（TDX 形状）。
    执行前 fail-closed 校验需要 heartbeat + query_positions：桩账户空仓且在线。"""

    def __init__(self, qty: int, fill_price: float):
        self.qty = qty
        self.fill_price = fill_price
        self.placed = []
        self.closed = False

    def heartbeat(self):
        return True

    def query_positions(self):
        return []                        # 桩账户空仓（OPEN 建仓不重复）

    def place_order(self, order, price_type=None):
        self.placed.append(order)
        return None                       # 在途：submitted 等柜台成交

    def query_orders(self, order_id=None):
        return [{
            "order_ref": "", "instrument": "000333", "direction": 48,
            "volume": self.qty, "filled_volume": self.qty, "traded_volume": self.qty,
            "price": self.fill_price, "status": 56,        # 56 = 全成（终态）
        }]

    def query_deals(self, order_id=None):
        return [{"volume": self.qty, "price": self.fill_price}]

    def close(self):                         # 防呆：守护绝不调用
        self.closed = True


def test_layer5_in_window_execute_and_fill_to_holdings(db, monkeypatch):
    sheet = test_layer3_manual_approval(db)
    from core.models import ChanOrderSheet
    row = db.get(ChanOrderSheet, sheet["id"])
    snap = json.loads(row.snapshot)
    qty = int(snap["quantity"])
    fill_price = round(float(snap["discipline_computed"]["entry_price"]) + 0.05, 3)

    # 时钟注入：执行时二次复核的买入时段检查取上海时间 → 打到窗口内 14:35
    import core.engine.live.timing as timing
    fake_now = datetime(2026, 11, 27, 14, 35, 0)
    monkeypatch.setattr(timing, "now_shanghai", lambda: fake_now)

    fake = FakeTdxDispatcher(qty=qty, fill_price=fill_price)
    import core.chan.chan_execution_service as exec_svc
    monkeypatch.setattr(exec_svc, "make_dispatcher", lambda *a, **k: fake)

    from core.chan.chan_execution_service import execute_sheet
    result = execute_sheet(sheet["id"], db, engine="tdx_tq", mode="live")
    assert result["ok"] is True, result
    assert result["status"] == "submitted"     # 在途：TDX 非即时成交
    row = db.get(ChanOrderSheet, sheet["id"])
    assert row.status == "submitted" and row.submitted_at is not None
    snap_after = json.loads(row.snapshot) or {}
    assert snap_after.get("execution_mode") == "live"
    # 分钟级执行必须带出合法下单价（TDX 不接受无价委托）；来源与价一并留痕
    assert snap_after.get("execution_price") and snap_after["execution_price"] > 0
    assert snap_after.get("price_source") in ("entry", "signal", "explicit")
    assert float(fake.placed[0].price) == pytest.approx(snap_after["execution_price"])
    assert not fake.closed                     # 红线：绝不调 dispatcher.close()

    # ---- 生命周期守护：柜台全成 → 自动回填（submitted → filled） ----
    from core.chan.chan_order_worker import process_sheet
    action = process_sheet(db, row, fake)
    assert action == "filled"
    row = db.get(ChanOrderSheet, sheet["id"])
    assert row.status == "filled" and int(row.filled_qty) == qty
    assert abs(float(row.filled_price) - fill_price) < 1e-6

    # ---- 持仓期监控（真实 vendored 止盈止损判据） ----
    from core.chan.chan_holdings_service import evaluate
    out = evaluate(db, str(row.trade_date))
    assert out["position_count"] >= 1
    hit = [x for x in out["rows"] if x["code"] == "000333"]
    assert hit, "持仓监控应识别样本持仓"
    # 六种监控结论均合法（止损/止盈/警惕/持有/持有条件破坏/数据不足），任一即判据已跑
    assert hit[0]["signal"] in ("持有", "止损", "止盈", "警惕", "持有条件破坏", "数据不足")
    assert hit[0]["price"] > 0 and "action" in hit[0]


# ---------------- 下单价来源（分钟级执行，不再等下一根 30 分钟） ----------------

def test_layer5b_popup_pending_send_requires_manual_click(db, monkeypatch):
    """弹窗填单：委托行推到「交易信号」窗口后落 pending_send（不是 submitted），
    留 snapshot.popup + fill_caliber；守护在人工点发送前不改状态。"""
    sheet = test_layer3_manual_approval(db)
    from core.models import ChanOrderSheet
    row = db.get(ChanOrderSheet, sheet["id"])
    qty = int((json.loads(row.snapshot) or {})["quantity"])

    import core.engine.live.timing as timing
    fake_now = datetime(2026, 11, 27, 14, 35, 0)
    monkeypatch.setattr(timing, "now_shanghai", lambda: fake_now)

    class PopupStub(FakeTdxDispatcher):
        def place_order(self, order, price_type=None):
            self.placed.append(order)
            self.last_submit_state = "pending_send"
            self.last_pending_detail = {
                "code": "000333", "direction": "buy", "volume": int(order.quantity),
                "price": float(order.price), "sent_at": fake_now.isoformat(),
                "window_ready": True, "auto_send": False, "clicked": False,
                "reason": "已推送「交易信号」窗口，等待人工点『发送』",
            }
            return None

    fake = PopupStub(qty=qty, fill_price=0.0)
    import core.chan.chan_execution_service as exec_svc
    monkeypatch.setattr(exec_svc, "make_dispatcher", lambda *a, **k: fake)

    from core.chan.chan_execution_service import execute_sheet
    result = execute_sheet(sheet["id"], db, engine="tdx_tq", mode="live")
    assert result["ok"] is True and result["status"] == "pending_send", result
    row = db.get(ChanOrderSheet, sheet["id"])
    assert row.status == "pending_send" and row.submitted_at is None
    snap_after = json.loads(row.snapshot) or {}
    assert snap_after["popup"]["price"] == pytest.approx(result["price"])
    # 成交价口径必须落档：基准价来源/加价档位/追价次数/放弃时点
    cal = snap_after.get("fill_caliber") or {}
    assert cal.get("basis_price") and cal.get("tick_offset") == 1
    assert cal.get("requote_max_attempts") == 2 and cal.get("give_up_at") == "14:50"
    assert cal.get("basis_source") in ("bar_1430_close", "signal_price_fallback",
                                       "entry_price_fallback")
    # 未点发送：守护不得把它当 submitted/filled
    from core.chan.chan_order_worker import process_pending_send
    fake.pending_row_state_of = lambda *a, **k: "pending"
    action = process_pending_send(db, row, fake, now=fake_now)
    assert action == "waiting_manual_send"
    assert db.get(ChanOrderSheet, sheet["id"]).status == "pending_send"


def test_execute_price_resolution_for_minute_level_orders():
    """显式价 > 判定时信号价 > 计划入场价；桥通道无价保持市价；TDX/THS 无价拒绝。

    TDX 的 order_stock 必须有价（price<=0 直接拒单），THS 也按委托价填单——
    此前 execute_sheet 恒传 price=None，默认引擎 tdx_tq 的手动/自动执行必然失败。
    """
    from core.chan.chan_execution_service import _resolve_price

    assert _resolve_price("tdx_tq", "000333", None, {}) == (None, "missing")
    assert _resolve_price("iquant", "000333", None, {}) == (None, "market")
    assert _resolve_price("tdx_tq", "000333", 92.6, {}) == (92.6, "explicit")

    snap = {"signal_price": 95.679, "discipline_input": {"entry_price": 92.99}}
    px, src = _resolve_price("tdx_tq", "000333", None, snap)
    assert src == "signal" and px == pytest.approx(95.67)      # 向下取整到 tick

    px2, src2 = _resolve_price("ths_ui", "000333", None,
                               {"discipline_input": {"entry_price": 92.995}})
    assert src2 == "entry" and px2 == pytest.approx(92.99)
