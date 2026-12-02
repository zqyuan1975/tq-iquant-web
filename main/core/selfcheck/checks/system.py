"""系统层自检：迁移单头、配置漂移、日志异常、连接池、在线状态、封装同源。

只读边界：不执行 alembic upgrade、不写配置、不启动/停止任何会话；网络请求仅在
``--probe`` 时发生（后端的 /health 与 /api/system/db-pool、桥的 /ping）。
"""
from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from ..common import (
    CheckFailed,
    CheckSkipped,
    flatten,
    open_readonly,
    read_json,
    read_text,
    scalar,
    table_names,
    tail_lines,
    truncate,
)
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

LAYER = "system"

#: QMT 桥（股票账户腿）现网端口，见 core/config.py 的常量
EXPECTED_BRIDGE_PORT = 8790
#: 连接池默认容量（config.database.pool_size 缺省值）
DEFAULT_POOL_SIZE = 15
#: 日志扫描窗口
LOG_TAIL_BYTES = 512 * 1024
LOG_TRACEBACK_HINT = 20
#: 日志命中的判定时间窗口（小时），可用 `selfcheck.log_scan_window_hours` 覆盖
LOG_SCAN_WINDOW_HOURS = 24
#: 封装产物内前端入口
PACKAGED_INDEX = Path("_internal") / "web" / "dist" / "index.html"

_REVISION_RE = re.compile(
    r"^(revision|down_revision)\s*(?::[^=\n]+)?=\s*(.+?)\s*$", re.MULTILINE)

_LOG_PATTERNS = (
    ("database is locked", RISK, "数据库锁等待超时（database is locked）"),
    ("QueuePool limit", RISK, "连接池耗尽（QueuePool limit）"),
    ("CRITICAL", RISK, "CRITICAL 级日志"),
    ("Traceback (most recent call last)", HINT, "异常堆栈（Traceback）"),
)

#: 日志行首时间戳（logging 的 asctime：``%Y-%m-%d %H:%M:%S``，本地墙钟）
_LOG_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")


def _finding(code: str, severity: str, title: str, detail: str = "",
             subject: str = "", count: int = 1,
             samples=()) -> Finding:
    return Finding(layer=LAYER, code=code, severity=severity, title=title,
                   detail=detail, subject=subject, count=count,
                   samples=tuple(samples))


def _guard(name: str, fn) -> CheckResult:
    started = dt.datetime.now()
    try:
        findings = fn()
        elapsed = int((dt.datetime.now() - started).total_seconds() * 1000)
        return CheckResult(
            layer=LAYER, name=name,
            status=CHECK_FINDINGS if findings else CHECK_OK,
            findings=list(findings), elapsed_ms=elapsed,
        )
    except CheckSkipped as exc:
        return CheckResult(layer=LAYER, name=name, status=CHECK_SKIPPED,
                           message=str(exc))
    except CheckFailed as exc:
        elapsed = int((dt.datetime.now() - started).total_seconds() * 1000)
        return CheckResult(
            layer=LAYER, name=name, status=CHECK_ERROR, message=str(exc),
            elapsed_ms=elapsed,
            findings=[_finding(code=f"{name}_failed", severity=HINT,
                               title=f"检查项无法执行：{name}", detail=str(exc),
                               subject=name)],
        )
    except Exception as exc:  # noqa: BLE001 — 单项异常不中断整轮自检
        elapsed = int((dt.datetime.now() - started).total_seconds() * 1000)
        return CheckResult(
            layer=LAYER, name=name, status=CHECK_ERROR,
            message=f"{type(exc).__name__}: {exc}", elapsed_ms=elapsed,
            findings=[_finding(code=f"{name}_error", severity=HINT,
                               title=f"检查项异常：{name}",
                               detail=f"{type(exc).__name__}: {exc}",
                               subject=name)],
        )


# ----------------------------------------------------------------------
# 迁移单头
# ----------------------------------------------------------------------

def parse_migration_graph(alembic_dir: Path) -> Dict[str, Any]:
    """解析 versions/*.py 的 revision / down_revision，返回 {revisions, heads}。"""
    versions_dir = Path(alembic_dir) / "versions"
    if not versions_dir.is_dir():
        raise CheckSkipped(f"迁移目录不存在：{versions_dir}")
    revisions: Dict[str, Optional[str]] = {}
    children: Dict[str, int] = {}
    files = sorted(p for p in versions_dir.glob("*.py") if p.name != "__init__.py")
    if not files:
        raise CheckSkipped(f"迁移目录为空：{versions_dir}")
    for path in files:
        text = read_text(path) or ""
        found: Dict[str, Any] = {}
        for match in _REVISION_RE.finditer(text):
            key, raw = match.group(1), match.group(2).strip()
            try:
                found[key] = ast.literal_eval(raw)
            except (ValueError, SyntaxError):
                found[key] = None
        revision = found.get("revision")
        if not isinstance(revision, str) or not revision:
            continue  # 非版本脚本（工具函数等）
        down = found.get("down_revision")
        revisions[revision] = down if isinstance(down, str) else None
        parents = down if isinstance(down, (tuple, list)) else ([down] if down else [])
        for parent in parents:
            if isinstance(parent, str):
                children[parent] = children.get(parent, 0) + 1
    if not revisions:
        raise CheckSkipped(f"未解析到任何迁移 revision：{versions_dir}")
    heads = sorted(rev for rev in revisions if children.get(rev, 0) == 0)
    return {"revisions": revisions, "heads": heads, "count": len(revisions)}


def check_alembic_heads(paths) -> List[Finding]:
    graph = parse_migration_graph(paths.alembic_dir)
    heads: List[str] = graph["heads"]
    findings: List[Finding] = []
    if len(heads) > 1:
        findings.append(_finding(
            code="alembic_multi_head", severity=BLOCKING,
            title="alembic 存在多个 head（迁移分叉）",
            detail="多头会让 upgrade 需要手工 merge，出包/升级流程必然中断。",
            subject="alembic", count=len(heads),
            samples=truncate(heads, limit=6),
        ))
    elif not heads:
        findings.append(_finding(
            code="alembic_no_head", severity=BLOCKING,
            title="alembic 迁移图没有 head（疑似环）",
            detail=f"解析到 {graph['count']} 个 revision 但没有终端节点。",
            subject="alembic",
        ))

    conn = open_readonly(paths.database_path)
    try:
        if "alembic_version" not in table_names(conn):
            findings.append(_finding(
                code="alembic_version_table_missing", severity=BLOCKING,
                title="业务库没有 alembic_version 表",
                detail="库不可判定版本，升级/回滚都无法对齐。",
                subject="alembic_version",
            ))
            return findings
        current = scalar(conn, "select version_num from alembic_version")
    finally:
        conn.close()

    revisions = graph["revisions"]
    if not current:
        findings.append(_finding(
            code="alembic_version_empty", severity=BLOCKING,
            title="业务库 alembic_version 为空",
            detail="库结构与迁移脚本无法对应。",
            subject="alembic_version",
        ))
    elif current not in revisions:
        findings.append(_finding(
            code="alembic_version_unknown", severity=BLOCKING,
            title="业务库版本不在迁移脚本集合内",
            detail=f"库内 revision={current}，代码里没有这个版本；"
                   "可能是另一分支的库或迁移文件被删。",
            subject=str(current),
        ))
    elif heads and current not in heads:
        findings.append(_finding(
            code="alembic_version_behind", severity=RISK,
            title="业务库版本落后于代码 head",
            detail=f"库内 {current}，代码 head 为 {', '.join(heads)}；"
                   "有未执行迁移，新代码读旧表会出错。",
            subject=str(current),
        ))
    return findings


# ----------------------------------------------------------------------
# 配置漂移
# ----------------------------------------------------------------------

def _load_yaml(path: Path, label: str) -> dict:
    text = read_text(path)
    if text is None:
        raise CheckSkipped(f"{label} 不存在：{path}")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CheckFailed(f"{label} 无法解析 YAML：{exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise CheckFailed(f"{label} 顶层不是映射：{type(data).__name__}")
    return data


def _code_defaults() -> Optional[dict]:
    try:
        from core.config import _defaults  # noqa: PLC0415 — 惰性，避免工具启动即 import
        return _defaults()
    except Exception:  # noqa: BLE001 — 代码默认值取不到时降级为两方比较
        return None


def check_config_drift(paths) -> List[Finding]:
    findings: List[Finding] = []
    config = _load_yaml(paths.config_path, "运行配置 config.yaml")
    template = _load_yaml(paths.template_path, "配置模板")
    defaults = _code_defaults()

    cfg_flat = flatten("", config)
    tpl_flat = flatten("", template)

    missing_in_config = sorted(set(tpl_flat) - set(cfg_flat))
    if missing_in_config:
        findings.append(_finding(
            code="config_missing_key", severity=HINT,
            title="模板有、运行配置缺失的键",
            detail="缺失键会回落到代码默认值（多为关闭），升级后新功能可能静默不生效。"
                   "打包版启动会自动补齐，源码运行不会。",
            subject="config.yaml", count=len(missing_in_config),
            samples=truncate(missing_in_config),
        ))
    extra_in_config = sorted(set(cfg_flat) - set(tpl_flat))
    if extra_in_config:
        findings.append(_finding(
            code="config_extra_key", severity=HINT,
            title="运行配置有、模板没有的键",
            detail="可能是已废弃键或手工新增；模板不覆盖时出包会丢失这些设置。",
            subject="config.yaml", count=len(extra_in_config),
            samples=truncate(extra_in_config),
        ))
    if defaults is not None:
        def_flat = flatten("", defaults)
        missing_in_template = sorted(set(def_flat) - set(tpl_flat))
        if missing_in_template:
            findings.append(_finding(
                code="template_missing_default", severity=HINT,
                title="代码默认值有、模板没有的键",
                detail="新部署从模板生成配置时拿不到这些键的显式值。",
                subject="config.template.yaml", count=len(missing_in_template),
                samples=truncate(missing_in_template),
            ))
        drift = [k for k in sorted(set(def_flat) & set(cfg_flat))
                 if def_flat[k] != cfg_flat[k]]
        if drift:
            findings.append(_finding(
                code="config_value_drift", severity=HINT,
                title="运行配置与代码默认值不同",
                detail="正常运行也会发生（用户改过开关），仅提示以便出包前确认。",
                subject="config.yaml", count=len(drift),
                samples=truncate(drift),
            ))

    # 历史坑：live 腿指向 8791（信用账户）导致实盘连不上桥
    for leg in ("live", "simulation"):
        url = str(((config.get("iquant_bridge") or {}).get(leg) or {})
                  .get("base_url") or "")
        port = _port_of(url)
        if port is not None and port != EXPECTED_BRIDGE_PORT:
            findings.append(_finding(
                code="bridge_port_mismatch", severity=HINT,
                title="QMT 桥端口与现网不一致",
                detail=f"iquant_bridge.{leg}.base_url={url}；现网股票账户腿为 "
                       f"{EXPECTED_BRIDGE_PORT}。",
                subject=f"iquant_bridge.{leg}",
            ))
    return findings


def _port_of(url: str) -> Optional[int]:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return None
    if parsed.port:
        return int(parsed.port)
    if parsed.scheme == "http":
        return 80
    if parsed.scheme == "https":
        return 443
    return None


# ----------------------------------------------------------------------
# 日志异常扫描
# ----------------------------------------------------------------------

def _line_time(line: str) -> Optional[dt.datetime]:
    match = _LOG_TS_RE.match(line)
    if not match:
        return None
    try:
        return dt.datetime.strptime(
            f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _log_scan_window_hours(paths) -> float:
    """日志命中的判定窗口（小时）：``selfcheck.log_scan_window_hours``，缺省 24。

    只读解析 config.yaml；文件缺失/非法/非正数一律回落默认值（自检不能因为
    读配置失败而报错，也不能退化成「全部算风险」）。
    """
    text = read_text(Path(paths.config_path))
    if not text:
        return LOG_SCAN_WINDOW_HOURS
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return LOG_SCAN_WINDOW_HOURS
    section = data.get("selfcheck") if isinstance(data, dict) else None
    raw = section.get("log_scan_window_hours") if isinstance(section, dict) else None
    try:
        hours = float(raw)
    except (TypeError, ValueError):
        return LOG_SCAN_WINDOW_HOURS
    return hours if hours > 0 else LOG_SCAN_WINDOW_HOURS


def _fmt_hours(hours: float) -> str:
    return str(int(hours)) if float(hours).is_integer() else str(hours)


def check_logs(paths, now: Optional[dt.datetime] = None) -> List[Finding]:
    """尾部日志关键字扫描（按时间窗口判定严重级）。

    只有窗口内的命中才计入风险；窗口外的历史命中降为提示，保留「共命中 N 次 +
    最近一次时间」——库锁/池满确实发生过，不删日志也不假装没有，但不再长期挂红。

    命中行常常是堆栈的续行（``sqlite3.OperationalError: database is locked``），
    本身没有时间戳，因此按「最近一条带时间戳的日志行」归属时间；整段都取不到
    时间戳时按窗口内处理（宁严不松）。
    """
    logs_dir = Path(paths.logs_dir)
    if not logs_dir.is_dir():
        raise CheckSkipped(f"日志目录不存在：{logs_dir}")
    # core.log.1 是轮转出来的旧文件，必须先读，时间戳才能顺序推进
    targets = [logs_dir / "core.log.1", logs_dir / "core.log"]
    lines: List[str] = []
    for target in targets:
        lines.extend(tail_lines(target, max_bytes=LOG_TAIL_BYTES))
    if not lines:
        raise CheckSkipped("core.log 无内容或不存在")

    stamped: List[Tuple[str, Optional[dt.datetime]]] = []
    last_ts: Optional[dt.datetime] = None
    for line in lines:
        ts = _line_time(line)
        if ts is not None:
            last_ts = ts
        stamped.append((line, last_ts))

    window_hours = _log_scan_window_hours(paths)
    cutoff = (now or dt.datetime.now()) - dt.timedelta(hours=window_hours)
    window_text = f"{_fmt_hours(window_hours)} 小时"

    findings: List[Finding] = []
    for needle, severity, title in _LOG_PATTERNS:
        matched = [(line, ts) for line, ts in stamped if needle in line]
        if not matched:
            continue
        total = len(matched)
        recent = [(line, ts) for line, ts in matched if ts is None or ts >= cutoff]
        count = len(recent)
        code = f"log_{needle.split()[0].lower().strip('(')}"

        if not count:
            # 窗口外历史命中：降为提示，只留计数与最近一次时间
            if needle.startswith("Traceback") and total < LOG_TRACEBACK_HINT:
                continue  # 少量历史堆栈仍属正常业务异常，不单列
            latest = max((ts for _, ts in matched if ts is not None), default=None)
            ordered = sorted((p for p in matched if p[1] is not None),
                             key=lambda p: p[1], reverse=True)
            findings.append(_finding(
                code=code, severity=HINT,
                title=f"{title}（近 {window_text}无新增）",
                detail=f"日志尾部（{LOG_TAIL_BYTES // 1024}KB × 2 文件）共命中 "
                       f"{total} 次，最近一次 "
                       f"{latest.strftime('%Y-%m-%d %H:%M:%S') if latest else '未知'}"
                       f"，均超出近 {window_text}窗口；保留计数、不删日志。",
                subject=needle, count=total,
                samples=truncate((line.strip()[:180] for line, _ in ordered),
                                 limit=5),
            ))
            continue

        if needle.startswith("Traceback") and count < LOG_TRACEBACK_HINT:
            continue  # 少量堆栈属正常业务异常
        if needle.startswith("Traceback") and count >= LOG_TRACEBACK_HINT * 5:
            severity = RISK
        detail = (f"日志尾部（{LOG_TAIL_BYTES // 1024}KB × 2 文件）近 {window_text}"
                  f"内命中 {count} 次")
        detail += f"（共 {total} 次）。" if total > count else "。"
        findings.append(_finding(
            code=code, severity=severity, title=title, detail=detail,
            subject=needle, count=count,
            samples=truncate((line.strip()[:180] for line, _ in recent), limit=5),
        ))
    return findings


# ----------------------------------------------------------------------
# 连接池（--probe）
# ----------------------------------------------------------------------

def _http_json(url: str, timeout: float = 5.0) -> Tuple[Optional[dict], str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, str(exc)
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None, "响应不是 JSON"
    return (data if isinstance(data, dict) else None), ""


def check_pool_status(paths, options) -> List[Finding]:
    if not options.probe:
        raise CheckSkipped("连接池在线状态需要 --probe")
    url = options.api_base.rstrip("/") + "/api/system/db-pool"
    payload, error = _http_json(url)
    if payload is None:
        return [_finding(
            code="pool_probe_unreachable", severity=HINT,
            title="无法读取连接池状态",
            detail=f"{url} 请求失败：{error}",
            subject="db-pool",
        )]
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    in_use = int(data.get("in_use") or 0)
    overflow = int(data.get("overflow") or 0)
    pool_size = int(data.get("pool_size") or DEFAULT_POOL_SIZE)
    findings: List[Finding] = []
    if in_use >= pool_size:
        findings.append(_finding(
            code="pool_exhausted", severity=RISK,
            title="数据库连接池被占满",
            detail=f"in_use={in_use} / pool_size={pool_size}，overflow={overflow}；"
                   "接口与 tick 会排队超时。",
            subject="db-pool", count=in_use,
            samples=truncate(json.dumps(x, ensure_ascii=False)
                             for x in (data.get("oldest") or [])[:3]),
        ))
    elif overflow > 0:
        findings.append(_finding(
            code="pool_overflow", severity=HINT,
            title="连接池已使用 overflow 连接",
            detail=f"in_use={in_use} / pool_size={pool_size}，overflow={overflow}。",
            subject="db-pool", count=overflow,
        ))
    return findings


# ----------------------------------------------------------------------
# 在线状态（--probe）
# ----------------------------------------------------------------------

def check_liveness(paths, options) -> List[Finding]:
    if not options.probe:
        raise CheckSkipped("后端/桥在线状态需要 --probe（默认不打行情探针）")
    findings: List[Finding] = []
    api_base = options.api_base.rstrip("/")
    payload, error = _http_json(api_base + "/health")
    if payload is None:
        findings.append(_finding(
            code="backend_offline", severity=HINT,
            title="后端 /health 不可达",
            detail=f"{api_base}/health：{error}",
            subject="backend",
        ))
    bridge = str(getattr(options, "bridge_base", "") or "").rstrip("/")
    if bridge:
        payload, error = _http_json(bridge + "/ping", timeout=8.0)
        if payload is None:
            findings.append(_finding(
                code="bridge_offline", severity=RISK,
                title="QMT 桥 /ping 不可达",
                detail=f"{bridge}/ping：{error}；实盘/模拟下单通道会全部失败。",
                subject="bridge",
            ))
    return findings


# ----------------------------------------------------------------------
# 封装产物同源
# ----------------------------------------------------------------------

def _sha256(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _git_short_head(root: Path) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(root),
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _iss_version(path: Path) -> Optional[str]:
    text = read_text(path)
    if not text:
        return None
    match = re.search(r'#define\s+AppVersion\s+"([^"]+)"', text)
    return match.group(1) if match else None


def check_build_parity(paths) -> List[Finding]:
    dist_dir = Path(paths.dist_dir)
    if not dist_dir.is_dir():
        raise CheckSkipped(f"未发现封装产物目录：{dist_dir}")
    findings: List[Finding] = []
    info = read_json(dist_dir / "build-info.json")
    if not info:
        findings.append(_finding(
            code="build_info_missing", severity=RISK,
            title="封装产物缺少 build-info.json",
            detail="无法判断产物来自哪个提交，也无法校验版本一致性。",
            subject="build-info.json",
        ))
        return findings

    iss_version = _iss_version(paths.version_iss)
    app_version = str(info.get("app_version") or "")
    if iss_version and app_version and iss_version != app_version:
        findings.append(_finding(
            code="build_version_mismatch", severity=HINT,
            title="封装版本与版本单一来源不一致",
            detail=f"build-info={app_version}，packaging/app-version.iss={iss_version}。",
            subject="build-info.json",
        ))
    if info.get("git_dirty") is not False:
        findings.append(_finding(
            code="build_dirty", severity=RISK,
            title="封装产物来自脏工作区",
            detail=f"build-info.git_dirty={info.get('git_dirty')!r}，"
                   "产物与源码不同源。",
            subject="build-info.json",
        ))
    head = _git_short_head(paths.root)
    commit = str(info.get("git_commit") or "")
    if head and commit and commit != "unknown" and not head.startswith(commit) \
            and not commit.startswith(head):
        findings.append(_finding(
            code="build_commit_drift", severity=HINT,
            title="封装产物提交与当前 HEAD 不同",
            detail=f"build-info.git_commit={commit}，当前 HEAD={head}。",
            subject="build-info.json",
        ))

    packaged_index = dist_dir / PACKAGED_INDEX
    source_index = Path(paths.web_dist_dir) / "index.html"
    if packaged_index.exists() and source_index.exists():
        packaged_hash = _sha256(packaged_index)
        source_hash = _sha256(source_index)
        if packaged_hash and source_hash and packaged_hash != source_hash:
            findings.append(_finding(
                code="build_frontend_mismatch", severity=RISK,
                title="封装内前端入口与源码构建产物不一致",
                detail="包内 _internal/web/dist/index.html 与 web/dist/index.html "
                       "哈希不同；用户装到的是旧前端。",
                subject="_internal/web/dist/index.html",
            ))
    elif not packaged_index.exists():
        findings.append(_finding(
            code="build_frontend_missing", severity=RISK,
            title="封装产物缺少前端入口",
            detail=str(PACKAGED_INDEX),
            subject="_internal/web/dist",
        ))
    return findings


def run(paths, options) -> List[CheckResult]:
    return [
        _guard("alembic_heads", lambda: check_alembic_heads(paths)),
        _guard("config_drift", lambda: check_config_drift(paths)),
        _guard("log_scan", lambda: check_logs(paths)),
        _guard("db_pool", lambda: check_pool_status(paths, options)),
        _guard("liveness", lambda: check_liveness(paths, options)),
        _guard("build_parity", lambda: check_build_parity(paths)),
    ]
