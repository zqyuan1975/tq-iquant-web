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
    TDXConnectionError,
    TDXLockTimeout,
    TdxTaskBlocked,
    current_priority,
    gate_config,
    gate_status,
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
_KERNEL32 = _ctypes.windll.kernel32
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _pid_alive(pid: int) -> bool:
    """检查进程是否存活（Windows OpenProcess，零 subprocess 开销）。"""
    try:
        handle = _KERNEL32.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            _KERNEL32.CloseHandle(handle)
            return True
        return False
    except Exception:
        return True  # 探测失败保守视为存活（宁可多等不可误断）


def _find_tdx_pid() -> Optional[int]:
    """通过 tasklist 查找 tdxw.exe 进程 PID（约 50ms，仅在检测到重启后调用）。"""
    try:
        import subprocess
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq tdxw.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=5)
        for line in r.stdout.strip().split("\n"):
            parts = line.split('","')
            if len(parts) >= 2 and "tdxw" in parts[0].lower():
                return int(parts[1].strip('"'))
    except Exception:
        pass
    return None


def _check_tdx_restarted() -> None:
    """检测通达信连接状态 → 自动重连 tqcenter DLL。

    在 ``get_tq()`` 入口调用（每 30s 检查一次，非每次调用都查）。
    通达信交易日 8:50–9:05 初始化会导致进程重启 → 本函数自动感知并重连。
    增强（2026-11-28）：除 PID 变化检测外，还检测同 PID 下 DLL 连接失效
    （通达信盘中可能因其他原因断开重连），通过轻量 TQ 调用探活实现。
    """
    global _tdx_pid, _tq, _tq_initialized, _pid_check_at
    now = _time_mod.monotonic()
    if now - _pid_check_at < _PID_CHECK_INTERVAL:
        return
    _pid_check_at = now
    if _tdx_pid is None:
        return  # 尚未成功连接过（首次初始化），不检查

    # ---- ① PID 变化检测：通达信进程重启 ----
    if not _pid_alive(_tdx_pid):
        new_pid = _find_tdx_pid()
        if new_pid is None:
            logger.warning("通达信进程 %s 已退出，新实例未启动——TQ 连接保持断开", _tdx_pid)
            _tq = None
            _tq_initialized = False
            return
        logger.warning(
            "通达信进程重启 PID %s → %s，自动重连 tqcenter DLL", _tdx_pid, new_pid)
        _tq = None
        _tq_initialized = False
        _tdx_pid = new_pid
        return

    # ---- ② DLL 连接探活：同 PID 但 tqcenter 连接可能断开（盘中网络抖动等） ----
    # 探活通过 → 连接保持原状，不得重置 _tq_initialized（否则下次 get_tq() 会每
    # 30s 重新 initialize 一次 DLL）；只有探活失败才重置，交由 get_tq() 重连。
    if _tq is not None and _tq_initialized:
        try:
            _tq.get_stock_list(market=0)
        except Exception:
            logger.warning(
                "tqcenter DLL 连接失效（PID %s 存活但调用异常），自动重连", _tdx_pid,
                exc_info=True)
            _tq = None
            _tq_initialized = False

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
            # 记录通达信 PID（供重启检测）
            global _tdx_pid
            _tdx_pid = _find_tdx_pid()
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


def close_tq():
    global _tq, _tq_initialized
    if _tq is not None:
        try:
            _tq.close()
        except Exception:
            pass
        _tq = None
        _tq_initialized = False
