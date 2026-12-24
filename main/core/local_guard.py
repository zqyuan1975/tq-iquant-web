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
    """ASGI 中间件：本机 Host / 同源写请求之外一律 403。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        response = check_request(
            scope.get("method", ""), scope.get("headers") or [],
            enabled=guard_enabled())
        if response is None:
            return await self.app(scope, receive, send)
        await response(scope, receive, send)
        return None
