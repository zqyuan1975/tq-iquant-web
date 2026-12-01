"""后版口径对照 + 命令单妖股/暴雷闸（2026-12-01）。

后版（``chan-woolfolk-quant_v1.2``）的候选链路是：

    screener 选股池 → ``liquidity_filter``（市值分档 / 双轨换手率 / 动态量能 /
    近20日真实均额）→ ``filter_codes_by_risk``（妖股 + 暴雷，PIT）→ 三步法

平台主线是「缓存标的 → 买点 → 三步法闸（威科夫+均线）→ 利空名单」，与后版不是
同一套前置闸。本模块**不改变主线候选**，只补两件事：

1. :func:`compare` —— 同一交易日的两套口径并列视图：缓存池候选 / 后版口径候选，
   逐只给出差异与剔除原因（阈值不复制，全部由 vendored ``screening`` 读配置执行）。
2. :func:`risk_gate` —— 命令单 OPEN/ADD 前的妖股/暴雷硬闸（命中写审计）。

边界（页面与接口必须同步披露）：暴雷的**关键词判据未接入**（后版
``tools/import_events.py`` 平台未接，``event_flags.json`` 无导入入口），实际只有
K 线代理信号（``warn_only`` 不硬排除）；因此本闸真正硬拦的是妖股判据 + K 线代理命中。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .adapter import vendor_path

RETURN_NOTE = ("后版关键词暴雷判据未接入（无 event_flags 导入入口）：暴雷仅 K 线代理 "
               "warn_only，不硬排除；妖股判据为逐日 K 线纯口径（PIT 截断到当日）。")

_RISK_CACHE: Dict[str, Dict[str, Any]] = {}


def _state(name: str) -> Path:
    return Path(vendor_path()) / "state" / name


def screener_rows() -> List[Dict[str, Any]]:
    """vendored 选股池快照（``screener_default.json``）的原始行。"""
    try:
        payload = json.loads((_state("data_cache") / "screener_default.json")
                             .read_text(encoding="utf-8"))
        rows = payload.get("rows") or []
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _screener_meta() -> Dict[str, Any]:
    try:
        payload = json.loads((_state("data_cache") / "screener_default.json")
                             .read_text(encoding="utf-8"))
        return {k: payload.get(k) for k in ("saved_at", "source", "query")}
    except (OSError, ValueError):
        return {}


def _name_map() -> Dict[str, str]:
    try:
        payload = json.loads(_state("name_map.json").read_text(encoding="utf-8")) or {}
        names = payload.get("names") or payload
        return {str(k).zfill(6): str(v) for k, v in names.items() if v}
    except (OSError, ValueError):
        return {}


def _norm(day: Optional[str]) -> str:
    if not day:
        return datetime.now().strftime("%Y-%m-%d")
    text = str(day).replace("-", "")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return str(day)[:10]


def risk_gate(code: str, day: Optional[str] = None,
              name: Optional[str] = None) -> Dict[str, Any]:
    """命令单 OPEN/ADD 前的妖股/暴雷硬闸（同一 code+day 进程内缓存）。

    命中返回 ``blocked=True`` 与逐条判据（判据文本来自 vendored ``risk_detail``，
    阈值来自 vendored ``config.yaml`` 的 ``risk_filter``，两者都不在本模块硬编码）。
    计算失败**不拦单**（与利空名单读取失败同口径：其它闸仍在），但返回 ``error``
    供审计/排查，避免静默。
    """
    d = _norm(day)
    c = str(code).zfill(6)
    if os.environ.get("TQ_CHAN_RISK_GATE_DISABLED") == "1":
        # 测试/离线环境统一旁路（仓库既有 TQ_*_DISABLED 惯例），不改变实盘语义
        return {"code": c, "day": d, "ok": True, "blocked": False, "reasons": [],
                "thresholds": {}, "name": name, "error": None, "skipped": True}
    key = f"{c}|{d}"
    if key in _RISK_CACHE:
        return dict(_RISK_CACHE[key])
    out: Dict[str, Any] = {"code": c, "day": d, "ok": True, "blocked": False,
                           "reasons": [], "thresholds": {}, "name": name, "error": None}
    try:
        from .chan_engine_runner import run_risk_check
        names = _name_map()
        if name:
            names[c] = str(name)
        res = run_risk_check([c], d, names)
        detail = (res.get("risk_detail") or {}).get(c) or {}
        verdict = str(detail.get("判定") or "")
        if verdict.startswith("排除"):
            out["blocked"] = True
            out["reasons"] = [part for part in verdict.replace("排除:", "").split(";") if part]
        out["thresholds"] = res.get("thresholds") or {}
        out["detail"] = {k: detail.get(k) for k in ("name", "判定") if detail.get(k)}
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = f"妖股/暴雷闸计算失败（未拦截）：{exc}"
    _RISK_CACHE[key] = dict(out)
    return out


def _gate_reason(code: str, gate_failed: Dict[str, Dict[str, Any]]) -> str:
    g = gate_failed.get(code)
    if isinstance(g, dict):
        return (f"三步法闸未通过（威科夫 {g.get('wyckoff_score')}/4、"
                f"均线 {g.get('ma_score')}）")
    return "未进入三步法候选（买点/利空/缓存判据）"


def compare(day: Optional[str] = None) -> Dict[str, Any]:
    """同一交易日的两套口径并列：缓存池候选 vs 后版 liquidity+risk 筛后候选。

    输入两侧都是「当日买点成立」的同一批票，差异只来自前置闸：
    - 缓存池候选：平台主线（三步法闸 威科夫≥2 + 均线≥5 + 利空名单）
    - 后版口径候选：``liquidity_filter`` + ``filter_codes_by_risk``（不做三步法）
    """
    d = _norm(day)
    from . import chan_review_service as review

    payload: Dict[str, Any] = {
        "day": d,
        "cache_candidates": [], "vendor_candidates": [],
        "diff": {"cache_only": [], "vendor_only": [], "vendor_dropped": []},
        "counts": {}, "thresholds": {}, "market_liquidity": {},
        "screener": _screener_meta(),
        "no_snapshot": [], "error": None, "note": RETURN_NOTE,
        "asof_mode": "replay" if d < datetime.now().strftime("%Y-%m-%d") else "realtime",
    }
    try:
        cand = review.candidates_of(d)
        sig = review.get_signals(d)
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"候选计算失败：{exc}"
        return payload
    rows = sig.get("rows") or []
    names = _name_map()
    buy = []
    for r in rows:
        code = str(r.get("code") or "").zfill(6)
        if str(r.get("buy_action") or "") == "买入" and code not in buy:
            buy.append(code)
            if r.get("name"):
                names.setdefault(code, str(r.get("name")))

    cache_cand = [str(c.get("code")).zfill(6) for c in (cand.get("candidates") or [])]
    gate_failed = {str(x.get("code") or "").zfill(6): x
                   for x in (cand.get("gate_failed") or [])}
    payload["cache_candidates"] = [
        {"code": c, "name": names.get(c), "wyckoff_score":
            next((x.get("wyckoff_score") for x in (cand.get("candidates") or [])
                  if str(x.get("code")).zfill(6) == c), None),
         "ma_score": next((x.get("ma_score") for x in (cand.get("candidates") or [])
                           if str(x.get("code")).zfill(6) == c), None)}
        for c in cache_cand
    ]

    snap = {str(r.get("sec_code")).zfill(6): r for r in screener_rows()
            if r.get("sec_code")}
    vendor_rows = [snap[c] for c in buy if c in snap]
    try:
        from .chan_engine_runner import run_caliber_screen
        v = run_caliber_screen(buy, vendor_rows, d, names)
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"后版口径计算失败：{exc}"
        return payload

    risk_detail = v.get("risk_detail") or {}
    liq_failed = v.get("liquidity_failed") or {}
    tracks = v.get("tracks") or {}
    risk_kept = [str(c).zfill(6) for c in (v.get("risk_kept") or [])]
    payload["thresholds"] = v.get("thresholds") or {}
    payload["market_liquidity"] = v.get("market_liquidity") or {}
    payload["no_snapshot"] = v.get("no_snapshot") or []
    payload["vendor_candidates"] = [
        {"code": c, "name": names.get(c), "track": tracks.get(c)} for c in risk_kept
    ]

    # 差异票（方向一）：当日买点票里被后版前置闸挡掉的（含无快照/流动性/风险三级原因）
    blocked_vendor = set(str(c).zfill(6) for c in (v.get("liquidity_kept") or [])) - set(risk_kept)
    blocked_vendor |= set(liq_failed)
    blocked_vendor |= set(str(c).zfill(6) for c in payload["no_snapshot"])
    for c in buy:
        if c not in blocked_vendor:
            continue
        item = {"code": c, "name": names.get(c)}
        if c in liq_failed:
            item.update(stage="liquidity",
                        reason=(liq_failed.get(c) or {}).get("reason"),
                        amount_source=(liq_failed.get(c) or {}).get("amount_source"))
        elif c in risk_detail and str((risk_detail.get(c) or {}).get("判定") or "").startswith("排除"):
            item.update(stage="risk",
                        reason=str((risk_detail.get(c) or {}).get("判定")).replace("排除:", ""))
        else:
            item.update(stage="no_snapshot",
                        reason="无选股池快照行，后版流动性闸无法验证（未参与，不做推断）")
        payload["diff"]["vendor_dropped"].append(item)
    # 缓存池候选里被后版前置闸挡掉的（子集，便于定位「平台选了但后版不要」）
    for item in payload["diff"]["vendor_dropped"]:
        if item["code"] in cache_cand:
            payload["diff"]["cache_only"].append(item)

    for c in risk_kept:
        if c not in cache_cand:
            payload["diff"]["vendor_only"].append({
                "code": c, "name": names.get(c),
                "stage": "three_step", "reason": _gate_reason(c, gate_failed)})

    payload["counts"] = {
        "buy": len(buy),
        "cache_candidates": len(cache_cand),
        "vendor_candidates": len(risk_kept),
        "liquidity_kept": len([c for c in (v.get("liquidity_kept") or [])]),
        "diff_cache_only": len(payload["diff"]["cache_only"]),
        "diff_vendor_only": len(payload["diff"]["vendor_only"]),
        "diff_vendor_dropped": len(payload["diff"]["vendor_dropped"]),
    }
    if payload["no_snapshot"]:
        payload["note"] += (f" 另有 {len(payload['no_snapshot'])} 只买点票无选股池快照，"
                            "未参与流动性闸（如实列出，不做推断）。")
    return payload


__all__ = ["compare", "risk_gate", "screener_rows", "RETURN_NOTE"]
