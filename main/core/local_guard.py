"""本机访问防护（2026-12-24）：Host / Origin 白名单，挡住 DNS 重绑定与跨站写请求。

背景：本服务无账号体系、无 token，只靠「只监听 127.0.0.1」来限定访问者；但浏览器
里的恶意页面可以把攻击者域名解析到 127.0.0.1（DNS rebinding），此时请求的 Host 是
攻击者域名，后端照收不误——实盘下单/熔断/资金基准都会被跨站改掉。

两条规则（都不加账号、不加 token）：
1. ``Host`` 必须是本机（127.0.0.1 / localhost / [::1]），带端口也可以；缺失 Host
   的极简客户端（HTTP/1.0、部分脚本）放行，避免破坏既有直连脚本。
2. 写方法（POST/PUT/PATCH/DELETE）若带 ``Origin`` 且其主机不是本机 → 拒绝。
   GET 不校验 Origin（前端同源 GET、SSE、直连脚本一律不受影响）。

开关：``config.server.local_only_guard``，**默认开启**；置 false 时完全跳过（行为与
改动前逐字一致）。ASGI TestClient 的伪主机 ``testserver`` 视为本机——它不是可解析的
真实域名，攻击者无法让浏览器发出该 Host。
"""
from typing import Iterable, Optional

import threading
import time
from pathlib import Path

from starlette.responses import JSONResponse

#: 允许的主机名（不含端口）
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})
#: 需要校验 Origin 的写方法
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _split_host(value: Optional[str]) -> str:
    """``host[:port]`` / ``[::1]:port`` → 主机名（小写）；无法解析返回空串。"""
    text = (value or "").strip().lower()
    if not text:
        return ""
    if text.startswith("["):
        end = text.find("]")
        return text[1:end] if end > 0 else text
    if text.count(":") == 1:
        return text.split(":", 1)[0]
    return text


def origin_host(origin: Optional[str]) -> str:
    """``scheme://host[:port]`` → 主机名；``null``/异常值返回空串。"""
    text = (origin or "").strip()
    if not text or text.lower() == "null":
        return ""
    marker = "://"
    if marker in text:
        text = text.split(marker, 1)[1]
    return _split_host(text.split("/", 1)[0])


def guard_enabled(config: Optional[dict] = None) -> bool:
    """读 ``server.local_only_guard``；缺键/读取异常按「开启」（宁可多挡）。"""
    if config is None:
        try:
            from core.config import load_config

            config = load_config()
        except Exception:  # noqa: BLE001 — 配置读失败按开启处理
            return True
    section = (config or {}).get("server")
    if not isinstance(section, dict) or "local_only_guard" not in section:
        return True
    return bool(section.get("local_only_guard"))


#: 配置缓存 TTL（秒）：取不到配置文件 mtime/size 时的兜底失效间隔。
GUARD_CACHE_TTL_SECONDS = 5.0
_CACHE_LOCK = threading.Lock()
#: {"checked_at": monotonic 时刻, "stamp": 配置文件 (路径, mtime_ns, size), "enabled": bool}
_CACHE: dict = {"checked_at": None, "stamp": None, "enabled": True}


def _config_stamp():
    """当前配置文件的 (路径, mtime_ns, size)；取不到返回 None。"""
    try:
        from core.config import _default_config_path

        path = Path(_default_config_path())
        stat = path.stat()
        return (str(path), int(stat.st_mtime_ns), int(stat.st_size))
    except Exception:  # noqa: BLE001 — 无配置文件/属性不可用 → 交给 TTL 兜底
        return None


def reset_guard_cache() -> None:
    """清空配置缓存（测试与热重载用）。"""
    with _CACHE_LOCK:
        _CACHE.update(checked_at=None, stamp=None, enabled=True)


def guard_enabled_cached(*, ttl: float = GUARD_CACHE_TTL_SECONDS,
                         now: Optional[float] = None) -> bool:
    """带缓存的 :func:`guard_enabled`（中间件每请求调用，避免重复解析 YAML）。

    中间件此前每个 HTTP 请求都 ``load_config()``：读盘 + YAML 解析 + 与默认值
    深度合并，SSE/health 轮询下是纯浪费。这里按「配置文件 mtime_ns + size」失效
    ——改配置后**立刻**重新解析；取不到文件属性时退回 ``ttl`` 兜底（默认 5s），
    保证「改配置后能及时生效」且不会永久用旧值。配置内容未变时只解析一次。
    """
    ttl = float(GUARD_CACHE_TTL_SECONDS if ttl is None else ttl)
    now_value = time.monotonic() if now is None else float(now)
    stamp = _config_stamp()
    with _CACHE_LOCK:
        checked_at = _CACHE["checked_at"]
        if (checked_at is not None
                and now_value - float(checked_at) < ttl
                and (stamp is None or stamp == _CACHE["stamp"])):
            return bool(_CACHE["enabled"])
    enabled = guard_enabled()
    with _CACHE_LOCK:
        _CACHE.update(checked_at=now_value, stamp=stamp, enabled=enabled)
    return enabled


def _reject(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"code": 403, "message": message, "data": None},
    )


def check_request(method: str, headers: Iterable, *,
                  enabled: bool = True):
    """判定是否放行；返回 None=放行，否则返回 403 JSONResponse。

    纯函数（header 为 ``[(name, value)]`` 的字节或字符串对），便于单测。
    """
    if not enabled:
        return None
    pairs = {}
    for raw_name, raw_value in headers:
        name = (raw_name.decode("latin-1") if isinstance(raw_name, bytes)
                else str(raw_name)).lower()
        value = (raw_value.decode("latin-1") if isinstance(raw_value, bytes)
                 else str(raw_value))
        pairs[name] = value
    host = _split_host(pairs.get("host"))
    if host and host not in LOCAL_HOSTS:
        return _reject("仅允许本机访问（Host=%s）" % host)
    if (method or "").upper() in WRITE_METHODS:
        origin = pairs.get("origin")
        if origin:
            ohost = origin_host(origin)
            if ohost not in LOCAL_HOSTS:
                return _reject("跨站写请求已拒绝（Origin=%s）" % origin)
    return None


class LocalOnlyGuardMiddleware:
    """ASGI 中间件：本机 Host / 同源写请求之外一律 403。

    开关读 ``guard_enabled_cached``（配置解析结果按「文件 mtime/size + 短 TTL」
    缓存），每请求不再重复解析 config.yaml；改配置仍会立即生效。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        response = check_request(
            scope.get("method", ""), scope.get("headers") or [],
            enabled=guard_enabled_cached())
        if response is None:
            return await self.app(scope, receive, send)
        await response(scope, receive, send)
        return None
