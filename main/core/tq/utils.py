import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from core.config import load_config

from .gate import (  # noqa: F401 — 统一出口，既有 `from core.tq.utils import ...` 不变
    GATE,
    P0,
    P1,
    P2,
    P3,
    PRIORITY_NAMES,
    TDXConnectionError,
    TDXLockTimeout,
    TdxFetchTimeout,
    TdxTaskBlocked,
    current_priority,
    gate_config,
    gate_status,
    p2_fetch_timeout_seconds,
    parse_priority,
    tdx_priority,
)

logger = logging.getLogger(__name__)


# 向后兼容：旧代码/测试引用 `utils._tdx_lock`（.locked()）。闸本体提供同一接口。
_tdx_lock = GATE
# 单例初始化专用锁：与通道闸分开，避免「已持闸的调用方再进 get_tq()」时自锁死。
# tqcenter 非线程安全，initialize 必须串行。
_init_lock = threading.Lock()
_tq = None
_tq_initialized = False

# ---- 通达信进程重启自动握手（2026-11-28 审计新增） ----
# 通达信交易日 8:50–9:05 有初始化流程，进程可能重启（PID 变化）→ tqcenter DLL
# 句柄绑死旧 PID → 所有 TQ 调用返回 None/异常。此处自动检测 PID 变化并重连。
import ctypes as _ctypes
import time as _time_mod

_tdx_pid: Optional[int] = None           # 上次成功连接的通达信进程 PID
_pid_check_at: float = 0.0               # 上次 PID 检查的 monotonic 时间戳
_PID_CHECK_INTERVAL = 30.0               # PID 检查间隔（秒），避免热路径开销
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259

# 2026-12-14 链路自愈重写：旧实现只 `except Exception` 探活，而 tqcenter 断连时
# **不抛异常而是返回 None/空列表** → `_tq_initialized` 永真 → 全部 TQ 调用静默
# 返回空，前端表现为「通达信未登录」，只能重启平台。现在判据改为「校验返回值」
# + 「按 config.tdx_path 精确匹配 tdxw.exe」+ 连续失败阈值。
try:
    _KERNEL32 = _ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.OpenProcess.restype = _ctypes.c_void_p
    _KERNEL32.OpenProcess.argtypes = [
        _ctypes.c_ulong, _ctypes.c_int, _ctypes.c_ulong]
    _KERNEL32.CloseHandle.argtypes = [_ctypes.c_void_p]
    _KERNEL32.GetExitCodeProcess.argtypes = [
        _ctypes.c_void_p, _ctypes.POINTER(_ctypes.c_ulong)]
    _KERNEL32.QueryFullProcessImageNameW.argtypes = [
        _ctypes.c_void_p, _ctypes.c_ulong, _ctypes.c_wchar_p,
        _ctypes.POINTER(_ctypes.c_ulong)]
    _KERNEL32.CreateToolhelp32Snapshot.restype = _ctypes.c_void_p
    _KERNEL32.CreateToolhelp32Snapshot.argtypes = [
        _ctypes.c_ulong, _ctypes.c_ulong]
    _KERNEL32.Process32FirstW.argtypes = [_ctypes.c_void_p, _ctypes.c_void_p]
    _KERNEL32.Process32NextW.argtypes = [_ctypes.c_void_p, _ctypes.c_void_p]
except Exception:  # noqa: BLE001 — 非 Windows/受限环境：退化为纯探活
    _KERNEL32 = None


class _PROCESSENTRY32W(_ctypes.Structure):
    """``PROCESSENTRY32W``（toolhelp32 进程快照条目）。"""

    _fields_ = [
        ("dwSize", _ctypes.c_ulong),
        ("cntUsage", _ctypes.c_ulong),
        ("th32ProcessID", _ctypes.c_ulong),
        ("th32DefaultHeapID", _ctypes.c_size_t),
        ("th32ModuleID", _ctypes.c_ulong),
        ("cntThreads", _ctypes.c_ulong),
        ("th32ParentProcessID", _ctypes.c_ulong),
        ("pcPriClassBase", _ctypes.c_long),
        ("dwFlags", _ctypes.c_ulong),
        ("szExeFile", _ctypes.c_wchar * 260),
    ]


def _pid_alive(pid: int) -> bool:
    """检查进程是否存活（OpenProcess + GetExitCodeProcess，零 subprocess 开销）。

    2026-12-14：旧实现在 OpenProcess 失败时一律返回 False，但「拒绝访问」只说明
    进程存在而无权打开（以管理员身份运行的通达信、受保护进程）——一律判死会让
    TQ 每次探活都走重连。现在按 GetLastError 区分：拒绝访问 → 存活；其余无法
    判定 → 保守视为存活；仅「进程不存在」才返回 False。
    """
    if not pid or _KERNEL32 is None:
        return True  # 无法判定：不误断
    try:
        handle = _KERNEL32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return _ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            code = _ctypes.c_ulong(0)
            if not _KERNEL32.GetExitCodeProcess(handle, _ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            _KERNEL32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return True  # 探测异常保守视为存活（宁可多等不可误断）


def _process_image_path(pid: int) -> str:
    """进程完整镜像路径（取不到返回空串，调用方按「路径未知」处理）。"""
    if _KERNEL32 is None:
        return ""
    handle = _KERNEL32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf = _ctypes.create_unicode_buffer(32768)
        size = _ctypes.c_ulong(len(buf))
        if not _KERNEL32.QueryFullProcessImageNameW(
                handle, 0, buf, _ctypes.byref(size)):
            return ""
        return buf.value or ""
    finally:
        _KERNEL32.CloseHandle(handle)


def _list_tdx_processes() -> list:
    """枚举本机 ``tdxw.exe`` → ``[(pid, 镜像完整路径)]``（失败返回 ``[]``）。

    本机可能装有多套通达信（D:\\zd_zyb / D:\\iTendx / C:\\专业版 等）：只能靠
    完整路径区分「平台配置的那一套」，否则会连到另一个实例的 DLL 上。
    """
    if _KERNEL32 is None:
        return []
    snap = _KERNEL32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _ctypes.c_void_p(-1).value:
        return []
    found = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = _ctypes.sizeof(_PROCESSENTRY32W)
        ok = _KERNEL32.Process32FirstW(snap, _ctypes.byref(entry))
        while ok:
            if str(entry.szExeFile or "").strip().lower() == "tdxw.exe":
                pid = int(entry.th32ProcessID)
                found.append((pid, _process_image_path(pid)))
            ok = _KERNEL32.Process32NextW(snap, _ctypes.byref(entry))
    finally:
        _KERNEL32.CloseHandle(snap)
    return found


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(str(path or "").strip())).rstrip("\\/")


def _find_tdx_pid() -> Optional[int]:
    """按 ``config.tdx_path`` 精确匹配通达信 PID（找不到/多实例歧义返回 None）。

    匹配规则：
    1. 镜像路径位于配置目录下 → 采用（唯一正确答案）；
    2. 仅一个 tdxw.exe 实例（路径读不到或配置为空）→ 采用（记 WARNING，说明未按
       配置路径匹配到）；
    3. 多个实例且都不在配置目录下 → 返回 None（宁可纯探活，也不连错实例）。
    """
    procs = _list_tdx_processes()
    if not procs:
        return None
    wanted = _norm_path(_tdx_path()) if _tdx_path() else ""
    if wanted:
        for pid, exe in procs:
            full = _norm_path(exe) if exe else ""
            if full and (full == wanted + "\\tdxw.exe"
                         or full.startswith(wanted + "\\")):
                return pid
    if len(procs) == 1:
        pid, exe = procs[0]
        logger.warning(
            "通达信实例未落在配置路径 %s 下（实际 %s，PID %s）：暂按唯一实例处理",
            wanted or "（未配置）", exe or "路径未知", pid)
        return pid
    logger.warning(
        "检测到 %d 个通达信实例且都不在配置路径 %s 下：无法确定连接实例 %s",
        len(procs), wanted or "（未配置）",
        [(p, e or "路径未知") for p, e in procs])
    return None


# ---- 链路状态机（连接/重连中/断开/未启用）+ 探活 ----
LINK_IDLE = "idle"                 # 本进程从未连上过（不主动探活，避免空转初始化）
LINK_CONNECTED = "connected"
LINK_RECONNECTING = "reconnecting"
LINK_OFFLINE = "offline"

_PROBE_FAIL_THRESHOLD_DEFAULT = 2
_PROBE_TIMEOUT_SECONDS = 2.0
# close() 在通达信重启/卡死期间可能阻塞数分钟；持 P0 闸无限等它会把回测锁死
# （2026-12-26 11:43 实证 244s），故给 close 加超时，超时即释放通道闸。
_RECONNECT_CLOSE_TIMEOUT = 20.0
#: 重连因通道忙而延后的错误标记（watchdog 据此不误判 offline）
RECONNECT_DEFERRED_TAG = "延后本轮重连"
#: 失效连接时等闸的时长：等不到就本轮不动单例（不与在途调用并发 close/initialize）。
_INVALIDATE_LOCK_TIMEOUT = 5.0
_PROBE_MARKETS = (0, "5")

_link_lock = threading.Lock()
_link_generation: int = 0              # 每次成功 initialize 递增（句柄换代标识）
_link_state: str = LINK_IDLE
_link_last_ok_at: Optional[float] = None   # time.time()
_link_last_error: str = ""
_link_reconnect_count: int = 0
_probe_fail_streak: int = 0
_link_settings_cache: Optional[dict] = None


def link_generation() -> int:
    """TQ 连接代数：每次 ``initialize`` 成功后 +1。

    交易通道（``tdx_tq_dispatcher``）据此识别「客户端重启/链路重连 → 账户句柄
    已换代」，在下一个查询/下单入口强制重取 account_id（柜面 ErrorId=9 的根因）。
    """
    return _link_generation


def _fmt_epoch(ts: Optional[float]) -> Optional[str]:
    if not ts:
        return None
    return _time_mod.strftime("%Y-%m-%d %H:%M:%S", _time_mod.localtime(ts))


def link_state() -> dict:
    """链路状态快照（纯内存态，零 TQ 调用；供 /health、watchdog、API 复用）。"""
    # 路径在锁外取：首次会解析 YAML，持锁做磁盘 IO 会挡住状态更新。
    tdx_path = _link_settings()["tdx_path"] or _tdx_path()
    with _link_lock:
        return {
            "state": _link_state,
            "pid": _tdx_pid,
            "generation": _link_generation,
            "initialized": bool(_tq is not None and _tq_initialized),
            "last_ok_at": _fmt_epoch(_link_last_ok_at),
            "last_error": _link_last_error,
            "reconnect_count": _link_reconnect_count,
            "consecutive_failures": _probe_fail_streak,
            "tdx_path": tdx_path,
        }


def _set_link_state(state: str, error: str = "") -> None:
    """更新状态机（只改内存态，不触发任何 TQ 调用）。"""
    global _link_state, _link_last_error, _probe_fail_streak
    with _link_lock:
        _link_state = state
        _link_last_error = str(error or "")[:300]
        if state == LINK_CONNECTED:
            _probe_fail_streak = 0


def _mark_connected() -> None:
    """标记连接成功：代数 +1、状态置 connected、清失败计数。"""
    global _link_generation, _link_last_ok_at, _link_reconnect_count
    global _link_state, _link_last_error, _probe_fail_streak
    with _link_lock:
        previous = _link_state
        _link_generation += 1
        _link_state = LINK_CONNECTED
        _link_last_ok_at = _time_mod.time()
        _link_last_error = ""
        _probe_fail_streak = 0
        if previous in (LINK_RECONNECTING, LINK_OFFLINE):
            _link_reconnect_count += 1
            count = _link_reconnect_count
        else:
            count = None
    if count is not None:
        logger.warning("通达信链路已恢复（第 %d 次自动重连成功，generation=%d）",
                       count, _link_generation)


def mark_link_ok() -> None:
    """记录一次成功探活（不递增代数：连接未换代，只是确认存活）。"""
    global _link_last_ok_at, _probe_fail_streak, _link_state
    with _link_lock:
        _link_last_ok_at = _time_mod.time()
        _probe_fail_streak = 0
        if _link_state in (LINK_RECONNECTING, LINK_OFFLINE):
            _link_state = LINK_CONNECTED
            _link_last_error = ""


def note_probe_failure(reason: str) -> int:
    """记录一次失败的探活，返回连续失败次数（达到阈值才允许判断开）。"""
    global _probe_fail_streak, _link_last_error
    with _link_lock:
        _probe_fail_streak += 1
        _link_last_error = str(reason or "")[:300]
        return _probe_fail_streak


def _probe_value_ok(raw) -> tuple:
    """校验探活返回值（tqcenter 断连时返回 None/空而不抛异常）。"""
    if raw is None:
        return False, "探活返回 None（客户端未登录或 DLL 句柄已失效）"
    if not isinstance(raw, (list, tuple, set)):
        return False, "探活返回结构异常：%s" % type(raw).__name__
    if not raw:
        return False, "探活返回空列表（行情未就绪或连接已断开）"
    sample = next(iter(raw))
    if isinstance(sample, dict):
        if str(sample.get("Code") or "").strip():
            return True, ""
        return False, "探活返回结构异常：%r" % (sample,)
    if str(sample).strip():
        return True, ""
    return False, "探活返回结构异常：%r" % (sample,)


def probe_link(timeout: Optional[float] = None) -> dict:
    """轻量只读探活：校验 **返回值** 而非「有没有抛异常」。

    返回 ``{"ok", "skipped", "reason"}``；``skipped=True`` 表示本轮无法判定
    （尚未初始化 / 通道被其它任务占用），调用方**不得**据此判断开。
    """
    tq = _tq
    if tq is None or not _tq_initialized:
        return {"ok": False, "skipped": True, "reason": "tqcenter 尚未初始化"}
    limit = _PROBE_TIMEOUT_SECONDS if timeout is None else float(timeout)
    reason = ""
    for market in _PROBE_MARKETS:
        try:
            if GATE.held_by_current_thread():
                # 调用方已持闸（如 data.py 在池查询里 get_tq）：直接调用，
                # 重复取闸会触发闸的「不可重入」保护。
                raw = tq.get_stock_list(market=market)
            else:
                with get_tdx_lock(timeout=limit, priority=P0):
                    raw = tq.get_stock_list(market=market)
        except (TDXLockTimeout, TdxTaskBlocked) as e:
            return {"ok": False, "skipped": True, "reason": "通道忙：%s" % e}
        except TDXConnectionError as e:
            return {"ok": False, "skipped": False, "reason": str(e)}
        except Exception as e:  # noqa: BLE001 — 异常即连接不可用
            return {"ok": False, "skipped": False,
                    "reason": "探活异常：%s: %s" % (type(e).__name__, e)}
        ok, reason = _probe_value_ok(raw)
        if ok:
            return {"ok": True, "skipped": False, "reason": ""}
        reason = "%s（market=%r）" % (reason, market)
    return {"ok": False, "skipped": False, "reason": reason}


def _link_settings() -> dict:
    """``config.tq_link``（进程内缓存一次；缺键/非法回落默认值）。"""
    global _link_settings_cache
    if _link_settings_cache is None:
        try:
            cfg = load_config()
            raw = cfg.get("tq_link") or {}
        except Exception:  # noqa: BLE001 — 配置损坏按默认值（绝不阻断通道）
            cfg, raw = {}, {}
        raw = raw if isinstance(raw, dict) else {}
        try:
            threshold = int(raw.get("probe_fail_threshold",
                                    _PROBE_FAIL_THRESHOLD_DEFAULT))
        except (TypeError, ValueError):
            threshold = _PROBE_FAIL_THRESHOLD_DEFAULT
        _link_settings_cache = {
            "probe_fail_threshold": max(1, threshold),
            # 顺手缓存 tdx_path：link_state() 是 /health 与前端轮询的热路径，
            # 不能每次都解析 YAML（改配置需重启 Core，与 tq_gate 同口径）。
            "tdx_path": str((cfg or {}).get("tdx_path", "") or ""),
        }
    return _link_settings_cache


def _channel_busy_for_reconnect() -> str:
    """通道是否仍有在途任务（持闸或排队等待者）；空闲返回空串。"""
    if GATE.locked():
        info = GATE.hold_info() or {}
        return "持闸线程=%s priority=%s 已 %.1fs" % (
            info.get("thread") or info.get("thread_ident") or "?",
            info.get("priority") or "?", float(info.get("seconds") or 0))
    waiters = {k: v for k, v in (GATE.stats().get("waiters") or {}).items() if v}
    if waiters:
        return "排队等待者=%s" % waiters
    return ""


def _bounded_close(timeout: float) -> bool:
    """在 ``timeout`` 秒内执行 ``close_tq()``；超时返回 False，避免无限占闸。"""
    done = threading.Event()

    def run():
        try:
            close_tq()
        finally:
            done.set()

    worker = threading.Thread(target=run, name="tdx-close", daemon=True)
    worker.start()
    if done.wait(max(0.05, float(timeout))):
        return True
    logger.error(
        "通达信 close() 阻塞超过 %.0fs，已释放 P0 通道闸（DLL 句柄仍可能挂起，"
        "延后下一轮重连）", timeout)
    return False


def invalidate_link(reason: str) -> bool:
    """就地失效 TQ 单例：置重连中并释放连接，交由 ``get_tq()`` 重新 initialize。

    ``_tq.close()`` 会作用在 DLL 句柄上，必须与在途 TQ 调用互斥——否则可能一边
    在 close、一边还有线程用同一句柄。所以这里先拿 TQ 闸：
    - 通道仍有在途任务（持闸/排队）→ 本轮直接**延后**，不抢 P0 闸、不 close；
    - 本线程已持闸（如 data.py 持闸期间触发探活）→ 直接关；
    - 闸被长任务占着（等不到）→ 本轮**不动单例**，只标记状态，下一轮再试；
    - close() 本身卡死于 DLL → 按 ``_RECONNECT_CLOSE_TIMEOUT`` 超时释放闸，
      不再让重连守护把 P0 闸占死数分钟（2026-12-26 244s 事故）。

    返回 ``True``=已执行 close（句柄已丢弃）；``False``=本轮未重置。
    状态在等闸/close **之前**就置 ``reconnecting``：``close()`` 在通达信重启期间
    可能阻塞很久（2026-12-15 实证约 10 分钟），若等 close 返回才改状态，/health
    和左下角徽标会继续显示「在线」而实际所有 TQ 调用都在超时。
    """
    reason = str(reason or "链路探活失败")
    busy = "" if GATE.held_by_current_thread() else _channel_busy_for_reconnect()
    if busy:
        logger.warning("通达信通道仍有在途任务，延后本轮重连（%s）：%s", busy, reason)
        _set_link_state(LINK_RECONNECTING,
                        "TQ 通道被占用（在途任务），%s：%s" % (
                            RECONNECT_DEFERRED_TAG, reason))
        return False
    _set_link_state(LINK_RECONNECTING, reason)
    closed = False
    if GATE.held_by_current_thread():
        close_tq()
        closed = True
    else:
        try:
            with get_tdx_lock(timeout=_INVALIDATE_LOCK_TIMEOUT, priority=P0):
                if _bounded_close(_RECONNECT_CLOSE_TIMEOUT):
                    closed = True
        except (TDXLockTimeout, TdxTaskBlocked):
            logger.warning(
                "通达信通道被占用（等闸 %.0fs 超时），%s，本轮不重置连接：%s",
                _INVALIDATE_LOCK_TIMEOUT, RECONNECT_DEFERRED_TAG, reason)
    if closed:
        logger.warning("通达信链路失效，已重置 tqcenter 连接（下次调用自动重连）：%s",
                       reason)
    return closed


def reconnect_link(reason: str = "") -> tuple:
    """强制重连一次（watchdog 用）：失效 → initialize → 返回值探活。

    返回 ``(ok, error)``；失败时链路状态置 ``offline``（由 watchdog 按退避重试）。
    """
    if not invalidate_link(reason or "链路探活失败"):
        # 旧实现在等闸超时后仍继续 get_tq→probe→skipped→mark_link_ok，会假报
        # 「已恢复」并清掉失败计数；这里直接按未恢复返回，交给下一轮重试。
        error = "TQ 通道被占用，%s：%s" % (
            RECONNECT_DEFERRED_TAG, reason or "链路探活失败")
        _set_link_state(LINK_RECONNECTING, error)
        return False, error
    try:
        get_tq()
    except TDXConnectionError as e:
        _set_link_state(LINK_OFFLINE, str(e))
        return False, str(e)
    except Exception as e:  # noqa: BLE001
        _set_link_state(LINK_OFFLINE, str(e))
        return False, "%s: %s" % (type(e).__name__, e)
    result = probe_link()
    if result["skipped"]:
        # initialize 成功但通道正被占用无法确认：按「已连接」处理（下一轮再验），
        # 避免把「通道忙」误判成断线反复重连。
        mark_link_ok()
        return True, ""
    if result["ok"]:
        mark_link_ok()
        return True, ""
    _set_link_state(LINK_OFFLINE, result["reason"])
    return False, result["reason"]


def ensure_tdx_ready(timeout: Optional[float] = None, getter=None) -> None:
    """下单/查询前的轻量就绪校验（P2）：不可用即抛 ``TDXConnectionError``。

    目标是把「柜台回裸 -1 / 静默空数据」提前成一条明确文案（客户端未启动、
    未登录、句柄失效），并就地触发一次重连，而不是让调用方拿到空结果。

    ``getter``：取 TQ 单例的可调用对象，默认本模块 ``get_tq``。交易通道传入
    ``self._tq``，确保走它自己的 client_path 注入与单例获取路径（测试替身也
    因此只需注入通道模块的 ``get_tq``）。
    """
    take = getter or get_tq
    result = probe_link(timeout=timeout)
    if result["ok"]:
        mark_link_ok()
        return
    if result["skipped"]:
        # 尚未初始化 / 通道被占：交给调用方的单例获取与闸流程，不误判。
        take()
        return
    invalidate_link(result["reason"])
    try:
        take()
    except TDXConnectionError as e:
        raise TDXConnectionError(
            "通达信交易链路不可用（%s）。请确认通达信客户端已启动并登录资金账号：%s"
            % (result["reason"], e)) from e


def _check_tdx_restarted() -> None:
    """检测通达信连接状态 → 自动重连 tqcenter DLL（``get_tq()`` 入口，30s 节流）。

    交易日 08:50–09:15 初始化会重启进程（PID 变化）；盘中网络抖动也可能让 DLL
    连接失效（PID 不变）。两条判据都要，且**按返回值判定**：

    ① PID 变化：旧 PID 已退出 → 按 ``config.tdx_path`` 找新实例；找不到则置失效
       并保留重连机会（PID 未知不再让检测永久失明）；
    ② 返回值探活：连续 ``probe_fail_threshold`` 次失败（默认 2）才判断开，
       避免单次抖动把正常连接断掉（重连本身有代价）。
    """
    global _tdx_pid, _pid_check_at
    now = _time_mod.monotonic()
    if now - _pid_check_at < _PID_CHECK_INTERVAL:
        return
    _pid_check_at = now
    if _tq is None or not _tq_initialized:
        return  # 尚未连接（首次初始化/已判失效待重连）：由 get_tq() 负责

    # ---- ① PID 变化检测：通达信进程重启 ----
    if _tdx_pid is not None and not _pid_alive(_tdx_pid):
        stale_pid = _tdx_pid
        new_pid = _find_tdx_pid()
        if new_pid is None:
            logger.warning(
                "通达信进程 %s 已退出，未发现可用的 tdxw.exe 实例——连接置失效",
                stale_pid)
            _tdx_pid = None
            invalidate_link("通达信进程已退出：%s" % stale_pid)
            return
        logger.warning("通达信进程重启 PID %s → %s，自动重连 tqcenter DLL",
                       stale_pid, new_pid)
        _tdx_pid = new_pid
        invalidate_link("通达信进程重启：%s → %s" % (stale_pid, new_pid))
        return

    # ---- ② 返回值探活：同 PID 但 tqcenter 连接可能断开 ----
    result = probe_link()
    if result["skipped"]:
        return
    if result["ok"]:
        mark_link_ok()
        return
    failures = note_probe_failure(result["reason"])
    threshold = _link_settings()["probe_fail_threshold"]
    if failures < threshold:
        logger.warning("tqcenter 探活失败（第 %d/%d 次，暂不重连）：%s",
                       failures, threshold, result["reason"])
        return
    logger.warning(
        "tqcenter 连接判定失效（连续 %d 次探活失败：%s），自动重连",
        failures, result["reason"])
    invalidate_link(result["reason"])

# P2-7：锁获取超时默认值/进程内缓存。读 config.yaml 有磁盘 IO，TQ 调用是热路径，
# 只在首次获取时读一次；改配置需重启（config.yaml 说明同此）。
_LOCK_TIMEOUT_DEFAULT = 30.0
_lock_timeout_cache: Optional[float] = None


def _lock_timeout_seconds() -> float:
    """config.tq_lock_timeout_seconds → 秒；缺失/非法回落 30s，<=0 表示无限阻塞。"""
    global _lock_timeout_cache
    if _lock_timeout_cache is None:
        try:
            raw = load_config().get("tq_lock_timeout_seconds",
                                    _LOCK_TIMEOUT_DEFAULT)
            value = float(raw)
        except (TypeError, ValueError):
            value = _LOCK_TIMEOUT_DEFAULT
        _lock_timeout_cache = value if value > 0 else 0.0
    return _lock_timeout_cache


class _TDXLockGuard:
    """``with get_tdx_lock():`` 的优先级门闩（P2-7 超时语义 + tq_gate 分级）。

    语义：
    - 拿到闸 → 与直接用 ``threading.Lock`` 完全一致；
    - 等待超过 ``timeout`` → 抛 :class:`TDXLockTimeout`，**不进入 with 体**。
      因此不存在「闸已释放/没拿到但操作仍在跑」的并发漏洞——操作要么持闸执行，
      要么一次都不执行；真正的持有者（可能卡在 TQ DLL 里）不受影响。
    - ``timeout <= 0`` → 无限阻塞（离线长任务用）。
    - 命中 tq_gate 时段策略 → 立即抛 :class:`TdxTaskBlocked`（不等超时）。

    ``priority``：P0/P1/P2（或 ``"P0"/"P1"/"P2"``）。省略时取本线程默认优先级
    （``tdx_priority`` 上下文），再回退 P1（实盘辅助级）。
    """

    __slots__ = ("_timeout", "_priority")

    def __init__(self, timeout: float, priority=None) -> None:
        self._timeout = float(timeout)
        self._priority = None if priority is None else parse_priority(priority)

    def acquire(self, blocking: bool = True, timeout: Optional[float] = None) -> bool:
        t = self._timeout if timeout is None else float(timeout)
        return GATE.acquire(
            self._priority, blocking=blocking, timeout=t,
            default_timeout=self._timeout)

    def release(self) -> None:
        GATE.release()

    def locked(self) -> bool:
        return GATE.locked()

    def __enter__(self):
        started = time.monotonic()
        ok = self.acquire()
        if not ok:
            waited = time.monotonic() - started
            logger.warning(
                "等待通达信锁超时 %.1fs（tq_lock_timeout_seconds=%s）：本轮跳过 TQ 调用",
                waited, self._timeout,
            )
            raise TDXLockTimeout(
                "等待通达信锁超时（%.1fs），TQ 通道正被其它任务占用" % self._timeout)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False


def get_tdx_lock(timeout: Optional[float] = None, priority=None) -> _TDXLockGuard:
    """TQ 通道闸（可超时、可分级）。默认超时取 config.tq_lock_timeout_seconds。

    所有 ``with get_tdx_lock():`` 的调用点在持闸超时后都会抛 TDXLockTimeout：
    数据/公式/预警调用按「本轮无数据」跳过，下单通道在**未发出任何委托前**
    中断（不会产生半提交状态），由引擎的 180s 超时/失败回队兜底。

    ``priority`` 见 :class:`_TDXLockGuard`；后台重任务入口用
    ``with tdx_priority(P2):`` 包住整段，不必逐处传参。
    """
    if timeout is None:
        timeout = _lock_timeout_seconds()
    return _TDXLockGuard(timeout, priority=priority)


def _tdx_path() -> str:
    """从 config.yaml 读 tdx_path；缺失回退默认。"""
    cfg = load_config()
    p = cfg.get("tdx_path", "") or "D:\\zd_zyb"
    return p


def inject_tqcenter_path(tdx_path: str) -> bool:
    p = Path(tdx_path) / "PYPlugins"
    for sub in ("sys", "user"):
        candidate = p / sub
        if candidate.exists():
            s = str(candidate)
            if s not in sys.path:
                sys.path.append(s)
    return True


def _import_tq():
    """导入 tqcenter.tq；失败统一转成 TDXConnectionError（而非裸 ModuleNotFoundError）。

    裸 ModuleNotFoundError 不会被路由层识别，会冒泡成"服务器内部错误"，
    用户无法知道是通达信路径配置问题。
    """
    try:
        from tqcenter import tq
    except ModuleNotFoundError as e:
        raise TDXConnectionError(
            "无法加载 tqcenter（未在通达信目录的 PYPlugins 下找到 tqcenter.py）。"
            f"请检查配置中的通达信路径是否正确，当前路径：{_tdx_path()}"
        ) from e
    return tq


def _real_channel_disabled() -> bool:
    """测试进程禁用真实通达信通道（``TQ_TQ_CHANNEL_DISABLED=1``）。

    背景（2026-12-01 实证）：测试进程里若真连上 tqcenter.dll，DLL 内部的原生
    ``printf`` 会按 GBK 往 fd 1 写中文（会话结束那行「TQ数据连接已关闭」就是它
    打的）。pytest 默认 fd 级捕获把这些非 UTF-8 字节收进临时文件，之后**每个**
    用例的 ``readouterr()`` 都抛 ``UnicodeDecodeError: byte 0x86 position 128``，
    全量跑从该点起整片 ERROR；同时用例会读到真实账户资产（246629.22）而不是桩
    数据。故测试进程一律禁止真实连接，用例需要通道时用替身注入
    （``monkeypatch.setattr(core.tq.utils, "get_tq", ...)``）；确实要连真柜台的
    用例加 ``@pytest.mark.external`` 并显式 ``TQ_TQ_CHANNEL_DISABLED=0`` 单跑。
    """
    return os.environ.get("TQ_TQ_CHANNEL_DISABLED") == "1"


def get_tq():
    """获取 tqcenter.tq 单例，首次调用惰性 initialize 连接。

    连接标识用本文件路径（utils.py），唯一标识本进程。
    需通达信（回测版 new_tdx64）已启动并登录行情。
    通达信进程重启（交易日 8:50–9:05 初始化）→ PID 变化自动检测并重连。
    """
    global _tq, _tq_initialized
    if _real_channel_disabled() and _tq is None:
        raise TDXConnectionError(
            "测试进程禁用真实通达信通道（TQ_TQ_CHANNEL_DISABLED=1）："
            "请用替身注入 core.tq.utils.get_tq")
    _check_tdx_restarted()
    if _tq is not None and _tq_initialized:
        return _tq
    # 首次导入 + initialize 串行：两个线程并发进 initialize 会对同一 DLL 句柄
    # 重复初始化（tqcenter 非线程安全）。快路径在上面，正常调用无锁开销。
    with _init_lock:
        if _tq is None:
            inject_tqcenter_path(_tdx_path())
            _tq = _import_tq()
        if not _tq_initialized:
            try:
                _tq.initialize(__file__)
            except TDXConnectionError:
                raise
            except Exception as e:
                raise TDXConnectionError(
                    f"连接通达信失败，请确认通达信已启动并登录：{e}") from e
            _tq_initialized = True
            # 记录通达信 PID（供重启检测）：本机多套通达信时按 config.tdx_path
            # 精确匹配；找不到也不影响检测（探活路径仍然生效，不再永久失明）。
            global _tdx_pid
            _tdx_pid = _find_tdx_pid()
            if _tdx_pid is None:
                logger.warning(
                    "未能确定通达信进程 PID（config.tdx_path=%s）：重启检测退化为"
                    "纯返回值探活，链路守护仍会按探活结果自动重连", _tdx_path())
            _mark_connected()
    return _tq


def init_tq(tdx_path: str):
    """显式初始化（兼容旧接口）；tdx_path 用于注入 sys.path。"""
    global _tq, _tq_initialized
    if _real_channel_disabled():
        raise TDXConnectionError(
            "测试进程禁用真实通达信通道（TQ_TQ_CHANNEL_DISABLED=1）："
            "请用替身注入 core.tq.utils.init_tq")
    inject_tqcenter_path(tdx_path)
    if _tq is None:
        _tq = _import_tq()
    try:
        _tq.initialize(__file__)
    except TDXConnectionError:
        raise
    except Exception as e:
        raise TDXConnectionError(f"连接通达信失败，请确认通达信已启动并登录：{e}") from e
    _tq_initialized = True
    global _tdx_pid
    _tdx_pid = _find_tdx_pid()
    _mark_connected()


def close_tq():
    global _tq, _tq_initialized
    if _tq is not None:
        try:
            _tq.close()
        except Exception:
            pass
        _tq = None
        _tq_initialized = False
