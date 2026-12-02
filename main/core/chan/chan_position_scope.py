"""外部持仓纳入缠论实盘风控的逐票授权台账（不建表、不改库）。

口径与平台实盘 ``live_position_scope``（``models/live_position_scope.py``）对齐，
只是把「会话 + 代码」换成「账户（engine/mode）+ 代码」——缠论线没有会话概念，
账户由 ``chan.account`` 显式锁定，切换账户后旧授权不得继续生效（避免在另一个
账户上代卖同名标的）。

  * 默认无记录 = **未授权**：只展示（数量/成本/可用/来源），**不执行止盈止损**，
    也不生成任何命令单；
  * 一行 = 该账户该代码显式授权：进入 ``chan_holdings_service`` 的持仓判定与
    分批止盈/止损自动化（人工 draft→approved 闸、preflight 可卖数量闸照旧）；
  * 收回时 ``enabled=false`` 保留历史行（谁在何时放开/收回），不物理删除。

存储用 ``data/chan/position_scope.json``；审计沿用 ``chan_audit``（同一事务）。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from . import chan_audit
from .chan_codes import norm_code

logger = logging.getLogger("core.chan.position_scope")

ACTION_AUTHORIZE = "position_scope_authorize"
ACTION_REVOKE = "position_scope_revoke"
TARGET_SCOPE = "chan_position_scope"

_LOCK = threading.Lock()


def _now() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


def _path() -> Path:
    try:
        from core.config import app_root
        return Path(app_root()) / "data" / "chan" / "position_scope.json"
    except Exception:  # noqa: BLE001
        return Path("data") / "chan" / "position_scope.json"


def _load() -> Dict[str, Any]:
    try:
        payload = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload.setdefault("entries", [])
    if not isinstance(payload["entries"], list):
        payload["entries"] = []
    return payload


def _save(payload: Dict[str, Any]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _eng_mode(engine: Any, mode: Any) -> tuple:
    """账户标识归一：缺省走 ``chan_engine_probe`` 的默认引擎/模式（与探测同源）。"""
    eng = str(engine or "").strip()
    md = str(mode or "").strip()
    if eng and md:
        return eng, md
    try:
        from . import chan_engine_probe as probe
        return eng or probe.default_engine(), md or probe.default_mode()
    except Exception:  # noqa: BLE001
        return eng or "tdx_tq", md or "live"


def _key(engine: str, mode: str, code: str) -> str:
    return "%s|%s|%s" % (engine, mode, code)


def entries(engine: Any = None, mode: Any = None) -> List[Dict[str, Any]]:
    """授权台账（只读）。给定 engine/mode 时只返回该账户的行；未给定返回全部。"""
    eng = str(engine or "").strip()
    md = str(mode or "").strip()
    out: List[Dict[str, Any]] = []
    for item in _load().get("entries") or []:
        if not isinstance(item, dict):
            continue
        code = norm_code(item.get("code") or "")
        if len(code) != 6:
            continue
        e, m = str(item.get("engine") or ""), str(item.get("mode") or "")
        if (eng and e != eng) or (md and m != md):
            continue
        out.append({
            "code": code, "engine": e, "mode": m,
            "enabled": bool(item.get("enabled")),
            "updated_at": item.get("updated_at"),
            "updated_by": item.get("updated_by"),
            "reason": item.get("reason"),
        })
    return out


def active_codes(engine: Any = None, mode: Any = None) -> Set[str]:
    """当前账户已授权（enabled=true）的代码集合（风控自动化据此放行）。"""
    return {x["code"] for x in entries(engine, mode) if x.get("enabled")}


def status(engine: Any = None, mode: Any = None) -> Dict[str, Any]:
    """页面用视图：逐条授权状态 + 生效条数（撤回行保留可见）。"""
    eng, md = _eng_mode(engine, mode)
    rows = entries(eng, md)
    return {
        "engine": eng, "mode": md,
        "entries": rows,
        "n_active": sum(1 for x in rows if x.get("enabled")),
        "n_total": len(rows),
        "note": ("默认无记录＝未授权（只展示、不执行止盈止损）；"
                 "授权后进入缠论持仓判定与分批止盈/止损自动化，下单仍走人工确认与 preflight 闸"),
    }


def _validate(code: Any) -> str:
    """代码校验：必须能取到**恰好 6 位数字**（不把 5 位左补成合法 6 位）。"""
    raw = str(code or "").strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) != 6:
        raise ValueError("代码须为 6 位数字（收到 %r）" % raw)
    return norm_code(digits)


def set_enabled(db, code: Any, enabled: bool, engine: Any = None,
                mode: Any = None, operator: str = "", reason: str = "") -> Dict[str, Any]:
    """授权/撤回一只外部持仓（幂等：重复授权只刷新时间与操作人）。

    写盘与审计在同一流程内完成：落盘失败直接抛错，不写审计，
    避免出现「台账里有、文件里没有」或反过来的假记录。
    """
    from .chan_audit import text_len_error
    code6 = _validate(code)
    eng, md = _eng_mode(engine, mode)
    err = text_len_error(operator, "操作人", 2, 40)
    if err:
        raise ValueError(err)
    err = text_len_error(reason, "原因", 2, 200)
    if err:
        raise ValueError(err)

    key = _key(eng, md, code6)
    now = _now().isoformat(timespec="seconds")
    with _LOCK:
        payload = _load()
        rows = payload.get("entries") or []
        hit = None
        for item in rows:
            if not isinstance(item, dict):
                continue
            if _key(str(item.get("engine") or ""), str(item.get("mode") or ""),
                    norm_code(item.get("code") or "")) == key:
                hit = item
                break
        before = bool((hit or {}).get("enabled"))
        if hit is None:
            hit = {"code": code6, "engine": eng, "mode": md}
            rows.append(hit)
            payload["entries"] = rows
        hit.update({"enabled": bool(enabled), "updated_at": now,
                    "updated_by": str(operator)[:40],
                    "reason": str(reason)[:200]})
        _save(payload)

    chan_audit.record(
        db, ACTION_AUTHORIZE if enabled else ACTION_REVOKE, TARGET_SCOPE, 0,
        label=code6, operator=operator, reason=reason,
        detail={"code": code6, "engine": eng, "mode": md,
                "enabled": bool(enabled), "before": before})
    try:
        db.commit()
    except Exception:  # noqa: BLE001 — 审计失败不回滚已生效的授权，但要留日志
        logger.warning("外部持仓授权审计写入失败（授权已生效）：%s", code6,
                       exc_info=True)
    return {"ok": True, "code": code6, "engine": eng, "mode": md,
            "enabled": bool(enabled), "updated_at": now,
            "changed": before != bool(enabled)}
