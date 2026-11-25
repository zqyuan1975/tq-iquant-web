"""通达信 7709 主站池：内置默认列表 + 配置覆盖、探活排序、失败隔离。

决策（设计稿 §11-1）：内置一份公开的默认主站地址，开箱即可用；配置
``live.minute_download.hosts`` 或环境变量 ``TQ_MINUTE_HOSTS`` 可覆盖。

策略：
- ``pick()`` 在「可用且探活未失败」的主站里按**成功承担量最少**优先挑选 →
  多站之间自然轮换，不让单站长期硬扛；
- 业务失败（超时/拒绝连接）按 ``failure_threshold`` 次隔离 ``isolation_seconds``，
  同一请求内失败即换站（调用方 exclude 已试过的站）；
- 独立健康复测：隔离中或长期未成功的主站每 ``probe_interval`` 复测一次；
  复测成功立即解除隔离、刷新延迟并回到轮换池；复测失败保持隔离，避免真实
  流量反复撞死站；
- 状态快照给出每站可用性、承担量（成功请求数/占比）、复测结果与时间。
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Set, Tuple

#: 公开的通达信行情主站地址（可按部署环境替换；不来自任何外部工具的私有清单）。
DEFAULT_HOSTS: Tuple[Tuple[str, int], ...] = (
    ("119.147.212.81", 7709),
    ("119.147.212.83", 7709),
    ("14.215.128.18", 7709),
    ("115.238.56.198", 7709),
    ("124.71.187.122", 7709),
    ("111.229.247.189", 7709),
)

DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_ISOLATION_SECONDS = 60.0
#: 隔离中/探活失败的主站复测间隔（秒）；也是探活失败后的最短复测周期。
DEFAULT_PROBE_INTERVAL_SECONDS = 30.0
#: 长期没有成功请求的主站多久复测一次（秒），用于把冷备站重新拉回轮换。
DEFAULT_PROBE_STALE_SECONDS = 180.0

#: 未探活过的延迟用该值排序（排在已探活节点之后）。
_UNKNOWN_LATENCY = float("inf")


@dataclass
class HostState:
    host: str
    port: int = 7709
    success: int = 0
    failure: int = 0
    consecutive_failures: int = 0
    latency_ms: Optional[float] = None
    isolated_until: float = 0.0
    last_error: str = ""
    #: 成功承担的业务请求数（轮换依据；探活成功不计入）。
    requests: int = 0
    last_success_at: Optional[float] = None
    last_failure_at: Optional[float] = None
    #: 最近一次健康复测：None=从未探活，False=失败，True=成功。
    probe_ok: Optional[bool] = None
    probe_at: Optional[float] = None
    probe_latency_ms: Optional[float] = None

    @property
    def key(self) -> str:
        return "%s:%d" % (self.host, self.port)


class HostPool:
    """主站候选与健康度（线程安全）。"""

    def __init__(self, hosts: Optional[Iterable] = None,
                 failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
                 isolation_seconds: float = DEFAULT_ISOLATION_SECONDS,
                 clock=time.monotonic) -> None:
        self.failure_threshold = max(int(failure_threshold), 1)
        self.isolation_seconds = max(float(isolation_seconds), 0.0)
        self._clock = clock
        self._lock = threading.Lock()
        self._states: List[HostState] = []
        for item in (hosts if hosts is not None else DEFAULT_HOSTS):
            self._states.append(_to_state(item))

    def _find(self, host: str, port: int) -> Optional[HostState]:
        for st in self._states:
            if st.host == host and st.port == port:
                return st
        return None

    def _get(self, host: str, port: int) -> HostState:
        st = self._find(host, port)
        if st is None:
            st = HostState(host=str(host), port=int(port))
            self._states.append(st)
        return st

    def candidates(self) -> List[Tuple[str, int]]:
        """全部主站候选：健康优先，其次按承担量/延迟/连续失败排序。"""
        now = self._clock()
        with self._lock:
            states = list(self._states)
        available = [s for s in states
                     if s.isolated_until <= now and s.probe_ok is not False]
        if not available:
            available = [s for s in states if s.isolated_until <= now]
        available.sort(key=self._rotation_key)
        avail_ids = {id(s) for s in available}
        rest = [s for s in states if id(s) not in avail_ids]
        rest.sort(key=lambda s: (s.isolated_until, s.consecutive_failures))
        return [(s.host, s.port) for s in available + rest]

    def pick(self, exclude: Optional[Iterable[Tuple[str, int]]] = None
             ) -> Optional[Tuple[str, int]]:
        """挑选本轮要用的主站：可用且探活未失败者中「承担量最少」优先。

        ``exclude`` 为本次请求内已失败过的站（失败即换站，不在同一轮重撞）。
        全部隔离时回退到最早解禁的站，保证「全挂」时仍能探测到真实失败。
        """
        now = self._clock()
        skip: Set[Tuple[str, int]] = {(h, p) for h, p in (exclude or ())}
        with self._lock:
            states = [s for s in self._states if (s.host, s.port) not in skip]
        if not states:
            return None
        pool = [s for s in states
                if s.isolated_until <= now and s.probe_ok is not False]
        if not pool:
            pool = [s for s in states if s.isolated_until <= now]
        if pool:
            st = min(pool, key=self._rotation_key)
        else:  # 全隔离：按最早解禁（仍给一次试探机会）
            st = min(states, key=lambda s: (s.isolated_until,
                                            s.consecutive_failures))
        return st.host, st.port

    @staticmethod
    def _rotation_key(st: "HostState"):
        return (st.requests,
                st.latency_ms if st.latency_ms is not None else _UNKNOWN_LATENCY,
                st.consecutive_failures)

    def available(self) -> List[Tuple[str, int]]:
        now = self._clock()
        with self._lock:
            return [(s.host, s.port) for s in self._states
                    if s.isolated_until <= now and s.probe_ok is not False]

    def report_success(self, host: str, port: int,
                       latency_ms: Optional[float] = None) -> None:
        with self._lock:
            st = self._get(host, port)
            st.success += 1
            st.requests += 1
            st.consecutive_failures = 0
            st.isolated_until = 0.0
            st.last_error = ""
            st.last_success_at = self._clock()
            if st.probe_ok is False:
                # 真实业务成功等价于一次健康复测通过，允许立即回池。
                st.probe_ok = True
                st.probe_at = st.last_success_at
            if latency_ms is not None and latency_ms >= 0:
                st.latency_ms = _ewma(st.latency_ms, latency_ms)

    def report_failure(self, host: str, port: int,
                       error: str = "") -> None:
        with self._lock:
            st = self._get(host, port)
            st.failure += 1
            st.consecutive_failures += 1
            st.last_error = str(error)[:200]
            st.last_failure_at = self._clock()
            if st.consecutive_failures >= self.failure_threshold:
                st.isolated_until = self._clock() + self.isolation_seconds

    def probe_targets(
        self,
        interval: float = DEFAULT_PROBE_INTERVAL_SECONDS,
        stale: float = DEFAULT_PROBE_STALE_SECONDS,
    ) -> List[Tuple[str, int]]:
        """本轮需要做健康复测的主站（隔离中 / 探活失败 / 长期未成功）。"""
        now = self._clock()
        interval = max(float(interval), 0.0)
        stale = max(float(stale), 0.0)
        out: List[Tuple[str, int]] = []
        with self._lock:
            states = list(self._states)
        for st in states:
            last_probe = st.probe_at
            if st.probe_ok is False or st.isolated_until > now:
                due = (last_probe is None or now - last_probe >= interval)
            else:
                cold = (st.last_success_at is None
                        or now - st.last_success_at >= stale)
                due = cold and (last_probe is None or now - last_probe >= interval)
            if due:
                out.append((st.host, st.port))
        return out

    def report_probe(self, host: str, port: int, ok: bool,
                     latency_ms: Optional[float] = None,
                     error: str = "") -> bool:
        """记录一次健康复测：成功即解除隔离并回池；失败保持隔离不接真实流量。

        返回 ``True`` 表示该站此前不可用、本次复测恢复（供调用方留恢复事件）。
        """
        with self._lock:
            st = self._get(host, port)
            now = self._clock()
            was_out = st.isolated_until > now or st.probe_ok is False
            st.probe_at = now
            st.probe_ok = bool(ok)
            if ok:
                st.probe_latency_ms = (round(float(latency_ms), 1)
                                       if latency_ms is not None else None)
                st.consecutive_failures = 0
                st.isolated_until = 0.0
                st.last_error = ""
                if latency_ms is not None and latency_ms >= 0:
                    st.latency_ms = _ewma(st.latency_ms, latency_ms)
            else:
                st.probe_latency_ms = None
                st.last_error = str(error)[:200] or st.last_error
                if st.isolated_until > 0.0:
                    # 已在隔离/待恢复：探活失败顺延隔离，避免真实流量撞死站。
                    st.isolated_until = max(
                        st.isolated_until, now + self.isolation_seconds)
            return bool(ok and was_out)

    def size(self) -> int:
        return len(self._states)

    def snapshot(self) -> List[dict]:
        now = self._clock()
        with self._lock:
            states = list(self._states)
            total = sum(s.requests for s in states)
        out = []
        for s in states:
            out.append({
                "host": s.key,
                "success": s.success,
                "failure": s.failure,
                "requests": s.requests,
                "share_pct": (round(s.requests * 100.0 / total, 1)
                              if total else 0.0),
                "consecutive_failures": s.consecutive_failures,
                "latency_ms": (round(s.latency_ms, 1)
                               if s.latency_ms is not None else None),
                "available": s.isolated_until <= now and s.probe_ok is not False,
                "isolated": s.isolated_until > now,
                "isolated_seconds_left": (round(max(0.0, s.isolated_until - now), 1)
                                          if s.isolated_until > now else 0.0),
                "last_error": s.last_error,
                "last_success_seconds_ago": _age(now, s.last_success_at),
                "last_failure_seconds_ago": _age(now, s.last_failure_at),
                "probe_ok": s.probe_ok,
                "probe_age_seconds": _age(now, s.probe_at),
                "probe_latency_ms": s.probe_latency_ms,
            })
        return out

    def summary(self) -> dict:
        """池级概览：可用/隔离数量、总承担量、最大单站占比。"""
        now = self._clock()
        with self._lock:
            states = list(self._states)
        total = sum(s.requests for s in states)
        usable = [s for s in states
                  if s.isolated_until <= now and s.probe_ok is not False]
        top = max(states, key=lambda s: s.requests) if states else None
        return {
            "size": len(states),
            "available": len(usable),
            "isolated": len(states) - len(usable),
            "served_total": total,
            "top_host": top.key if top is not None and top.requests else None,
            "top_share_pct": (round(top.requests * 100.0 / total, 1)
                              if top is not None and total else 0.0),
        }


def _ewma(prev: Optional[float], sample: float) -> float:
    return float(sample) if prev is None else prev * 0.7 + float(sample) * 0.3


def _age(now: float, at: Optional[float]) -> Optional[float]:
    if at is None:
        return None
    return round(max(0.0, now - at), 1)


def _to_state(item) -> HostState:
    if isinstance(item, HostState):
        return item
    if isinstance(item, dict):
        return HostState(host=str(item.get("host") or ""),
                         port=int(item.get("port") or 7709))
    if isinstance(item, str):
        text = item.strip()
        host, _, port = text.partition(":")
        return HostState(host=host, port=int(port) if port else 7709)
    if isinstance(item, Sequence) and len(item) >= 2:
        return HostState(host=str(item[0]), port=int(item[1]))
    raise ValueError("无法解析主站配置项: %r" % (item,))


def parse_hosts(value) -> Optional[List[HostState]]:
    """配置/环境变量 → 主站列表；空值返回 None（调用方回退内置默认）。"""
    if value is None:
        return None
    items = []
    if isinstance(value, str):
        items = [p.strip() for p in value.split(",") if p.strip()]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return None
    out = [_to_state(item) for item in items if item]
    return out or None


def load_host_pool(section: Optional[dict] = None, *,
                   failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
                   isolation_seconds: float = DEFAULT_ISOLATION_SECONDS,
                   clock=time.monotonic) -> HostPool:
    """按「环境变量 > 配置 > 内置默认」组装主站池。"""
    env = os.environ.get("TQ_MINUTE_HOSTS")
    configured = parse_hosts(env) or parse_hosts(
        (section or {}).get("hosts") if isinstance(section, dict) else None)
    hosts = configured if configured else list(DEFAULT_HOSTS)
    return HostPool(hosts, failure_threshold=failure_threshold,
                    isolation_seconds=isolation_seconds, clock=clock)


__all__ = [
    "DEFAULT_HOSTS", "HostPool", "HostState", "load_host_pool", "parse_hosts",
]
