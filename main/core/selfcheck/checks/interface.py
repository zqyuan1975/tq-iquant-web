"""接口层自检：路由可达 / 方法匹配 / 前后端入口对账 / 兜底路由。

设计要点：
- 后端路由用**模块级 import** 枚举（不启 lifespan，不建表、不连库、不发请求）；
- 前端调用从 ``web/src/api/*.ts`` 的 ``api.xxx(...)`` 与 ``EventSource(...)`` 抽取；
- 两侧路径都做「参数归一」后比较：``/stock-pools/${id}`` 与
  ``/api/stock-pools/{pool_id}`` 归一为 ``/api/stock-pools/{}`` 才可对齐。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..common import CheckFailed, CheckSkipped, read_text, truncate
from ..model import (
    BLOCKING,
    CHECK_ERROR,
    CHECK_FINDINGS,
    CHECK_OK,
    CHECK_SKIPPED,
    HINT,
    RISK,
    CheckResult,
    Finding,
)

LAYER = "interface"

#: 前端 axios 实例的调用方法 → HTTP 方法
_METHOD_MAP = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "delete": "DELETE",
    "patch": "PATCH",
}

_CALL_RE = re.compile(r"\bapi\s*\.\s*(get|post|put|delete|patch)\b")
_EVENT_SOURCE_RE = re.compile(r"new\s+EventSource\s*\(")
_PARAM_RE = re.compile(r"\{[^{}]*\}")
_TEMPLATE_PARAM_RE = re.compile(r"\$\{[^{}]*\}")

#: 后端兜底路由（404 envelope）的精确形态
_CATCH_ALL_PATH = "/api/{path:path}"

_IGNORED_METHODS = {"HEAD", "OPTIONS", "TRACE"}


@dataclass(frozen=True)
class RouteEntry:
    method: str
    path: str          # 归一后（参数 → {}）
    raw_path: str
    source: str = "backend"

    @property
    def subject(self) -> str:
        return f"{self.method} {self.raw_path}"


@dataclass(frozen=True)
class FrontendCall:
    method: str
    path: str          # 已补 /api 前缀并归一
    raw: str
    file: str
    line: int

    @property
    def subject(self) -> str:
        return f"{self.method} {self.path}"


# ----------------------------------------------------------------------
# 路径归一
# ----------------------------------------------------------------------

def normalize_path(path: str) -> str:
    """路径归一：模板参数统一为 ``{}``，去查询串与尾斜杠。"""
    text = str(path or "").strip()
    text = _TEMPLATE_PARAM_RE.sub("{}", text)
    text = _PARAM_RE.sub("{}", text)
    if "?" in text:
        text = text.split("?", 1)[0]
    if "#" in text:
        text = text.split("#", 1)[0]
    if len(text) > 1 and text.endswith("/"):
        text = text.rstrip("/")
    return text


def with_api_prefix(path: str) -> str:
    """前端调用路径补 baseURL（``/api``）。"""
    text = str(path or "").strip()
    if not text.startswith("/"):
        text = "/" + text
    if text == "/api" or text.startswith("/api/"):
        return text
    return "/api" + text


# ----------------------------------------------------------------------
# 后端路由枚举
# ----------------------------------------------------------------------

def enumerate_backend_routes(app) -> List[RouteEntry]:
    """展开 ``app.routes``（含 ``_IncludedRouter`` 的子路由）。

    FastAPI 会把 ``include_router`` 包成 ``_IncludedRouter``，其 ``.path`` 为 None，
    真正的 APIRoute 在 ``original_router.routes`` 里；且子路由 ``.path`` 已含完整
    前缀，不能再拼一次（拼了会得到 ``/api/x/api/x`` 的假路由）。
    """
    out: List[RouteEntry] = []
    for route in getattr(app, "routes", []):
        kind = type(route).__name__
        if kind == "Mount":
            continue
        if kind == "_IncludedRouter":
            prefix = getattr(route.original_router, "prefix", "") or ""
            candidates = getattr(route.original_router, "routes", [])
        else:
            prefix = getattr(route, "prefix", "") or ""
            candidates = [route]
        for sub in candidates:
            path = getattr(sub, "path", "") or ""
            if not path:
                continue
            if not path.startswith("/"):
                path = prefix + path
            methods = getattr(sub, "methods", None) or set()
            for method in sorted(methods):
                if method in _IGNORED_METHODS:
                    continue
                out.append(RouteEntry(method=method, path=normalize_path(path),
                                      raw_path=path))
    return out


def load_backend_app():
    """惰性 import ``core.main:app``（调用方需保证 main/ 在 sys.path 上）。"""
    try:
        from core.main import app  # noqa: PLC0415 — 故意惰性，避免影响工具启动
    except Exception as exc:  # noqa: BLE001 — 任何 import 失败都按阻断项报告
        raise CheckFailed(f"无法导入后端应用 core.main:app：{exc}") from exc
    return app


# ----------------------------------------------------------------------
# 前端调用抽取
# ----------------------------------------------------------------------

def _string_at(text: str, start: int) -> Optional[Tuple[str, int]]:
    """从 ``start`` 起找最近的「路径型」字符串字面量，返回 (内容, 结束下标)。

    只认 ``/`` 开头的字面量：泛型实参里也会出现字符串（``Omit<T, 'bucket'>``），
    那不是 URL，必须跳过继续找，否则 ``/live/sessions/{id}/pre-open-stats``
    这类调用会被误判成「没有字符串参数」。
    泛型实参里带分号是常见写法（``api.post<ApiResponse<{ ok: boolean; id: number }>>(``），
    所以 ``;`` 只有在括号/尖括号都不嵌套时才算「跨语句」终止符。
    """
    quote = None
    begin = -1
    depth = 0
    i = start
    # 窗口要够长：泛型实参可能写十几行（如 chan.ts 的 review/intraday，一行一个字段），
    # 400 字符会把它截断，调用被当成「没有 URL」漏掉，后端路由就误报成前端无入口。
    limit = min(len(text), start + 2000)
    while i < limit:
        ch = text[i]
        if quote is None:
            if ch in "'\"`":
                quote = ch
                begin = i + 1
            elif ch in "<({[":
                depth += 1
            elif ch in ">)}]":
                depth = max(0, depth - 1)
            elif ch == ";" and depth == 0:
                return None  # 跨语句了，说明这条调用没有字符串参数
        else:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                content = text[begin:i]
                if content.startswith("/") or content.startswith("`"):
                    return content, i + 1
                quote = None  # 类型参数里的普通字符串，继续往后找 URL
                begin = -1
        i += 1
    return None


def extract_frontend_calls(text: str, file_label: str) -> List[FrontendCall]:
    calls: List[FrontendCall] = []
    lines = text.splitlines()

    def line_of(offset: int) -> int:
        return text.count("\n", 0, offset) + 1

    for match in _CALL_RE.finditer(text):
        method = _METHOD_MAP[match.group(1)]
        found = _string_at(text, match.end())
        if found is None:
            continue
        raw, _ = found
        if not raw.startswith("/") and not raw.startswith("`"):
            continue
        calls.append(FrontendCall(
            method=method,
            path=normalize_path(with_api_prefix(raw)),
            raw=raw,
            file=file_label,
            line=line_of(match.start()),
        ))
    for match in _EVENT_SOURCE_RE.finditer(text):
        found = _string_at(text, match.end())
        if found is None:
            continue
        raw, _ = found
        if not raw.startswith("/"):
            continue
        calls.append(FrontendCall(
            method="GET",
            path=normalize_path(with_api_prefix(raw)),
            raw=raw,
            file=file_label,
            line=line_of(match.start()),
        ))
    del lines
    return calls


def collect_frontend_calls(api_dir: Path,
                           web_dir: Optional[Path] = None
                           ) -> List[FrontendCall]:
    """扫 ``web/src/api/*.ts`` 的 axios 调用 + 其余前端源码的 axios/``EventSource``。

    视图里直接 ``api.get('/x')``（不走 api 目录封装）同样是真实入口，只扫 api 目录
    会把这类调用漏掉，后端路由被误判成「前端无入口」。``__tests__`` 下的桩调用
    不是入口，排除。
    """
    api_dir = Path(api_dir)
    if not api_dir.exists():
        raise CheckSkipped(f"前端 api 目录不存在：{api_dir}")
    calls: List[FrontendCall] = []
    seen: Set[Tuple[str, str, str, int]] = set()

    def add(items: Iterable[FrontendCall]) -> None:
        for call in items:
            fingerprint = (call.method, call.path, call.file, call.line)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            calls.append(call)

    for ts_file in sorted(api_dir.glob("*.ts")):
        text = read_text(ts_file)
        if text is None:
            continue
        add(extract_frontend_calls(text, ts_file.name))

    if web_dir is not None and Path(web_dir).exists():
        for path in sorted(Path(web_dir).rglob("*")):
            if path.suffix not in (".ts", ".vue", ".js"):
                continue
            if path.parent == api_dir:
                continue  # 上面已扫过
            if "__tests__" in path.parts:
                continue  # 测试桩不等于页面入口
            try:
                head = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "api." not in head and "EventSource" not in head:
                continue
            add(extract_frontend_calls(head, path.name))
    return calls


# ----------------------------------------------------------------------
# 对账
# ----------------------------------------------------------------------

def diff_calls(routes: Sequence[RouteEntry],
               calls: Sequence[FrontendCall]) -> Dict[str, List]:
    by_path: Dict[str, Set[str]] = {}
    for route in routes:
        by_path.setdefault(route.path, set()).add(route.method)

    missing_backend: List[FrontendCall] = []
    method_mismatch: List[FrontendCall] = []
    matched_paths: Set[str] = set()
    for call in calls:
        methods = by_path.get(call.path)
        if methods is None:
            missing_backend.append(call)
            continue
        if call.method not in methods:
            method_mismatch.append(call)
            continue
        matched_paths.add(call.path)
    return {
        "missing_backend": missing_backend,
        "method_mismatch": method_mismatch,
        "matched_paths": sorted(matched_paths),
    }


def _unused_backend(routes: Sequence[RouteEntry],
                    matched_paths: Set[str]) -> List[RouteEntry]:
    return [
        route for route in routes
        if route.raw_path.startswith("/api/")
        and route.path not in matched_paths
        and route.raw_path != _CATCH_ALL_PATH
    ]


# ----------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------

def run(paths, options) -> List[CheckResult]:
    results: List[CheckResult] = []
    try:
        app = load_backend_app()
        routes = enumerate_backend_routes(app)
    except CheckFailed as exc:
        results.append(CheckResult(
            layer=LAYER, name="app_import", status=CHECK_ERROR,
            message=str(exc),
            findings=[Finding(
                layer=LAYER, code="app_import_failed", severity=BLOCKING,
                title="后端应用无法枚举路由（接口层全部结论失效）",
                detail=str(exc),
                subject="core.main:app",
            )],
        ))
        return results

    results.append(CheckResult(
        layer=LAYER, name="route_enumerate", status=CHECK_OK,
        message=f"后端路由 {len(routes)} 条",
    ))

    # 兜底路由（404/405 统一 envelope）缺失 → 前端会拿到 HTML/裸 detail
    catch_all = [r for r in routes if r.raw_path == _CATCH_ALL_PATH]
    if not catch_all:
        results.append(CheckResult(
            layer=LAYER, name="catch_all", status=CHECK_FINDINGS,
            findings=[Finding(
                layer=LAYER, code="catch_all_missing", severity=BLOCKING,
                title="缺少 /api/{path:path} 兜底路由",
                detail="未知接口会落到静态 SPA 兜底或裸 404，前端拿不到统一 envelope。",
                subject=_CATCH_ALL_PATH,
            )],
        ))
    else:
        methods = sorted({r.method for r in catch_all})
        results.append(CheckResult(
            layer=LAYER, name="catch_all", status=CHECK_OK,
            message=f"兜底路由方法：{', '.join(methods)}",
        ))

    # 探针依赖的健康检查
    health_paths = {r.raw_path for r in routes}
    lacking = [p for p in ("/health", "/api/health") if p not in health_paths]
    if lacking:
        results.append(CheckResult(
            layer=LAYER, name="health_route", status=CHECK_FINDINGS,
            findings=[Finding(
                layer=LAYER, code="health_route_missing", severity=HINT,
                title="健康检查路由缺失",
                detail="--probe 依赖 /health 与 /api/health 判断后端是否在线。",
                subject=",".join(lacking), samples=truncate(lacking),
            )],
        ))
    else:
        results.append(CheckResult(layer=LAYER, name="health_route",
                                   status=CHECK_OK))

    # 前后端对账
    try:
        calls = collect_frontend_calls(paths.api_source_dir, paths.web_dir)
    except CheckSkipped as exc:
        results.append(CheckResult(layer=LAYER, name="frontend_scan",
                                   status=CHECK_SKIPPED, message=str(exc)))
        calls = []
    except CheckFailed as exc:
        results.append(CheckResult(
            layer=LAYER, name="frontend_scan", status=CHECK_ERROR,
            message=str(exc),
            findings=[Finding(layer=LAYER, code="frontend_scan_failed",
                              severity=HINT, title="前端调用扫描失败",
                              detail=str(exc), subject="web/src/api")],
        ))
        calls = []

    if calls:
        diff = diff_calls(routes, calls)
        findings: List[Finding] = []
        missing = diff["missing_backend"]
        if missing:
            findings.append(Finding(
                layer=LAYER, code="frontend_missing_backend", severity=BLOCKING,
                title="前端调用但后端不存在对应路由",
                detail="这些调用必然 404，相关页面/按钮一用就报错。",
                subject=",".join(sorted({c.path for c in missing})),
                count=len(missing),
                samples=truncate(
                    f"{c.method} {c.path} ← {c.file}:{c.line}" for c in missing),
            ))
        mismatch = diff["method_mismatch"]
        if mismatch:
            findings.append(Finding(
                layer=LAYER, code="method_mismatch", severity=BLOCKING,
                title="路由存在但 HTTP 方法不匹配",
                detail="路径能命中别的路由或返回 405，前端请求会失败。",
                subject=",".join(sorted({c.path for c in mismatch})),
                count=len(mismatch),
                samples=truncate(
                    f"{c.method} {c.path} ← {c.file}:{c.line}" for c in mismatch),
            ))
        unused = _unused_backend(routes, set(diff["matched_paths"]))
        if unused:
            findings.append(Finding(
                layer=LAYER, code="backend_unused", severity=HINT,
                title="后端有路由但前端无调用入口",
                detail="可能是内部/运维接口，也可能是前端漏接；仅作提示。",
                subject="unused",
                count=len(unused),
                samples=truncate(f"{r.method} {r.raw_path}" for r in unused),
            ))
        results.append(CheckResult(
            layer=LAYER, name="frontend_backend_contract",
            status=CHECK_FINDINGS if findings else CHECK_OK,
            message=f"前端调用 {len(calls)} 处，命中 {len(diff['matched_paths'])} 个路径",
            findings=findings,
        ))
    return results
