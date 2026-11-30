"""跨引擎 UI 自动化的弹窗归属识别与互斥（tdx/ths 双引擎并行，2026-11-04）。

两个交易引擎（通达信 TDX / 同花顺 THS）同时运行时，各自的「下单确认/验证码/
提示」弹窗都浮在桌面上。此前各 dispatcher 按桌面全局枚举找弹窗（只过滤
「新增 + 按钮关键词」）——TDX 的确认自动化可能点到 THS 的弹窗（或反向），
鼠标/键盘模拟还会互相抢焦点。

本模块提供两件套：
- ``window_image_name(pid)``：进程映像名（ctypes QueryFullProcessImageName，
  带缓存），供弹窗归属判定；
- ``UI_AUTO_LOCK``：**可重入的跨进程** UI 自动化闸——任何鼠标/键盘模拟段落
  必须持锁执行。它由「线程 RLock + Windows 命名互斥体」组成：

  * 线程 RLock：同一后端进程内不同线程串行（TDX 确认面板 / THS 执行器）；
  * 命名互斥体（``Local\\TQ_iQuant_ui_automation``）：同一台机器上**任意进程**
    之间串行（2026-11-30 补：此前只有 RLock，第二个后端进程 / 独立脚本调用
    pywinauto 时不会排队，可能和实盘抢同一个桌面）。

  非 Windows 或命名互斥体创建失败 → 退化为纯线程锁并只告警一次（不阻断）。

通道判定：弹窗属主进程映像名含 "tdx" → 通达信；含 "xiadan"/"hexin" → 同花顺。
"""
from __future__ import annotations

import ctypes
import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)

#: 跨进程命名互斥体（Local\ 命名空间：同一登录会话内的所有进程可见）。
_NAMED_MUTEX = "Local\\TQ_iQuant_ui_automation"

_WAIT_OBJECT_0 = 0x00000000
_WAIT_ABANDONED = 0x00000080
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF


def _k32():
    """kernel32 句柄（句柄按 64 位声明，避免 ctypes 默认 c_int 截断）。"""
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    k32.ReleaseMutex.restype = ctypes.c_int
    k32.ReleaseMutex.argtypes = (ctypes.c_void_p,)
    k32.CloseHandle.restype = ctypes.c_int
    k32.CloseHandle.argtypes = (ctypes.c_void_p,)
    return k32


class _UIGate:
    """可重入的「线程 + 跨进程」UI 自动化闸（drop-in 替换 threading.RLock）。

    用法与 RLock 完全一致（``with UI_AUTO_LOCK:`` / ``acquire(timeout=)`` /
    ``release()``），额外在**跨进程**维度排队：任何持有同名命名互斥体的进程
    执行键鼠段落时，其它进程会阻塞（fail-closed，而不是抢桌面）。
    """

    def __init__(self, name: str = _NAMED_MUTEX):
        self._name = name
        self._rlock = threading.RLock()
        self._local = threading.local()
        self._handle: Optional[int] = None
        self._handle_failed = False

    # ---- 命名互斥体 ----
    def _mutex_handle(self) -> Optional[int]:
        if self._handle is not None or self._handle_failed:
            return self._handle
        try:
            handle = _k32().CreateMutexW(None, 0, self._name)
        except Exception:  # noqa: BLE001 — 非 Windows / API 不可用
            self._handle_failed = True
            logger.warning("跨进程 UI 互斥体不可用（非 Windows？），"
                           "退化为进程内互斥：%s", self._name)
            return None
        if not handle:
            self._handle_failed = True
            logger.warning("创建跨进程 UI 互斥体失败：%s", self._name)
            return None
        self._handle = int(handle)
        return self._handle

    def _wait_named(self, blocking: bool, timeout: float) -> bool:
        """占用命名互斥体。返回 False 表示超时/异常（调用方必须放弃键鼠段落）。"""
        handle = self._mutex_handle()
        if not handle:
            return True
        if timeout is not None and timeout >= 0:
            ms = max(1, int(timeout * 1000))
        elif blocking:
            ms = _INFINITE
        else:
            ms = 0
        try:
            rc = int(_k32().WaitForSingleObject(ctypes.c_void_p(handle), ms))
        except Exception:  # noqa: BLE001
            logger.exception("等待跨进程 UI 互斥体异常")
            return False
        if rc in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
            # ABANDONED = 上一个持有者进程已退出（内核自动释放），照常占用
            return True
        if rc == _WAIT_TIMEOUT:
            logger.warning("等待跨进程 UI 互斥体超时（%.1fs）：另一进程正占用键鼠",
                           ms / 1000.0)
        else:
            logger.error("等待跨进程 UI 互斥体失败：rc=%s", rc)
        return False

    def _release_named(self) -> None:
        handle = self._mutex_handle()
        if not handle:
            return
        try:
            if not _k32().ReleaseMutex(ctypes.c_void_p(handle)):
                logger.error("释放跨进程 UI 互斥体失败（非持有线程？）")
        except Exception:  # noqa: BLE001
            logger.exception("释放跨进程 UI 互斥体异常")

    # ---- RLock 兼容接口 ----
    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if timeout is None:
            timeout = -1
        if timeout is not None and timeout >= 0:
            got = self._rlock.acquire(timeout=timeout)
        elif blocking:
            got = self._rlock.acquire()
        else:
            got = self._rlock.acquire(blocking=False)
        if not got:
            return False
        depth = getattr(self._local, "depth", 0)
        if depth == 0 and not self._wait_named(blocking, timeout):
            self._rlock.release()
            return False
        self._local.depth = depth + 1
        return True

    def release(self) -> None:
        depth = getattr(self._local, "depth", 0)
        if depth <= 0:
            # 与 threading.RLock 同口径：非持有线程/未持有 → 直接报错，绝不
            # 「顺手」释放别人的跨进程互斥体（那会让两个进程同时操作桌面）。
            raise RuntimeError("cannot release un-acquired lock")
        if depth == 1:
            self._release_named()
        self._local.depth = depth - 1
        self._rlock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


# 双引擎 UI 自动化互斥（线程 + 跨进程）：THS _execute_via_ui /
# TDX _confirm_order_dialog 等鼠标键盘段落持锁串行，防焦点/鼠标竞态。
UI_AUTO_LOCK = _UIGate()

# 通道 → 属主进程映像名关键词（小写）
_CHANNEL_PROC_KEYWORDS = {
    "tdx": ("tdx",),
    "ths": ("xiadan", "hexin"),
}

_pid_image_cache: dict = {}
_cache_lock = threading.Lock()


def window_image_name(pid: int) -> str:
    """进程映像文件名（小写 basename），失败返回空串。带缓存。"""
    if not pid:
        return ""
    with _cache_lock:
        cached = _pid_image_cache.get(pid)
    if cached is not None:
        return cached
    name = ""
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if h:
            try:
                size = 512
                buf = ctypes.create_unicode_buffer(size)
                n = ctypes.c_ulong(size)
                # QueryFullProcessImageNameW（Vista+，不受权限模型限制）
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                    full = buf.value
                    name = full.rsplit("\\", 1)[-1].lower()
            finally:
                k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        name = ""
    # 只缓存成功结果：进程未起来/权限不足导致的空结果若被缓存，会让该 PID 在
    # 整个进程生命周期内永久判为「不属于本通道」（fail-closed 下等于自动化哑火）。
    if name:
        with _cache_lock:
            _pid_image_cache[pid] = name
    return name


def client_window_present(channel: str) -> bool:
    """该通道客户端是否有可见顶层窗口（进程映像名关键词匹配）。

    纯 ctypes、毫秒级：**不 import tqcenter、不初始化 TQ、不碰 UI 自动化**，
    供 watchdog 在盘前/盘中做「不依赖心跳侧证」的在线判定（2026-11-13）。
    与 live_service._window_present 同一口径；未知通道/非 Windows/任何异常 → False。
    """
    keywords = _CHANNEL_PROC_KEYWORDS.get(channel)
    if not keywords:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        found = []
        user32 = ctypes.windll.user32
        enum_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            try:
                if user32.IsWindowVisible(hwnd):
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    name = window_image_name(pid.value)
                    if any(k in name for k in keywords):
                        found.append(True)
                        return False
            except Exception:  # noqa: BLE001 - 单个窗口读失败不影响整体
                pass
            return True

        user32.EnumWindows(enum_proc(_cb), 0)
        return bool(found)
    except Exception:  # noqa: BLE001 - 非 Windows/ctypes 异常 → 判不在
        return False


def dialog_matches_channel(dialog, channel: str) -> bool:
    """弹窗是否属于指定通道的客户端进程（映像名关键词匹配）。

    channel 不在已知映射（如 iquant 桥不弹本机窗口）→ 放行 True（不做过滤，
    由调用方原语义）。

    **归属不明一律不放行**（fail-closed）：取 PID 失败或映像名读不出 → False。
    与「主路径 `window_image_name() == "tdxw.exe"`」口径统一，避免双引擎并行
    时把其它客户端的弹窗当成本引擎的确认框点掉（2026-11-09 实测复核时统一）。
    """
    keywords = _CHANNEL_PROC_KEYWORDS.get(channel)
    if not keywords:
        return True
    try:
        pid = dialog.process_id()
    except Exception:  # noqa: BLE001
        return False
    image = window_image_name(pid)
    if not image:
        return False
    return any(k in image for k in keywords)
