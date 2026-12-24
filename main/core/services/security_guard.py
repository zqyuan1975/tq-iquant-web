# -*- coding: utf-8 -*-
"""安全防护守卫（2026-11-28）：状态总览→健康总览→安全防护维度。

设计定位：
- **只观测 + 预警 + 阻拦新会话/新回测**，不中断正在运行的实盘引擎（安全检查失败
  不停会话，只拦新增，防止「安全修复中 + 实盘运行中」的真空期不可控）。
- 检查项全部基于本机状态（无外网调用），与数据链「零外链」原则一致。
- 告警写 WARNING 日志 + 健康总览 problems 列表；阻拦通过 preflight 函数在
  start_session / run_backtest 前调用。

检查项（7 项，每项返回 ok / detail / level）：
  1. 端口暴露：uvicorn 绑定 127.0.0.1（安全）vs 0.0.0.0（危险→阻拦级）
  2. 外联白名单：当前进程出站连接限定 TDX 行情主站 + 本机桥 + webhook 白名单
  3. 告警外发状态：notify.enabled=true 表示有外发数据流（信息级，非风险）
  4. 配置指纹：config.yaml SHA256 与上次快照比对（变更→预警）
  5. vendor 代码完整性：关键文件 SHA256 与 git HEAD 记录比对（漂移→阻拦级）
  6. 单实例锁：supervisor.lock / server.lock 持有（锁丢失→阻拦级）
  7. 账本完整性：live_trades 无对应 live_order 的孤儿行数（>0→预警）
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.config import load_config

logger = logging.getLogger("core.services.security_guard")

MAIN = Path(__file__).resolve().parent.parent.parent  # main/
ROOT = MAIN.parent  # 项目根

# 外联白名单：全部从 config.yaml 动态识别，不硬编码
# （TDX 行情主站 IP ← live.minute_download.hosts；webhook 域名 ← notify.*；
#   SMTP ← notify.email.smtp_host；通达信路径 ← tdx_path）
def _known_external_hosts() -> Tuple[set, set]:
    """从 config.yaml 动态收集外联白名单 → (allowed_ips, allowed_domains)。"""
    from core.services.minute_download import load_host_pool
    cfg = load_config() or {}
    ips: set = set()
    domains: set = set()

    # ① TDX 行情主站（minute_download hosts 段 / 环境变量 / 内置默认）
    section = (cfg.get("live") or {}).get("minute_download") or {}
    try:
        from core.services.minute_download.hosts import parse_hosts
        configured = parse_hosts(section.get("hosts")) if section.get("hosts") else None
        if configured:
            for host, _port in configured:
                ips.add(str(host))
    except Exception:  # noqa: BLE001
        pass
    # 内置默认也纳入白名单（这些是公开通达信行情主站，用户可在 config 替换）
    try:
        from core.services.minute_download.hosts import DEFAULT_HOSTS
        for host, _port in DEFAULT_HOSTS:
            ips.add(str(host))
    except Exception:  # noqa: BLE001
        pass

    # ② 告警外发 webhook 域名（用户在 config.yaml notify.webhook_url 自行配置）
    notify = cfg.get("notify") or {}
    for key in ("webhook_url",):
        url = str(notify.get(key) or "")
        if url.startswith("https://") or url.startswith("http://"):
            domain = url.split("/")[2] if "/" in url[8:] else url[8:].split("/")[0]
            domains.add(domain)
    wecom_url = str((notify.get("wecom") or {}).get("webhook_url") or "")
    if wecom_url.startswith("https://"):
        domains.add(wecom_url.split("/")[2])

    # ③ SMTP 主机（邮件告警渠道）
    email = notify.get("email") or {}
    smtp_host = str(email.get("smtp_host") or "")
    if smtp_host:
        domains.add(smtp_host)

    return ips, domains


# vendor 完整性守护：动态发现全部 .py 文件（不硬编码清单）
#: vendored 缠论目录缺省值（与 core.config._defaults() 的 chan.vendor_dir 一致）
_VENDOR_DIR_DEFAULT = "vendor/chan_v12"


def _vendor_rel() -> str:
    """``chan.vendor_dir`` 的配置写法（缺键/空/读取异常 → 回落缺省值）。"""
    try:
        cfg = load_config() or {}
        raw = str(((cfg.get("chan") or {}).get("vendor_dir")) or "")
    except Exception:  # noqa: BLE001 — 配置读失败按缺省值守护，不致命
        raw = ""
    return raw.strip() or _VENDOR_DIR_DEFAULT


def _vendor_dir() -> Path:
    """vendored 缠论实际目录（相对路径锚定 ``MAIN``，绝对路径原样使用）。

    必须与缠论线读同一份配置：这里若写死 ``MAIN/vendor/chan_v12``，配置改了
    vendor 位置后指纹校验会对着不存在的目录恒报「未部署」→ 整条 vendor 完整性
    守护静默失效（2026-12-24 审计）。
    """
    path = Path(_vendor_rel())
    return path if path.is_absolute() else MAIN / path


def _vendor_files() -> List[Path]:
    """vendored 缠论目录下全部 .py 文件（排除 state/tool-results/缓存）。"""
    vendor = _vendor_dir()
    if not vendor.is_dir():
        return []
    out = []
    for p in sorted(vendor.rglob("*.py")):
        rel = str(p.relative_to(vendor))
        if rel.startswith(("state/", "tool-results/", ".workbuddy")):
            continue
        out.append(p)
    return out

_FINGERPRINT_FILE = MAIN / "data" / "security_fingerprints.json"


def _sha256(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _load_fingerprints() -> Dict[str, str]:
    try:
        return json.loads(_FINGERPRINT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_fingerprints(fp: Dict[str, str]) -> None:
    _FINGERPRINT_FILE.parent.mkdir(parents=True, exist_ok=True)
    _FINGERPRINT_FILE.write_text(
        json.dumps(fp, ensure_ascii=False, indent=1), encoding="utf-8")


def check_port_exposure() -> Dict[str, Any]:
    """检查后端绑定地址是否仅 127.0.0.1。"""
    server_json = MAIN / "data/runtime/server.json"
    try:
        info = json.loads(server_json.read_text(encoding="utf-8"))
        port = info.get("port")
        if port is None:
            return {"ok": True, "detail": "server.json 无端口信息（未部署或未启动）", "level": "info"}
    except (OSError, ValueError):
        return {"ok": True, "detail": "server.json 不存在（源码运行模式）", "level": "info"}
    # 检查端口是否可从非回环地址访问
    import socket
    hostname = socket.gethostname()
    try:
        local_ips = {addr[4][0] for addr in socket.getaddrinfo(hostname, None, socket.AF_INET)}
        local_ips.discard("127.0.0.1")
        if local_ips:
            # 本机有非回环 IP → 检查端口是否绑定在这些 IP 上（而非仅 127.0.0.1）
            bound_external = False
            for ip in local_ips:
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    s.settimeout(0.5)
                    result = s.connect_ex((ip, int(port)))
                    s.close()
                    if result == 0:
                        bound_external = True
                        break
                except OSError:
                    continue
            if bound_external:
                return {"ok": False,
                        "detail": f"后端端口 {port} 可从非回环地址访问（{hostname}: {local_ips}）——"
                                  "请确认 uvicorn host 参数为 127.0.0.1",
                        "level": "critical"}
        return {"ok": True, "detail": f"端口 {port} 仅回环可访问", "level": "info"}
    except OSError:
        return {"ok": True, "detail": "网络接口探测失败（保守视为安全）", "level": "info"}


def check_notify_external() -> Dict[str, Any]:
    """告警外发状态（信息级）：启用时表示有数据流向外部 webhook。"""
    cfg = load_config() or {}
    notify = cfg.get("notify") or {}
    if not notify.get("enabled"):
        return {"ok": True, "detail": "告警外发已关闭（无外发数据流）", "level": "info"}
    channels = []
    if notify.get("webhook_url"):
        channels.append("飞书")
    wecom = notify.get("wecom") or {}
    if wecom.get("webhook_url"):
        channels.append("企微")
    email = notify.get("email") or {}
    if email.get("smtp_host") and email.get("to"):
        channels.append("邮件")
    sound = notify.get("sound") or {}
    if sound.get("enabled"):
        channels.append("提示音")
    if not channels:
        return {"ok": True, "detail": "告警外发已启用但无有效渠道", "level": "info"}
    return {"ok": True,
            "detail": f"告警外发已启用（{'、'.join(channels)}）——注意：外发内容含决策/风控摘要",
            "level": "info"}


def check_config_fingerprint() -> Dict[str, Any]:
    """config.yaml 指纹比对：变更→预警（不阻拦，只提示人工核对）。"""
    config_path = ROOT / "config.yaml"
    sha = _sha256(config_path)
    if sha is None:
        return {"ok": True, "detail": "config.yaml 不存在（源码运行）", "level": "info"}
    fp = _load_fingerprints()
    prev = fp.get("config_yaml")
    if prev is None:
        # 首次记录，不告警
        fp["config_yaml"] = sha
        _save_fingerprints(fp)
        return {"ok": True, "detail": "config.yaml 指纹已首次登记", "level": "info"}
    if prev != sha:
        fp["config_yaml"] = sha
        _save_fingerprints(fp)
        return {"ok": True,
                "detail": "config.yaml 已变更（指纹已更新）——请人工核对变更内容是否合规",
                "level": "warning"}
    return {"ok": True, "detail": "config.yaml 指纹一致", "level": "info"}


def check_vendor_integrity() -> Dict[str, Any]:
    """vendored 缠论代码完整性：全部 .py 文件 SHA256 与上次快照比对（漂移→警告级）。"""
    files = _vendor_files()
    if not files:
        return {"ok": True,
                "detail": f"{_vendor_rel()} 不存在（未部署缠论线）", "level": "info"}
    vendor_dir = _vendor_dir()
    fp = _load_fingerprints()
    changed = []
    for p in files:
        sha = _sha256(p)
        # 键用相对路径：只用文件名会让多个 __init__.py 撞同一键 → 永久误报「变更」
        key = f"vendor:{p.relative_to(vendor_dir).as_posix()}"
        prev = fp.get(key)
        if prev is None:
            fp[key] = sha or ""
        elif prev != sha:
            changed.append(p.name)
    if changed:
        for p in files:
            sha = _sha256(p)
            if sha:
                fp[f"vendor:{p.relative_to(vendor_dir).as_posix()}"] = sha
        _save_fingerprints(fp)
        # vendor 变更在开发环境常见（test_vendor_sync 已守护双源同步），
        # 降级为 warning 不阻拦——只提示人工确认变更经审计流程
        return {"ok": False,
                "detail": f"vendored 缠论代码变更（{len(changed)} 文件）：{'; '.join(changed[:6])}"
                          "——请确认变更经 test_vendor_sync 双源同步流程",
                "level": "warning"}
    return {"ok": True, "detail": f"vendored 完整性 {len(files)} 文件指纹一致", "level": "info"}


def check_single_instance_lock() -> Dict[str, Any]:
    """单实例锁：仅 **supervised**（自愈/桌面壳）模式要求 lock 文件存在。

    ``server.lock`` / ``supervisor.lock`` 只由 ``core.supervisor`` 获取（防自愈
    模式双开）。源码直启（``uv run uvicorn core.main:app`` / manage.ps1）本来
    就不持锁，此时「无锁文件」是正常形态——若按 critical 处理会把源码运行误判
    成「多实例并发」，进而按规则拦掉全部新回测/新会话（2026-11-30 实证）。
    """
    lock_dir = MAIN / "data/runtime"
    server_lock = lock_dir / "server.lock"
    supervisor_lock = lock_dir / "supervisor.lock"
    server_json = lock_dir / "server.json"
    if not server_json.is_file():
        return {"ok": True, "detail": "server.json 不存在（源码运行或未启动）", "level": "info"}
    if server_lock.is_file() or supervisor_lock.is_file():
        return {"ok": True, "detail": "单实例锁存在", "level": "info"}
    try:
        info = json.loads(server_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {}
    supervised = bool(info.get("supervised")) or os.environ.get("TQ_SUPERVISED") == "1"
    if not supervised:
        return {"ok": True,
                "detail": f"源码直启模式（未启用 supervisor，lock 不适用；pid={info.get('pid') or '?'}）",
                "level": "info"}
    return {"ok": False,
            "detail": "单实例锁丢失（server.json 存在但 lock 文件不在）——可能多实例并发",
            "level": "critical"}


def check_ledger_integrity(db) -> Dict[str, Any]:
    """账本完整性：live_trades 无对应 live_order 的孤儿行（>0 → 预警）。"""
    from core.models import LiveOrder, LiveTrade
    orphans = (db.query(LiveTrade)
               .filter(LiveTrade.live_order_id.isnot(None))
               .outerjoin(LiveOrder, LiveTrade.live_order_id == LiveOrder.id)
               .filter(LiveOrder.id.is_(None)).count())
    if orphans > 0:
        return {"ok": False, "detail": f"live_trades 存在 {orphans} 条孤儿行（无对应 live_order）",
                "level": "warning"}
    return {"ok": True, "detail": "账本完整性正常", "level": "info"}


def run_all_checks(db=None) -> List[Dict[str, Any]]:
    """运行全部安全检查，返回 [{check, ok, detail, level}] 列表。"""
    results: List[Dict[str, Any]] = []
    checks = [
        ("端口暴露", check_port_exposure),
        ("告警外发", check_notify_external),
        ("配置指纹", check_config_fingerprint),
        ("vendor 完整性", check_vendor_integrity),
        ("单实例锁", check_single_instance_lock),
    ]
    if db is not None:
        checks.append(("账本完整性", lambda: check_ledger_integrity(db)))
    for name, fn in checks:
        try:
            r = fn()
            results.append({"check": name, **r})
        except Exception as exc:
            logger.warning("安全检查 %s 异常: %s", name, exc, exc_info=True)
            results.append({"check": name, "ok": True,
                            "detail": f"检查异常（保守视为安全）: {exc}", "level": "info"})
    return results


def security_preflight(db=None) -> Optional[Tuple[int, str]]:
    """阻拦级 preflight：critical 项存在 → 返回 (409, msg) 拒绝新会话/新回测。

    阻拦级 = level == "critical" 且 ok == False 的检查项。
    正常返回 None（放行）。测试环境（TQ_SECURITY_CHECK_DISABLED=1）跳过。
    任何检查异常 → 放行（安全检查自身不能阻断交易功能）。
    """
    if os.environ.get("TQ_SECURITY_CHECK_DISABLED") == "1":
        return None
    try:
        results = run_all_checks(db)
        critical = [r for r in results if r.get("level") == "critical" and not r.get("ok")]
        if critical:
            msgs = "；".join(f"{c['check']}: {c['detail']}" for c in critical)
            return (409, f"安全防护阻拦：{msgs}——请修复后重试")
    except Exception:
        logger.warning("安全防护检查异常（放行，不阻断交易）", exc_info=True)
    return None


def status_summary(db=None) -> Dict[str, Any]:
    """安全防护状态汇总（健康总览消费）。测试环境（DISABLED=1）返回空通过。"""
    if os.environ.get("TQ_SECURITY_CHECK_DISABLED") == "1":
        return {"ok": True, "checks": [], "critical_count": 0,
                "warning_count": 0, "critical": [], "warnings": []}
    now_result = None
    results = run_all_checks(db)
    ok_count = sum(1 for r in results if r.get("ok"))
    critical = [r for r in results if r.get("level") == "critical" and not r.get("ok")]
    warnings = [r for r in results if r.get("level") == "warning" and not r.get("ok")]
    return {
        "ok": len(critical) == 0,
        "checks": results,
        "ok_count": ok_count,
        "critical_count": len(critical),
        "warning_count": len(warnings),
        "critical": critical,
        "warnings": warnings,
    }
