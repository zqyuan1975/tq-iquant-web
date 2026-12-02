"""缠论说明书时间表 API（/api/chan/timetable）。

只读/复盘任务：盘前体检、每小时量能K线、盘后复盘。不生成/执行委托。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from core.api.response import err, ok
from core.chan.adapter import VendorUnavailable, require_discipline


def _require_vendor() -> None:
    try:
        require_discipline()
    except VendorUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


router = APIRouter(
    prefix="/api/chan/timetable", tags=["chan_timetable"],
    dependencies=[Depends(_require_vendor)],
)


def _day(payload: Dict[str, Any]) -> Optional[str]:
    raw = str(payload.get("date") or "").strip()
    if not raw:
        return None
    normalized = raw.replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        return None
    return f"{normalized[:4]}-{normalized[4:6]}-{normalized[6:]}"


def _attach_impact(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """把「结构口径修正影响 N 只」挂到盘前体检结果（只读提示，不阻断交易）。"""
    if not payload:
        return payload
    from core.chan import chan_structure_impact as impact

    return impact.attach(payload)


@router.get("/status")
def timetable_status():
    """今日时间表状态：各窗口是否已完成/错过/待执行 + 盘前/盘后结果摘要。"""
    from core.chan import chan_timetable_service as svc

    data = svc.status()
    today = data.get("today") if isinstance(data, dict) else None
    if isinstance(today, dict):
        today["premarket"] = _attach_impact(today.get("premarket"))
    return ok(data)


@router.post("/premarket/run")
def run_premarket(payload: Dict[str, Any] = Body(default={})):
    """立即执行盘前体检（默认今日；date=YYYYMMDD 可回放指定日）。"""
    from core.chan import chan_timetable_service as svc

    day = _day(payload)
    if payload.get("date") and day is None:
        return err(422, "date 须为 YYYYMMDD")
    return ok(_attach_impact(svc.premarket(day=day)))


@router.post("/hourly/run")
def run_hourly(payload: Dict[str, Any] = Body(default={})):
    """立即执行一次每小时量能/K线查看（默认当前时刻与今日核心池）。"""
    from core.chan import chan_timetable_service as svc

    boundary = str(payload.get("boundary") or "").strip() or None
    if boundary is not None and len(boundary) != 5:
        return err(422, "boundary 须为 HH:MM")
    return ok(svc.hourly(boundary=boundary))


@router.post("/postmarket/run")
def run_postmarket(payload: Dict[str, Any] = Body(default={})):
    """立即执行盘后复盘（默认今日；rebuild 控制是否重算 vendored 复盘报告）。"""
    from core.chan import chan_timetable_service as svc

    day = _day(payload)
    if payload.get("date") and day is None:
        return err(422, "date 须为 YYYYMMDD")
    if svc.state.get("postmarket_running"):
        return err(409, "盘后复盘正在执行，请稍后查看结果")
    rebuild = payload.get("rebuild")
    result = svc.postmarket(day=day, rebuild=None if rebuild is None else bool(rebuild))
    return ok(result) if result.get("ok") else err(422, result.get("skipped")
                                                  or "；".join(result.get("errors") or [])
                                                  or "盘后复盘未完成", result)


@router.get("/history")
def timetable_history(date: Optional[str] = Query(default=None)):
    """回读指定日（默认今日）已落盘的盘前/每小时/盘后结果。"""
    from core.chan import chan_timetable_service as svc

    day = _day({"date": date or datetime.now().strftime("%Y%m%d")})
    if day is None:
        return err(422, "date 须为 YYYYMMDD")
    base = svc._out_dir()
    return ok({
        "date": day,
        "premarket": _attach_impact(svc._read_json(base / f"premarket_{day}.json") or None),
        "hourly": svc._read_json(base / f"hourly_{day}.json") or None,
        "postmarket": svc._read_json(base / f"postmarket_{day}.json") or None,
    })
