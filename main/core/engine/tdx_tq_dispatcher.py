"""通达信 TQ 交易通道（TdxTqDispatcher）。

参照 OpenCrabTrader ``backend/brokers/tdx_tq.py``，与 Core 内嵌的 TQ 模块用同一条
``tqcenter.tq`` 连接（同进程、同一通达信客户端，见 core/tq/utils.py）。前置条件：
通达信客户端已启动并登录资金账号，且 ``PYPlugins`` 下存在 ``tqcenter.py``。

与 QMT 桥的差异（决定 Core 侧委托认领路径）：

- 通达信 ``order_stock`` 无法写入备注（remark），委托表只有 ``Wtbh`` / ``Code`` /
  ``BSFlag`` / ``Status`` / ``WtPrice`` / ``WtVol`` / ``CjVol``，**没有委托时间列**。
  因此 ``supports_remark = False``，走 Core 的 legacy 模糊匹配（代码+方向+数量+插入
  时间窗）。为让该匹配成立，``place_order`` 成功认领委托号（Wtbh）后在本进程记录
  提交时间；``query_orders`` 对本进程下过的单回填真实提交时间，对陌生 ref（遗留单/
  手工单）补记当前时间并标记 ``insert_fabricated=True``——状态机 legacy 匹配不绑
  fabricated 候选、_resolve_order_id 兜底将其沉底，避免同形态遗留单被新单误绑（I-2）。
- 行情/交易日历复用 Core 同进程 TQ（通达信）模块，与回测取数口径一致。

TQ 常量（手册）：STOCK_BUY=0 / STOCK_SELL=1；PRICE_MY=0 自填价 / PRICE_SJ=1
市价(真实价) / PRICE_ZTJ=2 涨停价 / PRICE_DTJ=3 跌停价。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.tq.utils import (
    TDXConnectionError, ensure_tdx_ready, get_tdx_lock, get_tq,
    inject_tqcenter_path, link_generation, _tdx_path, P0,
)

from .event import OrderEvent, TradeEvent
from .execution_engine import OrderDispatcher
from .http_bridge_dispatcher import BridgeOrderRejected, BridgeUnavailableError
from .live.timing import now_shanghai
from .price_limit import (
    board_for, extract_name, is_st_name, resolve_limit_rule,
)

logger = logging.getLogger(__name__)

_CONST_LOCK = threading.Lock()
_CONST_MOD = None

#: 价格模式 -> TQ price_type 常量名（config.tq_trade.price_mode）。
PRICE_MODE_MAP = {
    "cage": "PRICE_MY",
    "my": "PRICE_MY",
    "latest": "PRICE_SJ",
    "sj": "PRICE_SJ",
    "market": "PRICE_SJ",
    "ztj": "PRICE_ZTJ",
    "dtj": "PRICE_DTJ",
}

# TQ 委托状态 WTSTATUS -> QMT m_nOrderStatus（Core 状态机口径）：
#   0 无效单/废单(57) 1 未成交(50) 2 部分成交(55, 非终态) 3 全部成交(56)
#   4 部分撤单(53, 终态) 5 全部撤单(54, 终态)
_STATUS_MAP = {0: 57, 1: 50, 2: 55, 3: 56, 4: 53, 5: 54}
#: 认领超时（秒）：与 live/order_machine._ORDER_REF_MATCH_TIMEOUT 同口径（180s）。
#: 仅用于「认领价差不符」风险事件的倒计时说明，不参与任何判定。
_CLAIM_EXPIRE_SECONDS = 180

#: 「交易信号」窗口推送后等待窗口出现 / CEF 就绪的上限与轮询间隔（2026-12-02）。
#: 客户端刚重启时该窗口尚不存在，由 order_stock 触发生成；不能因为「窗口不在」
#: 就拒绝推送（鸡生蛋死结）。只对“窗口不存在”放行，出现后再等 CEF，超时则
#: 显式失败并留痕，绝不静默当成功。
_POPUP_WAIT_TIMEOUT = 10.0
_POPUP_WAIT_INTERVAL = 0.5

#: 通达信报单推送模式（2026-12-15，config.tq_trade.tdx_push_mode）：
#: - serial     ：现状（保留）——每笔 place_order 推送后立即逐笔 OCR/点『发送』/认领；
#: - batch_row  ：方案5——同批先全部推入「交易信号」窗口，一次截窗/OCR
#:                批量定位后连续逐行点各行行尾『发送』（不碰底栏『全部发送』，
#:                不连带窗口内残留待发送行）；支持滚动定位可视区外行；
#: - batch_auto ：**默认档**，推送前先清窗（底栏『全部取消』）→ 整批推入 +
#:                连续两帧稳定 + 预检通过后点一次底栏『全部发送』，**用点击后
#:                队列是否清空判定整批是否发出**。严格 fail-closed：预检失败、
#:                底栏按钮 OCR 定位不到、队列未清空时绝不回退逐行坐标点击
#:                （2026-12-30 13:16 回退逐行曾致行上移串列、20009 废单），
#:                整批留 deferred 等清窗后重推；逐行模式仅显式 batch_row 档使用。
TDX_PUSH_MODE_SERIAL = "serial"
TDX_PUSH_MODE_BATCH_ROW = "batch_row"
TDX_PUSH_MODE_BATCH_AUTO = "batch_auto"
TDX_PUSH_MODES = (TDX_PUSH_MODE_SERIAL, TDX_PUSH_MODE_BATCH_ROW,
                  TDX_PUSH_MODE_BATCH_AUTO)
#: 批量确认合并窗口：末笔入批后静默 *_QUIET 秒（或首笔入批后 *_MAX_WAIT 秒）flush。
#: 2026-12-30：交易信号窗为翻页式队列（50 行可全部入队但分多屏显示），50 笔
#: 连续推送要求合并成 1 批、只点一次『全部发送』；0.35s/2.0s 会把逐笔入队切成
#: 多小批，故默认放宽到 1.5s/30s，配置可调（live_service 透传），大批量人工单
#: 再由 batch_window() 临时放宽至覆盖整批推送时长。
_BATCH_QUIET_SECONDS = 1.5
_BATCH_MAX_WAIT_SECONDS = 30.0
_BATCH_RESULTS_MAX = 200
#: 本引擎近期推送指纹保留时长/条数（batch_auto 归属残留行判据）
_OWNED_PUSH_TTL_SECONDS = 900.0
_OWNED_PUSH_MAX = 200


def normalize_push_mode(value: Any) -> str:
    """规范化 tq_trade.tdx_push_mode（非法/缺省 → batch_auto 默认档）。"""
    mode = str(value or "").strip().lower()
    return mode if mode in TDX_PUSH_MODES else TDX_PUSH_MODE_BATCH_AUTO

# 涨跌停价：**行情直给优先**（2026-12-01 用户口径）。
# 只读探测实测（TQ get_more_info_batch）：ZTPrice=涨停价、DTPrice=跌停价、
# HqDate=行情日期(YYYYMMDD)；get_pricevol 的 LastClose=交易所前收。
# get_zdt_data 只有涨跌停状态无价格，get_market_snapshot 本机 RPC 异常，均不采用。
_QUOTE_LIMIT_FIELDS = ("ZTPrice", "DTPrice", "HqDate")
#: 行情涨跌停价缓存秒数（盘前/开盘档一轮多单，同票不重复打 TQ）。
_QUOTE_LIMIT_TTL_SECONDS = 20.0
#: 兜底幅度配置键：config.tq_trade.price_limit_fallback_ratios
_FALLBACK_RATIO_KEY = "price_limit_fallback_ratios"
#: 兜底幅度配置缓存秒数（改配置后不重启也能在下一轮生效）。
_FALLBACK_RATIO_TTL_SECONDS = 60.0

# 连续竞价「有效申报价格范围」（价格笼子，2026-12-01）：09:25 之后限价申报的
# 买价不得高于基准价×(1+ratio)、卖价不得低于基准价×(1-ratio)；集合竞价无笼子。
# 基准价取「对手方一档」（买→卖一、卖→买一），无对手价用最新成交价。
# 比例按板块配置（config.tq_trade.price_cage_ratios），代码里不写死。
_CAGE_RATIO_KEY = "price_cage_ratios"
#: 笼子基准价行情缓存秒数（随盘变化，必须比涨跌停价缓存短）。
_CAGE_QUOTE_TTL_SECONDS = 5.0
#: 行情快照里基准价候选字段（TQ get_market_snapshot_batch 实测）：
#: Now=最新价、Buyp/Sellp=买/卖五档价格列表（一档为 [0]）。
_CAGE_SNAPSHOT_FIELDS = ("Now", "Buyp", "Sellp", "Open")

# 手册 query_stock_positions 字段：Code / Cbj(成本价) / TotalVol / CanUseVol
_POS_VOL_KEYS = ("TotalVol", "Amount", "Volume", "Cjsl")
_POS_AVAIL_KEYS = ("CanUseVol", "CanAmount", "CanUseVolume", "Available")
_POS_COST_KEYS = ("Cbj", "Cost", "CostPrice", "AvgPrice")
_POS_MV_KEYS = ("MarketValue", "Cszsz", "Gpszsz")

# 手册 query_stock_orders 字段：Wtbh / Code / BSFlag / Status / WtPrice / WtVol / CjVol
_ORD_ID_KEYS = ("Wtbh", "OrderId")
_ORD_PRICE_KEYS = ("WtPrice", "Price", "Wtjg")
_ORD_FILL_PRICE_KEYS = ("CjPrice", "Cjjg", "DealPrice")
_ORD_VOL_KEYS = ("WtVol", "Amount", "Volume", "Wtsl")
_ORD_FILLED_KEYS = ("CjVol", "DealAmount", "DealVolume", "Cjsl")

_ASSET_TOTAL_KEYS = ("Asset", "TotalAsset", "total_asset", "total_assets", "Zzc")
_ASSET_AVAIL_KEYS = ("Cash", "Available", "available", "Kyzj", "EnableBalance", "Kqzj", "Balance")
_ASSET_MV_KEYS = ("MarketValue", "market_value", "Cszsz", "Gpszsz")
_ASSET_BALANCE_KEYS = ("Balance", "balance", "Zye")
_ASSET_FREEZE_KEYS = ("TotalFreeze", "frozen", "Djzj")


def _num(row: dict, keys, default=None):
    """按候选字段名取数值：TQ 各版本字段名不统一，缺一套会静默变 0。"""
    for k in keys:
        if k in row:
            try:
                return float(row[k])
            except (TypeError, ValueError):
                continue
    return default


def _exchange_for(code: str) -> str:
    # 92xxxx 属北交所（新股段）须先判；11xxxx 沪市可转债（110/113/118）→SH——
    # 落入默认 SZ 分支会让持仓 exchange 与带后缀代码对不上，T+1 可用量校验
    # fail-open 成全量（当日买入即可卖出），下单也会发往错误市场。
    # 其余 6/5/9→SH、4/8→BJ、0/1/2/3→SZ。
    if code.startswith("92"):
        return "BJ"
    if code.startswith("11"):
        return "SH"
    if code.startswith(("6", "5", "9")):
        return "SH"
    if code.startswith(("4", "8")):
        return "BJ"
    return "SZ"


def normalize_symbol(code: str) -> str:
    """6 位代码 → 带后缀（000001.SZ）。已带后缀原样返回。"""
    text = str(code or "").strip()
    if "." in text:
        return text
    code6 = re.sub(r"\D", "", text)[:6]
    if len(code6) != 6:
        return text
    return "%s.%s" % (code6, _exchange_for(code6))


def _tqconst():
    """导入 tqcenter.tqconst（与 tq 同一 PYPlugins 目录）。

    优先用 config.tq_trade.client_path（交易客户端），否则回退 config.tdx_path。
    """
    global _CONST_MOD
    with _CONST_LOCK:
        if _CONST_MOD is None:
            from core.config import load_config
            cfg = load_config()
            tq_cfg = cfg.get("tq_trade") or {}
            base = (tq_cfg.get("client_path") if isinstance(tq_cfg, dict) else "") or _tdx_path()
            inject_tqcenter_path(base)
            try:
                from tqcenter import tqconst
            except ModuleNotFoundError as e:
                raise TDXConnectionError(
                    "无法加载 tqconst（通达信 PYPlugins 下未找到 tqcenter）。"
                    "请检查配置中的通达信路径：%s" % base
                ) from e
            _CONST_MOD = tqconst
        return _CONST_MOD


def _call(fn, *args, **kwargs):
    """调用 TQ 接口并吞掉其控制台输出。

    打包后是无控制台的 GUI 程序，``sys.stdout`` 可能为 None；TQ 内部 print 会抛
    AttributeError。统一重定向到 StringIO，同时保留本次调用的输出尾部，供下单失败
    时回显真实原因（P0-3 2026-11-24：真机 09:15 两笔 BUY 只回裸 ``-1``，SDK 的
    「未登录/句柄失效/参数被拒」全在 stdout 里被丢弃）。

    优先级 P0（实盘主链）：行情/下单/撤单/账户/成交全部经此，任何时段可拿通道，
    等待中的 P1/P2 在当前单次调用结束后让出（见 core.tq.gate）。
    """
    out = io.StringIO()
    # 每次调用前清空：保证 _last_output_tail() 只反映「本次」调用，不串上一单的输出。
    _LAST_CALL_OUTPUT["text"] = ""
    with get_tdx_lock(priority=P0):
        with contextlib.redirect_stdout(out):
            try:
                return fn(*args, **kwargs)
            finally:
                _LAST_CALL_OUTPUT["text"] = (out.getvalue() or "")[-800:]


#: 最近一次 _call 的 stdout 尾部（下单失败回显用；仅诊断，不参与业务判定）。
_LAST_CALL_OUTPUT: Dict[str, str] = {"text": ""}

#: ``-1``/None 回执里出现这些词 → 通道/登录/连接类故障（置离线，不做可重排）。
_TDX_OFFLINE_HINTS = (
    "未登录", "登录失败", "请登录", "重新登录", "登录已失效", "登录状态",
    "未连接", "连接失败", "连接中断", "断开", "断线", "通信失败", "通信异常",
    "句柄无效", "句柄失效", "账号无效", "账户不存在", "超时", "timeout",
    "socket", "disconnect", "not logged", "login",
    # 2026-11-26 事故：客户端重启后缓存句柄失效，柜面回「账户句柄不存在」
    # （ErrorId=9）——必须判成离线并重新 connect，否则重排只会反复撞同一句柄。
    "账户句柄不存在", "句柄不存在",
)

#: 句柄类故障（客户端重启/换账号 → 缓存 account_id 失效）：除置离线外还必须
#: 就地失效连接，让下次 heartbeat/_ensure 重新换取句柄（见 _invalidate_account）。
_TDX_HANDLE_HINTS = ("账户句柄", "句柄不存在", "句柄无效", "句柄失效")


def _last_output_tail() -> str:
    """最近一次 TQ 调用的 stdout 尾部（可能为空）。"""
    return str(_LAST_CALL_OUTPUT.get("text") or "").strip()


def _mask_account(account) -> str:
    """下单请求留痕用的账号脱敏（只保留后 4 位）。"""
    text = str(account or "")
    if not text:
        return ""
    return "***%s" % text[-4:] if len(text) > 4 else "***"


def _order_stock_trace(request: Dict[str, object], res=None, *,
                       called: bool = True, error: str = "",
                       at: Optional[datetime] = None) -> Dict[str, object]:
    """``order_stock`` 原始返回留痕（写进 ``last_pending_detail``）。

    只回答一个问题：这次是「已调用但柜台未受理」还是「根本没调用」。
    记录调用时刻、脱敏请求摘要、返回码 / ``Value`` / ``ErrorId`` / 错误文案；
    纯诊断字段，不参与任何业务判定，也不改变对外状态语义。
    """
    trace: Dict[str, object] = {
        "called": bool(called),
        "at": (at or now_shanghai()).isoformat(timespec="seconds"),
        "request": dict(request or {}),
    }
    if not called:
        trace.update({"return_code": None, "value": None, "message": None,
                      "error": str(error or "")[:300]})
        return trace
    if isinstance(res, dict):
        trace["return_code"] = res.get("ErrorId")
        trace["value"] = res.get("Value")
        trace["message"] = str(res.get("Error") or res.get("Msg") or "") or None
        trace["raw"] = repr(res)[:500]
    else:
        trace["return_code"] = res
        trace["value"] = None
        trace["message"] = None
        if not isinstance(res, (int, float, str, bool, type(None))):
            trace["raw"] = repr(res)[:500]
    if error:
        trace["error"] = str(error)[:300]
    return trace


def raw_to_bars(raw: dict, period: str) -> Dict[str, list]:
    """TQ ``get_history_raw`` 原始数据 → ``{code: [bar, ...]}``（模块级复用）。

    ``query_quote``（单股）、``query_quotes_batch``（批量）与实盘原生分钟
    数据源（``core.engine.live.native_minute``）共用，保证取数/字段口径
    与主通道逐字一致。无该周期 Close/空 → ``{}``；单字段缺帧按 0.0；
    stime 非 14 位丢弃。
    """
    out: Dict[str, list] = {}
    block = raw.get(period) or {}
    close = block.get("Close")
    if close is None or getattr(close, "empty", True):
        return out

    def _value(field: str, code: str, ts) -> float:
        frame = block.get(field)
        if frame is None:
            return 0.0
        try:
            v = float(frame.at[ts, code])
        except Exception:
            return 0.0
        # 批量失败走 _fetch_per_stock 逐只拉取 + pd.concat(axis=1) 时，
        # 各股票日期区间不同会产生 NaN 行；NaN 会毒化下游指标与价格。
        return 0.0 if v != v else v

    for col in getattr(close, "columns", []):
        code = str(col)
        bars = []
        for ts in close.index:
            try:
                stime = ts.strftime("%Y%m%d%H%M%S")
            except Exception:
                digits = re.sub(r"\D", "", str(ts))
                stime = digits[:14] if len(digits) >= 14 else ""
            if len(stime) != 14:
                continue
            cl = _value("Close", code, ts)
            # 收盘价缺失/NaN/≤0 的 bar 无意义（停牌或拼接产物），丢弃
            # 以免污染信号与实时估值。
            if cl <= 0:
                continue
            bars.append({
                "stime": stime,
                "open": _value("Open", code, ts),
                "high": _value("High", code, ts),
                "low": _value("Low", code, ts),
                "close": cl,
                "volume": _value("Volume", code, ts),
                "amount": _value("Amount", code, ts),
            })
        out[code] = bars
    return out


class TdxTqDispatcher(OrderDispatcher):
    """通达信 TQ 官方接口下单通道（同进程直连通达信客户端）。"""

    channel = "tdx_tq"
    #: 通达信委托表无备注列，Core 不能按 remark 认领，只能走 legacy 模糊匹配。
    supports_remark = False
    #: 支持批量行情（query_quotes_batch）：BarPoller 一轮一次批量拉取替代逐只。
    supports_batch_quote = True

    def __init__(self, account: str = "", account_type: str = "stock",
                 price_mode: str = "my", client_path: str = "",
                 auto_confirm_dialog: bool = True, confirm_timeout: float = 12.0,
                 confirmer=None, on_claim_anomaly=None,
                 manual_send: bool = False,
                 push_mode: str = TDX_PUSH_MODE_SERIAL,
                 batch_quiet: float = _BATCH_QUIET_SECONDS,
                 batch_max_wait: float = _BATCH_MAX_WAIT_SECONDS,
                 batch_auto_flush: bool = True,
                 **_kwargs):
        self._account = str(account or "")
        self._account_type = str(account_type or "stock")
        self._price_mode = str(price_mode or "my")
        self._client_path = str(client_path or "")
        # 2026-12-15：通达信报单推送三档（serial 保留 / batch_row / batch_auto 默认）。
        # 默认 serial 保持构造侧兼容（单测/其它调用方不传时行为不变）；平台实盘
        # 会话由 live_service 按 config.tq_trade.tdx_push_mode（缺省 batch_auto）传入。
        self.push_mode = normalize_push_mode(push_mode)
        self._batch_quiet = max(0.0, float(batch_quiet))
        self._batch_max_wait = max(self._batch_quiet, float(batch_max_wait))
        self._batch_auto_flush = bool(batch_auto_flush)
        self._batch_cond = threading.Condition(threading.Lock())
        self._batch_pending: List[Dict[str, Any]] = []
        self._batch_baseline: Optional[Sequence[tuple]] = None
        #: 批基线时的队列状态（empty/residual/unknown）：batch_auto『全部发送』闸门
        self._batch_baseline_state: str = "unknown"
        self._batch_first_ts = 0.0
        self._batch_last_ts = 0.0
        self._batch_flushing = False
        self._batch_thread: Optional[threading.Thread] = None
        self._batch_closed = False
        self._batch_results: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        #: 本引擎近期推送行指纹 → 推送 epoch 秒（batch_auto 归属残留行判据）
        self._owned_push_history: "OrderedDict[tuple, float]" = OrderedDict()
        #: 本次 place_order 是否以「批量待确认」返回（引擎据此识别提交态）
        self.last_batch_order_key: Optional[str] = None
        # 「弹窗填单 + 人点发送」（缠论实盘，2026-12-01）：order_stock 把代码/价格/
        # 数量推到客户端「交易信号」窗口后**不自动点『发送』**，只把待发送状态与
        # 口径写回调用方；是否自动点发送由 auto_confirm_dialog 决定（默认关）。
        # 默认 False = 平台主链原行为（受理即自动确认），不受缠论开关影响。
        self._manual_send = bool(manual_send)
        #: 本次 place_order 的提交状态：submitted / pending_send / popup_unavailable
        self.last_submit_state: str = ""
        #: 待发送明细（代码/方向/数量/价格/推送时刻/窗口/原因），供命令单留痕与重试
        self.last_pending_detail: Dict[str, object] = {}
        # 「下单确认」自动确认（无人值守）：实盘账户 order_stock 恒返回 Value=1
        # 「已发送信号至客户端，待用户确认！」，信号落在客户端「交易信号」窗口，
        # 每行需点「发送」才真正报柜台。
        self._auto_confirm_dialog = bool(auto_confirm_dialog)
        # 2026-12-01 测试护栏：跑 pytest 或显式 TDX_DRY_RUN=1 时，**禁止**驱动真实
        # 通达信 UI。事故：本机跑 test_tdx_tq_dispatcher 时确认器真的去「交易信号」
        # 窗口找行点『发送』，在真实客户端留下 000001/600000 待发送行与
        # logs/tdx_confirm 快照（单测只 mock 了 get_tq，没隔离 Windows 确认层）。
        self._dry_run_reason = self._detect_dry_run_reason()
        # 只有「会用内置 Windows 确认器」时才需要强制关闭；显式注入了确认器桩
        # （测试替身）时不动参数——桩不会碰真实客户端。
        if (self._dry_run_reason and self._auto_confirm_dialog
                and confirmer is None):
            self._auto_confirm_dialog = False
            logger.warning(
                "TDX 自动确认已强制关闭（%s）：dry-run 下不驱动真实客户端 UI；"
                "如需真机确认请显式传 auto_confirm_dialog=True 且不要设 TDX_DRY_RUN",
                self._dry_run_reason)
        #: 单笔下单「定位待发送行 + 点击 + 等委托表」的总时限（秒）
        self._confirm_timeout = float(confirm_timeout)
        #: 可注入的确认器（测试用）；None 时首次需要才构造
        self._confirmer = confirmer
        self._account_id = -1
        self._connected = False
        self._last_error = ""
        #: 已同步的 TQ 连接代数（core/tq/utils.link_generation）：每次 tqcenter
        #: 重新 initialize（客户端重启/链路守护重连）都会 +1，说明柜面账户句柄
        #: 已换代（ErrorId=9「账户句柄不存在」的根因），必须重取 account_id。
        self._link_generation = -1
        #: order_ref -> (YYYYMMDD, HHMMSS)：本进程下单时记录的柜台插入时间。
        #: 通达信委托表无时间列，仅靠它让 Core 的 legacy 模糊匹配时间窗成立。
        self._submit_times: Dict[str, tuple] = {}
        #: A-5（C-3）认领加固：已认领 refs（本进程单，防重复认领同一委托）与
        #: 已知 refs（委托表见过的全部 ref，进程内防重放——connect() 重连不清空）。
        self._claimed_refs: set = set()
        self._known_refs: set = set()
        #: I-2（终审）：get_orders 对「纯陌生 ref」补记的当前时间属 fabricated——
        #: 补记时间不是柜台真实插入时间（通达信委托表无时间列），时间窗校验对它
        #: 无意义。状态机 legacy 匹配一律不绑 fabricated 候选；_resolve_order_id
        #: 兜底段把 fabricated 沉底（仅无真实候选时使用）——防同形态遗留单/手工单
        #: 在首次回查被新单误绑（真钱风险）。A-4 recover 的补记（DB 已绑 ref，
        #: 属真实恢复）不算 fabricated（recover 直写 _submit_times，不经本集合）。
        self._fabricated_refs: set = set()
        #: 柜台已受理（ErrorId=0）但回查窗口内委托表未见该单 → 记本单确定性 order_id，
        #: place_order 返回 None。引擎据此把订单**保持 submitted**（不判拒单），
        #: 由后续 /deals 轮询认领或 180s 超时收口——避免真实在途单脱离跟踪。
        self.last_unconfirmed_order_id: Optional[str] = None
        #: 与 last_unconfirmed_order_id 配套的可读原因（2026-11-18）：引擎把它写进
        #: live_orders.error_message，工作台直接看到「已点击但行仍待发送」等真实
        #: 原因，而不是通用文案。非本通道语义时为空串。
        self._last_unconfirmed_message: str = ""
        #: 认领异常回调（引擎注入 → 转 risk 事件）：PRICE_MY 下同码同向同量候选
        #: 的 WtPrice 与审批价不符时调用，让「静默等 180s expire」在工作台可见。
        self.on_claim_anomaly = on_claim_anomaly
        #: 证券名称缓存 symbol -> (YYYY-MM-DD, name)：ST 判定用（名称按日失效，
        #: 摘帽/戴帽次日重取）。取不到记 None，避免每单重复打 TQ。
        self._name_cache: Dict[str, tuple] = {}
        #: 行情直给涨跌停价缓存 symbol -> (ts, (up, down, hq_date, last_close)|None)
        self._quote_limits_cache: Dict[str, tuple] = {}
        #: 兜底幅度表缓存 (ts, {board/st_board: Decimal})
        self._fallback_ratios_cache: tuple = (0.0, {})
        #: 价格笼子幅度表缓存 (ts, {board: Decimal})
        self._cage_ratios_cache: tuple = (0.0, {})
        #: 笼子基准价行情缓存 symbol -> (ts, {now,bid1,ask1,open}|None)
        self._cage_quote_cache: Dict[str, tuple] = {}
        #: B8（2026-11-10）：成交方向兜底用——上一次 query_deals 时的持仓数量快照
        #: （6 位代码 → 数量）。委托表/成交行查不到方向时，用「本次 - 上次」的
        #: 持仓增量推断方向（增=买、减=卖，低置信，仅兜底并打 WARNING）。
        self._last_pos_snapshot: Dict[str, int] = {}
        self._pos_snapshot_lock = threading.Lock()

    # ---- 连接 ----

    @staticmethod
    def _detect_dry_run_reason() -> str:
        """返回强制 dry-run 的原因（空串=按参数正常执行）。

        - ``TDX_DRY_RUN=1``：显式演练开关（运维/联调），优先；
        - ``PYTEST_CURRENT_TEST``：pytest 用例正在执行——单测绝不能驱动真实客户端
          UI（2026-12-01 事故：单测在真实「交易信号」窗口点『发送』）。
        """
        if str(os.environ.get("TDX_DRY_RUN", "")).strip() in ("1", "true", "yes"):
            return "TDX_DRY_RUN=1"
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return "pytest"
        return ""

    @staticmethod
    def entry_tag() -> str:
        """本次确认调用来源：test / manual / engine（写入 tdx_confirm/meta.txt）。"""
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return "test"
        tag = str(os.environ.get("TDX_ENTRY", "")).strip().lower()
        if tag in ("manual", "engine", "test"):
            return tag
        return "engine"

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def last_unconfirmed_message(self) -> str:
        """最近一次「已受理未认领」的具体原因（引擎写进 live_orders.error_message）。"""
        return self._last_unconfirmed_message

    @staticmethod
    def order_id(order: OrderEvent) -> str:
        """确定性订单 ID（与 QMT 桥同一算法），仅用于 Core 侧幂等标识。

        通达信委托无法写 remark，本值不会出现在柜台上，也不参与认领。
        """
        key = "%s|%s|%s|%s|%s|%s|%s|%s" % (
            order.strategy_id, order.portfolio_id, order.stock_code,
            order.trade_type.value, order.signal_type.value, order.signal_name,
            order.quantity, order.price,
        )
        if order.bar_time is not None:
            key += "|%s" % order.bar_time.isoformat()
        return hashlib.md5(key.encode("utf-8")).hexdigest()

    def _tq(self):
        if self._client_path:
            inject_tqcenter_path(self._client_path)
        return get_tq()

    def connect(self) -> bool:
        self._last_error = ""
        try:
            tq = self._tq()
            out = io.StringIO()
            with get_tdx_lock(priority=P0):
                with contextlib.redirect_stdout(out):
                    aid = tq.stock_account(account=self._account,
                                           account_type=self._account_type)
            try:
                aid = int(aid)
            except (TypeError, ValueError):
                aid = -1
            self._account_id = aid
            self._connected = aid >= 0
            if not self._connected:
                tail = out.getvalue().strip().splitlines()
                self._last_error = tail[-1] if tail else "获取交易账户句柄失败"
            return self._connected
        except TDXConnectionError as e:
            self._connected = False
            self._last_error = str(e)
            return False
        except Exception as e:  # 通达信未启动/未登录，多为 TQ 内部异常
            self._connected = False
            self._last_error = "连接通达信失败，请确认客户端已启动并登录资金账号：%s" % e
            return False

    def heartbeat(self) -> bool:
        if not self._connected or self._account_id < 0:
            return self.connect()
        try:
            self._query("query_stock_asset", {})
        except TDXConnectionError:
            self._connected = False
            return False
        if self._last_error:
            self._connected = False
            return False
        return True

    def close(self) -> None:
        """停止时退订对账：把当前 TQ 行情订阅整表退订。

        前提：平台全局同时只允许 1 个运行中的 live session（B6），当前通达信上的
        行情订阅必属本会话，整表退订不会误伤其它会话。TQ 连接归 tqcenter 单例
        持有（行情模块共用），此处仍不关闭连接，只退订行情。best-effort：
        查订阅/退订失败仅记日志，不影响停止流程。
        """
        self._connected = False
        # 批量确认 flush 线程退出（daemon，进程结束自动回收；显式 close 时唤醒）
        try:
            with self._batch_cond:
                self._batch_closed = True
                self._batch_cond.notify_all()
        except Exception:  # noqa: BLE001
            pass
        try:
            subscribed = _call(get_tq().get_subscribe_hq_stock_list) or []
            subscribed = [str(s).strip() for s in subscribed if str(s).strip()]
            if subscribed:
                from core.tq.data import TQData
                TQData().unsubscribe_bars(subscribed)
                logger.info("已退订 %d 只行情订阅（session 停止退订对账）", len(subscribed))
        except Exception as e:
            logger.debug("退订对账失败（忽略）：%s", e)

    def _ensure(self) -> None:
        self._sync_link_generation()
        if not (self._connected and self._account_id >= 0):
            if not self.connect():
                raise BridgeUnavailableError(
                    "通达信交易未就绪：%s" % (self._last_error or "请启动客户端并登录资金账号")
                )

    def _sync_link_generation(self) -> None:
        """TQ 连接换代 → 就地失效缓存的账户句柄（下一个入口自动重取）。

        2026-12-14：客户端重启 / 断网重连后，tqcenter 会重新 initialize，旧
        account_id 在柜面已失效（回「账户句柄不存在」）。链路守护每轮重连成功
        都会递增 generation，这里据此判断「句柄该换了」，不再等某次查询撞错。
        """
        generation = link_generation()
        if generation == self._link_generation:
            return
        if self._link_generation >= 0 and (self._connected or self._account_id >= 0):
            self._invalidate_account(
                "通达信链路已重连（generation %d → %d），账户句柄需重取"
                % (self._link_generation, generation))
        self._link_generation = generation

    def _ensure_link_ready(self) -> None:
        """下单前轻量就绪校验：离线时给明确文案，而不是让柜台回裸 ``-1``。

        只做一次探活（校验返回值）+ 一次重连尝试；成功即返回，后续 ``_ensure``
        仍会走正常的账户句柄换取。
        """
        try:
            ensure_tdx_ready(getter=self._tq)
        except TDXConnectionError as e:
            self._invalidate_account(str(e))
            raise BridgeUnavailableError("通达信交易未就绪：%s" % e) from e

    def _invalidate_account(self, reason: str) -> None:
        """账户句柄失效：就地置连接未就绪，下次 heartbeat/_ensure 重新 connect。

        2026-11-26 事故复盘：会话 08:20 自启、通达信客户端 08:53 才启动，旧句柄在
        客户端重启后失效；09:15 下单回「账户句柄不存在」若只当「可重排拒单」，
        心跳的资产查询仍可能成功 → 不会重连，09:31 再次撞同一句柄。因此句柄类
        故障必须显式失效 ``_connected/_account_id``，让重连真正发生。
        """
        self._connected = False
        self._account_id = -1
        self._last_error = reason
        logger.warning(
            "tdx 账户句柄失效，连接置未就绪，等待重新 connect：%s", reason)

    def _query(self, name: str, default):
        try:
            raw = _call(getattr(self._tq(), name), self._account_id)
        except TDXConnectionError:
            raise
        except Exception as e:
            self._last_error = "%s 查询失败：%s" % (name, e)
            logger.warning("tdx %s failed: %s", name, e)
            return default
        # TQ 查询失败时返回 {"ErrorId": "xx", "Error": "..."}，而非抛异常；
        # 不识别会把「账户未登录」当成「零持仓/零资金」，必须显式报错。
        if isinstance(raw, dict) and str(raw.get("ErrorId", "0")) not in ("", "0"):
            self._last_error = "%s 查询失败：%s" % (
                name, raw.get("Error") or raw.get("Msg") or raw)
            logger.warning("tdx %s error: %s", name, raw)
            return default
        self._last_error = ""
        return default if raw is None else raw

    # ---- 资产 / 持仓 / 委托 ----

    def get_asset(self) -> dict:
        self._ensure()
        raw = self._query("query_stock_asset", {})
        if not isinstance(raw, dict):
            return {}
        out = dict(raw)
        total = _num(raw, _ASSET_TOTAL_KEYS)
        avail = _num(raw, _ASSET_AVAIL_KEYS)
        mkt = _num(raw, _ASSET_MV_KEYS)
        bal = _num(raw, _ASSET_BALANCE_KEYS)
        frozen = _num(raw, _ASSET_FREEZE_KEYS)
        if total is not None:
            out["total_asset"] = total
        if avail is not None:
            out["available"] = avail
        if mkt is not None:
            out["market_value"] = mkt
        elif total is not None and avail is not None:
            out["market_value"] = round(total - avail, 2)
        if bal is not None:
            out["balance"] = bal
        if frozen is not None:
            out["frozen"] = frozen
        return out

    def get_positions(self) -> list:
        self._ensure()
        rows = self._query("query_stock_positions", [])
        if self._last_error:
            # 查询失败（未登录/ErrorId）不能返回空列表：账户快照与对账导入会把
            # 空表当成「真实零持仓」，既写坏快照又制造假对账差异。抛给调用方
            # 跳过本轮（引擎已按 BridgeUnavailableError 处理）。
            raise BridgeUnavailableError(
                "通达信持仓查询失败：%s" % self._last_error)
        out = []
        for r in rows if isinstance(rows, list) else []:
            vol = _num(r, _POS_VOL_KEYS, 0) or 0
            avail = _num(r, _POS_AVAIL_KEYS)
            out.append({
                "symbol": str(r.get("Code") or r.get("StockCode") or ""),
                "volume": int(vol),
                # 有「可用」列时严格采用（0 表示 T+1 锁定，不能回退成持仓量）
                "available": int(avail if avail is not None else vol),
                "cost": float(_num(r, _POS_COST_KEYS, 0) or 0),
                "market_value": float(_num(r, _POS_MV_KEYS, 0) or 0),
            })
        return out

    def get_orders(self) -> list:
        self._ensure()
        rows = self._query("query_stock_orders", [])
        out = []
        for r in rows if isinstance(rows, list) else []:
            raw_flag = r.get("BSFlag", r.get("Type", r.get("BsFlag")))
            try:
                flag = int(raw_flag or 0)
            except (TypeError, ValueError):
                flag = 0
            if raw_flag is None or flag not in (0, 1, -1):
                # 方向字段缺失/未知时静默按「买」会让卖出委托在认领与
                # 对账阶段永远匹配不上（方向不符），必须留下可见告警。
                logger.warning(
                    "委托 %s 方向字段缺失或未知（BSFlag=%r），按买入处理",
                    r.get("Wtbh") or r.get("OrderId"), raw_flag)
            if flag == -1:
                continue  # 撤单流水，不是委托
            raw_status = r.get("Status", r.get("WtStatus"))
            try:
                status = int(raw_status or 0)
            except (TypeError, ValueError):
                status = 0
            if status not in _STATUS_MAP:
                # 未知 WTSTATUS 静默映射为「未成交」会让已成交/已撤单一直
                # 挂成在途单，直到超时收割才消失；留痕便于排查 SDK 版本差异。
                logger.warning(
                    "委托 %s 未知 WTSTATUS=%r，按「未成交」处理",
                    r.get("Wtbh") or r.get("OrderId"), raw_status)
            out.append({
                "order_id": str(r.get("Wtbh") or r.get("OrderId") or ""),
                "symbol": str(r.get("Code") or r.get("StockCode") or ""),
                "direction": "buy" if flag == 0 else "sell",
                # B8：方向是否来自柜台真实字段（BSFlag/Type/BsFlag 且取值 0/1）。
                # query_deals 只在该值为真时直接透出 side，避免「字段缺失→按买处理」
                # 的兜底把成交方向猜成买入（卖单记成加仓是血亏路径）。
                "direction_known": raw_flag is not None and flag in (0, 1),
                # 合同编号（各 TQ 版本字段名不一，缺失为空串）：成交行缺方向时
                # 用它回查同一委托（分笔成交共用同一合同编号）。
                "contract_id": str(
                    r.get("Htbh") or r.get("ContractNo") or r.get("ContractID")
                    or r.get("ContractId") or r.get("Cjbh") or r.get("MatchNo")
                    or "").strip(),
                "price": float(_num(r, _ORD_PRICE_KEYS, 0) or 0),
                "fill_price": float(_num(r, _ORD_FILL_PRICE_KEYS, 0) or 0),
                "volume": int(_num(r, _ORD_VOL_KEYS, 0) or 0),
                "filled_volume": int(_num(r, _ORD_FILLED_KEYS, 0) or 0),
                "status": _STATUS_MAP.get(status, 50),
            })
        # A-5（C-3）：本轮见过的 refs 并入 _known_refs（供 _resolve_order_id「新增 ref
        # 优先」做 pre 快照）；缺 _submit_times 的 ref 用当前上海时间补记——重启单/手工单
        # 兜底认领后，状态机 legacy 匹配的时间窗（_ORDER_INSERT_TOLERANCE）才可用。
        # I-2（终审）：纯陌生 ref 的补记时间属 fabricated（非柜台真实插入时间），
        # 记入 _fabricated_refs 供匹配降级；_submit_times 里已有的 ref（本进程下单
        # place_order / A-4 recover 补记）是真实/可信时间，不算 fabricated。
        now = now_shanghai()
        date_s = now.strftime("%Y%m%d")
        time_s = now.strftime("%H%M%S")
        for o in out:
            ref = o.get("order_id")
            if not ref:
                continue
            self._known_refs.add(ref)
            if ref not in self._submit_times:
                self._submit_times[ref] = (date_s, time_s)
                self._fabricated_refs.add(ref)
        return out

    # ---- OrderDispatcher 契约 ----

    def query_positions(self) -> list:
        out = []
        for r in self.get_positions():
            code6 = re.sub(r"\D", "", str(r.get("symbol") or ""))[:6]
            if len(code6) != 6:
                continue
            out.append({
                "instrument": code6,
                "exchange": _exchange_for(code6),
                "volume": int(r.get("volume") or 0),
                "available": int(r.get("available") or 0),
                "cost": float(r.get("cost") or 0),
                "price": 0.0,
                "name": "",
            })
        return out

    def query_account(self) -> list:
        return [self.get_asset()]

    def query_orders(self, order_id: Optional[str] = None) -> list:
        """委托表 → Core /orders 形状（source=BRIDGE，remark 恒空）。

        I-2（终审）：每行带 ``insert_fabricated``——该 ref 的插入时间是否为 get_orders
        对陌生 ref 补记的当前时间（非柜台真实值）。状态机 legacy 匹配据此拒绝
        fabricated 候选，防同形态遗留单/手工单被新单误绑。
        """
        out = []
        orders = self.get_orders()
        if self._last_error:
            # 读失败时不能返回 []：状态机把「表里查不到该 ref」判为已撤单，
            # 会把真实在途单收敛成 canceled。
            raise BridgeUnavailableError(
                "通达信委托查询失败：%s" % self._last_error)
        for o in orders:
            ref = str(o.get("order_id") or "").strip()
            code = re.sub(r"\D", "", str(o.get("symbol") or ""))[:6]
            if not ref or len(code) != 6:
                continue
            insert_date, insert_time = self._submit_times.get(ref, ("", ""))
            out.append({
                "source": "BRIDGE",
                "remark": "",
                "order_ref": ref,
                "instrument": code,
                "exchange": _exchange_for(code),
                "direction": 49 if o.get("direction") == "sell" else 48,
                "volume": int(o.get("volume") or 0),
                "traded_volume": int(o.get("filled_volume") or 0),
                "filled_volume": int(o.get("filled_volume") or 0),
                "price": float(o.get("price") or 0),
                "insert_date": insert_date,
                "insert_time": insert_time,
                "insert_fabricated": ref in self._fabricated_refs,
                "status": int(o.get("status") or 50),
            })
        return out

    def _position_delta_map(self) -> Dict[str, int]:
        """持仓数量增量（本次 - 上次 query_deals 快照）：正=买、负=卖（低置信兜底）。

        只用于「委托表/成交行都查不到方向」的成交（B8）。读失败返回空 dict 且
        **不覆盖**上次快照——把一次查询故障当成「持仓清零」会制造巨额假增量。
        首次调用（无基线）返回空 dict，绝不凭空推断。
        """
        try:
            # 保存并还原 _last_error：这里是兜底推断，不能把委托查询的健康状态
            # 改写成持仓查询的瞬时错误（会污染会话健康展示）。
            prev_err = self._last_error
            try:
                rows = self.get_positions()
            finally:
                self._last_error = prev_err
        except Exception:  # noqa: BLE001
            return {}
        cur: Dict[str, int] = {}
        for r in rows or []:
            code = re.sub(r"\D", "", str(r.get("symbol") or ""))[:6]
            if len(code) != 6:
                continue
            try:
                cur[code] = int(r.get("volume") or 0)
            except (TypeError, ValueError, OverflowError):
                continue
        with self._pos_snapshot_lock:
            prev = self._last_pos_snapshot
            self._last_pos_snapshot = cur
        if not prev:
            return {}
        out: Dict[str, int] = {}
        for code, vol in cur.items():
            before = prev.get(code, 0)
            if vol != before:
                out[code] = vol - before
        return out

    def query_deals(self, order_id: Optional[str] = None) -> list:
        """由委托表「CjVol(成交量) + 成交价」合成成交回报（当日累计值）。

        Core 的 backfill_order 按 order_ref 聚合、用累计量覆盖 filled_quantity，
        因此直接返回累计成交行即可；佣金/印花税不在委托表暴露，按 0 记。

        方向判定（B8 2026-11-10，优先级从高到低）：
        1) 本委托行自带 BSFlag/Type/BsFlag（``direction_known``）→ 直接透出
           ``side``（order_machine._deal_trade_type 优先读 side）；
        2) 委托行缺方向字段时，用委托号/合同编号在**同一次** get_orders 结果里
           回查（分笔成交共用同一委托号，可归回同一委托），命中即用其方向；
        3) 仍无方向 → 用「本次 vs 上次」持仓增量推断（增=买、减=卖），打 WARNING
           标明低置信，行内 ``side_source=position_delta``；
        4) 两条都判不出（当日买卖对冲/数量不变等）→ 不输出 side，交由
           order_machine 记 external_deal_unknown_direction（绝不猜方向）。
        """
        out = []
        orders = self.get_orders()
        if self._last_error:
            # 读失败 ≠ 无成交：抛出让调用方跳过本轮，避免误判为「已全部无成交」。
            raise BridgeUnavailableError(
                "通达信委托查询失败：%s" % self._last_error)
        by_ref: Dict[str, dict] = {}
        by_contract: Dict[str, dict] = {}
        for o in orders:
            ref0 = str(o.get("order_id") or "").strip()
            if ref0:
                by_ref[ref0] = o
            cid0 = str(o.get("contract_id") or "").strip()
            if cid0:
                by_contract[cid0] = o
        # 持仓增量在循环前取一次（快照随每次轮询推进，增量窗口≈一个轮询周期）
        delta = self._position_delta_map()
        pending: list = []
        for o in orders:
            ref = str(o.get("order_id") or "").strip()
            filled = int(o.get("filled_volume") or 0)
            code = re.sub(r"\D", "", str(o.get("symbol") or ""))[:6]
            if not ref or filled <= 0 or len(code) != 6:
                continue
            fill_px = float(o.get("fill_price") or 0)
            price = fill_px or float(o.get("price") or 0)
            if price <= 0:
                continue
            price_source = "fill" if fill_px > 0 else "order_price_fallback"
            if price_source == "order_price_fallback":
                warned = getattr(self, "_deal_price_fallback_warned", None)
                if warned is None:
                    warned = set()
                    self._deal_price_fallback_warned = warned
                if ref not in warned:
                    warned.add(ref)
                    logger.warning(
                        "通达信成交回报缺少 fill_price，order_ref=%s 用委托价 "
                        "%s 顶替成交价（已标注 price_source）", ref, price)
            trade_date, trade_time = self._submit_times.get(
                ref, (now_shanghai().strftime("%Y%m%d"), now_shanghai().strftime("%H%M%S")))
            row = {
                "order_ref": ref,
                "remark": "",
                "instrument": code,
                "exchange": _exchange_for(code),
                "direction": 49 if o.get("direction") == "sell" else 48,
                "volume": filled,
                "price": price,
                "amount": price * filled,
                "commission": 0,
                "stamp_duty": 0,
                "trade_date": trade_date,
                "trade_time": trade_time,
                "price_source": price_source,
            }
            # ① 本行自带方向字段
            if o.get("direction_known"):
                row["side"] = o.get("direction")
                row["side_source"] = "order_lookup"
                out.append(row)
                continue
            # ② 委托号/合同编号回查同一批委托列表（分笔共用同一编号）
            other = None
            cid = str(o.get("contract_id") or "").strip()
            if cid:
                other = by_contract.get(cid)
            if other is None:
                other = by_ref.get(ref)
            if other is not None and other is not o and other.get("direction_known"):
                row["side"] = other.get("direction")
                row["side_source"] = "order_lookup"
                out.append(row)
                continue
            # ③ 降级：持仓增量（待整批收集后再判，避免同代码多笔歧义）
            pending.append(row)
            out.append(row)
        if pending:
            counts: Dict[str, int] = {}
            for r in pending:
                counts[r["instrument"]] = counts.get(r["instrument"], 0) + 1
            for r in pending:
                code = r["instrument"]
                if counts.get(code, 0) != 1:
                    # 同代码多笔都无法判向 → 增量归属有歧义，保持未知
                    continue
                d = delta.get(code)
                if not d:
                    continue
                r["side"] = "buy" if d > 0 else "sell"
                r["side_source"] = "position_delta"
                logger.warning(
                    "deal direction inferred from position delta (low confidence): "
                    "%s ref=%s qty=%d delta=%+d — 成交量 %d，按持仓增量判为 %s",
                    code, r["order_ref"], r["volume"], d, r["volume"], r["side"])
        return out

    def query_calendar(self) -> list:
        """交易日历：优先 TQ get_trading_dates（权威口径，约近 600 个交易日），

        空/异常回退 000001.SH 日线反推（1.3.1 前的既有路径，原样保留），
        再失败返回 [] 走 fail-open。元素保持 'YYYYMMDD' 字符串
        （TradingCalendar provider 契约）；alert/ths 均委托本方法。
        """
        try:
            from core.tq.data import TQData
            today = now_shanghai()
            start = (today - timedelta(days=900)).strftime("%Y%m%d")
            end = (today + timedelta(days=1)).strftime("%Y%m%d")
            dates = TQData().get_trading_dates(market="SH", start=start, end=end)
            out = []
            for d in dates or []:
                digits = re.sub(r"\D", "", str(d))
                if len(digits) >= 8:
                    out.append(digits[:8])
            if out:
                return out
        except Exception:
            pass
        # 回退：上证指数日线反推（原口径）
        try:
            from core.tq.data import TQData
            raw = TQData().get_history_raw(["000001.SH"], ["1d"], count=600)
        except Exception as e:
            self._last_error = "calendar unavailable: %s" % e
            return []
        close = (raw.get("1d") or {}).get("Close")
        if close is None or getattr(close, "empty", True):
            return []
        out = []
        for ts in close.index:
            digits = re.sub(r"\D", "", str(ts))
            if len(digits) >= 8:
                out.append(digits[:8])
        return out

    def _raw_to_bars(self, raw: dict, period: str) -> Dict[str, list]:
        """兼容既有调用点：转调模块级 ``raw_to_bars``（实盘原生源共用）。"""
        return raw_to_bars(raw, period)

    def query_quote(self, code: str, period: str = "1m", count: int = 10) -> list:
        """行情复用 Core 同进程内嵌的 TQ 模块（与回测取数口径一致）。

        复权口径（2026-11-22 口径切换）：显式取**不复权**（真实成交价），写死防止
        SDK 默认值变更后静默漂移。信号链路与执行报价同口径：
        - 当日/实时 bar 本就不复权，下单价、涨跌停夹取、风控阈值不受影响；
        - 历史段与回测 ``dividend_mode=exact``（不复权 + 公司行为入账）逐值一致，
          不再出现「实盘前复权、回测不复权」的口径分裂。
        前复权仅用于展示/对照，绝不进入信号或记账链路。
        """
        tq_code = normalize_symbol(code)
        code6 = re.sub(r"\D", "", str(code or ""))[:6]
        if len(code6) != 6:
            return []
        try:
            from core.tq.data import TQData
            raw = TQData().get_history_raw(
                [tq_code], [period], dividend_type="none",
                count=max(int(count or 10), 2))
        except Exception as e:
            self._last_error = "quote unavailable: %s" % e
            return []
        return self._raw_to_bars(raw, period).get(tq_code, [])

    def query_quotes_batch(
        self, codes, period: str = "1m", count: int = 10,
    ) -> Dict[str, list]:
        """批量行情：一次 get_history_raw 取多只，{原始入参 code: [bar, ...]}。

        仅本通道提供（supports_batch_quote=True），BarPoller 据此一轮一次
        SDK 调用替代逐只拉取，后续判定逻辑与逐只路径完全一致。
        无效代码剔除（结果键保留原始入参）；异常返回 {} 并记 last_error
        （BarPoller 据此回退逐只路径）。
        """
        try:
            pairs = []
            seen = set()
            for code in codes or []:
                code6 = re.sub(r"\D", "", str(code or ""))[:6]
                if len(code6) != 6:
                    continue
                tq_code = normalize_symbol(code)
                if tq_code in seen:
                    continue
                seen.add(tq_code)
                pairs.append((str(code), tq_code))
            if not pairs:
                return {}
            from core.tq.data import TQData
            raw = TQData().get_history_raw(
                [tq for _, tq in pairs], [period], dividend_type="none",
                count=max(int(count or 10), 2))
            converted = self._raw_to_bars(raw, period)
            return {orig: converted.get(tq, []) for orig, tq in pairs}
        except Exception as e:
            self._last_error = "batch quote unavailable: %s" % e
            return {}

    # ---- 下单 ----

    def _price_type(self, price: float):
        const = _tqconst()
        if price is None or price <= 0:
            return getattr(const, "PRICE_SJ", 1)
        name = PRICE_MODE_MAP.get(self._price_mode, "PRICE_MY")
        return getattr(const, name, getattr(const, "PRICE_MY", 0))

    def _resolve_order_id(self, symbol: str, direction: str, price: float,
                          volume: int, attempts: int = 4) -> str:
        """下单后回查委托列表取真实委托号（Wtbh）。

        ``order_stock`` 返回值只是受理标志，不是委托编号；只有出现在
        ``query_stock_orders`` 里才算真正报单。半自动确认模式下会一直查不到。

        A-5（C-3）认领加固：
        - **去重**：候选 ref 已被本进程其它单认领（``_claimed_refs``）→ 跳过，
          杜绝同形状多单重复绑同一委托（重复回填 → 虚拟持仓虚高）；
        - **新增 ref 优先**：每轮回查前快照 ``_known_refs``，只认「本轮新出现」的
          ref（最可能是刚提交的本单）；全部 attempts 无新增命中 → 放宽为
          「形状匹配且未认领」的任意 ref（手工单/重启单兜底）→ 仍无 → 失败返回 ""。
        - **价格过滤放宽**：price_mode 映射 PRICE_SJ/ZTJ/DTJ（市价/最新/涨停/跌停）
          时委托表 WtPrice 可能为 0 或非传入价，跳过价格相等过滤；自填价（cage/my）
          保持价格过滤。
        I-2（终审）：兜底段对 fabricated 候选（get_orders 补记的当前时间，非本进程
        真实下单/恢复单）降级——优先认领有真实时间的候选，仅当无任何真实候选时才
        用 fabricated（同形状遗留单/手工单不被优先误绑）。
        命中即记入 ``_claimed_refs``（提交时间由 place_order 统一补记）。
        """
        skip_price = PRICE_MODE_MAP.get(self._price_mode, "PRICE_MY") != "PRICE_MY"
        fallback = ""
        fallback_fabricated = ""
        # PRICE_MY 价差候选（ref -> 柜台 WtPrice）：只做观测，不参与认领判定。
        price_mismatches: Dict[str, float] = {}
        for i in range(max(attempts, 1)):
            pre = set(self._known_refs)
            for o in reversed(self.get_orders()):
                ref = str(o["order_id"])
                if not ref or ref in self._claimed_refs:
                    continue
                if normalize_symbol(o["symbol"]) != normalize_symbol(symbol):
                    continue
                if o["direction"] != direction or int(o["volume"]) != int(volume):
                    continue
                if not skip_price and price > 0:
                    cand_price = float(o["price"] or 0)
                    # 按分比对（用户口径）：柜台价与审批价四舍五入到 0.01 后不等
                    # 才算价差，避免浮点尾差（10.500000001）误报。
                    if round(cand_price, 2) != round(price, 2):
                        price_mismatches[ref] = cand_price
                        continue
                if ref not in pre:
                    self._claimed_refs.add(ref)
                    return ref
                # I-2：兜底候选分两档——真实时间优先，fabricated 沉底。
                if ref in self._fabricated_refs:
                    if not fallback_fabricated:
                        fallback_fabricated = ref
                elif not fallback:
                    fallback = ref  # 已知 ref：先记兜底候选，本轮继续找新增
            if i < attempts - 1:
                time.sleep(0.35)
        if not fallback and fallback_fabricated:
            fallback = fallback_fabricated
        if fallback:
            self._claimed_refs.add(fallback)
        elif price_mismatches:
            # 认领彻底失败且存在「同码同向同量、仅价格不符」的委托 → 让静默的
            # 180s expire 在工作台可见（不改认领判定：绝不按价差绑单）。
            self._report_claim_price_mismatch(
                symbol, direction, price, volume, price_mismatches)
        return fallback

    def _report_claim_price_mismatch(self, symbol: str, direction: str,
                                     price: float, volume: int,
                                     mismatches: Dict[str, float]) -> None:
        """PRICE_MY 认领价差风险事件（observe-only，不影响认领结果）。

        场景：本单已报出，但柜台委托表里同码同向同量的候选 WtPrice 与审批价
        不符（价控/客户端改写/他人手单），认领因此失败并静默等 180s expire。
        这里只把事实推到工作台（含倒计时），认领判定保持原样。
        """
        items = [
            {"order_ref": ref,
             "counter_price": float(cand),
             "diff": round(float(cand) - float(price), 4)}
            for ref, cand in list(mismatches.items())[:5]
        ]
        msg = ("通达信认领价差不符：%s %s %s 股期望价 %s，柜台候选 %s；"
               "不按价差绑单，%d 秒后按超时失效" % (
                   symbol, direction, int(volume), price,
                   ", ".join("%s=%s" % (it["order_ref"], it["counter_price"])
                             for it in items),
                   int(_CLAIM_EXPIRE_SECONDS)))
        logger.warning("%s", msg)
        cb = self.on_claim_anomaly
        if cb is None:
            return
        try:
            cb({
                "gate": "claim_price_mismatch",
                "rule": "claim_price_mismatch",
                "stock_code": symbol,
                "direction": direction,
                "volume": int(volume),
                "expected_price": float(price),
                "candidates": items,
                "expire_in_seconds": int(_CLAIM_EXPIRE_SECONDS),
                "message": msg,
            })
        except Exception:  # noqa: BLE001 观测回调失败不影响下单主流程
            logger.warning("claim anomaly callback failed", exc_info=True)

    def cancel_order(self, order_ref: str, stock_code: str) -> bool:
        """撤单（A-1）：受理成功返回 True；失败/拒单返回 False 并记 last_error。

        SDK cancel_order_stock（tqcenter.py :4284，type=5）返回形态：
        dict(ErrorId="0")=成功 / -1=失败（参数缺失、柜台错误、内部异常，错误细节走
        控制台 print）。返回判定与 place_order 同风格。TDXConnectionError（客户端
        离线/连接失效）向上抛，由调用方决定重试节奏。
        """
        self._ensure()
        try:
            res = _call(
                self._tq().cancel_order_stock,
                account_id=self._account_id,
                stock_code=normalize_symbol(stock_code),
                order_id=str(order_ref),
            )
        except TDXConnectionError:
            raise
        except Exception as e:
            self._last_error = "撤单调用失败：%s" % e
            logger.warning("tdx cancel_order failed: %s", e)
            return False
        if res is None or res == -1:
            self._last_error = "通达信撤单失败，返回 %r" % (res,)
            return False
        if isinstance(res, dict):
            err_id = str(res.get("ErrorId", ""))
            if err_id not in ("", "0"):
                self._last_error = "通达信撤单被拒：%s" % (
                    res.get("Error") or res.get("Msg") or res)
                return False
        return True

    def _daily_close_series(self, symbol: str, count: int = 10):
        """最近 ``count`` 根日线收盘（升序 pandas Series）；无有效数据返回 None。

        多取几根是为了同时拿到「上市交易日序」（新股判定）与最早 bar 日期，
        供 ``core.engine.price_limit.resolve_limit_rule`` 判板块/ST/新股。

        复权口径：**保持前复权**，且不得改为不复权。此序列只服务涨跌停前收
        基准（以及板块/ST/上市日序判定），不是信号口径也不是记账口径：
        除权日的前复权收盘即交易所的「除权后参考价」（涨跌停基准），若改用不复权
        原始前收，除权日会把 ±10%/±20% 带算偏 → 夹价错误。信号取数已在
        ``query_quote`` 统一为不复权，与此处相互独立。
        """
        try:
            from core.tq.data import TQData
            raw = TQData().get_history_raw(
                [symbol], ["1d"], dividend_type="front", count=count)
            close = (raw.get("1d") or {}).get("Close")
            if close is None or getattr(close, "empty", True):
                return None
            if symbol not in getattr(close, "columns", []):
                return None
            series = close[symbol].dropna().sort_index()
            return series if not series.empty else None
        except Exception as e:  # noqa: BLE001 校验取数故障一律 fail-open
            logger.warning("涨跌停校验取日线失败，跳过检查：%s", e)
            return None

    def _stock_name(self, symbol: str) -> Optional[str]:
        """证券名称（ST 判定用，取不到返回 None）。按日缓存，best-effort。

        TQ 批量信息接口的字段名跨版本不统一（Name / StockName / 证券名称 …），
        ``extract_name`` 深度遍历匹配；接口缺失或抛错一律视为取不到名称——
        由 ``resolve_limit_rule`` 降级为板块默认幅度（``confidence=medium``）。
        """
        today = now_shanghai().date().isoformat()
        cached = self._name_cache.get(symbol)
        if cached is not None and cached[0] == today:
            return cached[1]
        name = None
        try:
            from core.tq.data import TQData
            data = TQData()
            for fn_name in ("get_market_snapshot_batch", "get_stock_info_batch"):
                fn = getattr(data, fn_name, None)
                if fn is None:
                    continue
                name = extract_name(fn([symbol], ["Name"]), symbol)
                if name:
                    break
        except Exception as e:  # noqa: BLE001 名称只是 ST 判定的加分项
            logger.debug("取证券名称失败（ST 判定降级为板块默认）：%s %s", symbol, e)
        self._name_cache[symbol] = (today, name)
        return name

    # ---- 涨跌停价：行情直给优先，配置幅度兜底（2026-12-01） ----

    def _quote_limits_acceptable(self, hq_date: str) -> bool:
        """行情涨跌停价是否「当日」口径（HqDate == 今日，上海时区）。

        HqDate 不是今日 = 行情快照未滚动到今天（客户端未连/未推送），此时
        涨停价仍是上一交易日的区间；按「字段缺失」处理走配置兜底，绝不拿
        上一交易日的板价给今日放行价做夹取。
        """
        text = str(hq_date or "").strip()
        if not text:
            return False
        return text == now_shanghai().date().strftime("%Y%m%d")

    def _quote_limit_prices(self, symbol: str):
        """行情直给的 ``(涨停价, 跌停价, HqDate, 前收)``；缺字段/异常 → None。

        主路径（用户 2026-12-01 口径）：交易所口径的涨跌停价由行情直接给出，
        **不做百分比推导**。前收取 ``get_pricevol`` 的 ``LastClose``（同一条
        行情快照口径）。结果按 ``_QUOTE_LIMIT_TTL_SECONDS`` 缓存，盘前一轮多单
        不会重复打 TQ。
        """
        now = time.time()
        cached = self._quote_limits_cache.get(symbol)
        if cached is not None and now - cached[0] < _QUOTE_LIMIT_TTL_SECONDS:
            return cached[1]
        result = None
        try:
            from core.tq.data import TQData
            data = TQData()
            raw = data.get_more_info_batch([symbol], list(_QUOTE_LIMIT_FIELDS))
            row = (raw or {}).get(symbol) if isinstance(raw, dict) else None
            if isinstance(row, dict):
                up = _num(row, ("ZTPrice",))
                down = _num(row, ("DTPrice",))
                hq_date = str(row.get("HqDate") or "").strip()
                if up and down and up > 0 and down > 0 and up > down:
                    last_close = None
                    try:
                        pv = data.get_pricevol([symbol]) or {}
                        pv_row = pv.get(symbol) if isinstance(pv, dict) else None
                        if isinstance(pv_row, dict):
                            last_close = _num(pv_row, ("LastClose",))
                    except Exception as e:  # noqa: BLE001 前收只是文案/兜底基准
                        logger.debug("行情前收不可得（%s）：%s", symbol, e)
                    if not last_close:
                        # 行情前收取不到 → 用最近已完成日线收盘补位（仅文案/基准）
                        basis = self._prev_close_and_listing(symbol, pre_open=True)
                        if basis is not None:
                            last_close = float(basis[0])
                    result = (
                        Decimal(str(up)).quantize(Decimal("0.001")),
                        Decimal(str(down)).quantize(Decimal("0.001")),
                        hq_date,
                        Decimal(str(last_close)) if last_close else None,
                    )
        except Exception as e:  # noqa: BLE001 行情缺失 → 配置兜底，绝不阻断
            logger.debug("行情涨跌停价不可得（%s）：%s", symbol, e)
        self._quote_limits_cache[symbol] = (now, result)
        return result

    def _config_ratio_table(self, key: str, cache_attr: str) -> Dict[str, Decimal]:
        """读配置里的「板块 → 比例」表（缓存 ``_FALLBACK_RATIO_TTL_SECONDS``）。

        ``tq_trade.<key>`` 下按板块给可改幅度；非法值（≤0 / ≥1 / 非数值）忽略，
        缺键即视为该板块不可用（调用方按不猜/不报处理）。
        """
        now = time.time()
        ts, table = getattr(self, cache_attr)
        if table and now - ts < _FALLBACK_RATIO_TTL_SECONDS:
            return table
        out: Dict[str, Decimal] = {}
        try:
            from core.config import load_config
            tq_cfg = load_config().get("tq_trade") or {}
            raw = tq_cfg.get(key) if isinstance(tq_cfg, dict) else None
        except Exception:  # noqa: BLE001 配置不可读 → 视为无表
            raw = None
        if isinstance(raw, dict):
            for name, value in raw.items():
                try:
                    ratio = Decimal(str(value))
                except (InvalidOperation, ValueError):
                    continue
                if Decimal("0") < ratio < Decimal("1"):
                    out[str(name).strip().lower()] = ratio
        setattr(self, cache_attr, (now, out))
        return out

    def _fallback_limit_ratios(self) -> Dict[str, Decimal]:
        """配置里的兜底幅度表（``config.tq_trade.price_limit_fallback_ratios``）。

        只在「行情直给涨跌停价」不可用时使用（用户 2026-12-01 口径：金额/幅度
        不散落在代码里，按板块可改）。键：``main`` / ``chinext`` / ``star`` /
        ``bse``，ST 用 ``st_<board>`` 显式覆盖（ST 规则随板块与监管调整，配置
        没给就不猜——按不可得处理）。
        """
        return self._config_ratio_table(
            _FALLBACK_RATIO_KEY, "_fallback_ratios_cache")

    def _cage_ratios(self) -> Dict[str, Decimal]:
        """配置里的价格笼子幅度表（``config.tq_trade.price_cage_ratios``）。"""
        return self._config_ratio_table(_CAGE_RATIO_KEY, "_cage_ratios_cache")

    def _cage_snapshot(self, symbol: str) -> Optional[dict]:
        """笼子基准价行情（最新价 / 买一 / 卖一），5s 缓存；取不到 → None。"""
        now = time.time()
        cached = self._cage_quote_cache.get(symbol)
        if cached is not None and now - cached[0] < _CAGE_QUOTE_TTL_SECONDS:
            return cached[1]
        out = None
        try:
            from core.tq.data import TQData
            raw = TQData().get_market_snapshot_batch([symbol], [])
            row = (raw or {}).get(symbol) if isinstance(raw, dict) else None
            if isinstance(row, dict):
                def _level(field: str) -> Optional[Decimal]:
                    seq = row.get(field)
                    if isinstance(seq, (list, tuple)) and seq:
                        seq = seq[0]
                    try:
                        value = Decimal(str(seq))
                    except (InvalidOperation, ValueError):
                        return None
                    return value if value > 0 else None

                out = {
                    "now": _level("Now"),
                    "bid1": _level("Buyp"),
                    "ask1": _level("Sellp"),
                    "open": _level("Open"),
                }
        except Exception as e:  # noqa: BLE001 行情缺失 → 上层按不报单处理
            logger.debug("价格笼子基准行情不可得（%s）：%s", symbol, e)
        self._cage_quote_cache[symbol] = (now, out)
        return out

    def price_cage_info(self, stock_code: str,
                        direction: str = "buy") -> Optional[Dict[str, Any]]:
        """连续竞价「有效申报价格范围」口径（价格笼子）。

        返回 ``{"supported", "base", "base_kind", "ratio", "board", "reason"}``：

        * ``supported=False`` —— 该板块未配置笼子幅度（ETF/转债/未知代码等）：
          调用方按「无笼子能力」跳过，不拦单；
        * ``supported=True`` 且 ``base`` 为空 —— 基准价缺失（最新价与对手一档
          都没有）：调用方**不报单**并落 ``cage_unavailable`` 事件；
        * 基准价：买 → 卖一（无卖一取最新价）；卖 → 买一（无买一取最新价），
          与交易所「对手方一档 / 最新成交价」口径一致。
        """
        try:
            symbol = normalize_symbol(stock_code)
            board = board_for(symbol)
            ratio = self._cage_ratios().get(board)
            if ratio is None:
                return {"supported": False, "base": None, "base_kind": "",
                        "ratio": None, "board": board,
                        "reason": "board=%s 未配置价格笼子幅度" % board}
            snap = self._cage_snapshot(symbol)
            if not snap:
                return {"supported": True, "base": None, "base_kind": "",
                        "ratio": ratio, "board": board,
                        "reason": "基准价行情不可得（最新价/买一/卖一均缺失）"}
            if str(direction).lower() == "sell":
                base, kind = snap.get("bid1"), "bid1"
            else:
                base, kind = snap.get("ask1"), "ask1"
            if base is None:
                base, kind = snap.get("now"), "last"
            if base is None:
                return {"supported": True, "base": None, "base_kind": "",
                        "ratio": ratio, "board": board,
                        "reason": "基准价缺失（对手一档与最新价均为空）"}
            return {"supported": True, "base": base, "base_kind": kind,
                    "ratio": ratio, "board": board, "reason": ""}
        except Exception as e:  # noqa: BLE001
            logger.warning("价格笼子取数失败（%s）：%s", stock_code, e)
            return {"supported": True, "base": None, "base_kind": "",
                    "ratio": None, "board": "", "reason": "取数异常：%s" % e}

    def _fallback_ratio(
        self, symbol: str, name: Optional[str], rule,
    ) -> Optional[Decimal]:
        """兜底幅度：配置表按板块取；ST 缺 ``st_<board>`` 键 → None（不猜）。

        新股（无涨跌幅限制）/ETF/转债/未知代码（``rule.ratio is None``）一律
        不兜底，交调用方按 ``limit_unavailable`` 处理。
        """
        if rule is None or rule.ratio is None:
            return None
        ratios = self._fallback_limit_ratios()
        if is_st_name(name):
            ratio = ratios.get("st_%s" % rule.board)
            if ratio is None:
                logger.info(
                    "涨跌停兜底：%s 为 ST 且未配置 st_%s 幅度，按不可得处理",
                    symbol, rule.board)
            return ratio
        return ratios.get(board_for(symbol))

    def price_limit_info(self, stock_code: str) -> Optional[Dict[str, Any]]:
        """当日涨跌停区间 + 口径来源（行情直给优先，配置幅度兜底）。

        返回 ``{"prev_close", "limit_up", "limit_down", "source",
        "hq_date", "rule"}``；``source`` 语义：

        * ``quote``           —— 行情直给 ``ZTPrice``/``DTPrice``（交易所口径，
                                 不做百分比推导，即使与配置表冲突也以行情为准）；
        * ``fallback_config`` —— 行情缺字段/未滚动，用「最近已完成日线前收 ×
                                 配置兜底幅度」；事件里必须标注「使用了兜底幅度」；
        * 返回 ``None``       —— 区间不可得（缺前收 / 缺幅度 / 无涨跌停限制），
                                 调用方**不得报单**，落 price_unavailable /
                                 limit_unavailable 事件。
        """
        try:
            symbol = normalize_symbol(stock_code)
            quote = self._quote_limit_prices(symbol)
            if quote is not None and self._quote_limits_acceptable(quote[2]):
                up, down, hq_date, last_close = quote
                return {"prev_close": last_close, "limit_up": up,
                        "limit_down": down, "source": "quote",
                        "hq_date": hq_date, "rule": None}
            basis = self._prev_close_and_listing(symbol, pre_open=True)
            if basis is None:
                return None
            prev_close, listed_bars, earliest = basis
            name = self._stock_name(symbol)
            rule = resolve_limit_rule(
                symbol, name=name, listed_bars=listed_bars,
                earliest_bar_date=earliest, today=now_shanghai().date())
            ratio = self._fallback_ratio(symbol, name, rule)
            if ratio is None:
                logger.info("涨跌停兜底幅度不可得（%s）：%s", symbol,
                            rule.label if rule is not None else "-")
                return None
            limit_up, limit_down = self._limit_prices(prev_close, ratio)
            return {"prev_close": prev_close, "limit_up": limit_up,
                    "limit_down": limit_down, "source": "fallback_config",
                    "hq_date": None, "rule": rule}
        except Exception as e:  # noqa: BLE001
            logger.warning("涨跌停价取数失败（%s）：%s", stock_code, e)
            return None

    def _prev_close_and_listing(self, symbol: str, pre_open: bool):
        """取 ``(前收, 上市已交易日数, 最早日线日期)``；无有效数据返回 None。

        盘中（pre_open=False）：最新日线必须 == 今天（上海时区），前收取倒数第二
        根；数据滞后（客户端未启动/离线缓存/停牌补数）视为无效 → None（fail-open）。
        盘前（pre_open=True）：当日 bar 尚不存在，前收取最新一根。
        "上市已交易日数" = 前收那根之前的日线条数（含前收当根之前的所有）。
        """
        series = self._daily_close_series(symbol, 10)
        if series is None:
            return None
        try:
            earliest = series.index[0].date()
            if pre_open:
                # 2026-12-01 修正（002011/601100/002130/002422/300019 事故）：
                # 09:30 之后当日日线 bar 已存在且**盘中实时更新**，旧实现无条件取
                # 最后一根 → 拿「当日盘中快照价」当昨收，涨跌停区间整体偏移
                # （实证 300019 用 12.68 当昨收推出涨停 15.22，而真实涨停 15.10，
                # 放行价 15.21 被柜台判「价格错误，超过涨跌停限制」）。
                # 当日 bar 存在时前收必须取倒数第二根（最近一个**已完成**交易日）。
                if series.index[-1].date() == now_shanghai().date():
                    if len(series) < 2:
                        return None
                    value = float(series.iloc[-2])
                    listed_bars = len(series) - 1
                else:
                    value = float(series.iloc[-1])
                    listed_bars = len(series)
            else:
                if len(series) < 2:
                    return None
                if series.index[-1].date() != now_shanghai().date():
                    logger.warning(
                        "涨跌停校验跳过：%s 日线最新 bar %s 非今日（数据滞后）",
                        symbol, series.index[-1].date())
                    return None
                value = float(series.iloc[-2])
                listed_bars = len(series) - 1
        except Exception as e:  # noqa: BLE001 索引不是日期等异常形态
            logger.warning("涨跌停校验取前收失败，跳过检查：%s", e)
            return None
        if value != value or value < 1:  # NaN / 前复权早期失真
            return None
        return Decimal(str(value)), listed_bars, earliest

    @staticmethod
    def _limit_prices(prev_close: Decimal, ratio: Decimal):
        """前收 × (1 ± ratio)，四舍五入到分 → ``(涨停价, 跌停价)``。"""
        cent = Decimal("0.01")
        limit_up = (prev_close * (1 + ratio)).quantize(
            cent, rounding=ROUND_HALF_UP)
        limit_down = (prev_close * (1 - ratio)).quantize(
            cent, rounding=ROUND_HALF_UP)
        return limit_up, limit_down

    def check_price_limit(
        self, stock_code: str, direction: str, price
    ) -> Optional[str]:
        """涨跌停前置校验（公共口径，通道无关）：买 ≥ 涨停价 / 卖 ≤ 跌停价 →
        返回拒绝原因文案；通过/跳过返回 None。

        引擎按组合 price_limit_check_enabled 配置门控调用（与回测同门控），
        place_order 不再内联校验（防双查）。口径（2026-12-01）：**行情直给的
        ZTPrice/DTPrice 优先**（交易所口径，不做百分比推导）；行情缺字段时才退回
        ``resolve_limit_rule`` 按「板块 + ST + 新股上市初期」本地推。
        市价单（price 空/非正，成交价由交易所决定）与取不到有效前收（无数据 /
        前复权早期失真 <1 元）跳过；新股/ETF/转债等无可靠幅度也跳过——整个
        校验块 fail-open：校验自身故障绝不阻断下单，超限价由柜台复核。
        """
        if price is None or price <= 0:
            return None
        try:
            symbol = normalize_symbol(stock_code)
            order_price = Decimal(str(price))
            # 主路径（2026-12-01）：行情直给的当日涨跌停价优先，不做百分比推导，
            # 即使与板块/配置幅度冲突也以行情为准。
            quote = self._quote_limit_prices(symbol)
            if quote is not None and self._quote_limits_acceptable(quote[2]):
                limit_up, limit_down, hq_date = quote[0], quote[1], quote[2]
                if direction == "buy" and order_price >= limit_up:
                    return ("委托买价 %s ≥ 涨停价 %s（行情口径 HqDate=%s"
                            "，source=quote），已拦截"
                            % (price, limit_up, hq_date))
                if direction == "sell" and order_price <= limit_down:
                    return ("委托卖价 %s ≤ 跌停价 %s（行情口径 HqDate=%s"
                            "，source=quote），已拦截"
                            % (price, limit_down, hq_date))
                return None
            basis = self._prev_close_and_listing(symbol, pre_open=False)
            if basis is None:
                return None
            prev_close, listed_bars, earliest = basis
            name = self._stock_name(symbol)
            rule = resolve_limit_rule(
                symbol, name=name,
                listed_bars=listed_bars, earliest_bar_date=earliest,
                today=now_shanghai().date())
            # 兜底幅度同样取配置表（不散落硬编码；ST 需显式 st_<board>）
            ratio = self._fallback_ratio(symbol, name, rule)
            if ratio is None:
                logger.info(
                    "涨跌停校验跳过（%s 无可靠幅度，fail-open 交柜台）：%s",
                    symbol, rule.label if rule is not None else "-")
                return None
            label = rule.label if rule is not None else "-"
            limit_up, limit_down = self._limit_prices(prev_close, ratio)
            if direction == "buy" and order_price >= limit_up:
                return ("委托买价 %s ≥ 涨停价 %s（前收 %s，%s），已拦截"
                        % (price, limit_up, prev_close, label))
            if direction == "sell" and order_price <= limit_down:
                return ("委托卖价 %s ≤ 跌停价 %s（前收 %s，%s），已拦截"
                        % (price, limit_down, prev_close, label))
            return None
        except Exception as e:
            logger.warning("涨跌停前置校验异常，跳过检查继续下单：%s", e)
            return None

    def price_limit_bounds(self, stock_code: str):
        """当日涨跌停价 ``(prev_close, up, down)``（兼容旧调用口径）。

        内部委托 ``price_limit_info``：行情直给优先、配置幅度兜底；区间不可得
        （缺前收/缺幅度/无涨跌停限制）→ None。盘前/开盘/顺延放行一律应改用
        ``price_limit_info`` 以拿到口径来源。
        """
        info = self.price_limit_info(stock_code)
        if not info:
            return None
        prev = info.get("prev_close")
        try:
            return (
                float(prev) if prev is not None else None,
                float(info["limit_up"]),
                float(info["limit_down"]),
            )
        except (TypeError, ValueError, KeyError):
            return None

    @staticmethod
    def _snapshot_dialog_hwnds() -> set:
        """当前可见 #32770 对话框句柄集合（弹窗新增检测基线）。"""
        try:
            from pywinauto import Desktop
        except ImportError:
            return set()
        out = set()
        try:
            for w in Desktop(backend="win32").windows():
                try:
                    if w.class_name() == "#32770" and w.is_visible():
                        out.add(w.handle)
                except Exception:
                    continue
        except Exception:
            pass
        return out

    _CONFIRM_BUTTON_KEYWORDS = ("确定", "确认", "是(Y)", "是")

    @classmethod
    def _pick_confirm_dialog(cls, windows, before: set):
        """从窗口列表挑「新增的、含确认按钮的、**属于通达信进程**的 #32770
        对话框」→ (dlg, button)。

        进程归属过滤（win_dialog_scope）：双引擎并行时桌面上的弹窗可能来自
        THS（xiadan.exe）——TDX 自动化只认映像名含 tdx 的属主进程。
        """
        from .live.win_dialog_scope import dialog_matches_channel
        for w in windows:
            try:
                if w.class_name() != "#32770" or not w.is_visible():
                    continue
                if not dialog_matches_channel(w, "tdx"):
                    continue
                if w.handle in before:
                    continue
                for b in w.descendants(class_name="Button"):
                    t = b.window_text() or ""
                    if any(k in t for k in cls._CONFIRM_BUTTON_KEYWORDS):
                        return w, b
            except Exception:
                continue
        return None, None

    def _find_confirm_panel(self):
        """在 tdxw.exe 顶层窗口树内定位「下单确认面板」。

        实证（2026-11-04 真机）：通达信的确认面板**不是独立 #32770 对话框**，
        而是主框架 `TdxW_MainFrame_Class` 内的自绘面板——含「确定」按钮 +
        「买入委托/卖出委托」标题 +「…成本价、盈利等数据仅供参考」提示。
        特征判定：'确定' 与 '…仅供参考'提示语 同时存在于窗口树（卖出确认面板无买入/卖出标题）。

        返回 (frame, confirm_ctrl, cancel_ctrls) 或 (None, None, [])。"""
        from .live.win_dialog_scope import window_image_name, dialog_matches_channel
        try:
            from pywinauto import Desktop
        except ImportError:
            return None, None, []
        for w in Desktop(backend="win32").windows():
            try:
                if not w.is_visible():
                    continue
                if window_image_name(w.process_id()) != "tdxw.exe":
                    continue
                if not dialog_matches_channel(w, "tdx"):
                    continue
                texts = set()
                confirm_ctrl = None
                cancel_ctrls = []
                for c in w.descendants():
                    try:
                        t = (c.window_text() or "").strip()
                    except Exception:
                        continue
                    if not t:
                        continue
                    texts.add(t)
                    if t == "确定" and confirm_ctrl is None:
                        confirm_ctrl = c
                    if t == "取消":
                        cancel_ctrls.append(c)
                if confirm_ctrl is not None and any(
                        "仅供参考" in t for t in texts):
                    return w, confirm_ctrl, cancel_ctrls
            except Exception:
                continue
        return None, None, []

    def _find_chrome_hosts(self, frame) -> list:
        """通达信交易界面是 WebView（Chrome）渲染——确认/取消弹窗是网页 DOM
        元素，Win32/UIA 控件枚举均不可见。键盘事件必须发给 Chrome 的输入
        接收窗口（RenderWidgetHostHWND）才进入网页。"""
        hosts = []
        try:
            for c in frame.descendants():
                try:
                    if c.class_name() in ("Chrome_RenderWidgetHostHWND",
                                          "Chrome_WidgetWin_1"):
                        hosts.append(c)
                except Exception:
                    continue
        except Exception:
            pass
        return hosts

    def _confirm_order_dialog(self, before: set, timeout: float = 5.0,
                              action: str = "confirm") -> bool:
        """自动处置通达信「下单确认」面板（鼠标键盘模拟，无人值守）。

        真机实证（2026-11-04 凌晨）：
        - 面板是 tdxw 主框架内嵌 WebView 的 **网页 DOM 模态框**——「确定/
          取消/全部确认/全部取消」按钮是 HTML 元素，Win32/UIA 枚举均不可见
          （BM_CLICK/坐标点击/esc 全部无效——焦点不在网页内）；
        - **焦点注入 Chrome_RenderWidgetHostHWND 后发键盘**：网页模态框标准
          行为 Enter=确认、Esc=取消（Esc 实测面板消失 ✓）。
        - 键盘段落持 UI_AUTO_LOCK（跨引擎互斥：THS 自动化同进程并发）。

        action: confirm=Enter（执行委托）；cancel=Esc（放弃委托）。
        """
        from .live.win_dialog_scope import UI_AUTO_LOCK
        key = "{ENTER}" if action == "confirm" else "{ESC}"
        deadline = time.time() + timeout
        with UI_AUTO_LOCK:
            while time.time() < deadline:
                try:
                    frame, confirm_ctrl, _cancels = self._find_confirm_panel()
                    if frame is None:
                        # 面板已消失（键盘生效后的复查窗口）= 处置成功
                        return True
                    hosts = self._find_chrome_hosts(frame)
                    if not hosts:
                        logger.warning("tdx 确认面板无 chrome host，无法注入键盘")
                        return False
                    for h in hosts:
                        focused = False
                        try:
                            h.set_focus()
                            time.sleep(0.25)
                            # 焦点真落到了目标 host 上？（注入失败多半是焦点没进去）
                            try:
                                focused = bool(h.has_focus())
                            except Exception:  # noqa: BLE001
                                focused = False
                            h.type_keys(key)
                            time.sleep(0.7)
                        except Exception as e:  # noqa: BLE001
                            # 异常消息可能为空（如 pywinauto 的 TargetNotExist 无文案），
                            # 只打 %s 会留下「tdx 确认键盘注入失败: 」空日志——补记
                            # 类型/repr/焦点/剩余时间，便于下次定位（2026-11-10 实证）。
                            logger.warning(
                                "tdx 确认键盘注入失败: %s: %r（host=%s 焦点=%s "
                                "key=%s 剩余 %.1fs）",
                                type(e).__name__, e,
                                getattr(h, "handle", None), focused, key,
                                max(0.0, deadline - time.time()))
                    time.sleep(0.6)
                    frame2, _c2, _cn2 = self._find_confirm_panel()
                    if frame2 is None:
                        logger.info(
                            "tdx 下单确认面板已自动处置（%s）", action)
                        return True
                    continue
                except Exception:
                    logger.exception("tdx 确认面板检测异常")
                time.sleep(0.5)
        return False

    def place_order(self, order: OrderEvent) -> Optional[TradeEvent]:
        # 下单前先确认「客户端在、已登录、句柄有效」：链路断开时直接给明确原因
        # （BridgeUnavailableError），而不是推到 order_stock 拿裸 -1 再猜。
        self._ensure_link_ready()
        self._ensure()
        symbol = normalize_symbol(order.stock_code)
        code6 = re.sub(r"\D", "", symbol)[:6]
        vol = int(order.quantity)
        price = float(order.price) if order.price is not None else 0.0
        if len(code6) != 6:
            raise BridgeOrderRejected("invalid stock code %s" % order.stock_code)
        if vol <= 0:
            raise BridgeOrderRejected(
                "invalid order volume %s (must be > 0)" % vol)
        if price <= 0:
            # 通达信下单框结构上必须有价：这里必须给出「价非法」的明确语义，
            # 不能与「量非法」混成一条含糊的 volume/price 失败。
            raise BridgeOrderRejected(
                "invalid order price %r (must be > 0): TDX requires an "
                "explicit order price" % (order.price,))

        direction = "buy" if order.trade_type.value == "BUY" else "sell"
        self.last_submit_state = ""
        self.last_batch_order_key = None
        self.last_pending_detail = {}
        #: 信号行时间匹配基准（客户端与本进程同机同时钟，±45s 内即本次信号），
        #: 同时作为 order_stock 调用时刻留痕。
        sent_at = now_shanghai()
        # order_stock 请求摘要（账号脱敏）：失败/超时分支与原始返回一起落
        # last_pending_detail，用于区分「已调用但柜台未受理」与「根本没调用」。
        request_price_type = self._price_type(price)
        order_stock_request = {
            "account": _mask_account(self._account),
            "code": code6, "direction": direction, "volume": vol,
            "price": price, "price_type": request_price_type, "notify": 0,
        }

        def _failure_detail(reason: str, trace: Dict[str, object],
                            state: str = "ready",
                            window_ready: bool = False) -> Dict[str, object]:
            return {
                "code": code6, "direction": direction, "volume": vol,
                "price": price,
                "sent_at": sent_at.isoformat(timespec="seconds"),
                "reason": reason,
                "window_ready": window_ready,
                "dry_run": self._dry_run_reason,
                "popup_state": state,
                "order_stock": trace,
            }

        # 缠论「弹窗填单」模式（2026-12-02 三态）：
        #   ready  → 窗口+CEF 就绪，正常推送；
        #   absent → 窗口不存在（客户端刚重启，窗口由本次 order_stock 触发创建），
        #            **允许推送**，推送后轮询等待窗口与 CEF 就绪；
        #   hollow → 窗口存在但无 CEF（空壳），fail-closed 拒绝推送。
        popup_state = "ready"
        if self._manual_send:
            popup_state, why = self.popup_window_state()
            if popup_state == "hollow":
                self.last_submit_state = "popup_unavailable"
                self.last_pending_detail = _failure_detail(
                    why,
                    _order_stock_trace(order_stock_request, called=False,
                                       error=why, at=sent_at),
                    state=popup_state)
                self._last_error = why
                logger.warning("tdx order_stock 失败留痕（hollow，未调用）：%s",
                               why)
                raise BridgeOrderRejected(why)
        # 涨跌停前置校验已上移引擎提交链（price_limit_check_enabled 门控，
        # check_price_limit 公共方法，四通道同口径）；此处不再内联校验（防双查）。
        const = _tqconst()
        order_type = (const.STOCK_BUY if direction == "buy" else const.STOCK_SELL)
        # 「下单确认」弹窗基线（order_stock 前的对话框句柄集——弹窗自动点击
        # 只点**新增**的确认框，不误碰客户端其它对话框）
        dialog_before = (self._snapshot_dialog_hwnds()
                         if self._auto_confirm_dialog else set())
        # 「交易信号」待发送行基线（order_stock **之前**拍）：确认流程只点基线
        # 之后新出现的行。2026-11-05 09:51 实证：新行尚未渲染时旧逻辑按时间
        # 就近误点了 09:51:08 的历史残留行（同代码/数量/价格才没出事）。
        # 批量模式（2026-12-15）：同一批只在首笔入批前拍一次基线（后续笔复用
        # 批基线，避免每笔都做一次整窗 OCR 拖慢推送；批内前几笔行都在基线之后）。
        if self._auto_confirm_dialog and self._batch_enabled():
            take_baseline = self._batch_needs_baseline()
        else:
            take_baseline = bool(self._auto_confirm_dialog)
        # batch_auto 的『全部发送』闸门要求「推送前队列已空」：清窗基线与
        # order_stock 之前拍（empty/cleared/residual/unknown）。推送前本批
        # 一笔未入队，一次底栏『全部取消』即可无差别清历史行，避免事后靠 OCR
        # 区分新旧行；清窗失败则回退逐行安全路径。其它档只取指纹不变。
        baseline: Sequence[tuple] = ()
        queue_baseline_state = "unknown"
        if take_baseline:
            confirmer = self._get_confirmer()
            snap_queue = getattr(confirmer, "snapshot_queue_baseline", None)
            if self.push_mode == TDX_PUSH_MODE_BATCH_AUTO and callable(snap_queue):
                baseline, queue_baseline_state = snap_queue()
            else:
                baseline = confirmer.snapshot_rows()
        try:
            res = _call(
                self._tq().order_stock,
                account_id=self._account_id,
                stock_code=symbol,
                order_type=order_type,
                order_volume=vol,
                price_type=request_price_type,
                price=price,
                notify=0,
            )
        except TDXConnectionError as e:
            self.last_pending_detail = _failure_detail(
                str(e),
                _order_stock_trace(order_stock_request, called=True,
                                   error=str(e), at=sent_at),
                state=popup_state)
            logger.warning("tdx order_stock 失败留痕（连接异常）：%s", e)
            raise BridgeUnavailableError(str(e))
        except Exception as e:
            text = "tdx place order error: %s" % e
            self.last_pending_detail = _failure_detail(
                text,
                _order_stock_trace(order_stock_request, called=True,
                                   error=text, at=sent_at),
                state=popup_state)
            logger.warning("tdx order_stock 失败留痕（调用异常）：%s", text)
            raise BridgeOrderRejected(text)

        if res is None or res == -1:
            # P0-3（2026-11-24）：旧逻辑只报「返回 -1」，09:15 两笔 BUY 的真实原因
            # （未登录/句柄失效/参数被拒）全被吞。TQ 的真实提示走 stdout，这里回显
            # 尾部；登录/连接/超时类 → BridgeUnavailableError（引擎置通道离线并告警，
            # 不再当「可重排」反复撞同一故障）。
            tail = _last_output_tail()
            err_text = "通达信下单失败，返回 %r" % (res,)
            if tail:
                err_text += "；客户端输出：%s" % tail
            self.last_pending_detail = _failure_detail(
                err_text,
                _order_stock_trace(order_stock_request, res, error=tail,
                                   at=sent_at),
                state=popup_state)
            logger.warning("tdx order_stock 失败留痕（返回 %r）：%s", res, tail or "—")
            low = tail.lower()
            if any(h in low for h in _TDX_OFFLINE_HINTS):
                if any(h in low for h in _TDX_HANDLE_HINTS):
                    # 句柄类：置离线不够，还要失效缓存句柄，否则心跳/重排不会重连。
                    self._invalidate_account(err_text)
                raise BridgeUnavailableError(err_text)
            raise BridgeOrderRejected(err_text)
        if isinstance(res, dict):
            err_id = str(res.get("ErrorId", ""))
            if err_id not in ("", "0"):
                text = "通达信拒单：%s" % (
                    res.get("Error") or res.get("Msg") or res)
                self.last_pending_detail = _failure_detail(
                    text,
                    _order_stock_trace(order_stock_request, res, error=text,
                                       at=sent_at),
                    state=popup_state)
                logger.warning("tdx order_stock 失败留痕（ErrorId=%s）：%s",
                               err_id, text)
                # ErrorId=9 实测为「账户句柄不存在」（2026-11-26）；句柄类故障
                # 必须重新 connect 换句柄，不能按普通业务拒单重排。
                if err_id == "9" or any(h in text for h in _TDX_HANDLE_HINTS):
                    self._invalidate_account(text)
                    raise BridgeUnavailableError(text)
                raise BridgeOrderRejected(text)
            msg = str(res.get("Msg") or "")
        else:
            msg = str(res)

        # 窗口推送前不存在（absent）：order_stock 已受理，等待客户端创建窗口并
        # 完成 CEF 渲染。超时 → 显式失败 + 留痕，绝不当作 pending_send 成功。
        if self._manual_send and popup_state == "absent":
            ready, wait_why = self._wait_popup_after_push()
            if not ready:
                self.last_submit_state = "popup_unavailable"
                self.last_pending_detail = _failure_detail(
                    wait_why,
                    _order_stock_trace(order_stock_request, res, at=sent_at),
                    state="absent")
                self.last_pending_detail["wait_timeout_s"] = _POPUP_WAIT_TIMEOUT
                self._last_error = wait_why
                logger.warning("tdx order_stock 失败留痕（已调用，等窗口超时）：%s",
                               wait_why)
                raise BridgeUnavailableError(wait_why)

        # 实盘账户 order_stock 恒返回 Value=1（待用户确认），信号落到客户端
        # 「交易信号」窗口：每行「发送」才真正报柜台（2026-11-04 真机实证，
        # 该窗口为 CEF 渲染，无 Win32 按钮可 BM_CLICK，必须 OCR 定位后真实点击）。
        pending = self._pending_confirmation(res, msg)
        ref = ""
        confirm_detail = ""
        clicked = False
        # 2026-12-15：批量推送模式（batch_row / batch_auto）——本笔只入批，
        # 由合并 flush 线程统一做一次截窗/OCR + 批量点击/认领（返回 None +
        # last_submit_state=batch_queued，引擎保持 submitted 等批量结果）。
        if pending and self._auto_confirm_dialog and self._batch_enabled():
            return self._enqueue_batch_order(
                order=order, symbol=symbol, code6=code6, direction=direction,
                price=price, vol=vol, sent_at=sent_at, baseline=baseline,
                dialog_before=dialog_before, popup_state=popup_state,
                res=res, msg=msg, order_stock_request=order_stock_request,
                queue_baseline_state=queue_baseline_state)
        if pending and self._auto_confirm_dialog:
            ref, confirm_detail, clicked = self._confirm_pending_order(
                symbol, direction, price, vol, code6, sent_at,
                dialog_before, msg, baseline)

        # 缠论「弹窗填单 + 人点发送」：待确认态一律不自动点发送（auto_confirm_dialog
        # 为真时走上面的既有确认链，成功就继续正常回执）。留痕 + 返回 None，
        # 由命令单进入 pending_send 等待人工点『发送』，守护线程随后认领。
        if pending and self._manual_send:
            self.last_pending_detail = {
                "code": code6, "direction": direction, "volume": vol,
                "price": price,
                "sent_at": sent_at.isoformat(timespec="seconds"),
                "window_ready": True, "dry_run": self._dry_run_reason,
                "popup_state": popup_state,
                "order_stock": _order_stock_trace(order_stock_request, res,
                                                  at=sent_at),
                "auto_send": bool(self._auto_confirm_dialog),
                "clicked": bool(clicked),
                "reason": confirm_detail or ("已推送「交易信号」窗口，"
                                             "代码/价格/数量已填好，等待人工点『发送』"),
                "hint": ("请在通达信「交易信号」窗口点本行『发送』；"
                         "14:50 前未发送系统会撤掉该待发送行"),
            }
            if not ref:
                self.last_submit_state = "pending_send"
                self._last_error = str(self.last_pending_detail["reason"])
                logger.info(
                    "缠论弹窗填单：%s %s %s股 @%s 已推送待发送（auto_send=%s）",
                    direction, symbol, vol, price, self._auto_confirm_dialog)
                return None

        if not ref:
            ref = self._resolve_order_id(symbol, direction, price, vol)
        if not ref:
            if pending and not self._auto_confirm_dialog:
                raise BridgeOrderRejected(
                    "通达信下单待人工确认（%s）：自动确认已关闭"
                    "（tq_trade.auto_confirm_dialog=false），请在客户端"
                    "「交易信号」窗口点该行『发送』" % (msg or ""))
            if pending and not clicked:
                raise BridgeOrderRejected(
                    "通达信下单待人工确认，自动确认未成功（%s）。请检查客户端"
                    "「交易信号」窗口是否已打开、本单行是否可点『发送』，"
                    "或关闭下单确认后重试；若窗口内残留本单未发送行"
                    "（未点『发送』即未报出），请人工点该行『取消』——"
                    "系统不会自动取消，以免误撤其它待发委托"
                    % (confirm_detail or msg))
            # 柜台已受理（ErrorId=0）但回查窗口（~1.05s）内委托表未见该单：
            # 委托表刷新延迟/连续竞价高峰都会命中。**不能当拒单**——拒单会让引擎
            # 把订单标 rejected 并移出在途集合，真实在途单从此无 ref、无成交回填、
            # 无法撤单，虚拟持仓/现金与柜台脱节（SELL 还会二次卖出）。
            # 已点『发送』但委托表尚未出现同理：点击成功≠委托表立即可见。
            # 返回 None + 标记 last_unconfirmed_order_id：引擎保持 submitted，
            # 后续 poll_deals 继续 legacy 模糊认领，最坏 180s expire 收口。
            self.last_unconfirmed_order_id = self.order_id(order)
            self._last_unconfirmed_message = (
                "已受理未认领：%s" % (confirm_detail or msg or res))[:500]
            self._last_error = self._last_unconfirmed_message
            logger.warning(
                "tdx order accepted but unclaimed: %s %s x%s @%s (%s)",
                direction, symbol, vol, price, confirm_detail or msg or res,
            )
            return None

        now = now_shanghai()
        self._submit_times[ref] = (now.strftime("%Y%m%d"), now.strftime("%H%M%S"))
        self.last_submit_state = "submitted"
        # I-2（终审）：本进程真实下单认领的 ref 不是 fabricated（resolve 回查期间
        # get_orders 可能已把它当陌生 ref 补记过），清除标记让状态机 legacy 匹配正常绑定。
        self._fabricated_refs.discard(ref)

        fill_price = order.price if order.price is not None else Decimal(str(price))
        return TradeEvent(
            strategy_id=order.strategy_id,
            portfolio_id=order.portfolio_id,
            stock_code=order.stock_code,
            trade_type=order.trade_type,
            price=fill_price,
            quantity=vol,
            amount=fill_price * vol,
            commission=Decimal("0"),
            stamp_duty=Decimal("0"),
            trade_time=order.bar_time or now_shanghai(),
            signal_type=order.signal_type,
            signal_name=order.signal_name,
        )

    # ---- 批量推送与确认（2026-12-15 三档 push_mode：serial / batch_row / batch_auto）

    def _batch_enabled(self) -> bool:
        """当前是否走批量确认（仅自动确认、非人工点发送、非 serial 档）。"""
        return bool(
            self.push_mode != TDX_PUSH_MODE_SERIAL
            and self._auto_confirm_dialog
            and not self._manual_send
        )

    def _batch_needs_baseline(self) -> bool:
        """本次推送前是否需要拍基线（批内首笔拍一次，后续笔复用批基线）。"""
        with self._batch_cond:
            return not self._batch_pending

    def _remember_owned_push(self, spec) -> None:
        """登记本引擎已推送行指纹（batch_auto 归属窗口内残留行的主证据）。"""
        fp = (str(spec.code6), str(spec.direction), int(spec.volume),
              round(float(spec.price or 0.0), 2), spec.seconds)
        now = time.time()
        with self._batch_cond:
            hist = self._owned_push_history
            hist[fp] = now
            while len(hist) > _OWNED_PUSH_MAX:
                hist.popitem(last=False)
            for k in [k for k, ts in hist.items()
                      if now - ts > _OWNED_PUSH_TTL_SECONDS]:
                hist.pop(k, None)

    def _owned_baseline_fingerprints(self) -> Tuple[tuple, ...]:
        """返回仍在有效期内的本引擎推送指纹。"""
        now = time.time()
        with self._batch_cond:
            hist = self._owned_push_history
            for k in [k for k, ts in hist.items()
                      if now - ts > _OWNED_PUSH_TTL_SECONDS]:
                hist.pop(k, None)
            return tuple(hist.keys())

    def _enqueue_batch_order(self, *, order, symbol, code6, direction, price,
                             vol, sent_at, baseline, dialog_before,
                             popup_state, res, msg, order_stock_request,
                             queue_baseline_state="unknown"):
        """把已推送到「交易信号」窗口的一笔登记进批量确认队列（返回 None）。

        返回 None 与「已受理未认领」同形：引擎保持 submitted、不判拒单；批量
        flush 线程在短静默窗口后统一做一次截窗/OCR 与批量点击（方案5 逐行点
        / batch_auto 预检通过点底栏『全部发送』）。
        """
        from .live.tdx_signal_confirm import SignalSpec

        limit_up = limit_down = 0.0
        try:
            bounds = self.price_limit_bounds(symbol)
        except Exception as e:  # noqa: BLE001
            logger.debug("tdx 批量确认：涨跌停取价异常，按未知处理：%s", e)
            bounds = None
        if bounds:
            _prev, limit_up, limit_down = bounds
        spec = SignalSpec(
            code6=code6, direction=direction, volume=int(vol),
            price=float(price), sent_at=sent_at, limit_up=float(limit_up),
            limit_down=float(limit_down), pid=os.getpid(),
            entry=self.entry_tag(), session_id=getattr(self, "session_id", None),
            account_id=str(self._account_id),
        )
        self._remember_owned_push(spec)
        key = self.order_id(order)
        nowm = time.monotonic()
        item = {
            "key": key, "spec": spec, "order": order, "sent_at": sent_at,
            "dialog_before": dialog_before, "popup_state": popup_state,
            "msg": msg, "res": res, "order_stock": order_stock_request,
        }
        with self._batch_cond:
            if not self._batch_pending:
                self._batch_baseline = baseline
                self._batch_baseline_state = str(queue_baseline_state or "unknown")
                self._batch_first_ts = nowm
            self._batch_pending.append(item)
            self._batch_last_ts = nowm
            batch_n = len(self._batch_pending)
            self._batch_cond.notify_all()
        self._ensure_batch_thread()
        self.last_submit_state = "batch_queued"
        self.last_batch_order_key = key
        self.last_unconfirmed_order_id = key
        self._last_unconfirmed_message = (
            "已推送「交易信号」窗口，等待批量确认（push_mode=%s，批内 %d 笔）"
            % (self.push_mode, batch_n))
        self.last_pending_detail = {
            "code": code6, "direction": direction, "volume": vol,
            "price": price, "sent_at": sent_at.isoformat(timespec="seconds"),
            "window_ready": True, "dry_run": self._dry_run_reason,
            "popup_state": popup_state, "push_mode": self.push_mode,
            "queue_baseline": str(queue_baseline_state or "unknown"),
            "batch_key": key, "batch_size": batch_n,
            "order_stock": _order_stock_trace(order_stock_request, res,
                                              at=sent_at),
        }
        logger.info(
            "tdx 批量确认：%s %s x%s @%s 已入批待确认（key=%s 批内=%d 笔 "
            "push_mode=%s）", direction, code6, vol, price, key[:8], batch_n,
            self.push_mode)
        return None

    def _ensure_batch_thread(self) -> None:
        with self._batch_cond:
            if not self._batch_auto_flush:
                return
            if self._batch_thread is not None and self._batch_thread.is_alive():
                return
            t = threading.Thread(target=self._batch_loop,
                                 name="tdx-batch-confirm", daemon=True)
            self._batch_thread = t
        t.start()

    @contextlib.contextmanager
    def batch_window(self, *, quiet: float, max_wait: float):
        """临时放宽批量合并窗口（大批量人工单），退出即恢复，不污染常规档位。

        `_batch_loop` 每次循环实时读取 `_batch_quiet` / `_batch_max_wait`，因此
        推送前放宽即可让整批 50 笔自然汇入同一批；退出时立即唤醒 flush 线程。
        """
        with self._batch_cond:
            old_quiet, old_wait = self._batch_quiet, self._batch_max_wait
            self._batch_quiet = max(old_quiet, float(quiet))
            self._batch_max_wait = max(self._batch_quiet, float(max_wait))
            self._batch_cond.notify_all()
        try:
            yield
        finally:
            with self._batch_cond:
                self._batch_quiet, self._batch_max_wait = old_quiet, old_wait
                self._batch_cond.notify_all()

    def _confirm_timeout_for_batch(self, n: int) -> float:
        """大批量翻页队列渲染需要更长的定位窗口，按笔数线性放宽、上限 30s。"""
        if n <= 10:
            return float(self._confirm_timeout)
        return max(float(self._confirm_timeout), min(30.0, 6.0 + 0.4 * n))

    def _batch_loop(self) -> None:
        """合并窗口 flush 线程：末笔入批静默 quiet 秒（或首笔后 max_wait 秒）执行一批。"""
        while True:
            items: List[Dict[str, Any]] = []
            baseline: Optional[Sequence[tuple]] = None
            baseline_state = "unknown"
            with self._batch_cond:
                while True:
                    if self._batch_closed and not self._batch_pending:
                        return
                    if not self._batch_pending:
                        self._batch_cond.wait(0.1)
                        continue
                    nowm = time.monotonic()
                    quiet_left = self._batch_quiet - (nowm - self._batch_last_ts)
                    hard_left = (self._batch_max_wait
                                 - (nowm - self._batch_first_ts))
                    if quiet_left <= 0 or hard_left <= 0:
                        items = list(self._batch_pending)
                        self._batch_pending.clear()
                        baseline = self._batch_baseline
                        baseline_state = self._batch_baseline_state
                        self._batch_baseline = None
                        self._batch_baseline_state = "unknown"
                        self._batch_flushing = True
                        break
                    self._batch_cond.wait(
                        max(0.01, min(quiet_left, hard_left, 0.1)))
            try:
                self._flush_batch_items(items, baseline, baseline_state)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "tdx 批量确认 flush 异常（%d 笔，交 expire/复核路径收口）",
                    len(items))
                for it in items:
                    self._record_batch_result(it["key"], {
                        "ok": False, "ref": "", "clicks": 0,
                        "detail": "batch flush 异常", "mode": self.push_mode,
                    })
            finally:
                with self._batch_cond:
                    self._batch_flushing = False
                    self._batch_cond.notify_all()

    def flush_batch_now(self) -> int:
        """同步 flush 当前积压批次（测试/运维入口；返回本轮处理笔数）。"""
        with self._batch_cond:
            items = list(self._batch_pending)
            self._batch_pending.clear()
            baseline = self._batch_baseline
            baseline_state = self._batch_baseline_state
            self._batch_baseline = None
            self._batch_baseline_state = "unknown"
            self._batch_flushing = True
        try:
            if items:
                self._flush_batch_items(items, baseline, baseline_state)
            return len(items)
        finally:
            with self._batch_cond:
                self._batch_flushing = False
                self._batch_cond.notify_all()

    def _flush_batch_items(self, items: List[Dict[str, Any]],
                           baseline: Optional[Sequence[tuple]],
                           baseline_state: str = "unknown") -> None:
        """对一批已推送委托执行一次批量确认，并逐笔记录结果供引擎消费。"""
        if not items:
            return
        confirmer = self._get_confirmer()
        specs = [it["spec"] for it in items]
        #: 逐 item 认领到的委托号：_resolve_order_id 命中即记 _claimed_refs（防重复
        #: 认领），二次调用会把已认领 ref 跳过返回 ""——必须复用回调里拿到的 ref。
        resolved: Dict[int, str] = {}

        def _mk_submitted(idx, sp):
            def _sub():
                try:
                    ref = self._resolve_order_id(
                        normalize_symbol(sp.code6), sp.direction, sp.price,
                        sp.volume, attempts=1)
                except Exception:  # noqa: BLE001
                    ref = ""
                if ref:
                    resolved[idx] = ref
                return bool(ref)
            return _sub

        subs = [_mk_submitted(k, it["spec"]) for k, it in enumerate(items)]

        def _on_clicked() -> None:
            try:
                self._handle_legacy_confirm_dialog(
                    items[0].get("dialog_before") or set())
            except Exception:  # noqa: BLE001
                logger.exception("tdx 批量确认后旧式确认面板处置异常")

        mode = ("auto" if self.push_mode == TDX_PUSH_MODE_BATCH_AUTO
                else "row")
        batch_detail = ""
        if len(items) == 1:
            it = items[0]
            state = {"ref": ""}

            def _sub_one():
                ref = self._resolve_order_id(
                    normalize_symbol(it["spec"].code6), it["spec"].direction,
                    it["spec"].price, it["spec"].volume, attempts=1)
                if ref:
                    state["ref"] = ref
                    resolved[0] = ref
                return bool(ref)

            outcome = confirmer.confirm(
                specs[0], is_submitted=_sub_one, on_clicked=_on_clicked,
                baseline=baseline)
            per: List[Any] = [outcome]
            used = "single"
        elif hasattr(confirmer, "confirm_batch"):
            # 50 行翻页队列渲染/连续两帧稳定需要更长定位窗口；按批量临时放宽，
            # 结束即恢复，避免后续小批次/单笔等待被永久拉长。
            timeout_need = self._confirm_timeout_for_batch(len(items))
            old_timeout = getattr(confirmer, "timeout", None)
            if isinstance(old_timeout, (int, float)) and timeout_need > old_timeout:
                confirmer.timeout = timeout_need
            deadline = time.time() + timeout_need
            try:
                bout = confirmer.confirm_batch(
                    specs, is_submitted_list=subs, baseline=baseline,
                    mode=mode, on_clicked=_on_clicked,
                    baseline_state=baseline_state,
                    owned_baseline=(self._owned_baseline_fingerprints()
                                    if mode == "auto" else ()),
                    account_id=(str(self._account_id)
                                if mode == "auto" else ""),
                    deadline=deadline)
            finally:
                if isinstance(old_timeout, (int, float)):
                    confirmer.timeout = old_timeout
            per = list(getattr(bout, "per_spec", []) or [])
            used = str(getattr(bout, "mode_used", mode) or mode)
            batch_detail = str(getattr(bout, "detail", "") or "")
            while len(per) < len(items):
                per.append(None)
        else:
            # 兼容只实现 confirm 的注入桩/旧确认器：退回逐笔同步确认
            per = []
            for sp, sub in zip(specs, subs):
                per.append(confirmer.confirm(sp, is_submitted=sub,
                                             baseline=baseline))
            used = "serial_fallback"

        ok_n = 0
        clicked_n = 0
        for idx, (it, sp, out) in enumerate(zip(items, specs, per)):
            clicked = int(getattr(out, "clicks", 0) or 0)
            ok = bool(getattr(out, "ok", False))
            detail = (str(getattr(out, "detail", "") or "")
                      if out is not None else "批量确认未返回本笔结果")
            ref = resolved.get(idx, "")
            if not ref and (ok or clicked):
                try:
                    ref = self._resolve_order_id(
                        normalize_symbol(sp.code6), sp.direction, sp.price,
                        sp.volume, attempts=2) or ""
                except Exception:  # noqa: BLE001
                    ref = ""
            if ref:
                nowt = now_shanghai()
                self._submit_times[ref] = (nowt.strftime("%Y%m%d"),
                                           nowt.strftime("%H%M%S"))
                self._fabricated_refs.discard(ref)
            self._record_batch_result(it["key"], {
                "ok": ok, "ref": ref, "clicks": clicked,
                "detail": detail, "mode": used,
            })
            if ok:
                ok_n += 1
            if clicked > 0:
                clicked_n += 1
            logger.info(
                "tdx 批量确认结果：%s %s x%s @%s → %s%s ref=%s clicks=%d %s",
                sp.direction, sp.code6, sp.volume, sp.price,
                "ok" if ok else "FAIL", ("（已认领）" if ref else ""),
                ref or "-", clicked, detail)
        logger.info(
            "tdx 批量确认完成：%d 笔 mode=%s 成功=%d 已点击=%d %s",
            len(items), used, ok_n, clicked_n, batch_detail)

    def _record_batch_result(self, key: str, rec: Dict[str, Any]) -> None:
        with self._batch_cond:
            self._batch_results[key] = rec
            self._batch_results.move_to_end(key)
            while len(self._batch_results) > _BATCH_RESULTS_MAX:
                self._batch_results.popitem(last=False)

    def pop_batch_result(self, key: str) -> Optional[Dict[str, Any]]:
        """取走并移除一笔批量确认结果（引擎消费一次即清，防重复处理）。"""
        with self._batch_cond:
            return self._batch_results.pop(key, None)

    # ---- 「交易信号」待确认自动处置 ----

    @staticmethod
    def _pending_confirmation(res, msg: str) -> bool:
        """order_stock 是否处于「待用户确认」态。

        官方契约：Value 0=失败 / 1=待用户确认 / 2=成功。Value 缺失时按
        Msg 文案兜底（旧版本/桩实现）。
        """
        value = res.get("Value") if isinstance(res, dict) else None
        try:
            value_i = int(value) if value is not None else None
        except (TypeError, ValueError):
            value_i = None
        if value_i == 2:
            return False
        if value_i == 1:
            return True
        text = msg or ""
        return ("待用户确认" in text) or ("待确认" in text)

    def _get_confirmer(self):
        """惰性构造「交易信号」确认器（基线采集与确认共用同一实例）。"""
        if self._confirmer is None:
            from .live.tdx_signal_confirm import TdxSignalConfirmer
            self._confirmer = TdxSignalConfirmer(timeout=self._confirm_timeout)
        return self._confirmer

    def pending_row_state(self, live_order) -> Optional[str]:
        """180s 到期前复核：本单在「交易信号」窗口里是否仍停在『待发送』。

        返回 ``"pending"``（点击未生效/未报出）/ ``"absent"``（行已消失或已转
        『已发送』，视为已报出）/ ``"unknown"``（无窗口/OCR 不可判）。
        ``None`` = 本通道不支持（自动确认关闭或 LiveOrder 字段不全），调用方
        直接跳过、保持既有 expire 行为。只读截图 + OCR，不点击、不取消。
        """
        if not self._auto_confirm_dialog and not self._manual_send:
            return None
        try:
            code6 = re.sub(
                r"\D", "", str(getattr(live_order, "stock_code", "") or ""))[:6]
            if len(code6) != 6:
                return None
            trade_type = str(getattr(live_order, "trade_type", "") or "").lower()
            direction = "buy" if "buy" in trade_type else "sell"
            volume = int(getattr(live_order, "quantity", 0) or 0)
            if volume <= 0:
                return None
            created_at = getattr(live_order, "created_at", None)
            # DB created_at 为 UTC naive（SQLite CURRENT_TIMESTAMP），行时间按
            # 上海时间显示 → +8h 对齐再看秒数。
            sent_at = (created_at + timedelta(hours=8)
                       if isinstance(created_at, datetime) else None)
            return self.pending_row_state_of(
                code6, direction, volume,
                float(getattr(live_order, "price", 0) or 0), sent_at)
        except Exception:  # noqa: BLE001
            logger.exception("tdx pending_row_state 异常，按不支持（None）处理")
            return None

    def pending_row_state_of(self, code6: str, direction: str, volume: int,
                             price: float, sent_at=None) -> Optional[str]:
        """按「代码/方向/数量/价格/推送时刻」复核待发送行状态（只读，不点击）。"""
        if self._dry_run_reason and self._confirmer is None:
            return "unknown"
        try:
            from .live.tdx_signal_confirm import SignalSpec
            spec = SignalSpec(
                code6=str(code6), direction=str(direction), volume=int(volume),
                price=float(price or 0), sent_at=sent_at,
                pid=os.getpid(), entry=self.entry_tag(),
                session_id=getattr(self, "session_id", None),
            )
            return self._get_confirmer().pending_row_state(spec)
        except Exception:  # noqa: BLE001
            logger.exception("tdx pending_row_state_of 异常，按不可判处理")
            return "unknown"

    def popup_window_state(self) -> Tuple[str, str]:
        """「交易信号」窗口三态（2026-12-02）：``ready`` / ``absent`` / ``hollow``。

        - ``ready``：窗口存在且 CEF 渲染子窗口就绪 → 正常推送；
        - ``absent``：窗口不存在 → **允许推送**（窗口由 order_stock 触发创建），
          推送后由 :meth:`_wait_popup_after_push` 轮询等待；
        - ``hollow``：窗口存在但无 CEF（空壳）→ fail-closed 拒绝推送。

        reason 只在失败/留痕时使用，不弹窗、不点击。dry-run（pytest /
        TDX_DRY_RUN=1）且未注入确认器时一律 ``ready``，不碰真实 UI。
        """
        if self._dry_run_reason and self._confirmer is None:
            return "ready", ""
        try:
            conf = self._get_confirmer()
            window = conf.probe_window()
            if window is None:
                return "absent", ""
            if not window.visible:
                try:
                    conf.force_show(window)
                except Exception as exc:  # noqa: BLE001
                    return "hollow", "「交易信号」窗口不可见且无法提取到前台：%s" % exc
            if not getattr(window, "has_cef", False):
                # 2026-12-02 真机取证：客户端可能残留只有 #32770 外壳、没有
                # SubWebView/CefBrowserWindow 的「交易信号」窗口（本机 hwnd
                # 2427166 即此形态）。这种空壳可见但渲染不出任何委托行，
                # 推送后行既看不到也点不到——必须 fail-closed，不能只看「窗口在」。
                return "hollow", (
                    "「交易信号」窗口存在但没有网页渲染子窗口（CEF），当前是空壳："
                    "推送后看不到也点不到本行，已拒绝推送；请关闭该窗口后从通达信"
                    "交易界面重新打开「交易信号」（或重启交易模块）再重试")
            return "ready", ""
        except Exception as exc:  # noqa: BLE001
            return "hollow", "检测「交易信号」窗口失败：%s" % exc

    def popup_window_ready(self) -> Tuple[bool, str]:
        """兼容旧接口：``hollow`` 之外均视为可推送（absent 推后等待）。"""
        state, why = self.popup_window_state()
        return state != "hollow", why

    def _wait_popup_after_push(self) -> Tuple[bool, str]:
        """推送后等待「交易信号」窗口出现并等 CEF 就绪（上限 ``_POPUP_WAIT_TIMEOUT``）。

        返回 ``(ok, reason)``。超时返回 False，调用方必须把原因写进
        ``last_submit_state``/``last_pending_detail`` 并向上报失败，不得静默。
        """
        deadline = time.monotonic() + _POPUP_WAIT_TIMEOUT
        last = "窗口未出现"
        while True:
            try:
                conf = self._get_confirmer()
                window = conf.probe_window()
            except Exception as exc:  # noqa: BLE001
                window = None
                last = "检测窗口异常：%s" % exc
            if window is not None:
                if not window.visible:
                    try:
                        conf.force_show(window)
                    except Exception as exc:  # noqa: BLE001
                        last = "窗口已出现但无法提取到前台：%s" % exc
                if getattr(window, "has_cef", False):
                    return True, ""
                last = "窗口已出现但渲染子窗口（CEF）未就绪"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, (
                    "推送后等待 %.0fs，「交易信号」窗口仍%s；本单可能已进入客户端"
                    "待发送队列但无法确认，请人工检查窗口/委托表后处理"
                    % (_POPUP_WAIT_TIMEOUT, last))
            time.sleep(min(_POPUP_WAIT_INTERVAL, remaining))

    def find_submitted_ref(self, detail: Dict[str, object]) -> str:
        """按弹窗明细回查委托表：本单是否已被人工点过『发送』（返回委托号）。"""
        try:
            code6 = str((detail or {}).get("code") or "")
            direction = str((detail or {}).get("direction") or "buy")
            price = float((detail or {}).get("price") or 0)
            volume = int((detail or {}).get("volume") or 0)
            if len(code6) != 6 or volume <= 0:
                return ""
            self._ensure()
            return self._resolve_order_id(normalize_symbol(code6), direction,
                                          price, volume, attempts=1)
        except Exception:  # noqa: BLE001
            logger.exception("tdx 回查已发送委托异常")
            return ""

    def click_pending_popup(self, detail: Dict[str, object]) -> Dict[str, object]:
        """补点本单在「交易信号」窗口的『发送』（仅 auto_send 打开时由调用方触发）。"""
        if self._dry_run_reason and self._confirmer is None:
            return {"ok": False, "ref": "", "clicks": 0,
                    "detail": "dry-run（%s）：不驱动客户端 UI" % self._dry_run_reason}
        if not self._auto_confirm_dialog:
            return {"ok": False, "ref": "", "clicks": 0,
                    "detail": "自动点发送已关闭（chan.tdx_popup.auto_send=false）"}
        try:
            from .live.tdx_signal_confirm import SignalSpec
            sent_at = None
            raw = str((detail or {}).get("sent_at") or "")
            if raw:
                try:
                    sent_at = datetime.fromisoformat(raw)
                except ValueError:
                    sent_at = None
            spec = SignalSpec(
                code6=str(detail.get("code") or ""),
                direction=str(detail.get("direction") or "buy"),
                volume=int(detail.get("volume") or 0),
                price=float(detail.get("price") or 0),
                sent_at=sent_at, pid=os.getpid(), entry=self.entry_tag(),
                session_id=getattr(self, "session_id", None),
            )
            outcome = self._get_confirmer().confirm(spec)
            ref = ""
            if outcome.ok:
                ref = self._resolve_order_id(
                    normalize_symbol(spec.code6), spec.direction,
                    spec.price, spec.volume, attempts=2)
            return {"ok": bool(outcome.ok and ref), "ref": ref,
                    "clicks": int(outcome.clicks), "detail": outcome.detail}
        except Exception as exc:  # noqa: BLE001
            logger.exception("tdx 补点发送异常")
            return {"ok": False, "ref": "", "clicks": 0, "detail": str(exc)}

    def cancel_pending_popup(self, detail: Dict[str, object]) -> Dict[str, object]:
        """撤掉本单在「交易信号」窗口里未发送的残留行（14:50 放弃时点用）。

        只在「代码+方向+数量+价格+时间」唯一命中一行时点击该行『取消』，
        命中不了就如实返回失败原因（绝不对坐标做猜测，避免误撤他人委托）。
        """
        if self._dry_run_reason and self._confirmer is None:
            return {"ok": False, "clicks": 0,
                    "detail": "dry-run（%s）：不驱动客户端 UI，未点击任何行"
                              % self._dry_run_reason}
        try:
            from .live.tdx_signal_confirm import SignalSpec
            sent_at = None
            raw = str((detail or {}).get("sent_at") or "")
            if raw:
                try:
                    sent_at = datetime.fromisoformat(raw)
                except ValueError:
                    sent_at = None
            spec = SignalSpec(
                code6=str(detail.get("code") or ""),
                direction=str(detail.get("direction") or "buy"),
                volume=int(detail.get("volume") or 0),
                price=float(detail.get("price") or 0),
                sent_at=sent_at, pid=os.getpid(), entry=self.entry_tag(),
                session_id=getattr(self, "session_id", None),
            )
            if len(spec.code6) != 6 or spec.volume <= 0:
                return {"ok": False, "clicks": 0,
                        "detail": "待发送明细不完整，无法唯一匹配取消（需人工核对）"}
            out = self._get_confirmer().cancel(spec)
            return {"ok": bool(out.ok), "clicks": int(out.clicks),
                    "detail": out.detail}
        except Exception as exc:  # noqa: BLE001
            logger.exception("tdx 取消待发送行异常")
            return {"ok": False, "clicks": 0, "detail": "取消待发送行异常：%s" % exc}

    def _confirm_pending_order(self, symbol: str, direction: str, price: float,
                               vol: int, code6: str, sent_at, dialog_before,
                               msg: str, baseline=()):
        """点掉「交易信号」窗口本次委托行的『发送』并等委托表认领。

        返回 (order_ref, 诊断说明, 是否已点击)。order_ref 为空表示自动确认未
        成功；是否已点击用于区分「未发出任何委托」（可安全判拒单）与「已点
        但委托表尚未刷新」（不可判拒单，交由引擎保持 submitted 等认领）。
        ``baseline`` 是 order_stock 之前拍下的旧行指纹（只点之后新出现的行）。
        """
        from .live.tdx_signal_confirm import SignalSpec

        # 当日涨跌停（确认器「价格列 ROI 识别价」约束用）：复用本通道既有的
        # price_limit_bounds（最近一根已完成日线收盘 + 板块/ST/新股幅度推算，
        # 不新增取数路径），只在确认这条路径上取一次。取不到 → 0（确认器按
        # 「未知」跳过该条约束，fail-open，不因缺涨跌停价拒单）。
        limit_up = limit_down = 0.0
        try:
            bounds = self.price_limit_bounds(symbol)
        except Exception as e:  # noqa: BLE001
            logger.debug("tdx 自动确认：涨跌停取价异常，按未知处理：%s", e)
            bounds = None
        if bounds:
            _prev, limit_up, limit_down = bounds
        spec = SignalSpec(code6=code6, direction=direction, volume=int(vol),
                          price=float(price), sent_at=sent_at,
                          limit_up=float(limit_up),
                          limit_down=float(limit_down),
                          pid=os.getpid(), entry=self.entry_tag(),
                          session_id=getattr(self, "session_id", None))
        state = {"ref": ""}

        def _submitted() -> bool:
            ref = self._resolve_order_id(symbol, direction, price, vol, attempts=1)
            if ref:
                state["ref"] = ref
            return bool(ref)

        def _on_clicked() -> None:
            # 兼容仍带独立「下单确认」面板的旧形态：点『发送』后可能再弹一次
            try:
                self._handle_legacy_confirm_dialog(dialog_before)
            except Exception:  # noqa: BLE001
                logger.exception("tdx 下单后旧式确认面板处置异常")

        outcome = self._get_confirmer().confirm(
            spec, is_submitted=_submitted, on_clicked=_on_clicked,
            baseline=baseline)
        if not outcome.ok:
            logger.warning("tdx 交易信号自动确认失败：%s（%s）",
                           outcome.detail, msg or "")
        return state["ref"], outcome.detail, int(outcome.clicks) > 0

    def _handle_legacy_confirm_dialog(self, dialog_before) -> None:
        """旧版「下单确认」面板（自绘面板或新增 #32770）兜底处置。"""
        try:
            panel, _btn, _txt = self._find_confirm_panel()
        except Exception:  # noqa: BLE001
            panel = None
        if panel is not None:
            self._confirm_order_dialog(dialog_before, timeout=2.0)
            return
        try:
            from pywinauto import Desktop
            dlg, btn = self._pick_confirm_dialog(
                Desktop(backend="win32").windows(), dialog_before)
        except Exception:  # noqa: BLE001
            return
        if dlg is None or btn is None:
            return
        try:
            btn.click_input()
        except Exception:  # noqa: BLE001
            self._confirm_order_dialog(dialog_before, timeout=2.0)
