"""外部信号注入源 — 通达信条件预警文本文件信号源（0011 外部信号注入链路）。

通达信客户端「条件预警」可配置公式触发时动态输出文本文件（GBK 编码、CRLF、
追加写入、制表符分隔，每行一条，行尾常带一个多余 TAB）：

    当前版本（真机样本 tjyj.txt / BDXH.txt，无行号列，7 列 + 现量列可缺省）：
    300456\\t赛微电子\\t2026-09-08 23:08\\t37.61\\t-2.77%\\t 5387\\t波段加仓\\t

    早期版本（带行号列，8 列，保留兼容）：
    1\\t920718\\t六合高科\\t2026-10-30 09:50\\t 9.83\\t-1.90%\\t    1\\t分时突击

平台定时增量读取（时间戳游标 + 已消费行数 + lookback 时间窗口），公式名匹配
策略后注入 signal_cache 走 Portfolio.on_bar 全套（风控/审批/在途单闸不绕过）。
所有周期公式信号均可经此链路注入——包括 1m（绕过 TQ 公式引擎 1m 返回全空的
限制）。

时间窗口模型（批次1 外部信号改造）：通达信条件预警启动时会**补齐全部历史信号**
写入文件——按行号游标处理会消费所有旧信号（旧信号股价已拉升/条件已消失，
不应交易）。改为双重过滤：

    ① 时间戳游标（_last_read_time，初始=启动时当前时间）——只处理时间 >= 游标
       的行，启动前存量（含窗口内近端补齐行）全挡；游标时间戳上再记「已消费
       行数」（_cursor_count），同一分钟内晚到的第二/第 N 行不会被 <= 判定
       静默丢弃（见 read_new_signals）；
    ② lookback 窗口（默认 300s）——晚到的陈旧行（时间 > 游标但早于
       now - lookback_seconds）不返回，信号新鲜度兜底。

本源是通道无关的：文件由外部（通达信客户端）产生，平台只读，不回写不删除。
"""
import json
import logging
import os
import re
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable, Dict, List, Optional, Set, Tuple

from .timing import now_shanghai

logger = logging.getLogger(__name__)

# 布局探测结果 = (代码列, 名称列, 时间列, 价格列, 公式名列, 最少列数)
# 当前版本：无行号列（真机样本 300456\t赛微电子\t2026-09-08 23:08\tt...）
_LAYOUT_PLAIN = (0, 1, 2, 3, 6, 7)
# 早期版本：首列行号、次列代码（8 列）
_LAYOUT_LEGACY = (1, 2, 3, 4, 7, 8)
# 代码列：6 位纯数字 / 600000.SH / SH600000 / SH.600000（大小写均可）
_SYMBOL_RE = re.compile(
    r"^(?:(?P<pre>SH|SZ|BJ)[.:]?)?(?P<digits>\d{6})"
    r"(?:[.:]?(?P<post>SH|SZ|BJ))?$", re.IGNORECASE)


def extract_code6(text) -> Optional[str]:
    """从代码单元格提取 6 位数字码；支持 SH600000 / 600000.SH / 600000。"""
    raw = str(text or "").strip().upper()
    m = _SYMBOL_RE.match(raw)
    return m.group("digits") if m else None


def _decode_signal_bytes(raw: bytes) -> str:
    """预警文件字节解码：UTF-8/UTF-8 BOM 优先，失败回落 GBK（兼容通达信默认输出）。

    背景：通达信客户端写 GBK，但“其他方式生成”的预警文本常见 UTF-8；旧实现
    固定 GBK errors=replace，会把 UTF-8 中文公式名解成乱码 → 匹配不到策略且无告警。
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gbk")
    except UnicodeDecodeError:
        return raw.decode("gbk", errors="replace")
_TIME_FORMATS = (
    "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M", "%Y/%m/%d %H:%M:%S",
)
# 单次读取上限：正常预警文件全天不过数百 KB；超过该值只读尾部（防误配成日志
# 等大文件时每 5s 全量读盘）。尾部首个半行丢弃。
_MAX_READ_BYTES = 4 * 1024 * 1024
# 坏行告警去重上限（独立轮询 5s 一次，不去重会刷屏）
_MAX_WARNED_LINES = 50


def _exchange_for(code: str) -> str:
    """6 位代码推断交易所后缀（与 tdx_tq_dispatcher._exchange_for / live_service
    _normalize_external_symbol 同口径：92→BJ（北交所新股段）、11→SH（沪可转债）、
    6/5/9→SH、4/8→BJ、其余→SZ）。"""
    if code.startswith("92"):
        return "BJ"
    if code.startswith("11"):
        return "SH"
    if code.startswith(("6", "5", "9")):
        return "SH"
    if code.startswith(("4", "8")):
        return "BJ"
    return "SZ"


def normalize_external_symbol(code: str) -> str:
    """预警文件 6 位代码 → 平台统一带后缀格式（920718 → 920718.BJ）。

    已带后缀原样返回；非 6 位数字且无后缀返回空串（调用方丢弃该行）。
    """
    raw = str(code or "").strip().upper()
    m = _SYMBOL_RE.match(raw)
    if not m:
        return ""
    code6 = m.group("digits")
    suffix = (m.group("post") or m.group("pre") or "").upper()
    if suffix:
        return "%s.%s" % (code6, suffix)
    return "%s.%s" % (code6, _exchange_for(code6))


def _detect_layout(cols: List[str]):
    """按首列探测列布局：首列是 6 位代码 → 当前版本（无行号）；
    首列是纯数字行号且次列是 6 位代码 → 早期版本（带行号）。"""
    if len(cols) >= _LAYOUT_PLAIN[5] and extract_code6(cols[0]):
        return _LAYOUT_PLAIN
    if (len(cols) >= _LAYOUT_LEGACY[5] and cols[0].isdigit()
            and extract_code6(cols[1])):
        return _LAYOUT_LEGACY
    return None


def _looks_like_header(cols: List[str]) -> bool:
    """表头行识别：通达信部分版本会在文件首行输出「代码 名称 …」表头。

    只做宽松匹配（避免把股票名含「代码」的极端行当表头：还要求该行时间列
    解析失败/不存在）。表头跳过不告警（避免每轮刷 WARNING）。
    """
    head = "\t".join(cols[:3])
    return ("代码" in head or "名称" in head or "预警" in head) and (
        len(cols) < 4 or not any(
            _parse_time_text(c) for c in cols[2:4]))


def _parse_time_text(text: str) -> Optional[datetime]:
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_columns(cols: List[str]) -> Tuple[Optional[Dict], Optional[Tuple[str, str]]]:
    """列数组 → (信号 dict | None, (原因类别, 告警文案) | None)。

    只做纯解析，不判断公式名/新鲜度（供文件源与工作台预览共用同一套口径）。
    失败原因类别沿用文件源告警去重键：列数/代码、代码、时间、价格；表头行为
    ``("header", "")``，调用方静默跳过。
    """
    layout = _detect_layout(cols)
    if layout is None:
        if _looks_like_header(cols):
            return None, ("header", "")
        return None, (
            "列数/代码",
            "列数不足或代码列无效（%d 列，首列 %r）" % (len(cols), cols[0]),
        )
    code_idx, name_idx, time_idx, price_idx, formula_idx, _min_cols = layout
    code = extract_code6(cols[code_idx])
    if not code or len(code) != 6:
        return None, ("代码", "代码无效（%r）" % cols[code_idx])
    ts = _parse_time_text(cols[time_idx])
    if ts is None:
        return None, ("时间", "时间解析失败（%r）" % cols[time_idx])
    try:
        price = Decimal(cols[price_idx])
    except InvalidOperation:
        return None, ("价格", "价格解析失败（%r）" % cols[price_idx])
    return {
        "code": code,
        "name": cols[name_idx],
        "time": ts,
        "price": price,
        "formula_name": cols[formula_idx],
        "raw": "\t".join(cols),
    }, None


#: 预览行的处置标记（工作台展示用；与台账 status 不同——这里是「会不会导入」）
PREVIEW_OK = "ok"
PREVIEW_BLANK = "blank"
PREVIEW_HEADER = "header"
PREVIEW_PARSE_ERROR = "parse_error"
PREVIEW_FORMULA_MISMATCH = "formula_mismatch"
# XB-2：公式名没有命中任何「来源=外部文件」的绑定（区别于「未匹配已配置公式」）
PREVIEW_UNBOUND_FORMULA = "unbound_formula"
PREVIEW_STALE = "stale"
PREVIEW_DUPLICATE = "duplicate"
PREVIEW_NOT_TODAY = "not_today"

# P1-5（2026-12-24）：被丢弃行留台账的状态值（写入 live_external_signals.status，
# 只是新字符串值，无需模型/迁移）。stale = 被 lookback 新鲜度窗口挡掉；
# not_read = 行不可解析（编码/列数/时间格式问题），此前只有 WARNING 日志零痕迹。
DROP_STALE = "stale"
DROP_NOT_READ = "not_read"
DROP_REASON_TEXT = {
    DROP_STALE: "晚到行被 lookback 新鲜度窗口挡掉（早于 now − lookback）",
    DROP_NOT_READ: "预警行不可解析（编码/列数/时间格式），本轮未读取",
}
# 单轮最多留档的丢弃行数（防坏文件/大文件把台账写爆；超出部分仍只记日志）。
_DROP_MAX_PER_READ = 50


def preview_signal_text(
    text: str,
    formula_names: Set[str],
    now: Optional[datetime] = None,
    lookback_seconds: int = 300,
    known_keys: Optional[Set[Tuple[str, str, datetime, str]]] = None,
    bindings: Optional[List[Dict]] = None,
) -> List[Dict]:
    """只读解析一段预警文本（不读盘、不写库、无副作用），逐行返回处置结论。

    ``known_keys`` 为已入库唯一键 ``(code, formula_name, signal_time, direction)``
    集合（direction 未知时用空串），用于提示「已导入过」。``now`` 为空时不做
    新鲜度/当日判定（纯格式预览）。

    ``bindings``（XB-2）为会话的外部信号绑定清单；非空时以「是否命中绑定」
    判定：未命中的行给 ``unbound_formula``（区别于旧口径的「未匹配已配置公式」），
    原因里带可用绑定清单。为空时完全沿用旧口径（公式名集合匹配）。
    """
    binding_list = list(bindings or [])
    if binding_list:
        names = {
            str(b.get("formula_name") or "") for b in binding_list
            if b.get("formula_name")
        }
    else:
        names = set(formula_names or ())
    rows: List[Dict] = []
    for idx, raw in enumerate(text.splitlines(), 1):
        line = raw.strip().lstrip("﻿").strip()
        row = {"line_no": idx, "raw": raw, "status": PREVIEW_OK, "reason": "",
               "code": None, "name": None, "time": None, "price": None,
               "formula_name": None}
        if not line:
            row.update(status=PREVIEW_BLANK, reason="空行")
            rows.append(row)
            continue
        cols = [c.strip() for c in line.split("\t")]
        sig, err = _parse_columns(cols)
        if err is not None:
            kind, msg = err
            if kind == "header":
                row.update(status=PREVIEW_HEADER, reason="表头行，跳过")
            else:
                row.update(status=PREVIEW_PARSE_ERROR, reason=msg or kind)
            rows.append(row)
            continue
        row.update(
            code=sig["code"], name=sig["name"], time=sig["time"],
            price=sig["price"], formula_name=sig["formula_name"],
        )
        if sig["formula_name"] not in names:
            if binding_list:
                row.update(
                    status=PREVIEW_UNBOUND_FORMULA,
                    reason="未绑定公式：公式名「%s」未命中任何外部文件绑定"
                           "（可用绑定：%s）"
                           % (sig["formula_name"],
                              "、".join(
                                  "%s[%s/%s]" % (
                                      b.get("formula_name"),
                                      "买" if b.get("direction") == "buy"
                                      else (b.get("direction") or "—"),
                                      b.get("period") or "—")
                                  for b in binding_list) or "无"),
                )
            else:
                row.update(
                    status=PREVIEW_FORMULA_MISMATCH,
                    reason="公式名「%s」不在本会话任何策略的公式中（会话公式：%s）"
                           % (sig["formula_name"],
                              "、".join(sorted(names)) if names else "无"),
                )
        elif now is not None and sig["time"].date() != now.date():
            row.update(
                status=PREVIEW_NOT_TODAY,
                reason="非当日信号（%s），不导入" % sig["time"].strftime("%Y-%m-%d"),
            )
        elif now is not None and sig["time"] < now - timedelta(
                seconds=max(0, int(lookback_seconds))):
            row.update(
                status=PREVIEW_STALE,
                reason="早于新鲜度窗口（%d 秒），按文件源口径不交易"
                       % max(0, int(lookback_seconds)),
            )
        elif known_keys and (sig["code"], sig["formula_name"], sig["time"], ""
                             ) in known_keys:
            row.update(status=PREVIEW_DUPLICATE,
                       reason="该信号已导入过（同代码+公式+信号时间）")
        rows.append(row)
    return rows


class ExternalSignalFileSource:
    """通达信条件预警文本文件信号源。

    定时读取预警文件 → 解析（时间戳游标 + lookback 窗口增量）→ 返回新信号列表。
    文件由通达信客户端条件预警功能动态输出（追加写入），游标语义适配增量：
    每轮只消费晚于游标的时间窗口内新行，旧行不再重放。公式名不在
    strategy_formula_names 集合中的行不返回（文件里可能混有其它公式的预警）。
    """

    def __init__(
        self,
        file_path: str,
        strategy_formula_names: Set[str],
        lookback_seconds: int = 300,
        clock: Optional[Callable[[], datetime]] = None,
        state_path: Optional[str] = None,
    ):
        self._path = file_path
        self._formula_names = set(strategy_formula_names or ())
        self._lookback_seconds = max(0, int(lookback_seconds))
        # 默认时钟统一走上海时区（引擎/界面均用 now_shanghai）；旧默认
        # datetime.now 在 UTC 服务器上会与文件内上海时间差 8 小时，导致游标/
        # lookback 全失效。
        self._clock = clock or now_shanghai
        # 时间戳游标：首次启动（无历史状态）= 启动时当前时间，把通达信启动补齐
        # 的历史存量行挡掉（宁漏不重）；同日重启可从 state_path 持久化状态恢复
        # 到上轮游标，停机期间写入的新行不丢（见 _load_state/read_new_signals）。
        self._last_read_time: datetime = self._clock()
        # 游标时间戳上的「已消费行数」：文件只追加、每轮全量重读，同一分钟内
        # 晚到的第二行若只按时间（<= 游标）判定会被静默丢弃。改为：时间 == 游标
        # 的行按出现顺序跳过前 _cursor_count 条（已消费），其余全是新行。
        self._cursor_count: int = 0
        # 文件缺失告警去重：只在「存在 → 缺失」状态跳变时打一条 WARNING，
        # 避免每轮 tick 刷屏，同时让填错路径可见（不再静默当无信号）。
        self._missing_warned = False
        # 无变化跳过：独立轮询 5s 一次，size+mtime_ns 未变则不读盘不解析。
        self._last_stat: Optional[Tuple[int, int]] = None
        # 坏行告警去重（同一行同一原因只告警一次，防 5s 轮询刷屏）
        self._warned_lines: Set[Tuple[str, str]] = set()
        # 末段无换行（其他工具一次性生成的文件常无结尾换行）：先挂起，下一轮
        # stat 未变（确认写稳定）再消费，不再“永远不消费”。
        self._tail_pending: Optional[str] = None
        self._tail_flushed = False
        # P1-5（2026-12-24）：本轮被丢弃的行（留台账用，供「今日丢弃 N 条」可见）。
        # 每轮重置；元素 = {code,name,formula_name,time,price,raw,drop_reason}，
        # drop_reason 取 DROP_STALE（lookback 新鲜度窗口挡掉）/ DROP_NOT_READ
        # （行不可解析）。只记录、不影响返回的信号集合。
        self.last_dropped: List[Dict] = []
        # XB-2：本轮「公式名未命中任一配置公式」的行（未绑定公式告警用）。
        # 只记录、不返回（返回集合与改前一致）；引擎据此按「未绑定公式」告警。
        self.last_unmatched: List[Dict] = []
        self._unmatched_seen: Set[Tuple[str, str, datetime]] = set()
        # 不可解析行去重（同一行同一原因每天只留一条台账，防 5s 轮询刷屏）
        self._not_read_seen: Set[str] = set()
        # 游标持久化：重启恢复用（不写信号文件同目录，避免污染通达信输出目录）
        self._state_path = state_path
        if self._state_path:
            self._load_state()
            # 初始游标落盘：即使重启前尚无新信号，重启后也能从此刻续读，
            # 不会因“无状态”退回首次启动的 now 屏蔽窗口。
            self._save_state()

    def read_new_signals(self) -> List[Dict]:
        """增量读取新信号行，解析为标准化信号 dict 列表。

        返回: [{"code": "920718", "name": "六合高科", "time": datetime,
                "price": Decimal("9.83"), "formula_name": "分时突击"}]
        （code 为文件中的 6 位原码，带后缀归一由引擎注入时完成。）

        双重过滤（批次1）：
        ① 时间戳游标——时间 < _last_read_time 的行已消费；时间 == 游标时按
           出现顺序跳过前 _cursor_count 条（同一分钟内更早读到的行），其余
           视为新行（同一分钟晚到的第二/第 N 行不再丢失）；
        ② lookback 窗口——只返回 signal_time >= now - lookback_seconds 的信号。
        游标推进：本轮文件全部可解析行中最晚 signal_time（单调不回退，防补齐
        旧行把游标拉回过去），同时记下该时间戳上的行数。编码 GBK（通达信
        输出）。解析失败的行跳过 + warning 留痕。

        去重不在本层做：文件不含买卖方向（方向由策略公式信号配置决定），
        同代码同日可能先出买入、后出卖出行。引擎按信号槽（代码 + 交易日 +
        方向 + 周期/公式）分阶段去重——未注入前以最新一条为准，注入后同槽只
        留档（superseded）不重下，本层只保证「不重读已消费的行」。
        """
        now = self._clock()
        cutoff = now - timedelta(seconds=self._lookback_seconds)
        lines = self._read_complete_lines()
        if lines is None:
            self._tail_flushed = False
            self.last_dropped = []
            self.last_unmatched = []
            return []  # 文件 size+mtime 未变：本轮跳过读盘与解析
        tail_flushed = self._tail_flushed
        self._tail_flushed = False
        parsed: List[Dict] = []
        dropped: List[Dict] = []
        unmatched: List[Dict] = []
        for raw in lines:
            line = raw.strip().lstrip("﻿").strip()
            if not line:
                continue  # 空行
            sig = self._parse_line(line)
            if sig is not None and sig["formula_name"] not in self._formula_names:
                # XB-2：公式名不在本会话任何策略公式中——不返回（行为不变），
                # 但记入 last_unmatched 供引擎按「未绑定公式」告警（去重、限量）。
                key = (str(sig.get("formula_name") or ""),
                       "%s|%s" % (sig.get("code"), sig.get("time")), sig["time"])
                if key not in self._unmatched_seen and len(unmatched) < _MAX_WARNED_LINES:
                    self._unmatched_seen.add(key)
                    unmatched.append(sig)
                continue
            if sig is not None:
                parsed.append(sig)
            elif line not in self._not_read_seen and len(dropped) < _DROP_MAX_PER_READ:
                # P1-5：不可解析行留台账（此前只有 WARNING 日志、零痕迹）。
                # 同一行每天只记一条，避免 5s 轮询把坏行刷爆台账。
                self._not_read_seen.add(line)
                dropped.append({
                    "code": None, "name": None, "formula_name": None,
                    "time": now, "price": None, "raw": line[:1000],
                    "drop_reason": DROP_NOT_READ,
                })
        # 游标时间戳及之后每个时间戳的行数：同一分钟多行靠「已消费行数」区分新旧
        counts: Dict[datetime, int] = {}
        latest = self._last_read_time
        for sig in parsed:
            ts = sig["time"]
            if ts < self._last_read_time:
                continue
            counts[ts] = counts.get(ts, 0) + 1
            if ts > latest:
                latest = ts
        signals: List[Dict] = []
        seen_at_cursor = 0
        added_same_cursor = 0
        same_minute_rows = 0
        for sig in parsed:
            ts = sig["time"]
            if ts < self._last_read_time:
                continue  # ① 早于游标：已消费（含启动前存量行）
            if ts == self._last_read_time:
                seen_at_cursor += 1
                if not tail_flushed and seen_at_cursor <= self._cursor_count:
                    continue  # 该时间戳此前的行已消费过（全量重读去重）
                # ② lookback 窗口：晚到的陈旧行不交易（股价已拉升/条件已消失）
                if ts < cutoff:
                    dropped.append(dict(sig, drop_reason=DROP_STALE))
                    continue
                signals.append(sig)
                added_same_cursor += 1
                same_minute_rows += 1
                continue
            # ② 时间晚于游标的新行同样受 lookback 新鲜度约束
            if ts < cutoff:
                dropped.append(dict(sig, drop_reason=DROP_STALE))
                continue
            signals.append(sig)
        if same_minute_rows:
            logger.info(
                "external signal same-minute row consumed: %d row(s) at %s "
                "(file %s)",
                same_minute_rows,
                self._last_read_time.strftime("%Y-%m-%d %H:%M"),
                self._path,
            )
        # 游标单调推进 = 文件中最晚信号时间；行数 = 该时间戳在文件中的总行数
        # （含本轮被 lookback 挡掉的，避免下一轮把它们当新行再判一次）。
        prev_cursor, prev_count = self._last_read_time, self._cursor_count
        if latest == prev_cursor:
            new_count = prev_count + added_same_cursor
        else:
            new_count = counts.get(latest, 0)
        self._last_read_time = latest
        self._cursor_count = new_count
        if ((self._last_read_time, self._cursor_count)
                != (prev_cursor, prev_count)):
            self._save_state()
        # P1-5：本轮丢弃行（stale / not_read）交给引擎留台账 + 计数，仅供观测；
        # 返回的 signals 集合与改前的判定完全一致。
        self.last_dropped = dropped[:_DROP_MAX_PER_READ]
        # XB-2：本轮未命中配置公式的行（引擎按「未绑定公式」告警，不改返回集合）
        self.last_unmatched = unmatched
        return signals

    def reset_daily(self):
        """每日重置：时间戳游标归位当日 00:00（方向去重集合由引擎维护并同步清空）。

        旧实现归位 `clock()`（重置时刻），长跑会话跨日后首个 tick 偏晚（休眠/
        暂停）会把开盘前已写入的预警行全部跳过；改为当日零点，当日所有行都
        进入 lookback/交易时段闸判定，不再因重置时刻被静默吞掉。
        """
        now = self._clock()
        self._last_read_time = datetime.combine(now.date(), time.min)
        self._cursor_count = 0
        self._tail_pending = None
        self._unmatched_seen.clear()
        self.last_unmatched = []
        # 强制下一轮重读：文件内容未变（size+mtime 同）也要重新按新游标判定
        self._last_stat = None
        self._save_state()

    # ------------------------------------------------------------------
    # 游标持久化（同会话重启不丢停机期间信号；首次启动无状态仍宁漏不重）
    def _load_state(self) -> None:
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                return
            if state.get("path") != self._path:
                return
            cursor = state.get("cursor")
            if not isinstance(cursor, str):
                return
            dt = datetime.fromisoformat(cursor)
            if dt > self._clock():
                return  # 时钟回拨/坏状态不信任
            count = state.get("cursor_count")
            self._last_read_time = dt
            self._cursor_count = max(0, int(count or 0))
            logger.info(
                "external signal cursor restored: %s cursor=%s rows=%d (file %s)",
                self._state_path, dt.strftime("%Y-%m-%d %H:%M"), self._cursor_count,
                self._path,
            )
        except FileNotFoundError:
            return
        except Exception:  # noqa: BLE001 — 坏状态文件忽略，按首次启动处理
            logger.warning(
                "外部信号游标状态读取失败（按首次启动处理）：%s",
                self._state_path, exc_info=True)

    def _save_state(self) -> None:
        if not self._state_path:
            return
        try:
            d = os.path.dirname(self._state_path)
            if d:
                os.makedirs(d, exist_ok=True)
            tmp = "%s.tmp.%d" % (self._state_path, os.getpid())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({
                    "path": self._path,
                    "cursor": self._last_read_time.isoformat(),
                    "cursor_count": int(self._cursor_count),
                    "saved_at": self._clock().isoformat(),
                }, f, ensure_ascii=False)
            os.replace(tmp, self._state_path)
        except Exception:  # noqa: BLE001 — 状态保存失败不影响读信号
            logger.warning(
                "外部信号游标状态保存失败（忽略）：%s",
                self._state_path, exc_info=True)

    # ------------------------------------------------------------------
    # 只读状态（GET 会话详情的 signal_source 用；不暴露可变内部状态）
    @property
    def path(self) -> str:
        return self._path

    @property
    def formula_names(self) -> Set[str]:
        return set(self._formula_names)

    @property
    def last_read_time(self) -> datetime:
        return self._last_read_time

    @property
    def cursor_rows(self) -> int:
        return self._cursor_count

    # ------------------------------------------------------------------
    def _read_complete_lines(self) -> Optional[List[str]]:
        """读文件并按 \n 切行；兼容 GBK / UTF-8（含 BOM）。

        无变化（size+mtime 未变）直接返回 None 跳过解析；文件末尾无换行时先挂起，
        下一轮 stat 未变（写稳定）再把末段作为完整行消费——兼容其他工具一次性
        生成且无结尾换行的预警文件（旧实现永远不消费该行）。
        文件不存在/读失败 → 空列表（fail-closed：无信号即不下单）。
        返回 None = 本轮无需重新解析。文件超过 _MAX_READ_BYTES 只读尾部并丢弃
        首个不完整行。
        """
        try:
            with open(self._path, "rb") as f:
                st = os.fstat(f.fileno())
                size = st.st_size
                stat_key = (size, st.st_mtime_ns)
                prev_size = self._last_stat[0] if self._last_stat else 0
                if self._last_stat is not None and stat_key == self._last_stat:
                    if self._tail_pending:
                        line = self._tail_pending
                        self._tail_pending = None
                        self._tail_flushed = True
                        return [line]
                    return None
                if self._last_stat is not None and size < prev_size:
                    # 文件被截断/重建（通达信重启换文件、手工清空等）：游标保留，
                    # 早于游标的行不再消费——宁漏不重（重放旧信号会重复下单）。
                    logger.warning(
                        "外部信号文件被截断/重建（%d → %d 字节），保留时间戳游标，"
                        "仅消费游标之后的新行：%s",
                        prev_size, size, self._path,
                    )
                if size > _MAX_READ_BYTES:
                    self._warn_bad_line(
                        "size_cap",
                        "外部信号文件超过单次读取上限（%d 字节），仅读尾部 %d 字节：%s"
                        % (size, _MAX_READ_BYTES, self._path),
                    )
                    f.seek(size - _MAX_READ_BYTES)
                    raw = f.read()
                    nl = raw.find(b"\n")
                    raw = raw[nl + 1:] if nl >= 0 else b""
                else:
                    raw = f.read()
                self._last_stat = stat_key
        except FileNotFoundError:
            self._last_stat = None
            self._tail_pending = None
            if not self._missing_warned:
                self._missing_warned = True
                logger.warning(
                    "外部信号文件不存在（等待通达信条件预警输出，后续同状态不再告警）：%s",
                    self._path,
                )
            return []
        except OSError:
            self._last_stat = None
            self._tail_pending = None
            logger.warning("外部信号文件读取失败：%s", self._path, exc_info=True)
            return []
        if self._missing_warned:
            self._missing_warned = False
            logger.info("外部信号文件已出现，恢复读取：%s", self._path)
        try:
            text = _decode_signal_bytes(raw)
        except Exception:  # noqa: BLE001 — 解码兜底
            logger.warning("外部信号文件解码失败：%s", self._path, exc_info=True)
            return []
        parts = text.split("\n")
        if text.endswith("\n"):
            self._tail_pending = None
            parts = parts[:-1]
        else:
            tail = parts[-1] if parts else ""
            self._tail_pending = tail if tail.strip() else None
            parts = parts[:-1]
        parts = [p.rstrip("\r") for p in parts]
        return parts

    def _warn_bad_line(self, reason: str, message_or_line: str) -> None:
        """坏行/异常状态告警去重：同一 (原因, 内容) 只告警一次（5s 轮询不刷屏）。

        去重集合有上限，超过后清空重来（避免长跑累积；清空后最多再告警一轮）。
        """
        key = (reason, message_or_line)
        if key in self._warned_lines:
            return
        if len(self._warned_lines) >= _MAX_WARNED_LINES:
            self._warned_lines.clear()
        self._warned_lines.add(key)
        if reason == "size_cap":
            logger.warning(message_or_line)
        else:
            logger.warning("外部信号行%s，跳过：%r", message_or_line, key[1])

    @staticmethod
    def _detect_layout(cols: List[str]):
        """按首列探测列布局（见模块级 _detect_layout：文件源与预览共用）。"""
        return _detect_layout(cols)

    @staticmethod
    def _looks_like_header(cols: List[str]) -> bool:
        """表头行识别（见模块级 _looks_like_header：文件源与预览共用）。"""
        return _looks_like_header(cols)

    @staticmethod
    def _parse_time(text: str) -> Optional[datetime]:
        return _parse_time_text(text)

    def _parse_line(self, line: str):
        """单行解析：布局探测 → 代码 6 位 → 时间/价格解析。
        任何一步失败返回 None（跳过 + warning，去重）。解析口径与工作台预览
        共用 ``_parse_columns``，保证「预览通过 = 文件源能读」。
        公式名过滤不在此层：``read_new_signals`` 负责区分「未命中配置公式」
        （记入 last_unmatched 供「未绑定公式」告警），返回集合与改前一致。"""
        cols = [c.strip() for c in line.split("\t")]
        sig, err = _parse_columns(cols)
        if err is not None:
            kind, msg = err
            if kind != "header":
                self._warn_bad_line(kind, msg)
            return None
        return sig
