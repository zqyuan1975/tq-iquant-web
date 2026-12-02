"""建笔口径修正影响清单（2026-12-02）。

只做信息提示：读取 ``data/chan/bi_fix_impact_<asof>.json``，把「结构口径修正
影响 N 只」与代码清单挂到盘前体检结果上，**不参与任何交易开关/人工确认**。
清单文件缺失或损坏时静默返回 None，盘前体检行为逐字不变。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

IMPACT_FILE = "bi_fix_impact_20261201.json"


def _path() -> Path:
    from core.config import app_root

    return Path(app_root()) / "data" / "chan" / IMPACT_FILE


def load() -> Optional[Dict[str, Any]]:
    path = _path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 提示失败不得影响盘前体检
        return None
    items: List[Dict[str, Any]] = list(data.get("items") or [])
    codes = [str(x.get("code")) for x in items if x.get("changed")]
    count = int(data.get("changed_count") or len(codes))
    if count <= 0 or not codes:
        return None
    return {
        "available": True,
        "asof": data.get("asof"),
        "count": count,
        "buy_type_changed_count": int(data.get("buy_type_changed_count") or 0),
        "codes": codes,
        "message": f"结构口径修正影响 {count} 只：{'、'.join(codes)}",
        "source": str(path),
        "generated_at": data.get("generated_at"),
    }


def attach(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """把提示并入盘前体检结果（原地修改并返回）。

    兼容老前端：``market.risk_flags`` 是页面已渲染的字段，这里追加一行提示；
    同时写入独立的 ``structure_caliber_impact`` 供后续前端单独展示。不改变
    ``ok``、仓位上限或任何交易判定。
    """
    if not payload:
        return payload
    info = load()
    if not info:
        return payload
    payload["structure_caliber_impact"] = info
    market = payload.get("market")
    if isinstance(market, dict):
        flags = list(market.get("risk_flags") or [])
        if info["message"] not in flags:
            flags.append(info["message"])
        market["risk_flags"] = flags
    return payload
