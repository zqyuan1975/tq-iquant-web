"""委托「状态说明」口径（deferred 等）：与「错误」分开，灰/蓝展示。

放在引擎侧独立模块，供 live_service（REST 序列化）与 live_engine（运行中
会话的待放行列表、SSE order 事件）共用，避免两侧口径漂移或循环导入。

历史包袱：等待提示曾被写进 ``error_message``（``waiting_first_bar:since=…``），
前端把它当错误红字显示。这里统一在读取时剥离，库里旧行无需回填。
"""
import re
from datetime import datetime
from typing import Optional

#: 历史遗留状态标记（见模块 docstring）
STATUS_MARKER_RE = re.compile(r"\s*waiting_first_bar:since=[^;\s]+;?")


def strip_status_markers(raw: Optional[str]):
    """剥掉 error_message 里的历史「等待」标记，返回 (纯错误文案, 等待起点)。"""
    text = str(raw or "")
    m = STATUS_MARKER_RE.search(text)
    since = None
    if m:
        since = m.group(0).strip().rstrip(";").split("=", 1)[-1]
        text = STATUS_MARKER_RE.sub("", text)
    return text.strip().strip(";").strip(), since


def order_status_note(o) -> Optional[dict]:
    """deferred 单的「状态说明」（不是错误）：``{code, text, date}``。

    - 保护窗 → 「保护窗暂缓（15:10 后恢复）」（与预警信号状态列同口径）
    - 日线级（bar 标签 00:00）→ 「等 T+1 开盘（信号日 YYYY-MM-DD）」
    - 分钟级 → 「等待首根 1m bar（信号 YYYY-MM-DD HH:MM）」
    非 deferred/blocked_window 一律返回 None（错误列留空）。
    """
    status = str(getattr(o, "status", "") or "").lower()
    raw = str(getattr(o, "error_message", "") or "")
    if status not in ("deferred", "blocked_window"):
        return None
    if "advance_residual_requeue:" in raw:
        # P1-1：提前信号残量次日续做（开关开启且当日提前轮委托未成交时产生）。
        # 这是「处置结果说明」而非错误，与保护窗/等首根 bar 同口径给灰角标。
        bar = getattr(o, "bar_time", None)
        return {"code": "advance_residual_next_auction",
                "text": "提前信号残量续做：次日 09:15 集合竞价补报（仅一次）",
                "date": bar.date().isoformat() if bar is not None else None}
    _, since = strip_status_markers(raw)
    bar = getattr(o, "bar_time", None)
    if "保护窗" in raw or status == "blocked_window":
        return {"code": "deferred_protected_window",
                "text": "保护窗暂缓（15:10 后恢复）",
                "date": bar.date().isoformat() if bar is not None else None}
    # 信号时点为当日 00:00 = 日线级委托（回测口径按下一根日线 open 成交）
    daily = (bar is not None
             and (bar.hour, bar.minute, bar.second) == (0, 0, 0))
    if daily:
        day = bar.date().isoformat()
        return {"code": "deferred_daily_next_open",
                "text": "等 T+1 开盘（信号日 %s）" % day, "date": day}
    since_text = since
    if not since_text and bar is not None:
        since_text = bar.strftime("%Y-%m-%dT%H:%M")
    if since_text:
        try:
            since_text = datetime.fromisoformat(since_text).strftime(
                "%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return {"code": "deferred_waiting_first_bar",
            "text": ("等待首根 1m bar" +
                     ("（信号 %s）" % since_text if since_text else "")),
            "date": bar.date().isoformat() if bar is not None else None}


#: TQ 收盘保护窗拒绝文案的特征词（历史 failed 行只留下自然语言错误，无状态码）
PROTECTED_WINDOW_MARKERS = (
    "保护窗", "保护窗口", "实盘辅助 TQ", "收盘保护",
)


def is_protected_window_error(text: Optional[str]) -> bool:
    """错误文案是否来自 TQ 收盘保护窗（14:55–15:10）拒绝。

    保护窗暂缓是「可重试」而非失败；旧版本进程把这类拒绝落成 ``status=failed``
    （见 2026-11-30 15:07 的 17 条信号），只能靠文案识别后按暂缓口径处理。
    """
    raw = str(text or "")
    return any(marker in raw for marker in PROTECTED_WINDOW_MARKERS)


def signal_status_note(status: Optional[str], alert_status: Optional[str],
                       alert_error: Optional[str]) -> Optional[dict]:
    """预警信号的「状态说明」（非错误），与委托状态说明同口径。

    - 新版本 ``blocked_window`` → 保护窗暂缓；
    - 旧版本遗留的 ``failed`` + 保护窗文案 → 同样是暂缓（可被补推捞起），
      不能继续显示成红色「推送失败」。
    其余状态返回 None（错误列只在确有错误时出现）。
    """
    st = str(status or "").lower()
    ast = str(alert_status or "").lower()
    if st == "blocked_window" or ast == "blocked_window":
        return {"code": "signal_blocked_window",
                "text": "保护窗暂缓（15:10 后自动补推）"}
    if (st == "failed" or ast == "failed") and is_protected_window_error(alert_error):
        # 不承诺补推时点：当日行会被 retry_blocked 捞起，跨日行按旧记录保留原样。
        return {"code": "signal_blocked_window_legacy",
                "text": "保护窗暂缓（旧版记录）"}
    return None
