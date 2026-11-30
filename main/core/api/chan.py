"""缠论 v1.2 投研/实盘线 API（纯增量，不碰 /api/backtest 与 /api/live）。

所有端点挂 /api/chan，统一 envelope。SSE 用真实 StreamingResponse。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, StreamingResponse

from core.api.response import err, ok
from core.db import SessionLocal
from core.chan.adapter import VendorUnavailable, require_discipline
from core.chan import chan_review_service as review
from core.chan import chan_backtest_service as backtest
from core.chan import chan_execution_service as execution
from core.chan import chan_holdings_service as holdings
from core.chan import chan_data_service as data_svc


def _require_vendor() -> None:
    """缠论端点统一闸：vendored 依赖缺失时给明确 503，而不是 NoneType 500。"""
    try:
        require_discipline()
    except VendorUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


router = APIRouter(
    prefix="/api/chan", tags=["chan_v12"], dependencies=[Depends(_require_vendor)]
)


def _db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------------- 复盘 / 信号 / 纪律 ----------------

@router.get("/review/dates")
def review_dates():
    return ok({"dates": review.list_dates(), **review.coverage()})


@router.get("/review")
def review_get(date: str = Query(..., description="YYYYMMDD")):
    return ok(review.get_review(date))


@router.post("/review/rebuild")
def review_rebuild(payload: Dict[str, Any] = Body(...)):
    day = str(payload.get("date") or "")
    if len(day.replace("-", "")) != 8:
        return err(422, "date 须为 YYYYMMDD")
    return ok(review.rebuild_review(day))


@router.get("/signals")
def signals(date: str = Query(...), codes: Optional[str] = Query(default=None)):
    code_list = [c.strip() for c in codes.split(",") if c.strip()] if codes else None
    return ok(review.get_signals(date, code_list))


@router.get("/discipline")
def discipline():
    return ok(review.get_discipline())


# ---------------- 数据连接层（平台 TDX 唯一通道） ----------------

@router.post("/data/refresh")
def data_refresh(payload: Dict[str, Any] = Body(default={})):
    """从平台通达信（config tdx_path）增量补 vendored K 线缓存。

    红线：唯一取数通道是平台 TQ SDK（免费本地 tqcenter，锚定 tdx_path），
    绝不走 vendored HTTP 17709 端口（按实例启动顺序动态分配，会静默改源），
    绝不接入收费版通达信数据 API。
    """
    codes = payload.get("codes")
    if isinstance(codes, str):
        codes = [c.strip() for c in codes.split(",") if c.strip()]
    count = payload.get("count") or 15
    try:
        count = max(15, min(int(count), 400))
    except (TypeError, ValueError):
        count = 15
    return ok(data_svc.refresh(codes=codes, count=count,
                               full=bool(payload.get("full"))))


@router.get("/data/health")
def data_health():
    """缓存健康闸：vendored cache_guard 校验 + 相对交易日的新鲜度。"""
    return ok(data_svc.health())


@router.post("/intraday")
def intraday(payload: Dict[str, Any] = Body(default={})):
    """盘中 30 分钟入场确认（30分MACD金叉+底分型，vendored 判据子进程运行）。

    承接归档报告「盘中确认命令」工作流：python tools/fetch_min30.py +
    python main.py intraday。codes 缺省时由前端传当日命令单/候选代码。
    """
    codes = payload.get("codes")
    if isinstance(codes, str):
        codes = [c.strip() for c in codes.split(",") if c.strip()]
    return ok(data_svc.intraday(
        codes=codes, include_forming=bool(payload.get("include_forming"))))


# ---------------- 自动调度器（30 分钟根收盘） ----------------

@router.get("/scheduler")
def scheduler_status():
    """调度器状态：今日候选池 / 各 bar 收盘处理记录 / 触发清单 / 自动建单。"""
    from core.chan import chan_scheduler
    return ok(chan_scheduler.status())


@router.post("/scheduler/toggle")
def scheduler_toggle(payload: Dict[str, Any] = Body(...)):
    """运行时启停调度器（仅本进程；持久默认看 config chan.scheduler_enabled）。"""
    from core.chan import chan_scheduler
    chan_scheduler.set_enabled(bool(payload.get("enabled")))
    if chan_scheduler.enabled():
        chan_scheduler.ensure_started()
    return ok(chan_scheduler.status())


@router.post("/auto-trade/toggle")
def auto_trade_toggle(payload: Dict[str, Any] = Body(...)):
    """运行时启停缠论实盘「自动交易」（仅本进程；持久默认看 config chan.auto_trade_enabled）。

    开启后调度器生成的 draft 单自动「批准→执行」，纪律闸/买入时段/交易互斥仍生效；
    关闭即回到 draft 人工确认。不影响主链实盘会话的 execution_mode。
    """
    from core.chan import chan_scheduler
    chan_scheduler.set_auto_trade(bool(payload.get("enabled")))
    return ok(chan_scheduler.status())


# ---------------- 回测 ----------------

@router.post("/backtest/run")
def backtest_run(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    start = str(payload.get("start_date") or "")
    end = str(payload.get("end_date") or "")
    if not start or not end:
        return err(422, "start_date / end_date 必填（YYYY-MM-DD）")
    codes = payload.get("codes")
    if isinstance(codes, str):
        codes = [c.strip() for c in codes.split(",") if c.strip()]
    return ok(backtest.run_backtest(
        db, start, end, codes, payload.get("name")))


@router.get("/backtest/runs")
def backtest_runs(db=Depends(_db)):
    return ok(backtest.list_runs(db))


@router.get("/backtest/{run_id}")
def backtest_get(run_id: int, db=Depends(_db)):
    data = backtest.get_run(run_id, db)
    return ok(data) if data else err(404, "回测记录不存在")


@router.get("/backtest/{run_id}/report")
def backtest_report(run_id: int, db=Depends(_db)):
    html = backtest.get_report(run_id, db)
    if html is None:
        return err(404, "报告不存在")
    return HTMLResponse(content=html)


@router.get("/backtest/{run_id}/detail")
def backtest_detail(run_id: int, db=Depends(_db)):
    data = backtest.get_run(run_id, db)
    return ok(data.get("detail")) if data else err(404, "回测记录不存在")


# ---------------- 命令单 ----------------

@router.get("/sheet")
def sheet_list(status: Optional[str] = Query(default=None), db=Depends(_db)):
    return ok(execution.list_sheets(db, status))


@router.post("/sheet/build")
def sheet_build(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    for key in ("trade_date", "code", "signal_name", "signal_type"):
        if not payload.get(key):
            return err(422, f"{key} 必填")
    result = execution.create_sheet(db, payload)
    if not result.get("ok", True):
        return err(422, result["error"], result.get("detail"))
    return ok(result)


@router.post("/sheet/{sheet_id}/approve")
def sheet_approve(sheet_id: int, payload: Dict[str, Any] = Body(default={}), db=Depends(_db)):
    data = execution.approve_sheet(
        sheet_id, db,
        operator=str(payload.get("operator") or ""),
        approved=bool(payload.get("approved", True)),
        note=str(payload.get("note") or ""),
    )
    return ok(data) if data else err(404, "命令单不存在或状态不允许")


@router.post("/sheet/{sheet_id}/execute")
def sheet_execute(sheet_id: int, payload: Dict[str, Any] = Body(default={}), db=Depends(_db)):
    result = execution.execute_sheet(
        sheet_id, db,
        engine=payload.get("engine"),
        mode=str(payload.get("mode") or "simulation"),
        price=payload.get("price"),
    )
    return ok(result) if result.get("ok") else err(422, result.get("error", "执行失败"), result)


# ---------------- 持仓期止盈止损（独立线） ----------------

@router.get("/holdings")
def holdings_evaluate(asof: Optional[str] = Query(default=None), db=Depends(_db)):
    """按 vendored 判据评估独立线已成交持仓；asof 缺省为今天。"""
    return ok(holdings.evaluate(db, asof))


@router.get("/holdings-curve")
def holdings_curve(days: int = Query(default=60), db=Depends(_db)):
    """独立线持仓市值曲线（逐成交日净持仓 × 当日收盘，历史仓位复现小图）。"""
    return ok(holdings.daily_curve(db, days=days))


@router.get("/chart")
def chart(code: str = Query(...), date: Optional[str] = Query(default=None)):
    """单票缠论结构 HTML 图（K线+笔+中枢+买卖点+指数，vendored build_html_report）。"""
    result = review.chart_html(code, date)
    if result.get("error") or not result.get("html"):
        return err(422, result.get("error") or "图表生成失败")
    return HTMLResponse(content=result["html"])


@router.post("/sheet/{sheet_id}/fill")
def sheet_fill(sheet_id: int, payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """成交回执：submitted → filled，写回成交数量/价格/券商单号。"""
    try:
        qty = int(payload.get("filled_qty") or 0)
        price = float(payload.get("filled_price") or 0)
    except (ValueError, TypeError):
        return err(422, "filled_qty / filled_price 必须为数值")
    result = holdings.fill_sheet(
        sheet_id, db, qty, price, payload.get("broker_order_id"))
    return ok(result) if result.get("ok") else err(422, result.get("error", "回执失败"))


# ---------------- SSE 事件流 ----------------

@router.get("/sheet/{sheet_id}/events")
async def sheet_events(sheet_id: int):
    """命令单事件流（兼容保留）：有限心跳，最多约 5 分钟后自动结束。

    前端从未调用（命令单状态刷新走 ``GET /sheet/{id}`` 轮询）；此前是
    ``while True`` + 阻塞 sleep，每个连接永久占用一个线程池 worker。
    改为 async + 上限，连接到期主动收尾，避免线程泄漏。
    """
    import asyncio

    async def gen():
        yield 'data: ' + json.dumps({"type": "connected", "sheet_id": sheet_id}) + '\n\n'
        for _ in range(10):
            await asyncio.sleep(30)
            yield 'data: ' + json.dumps({"type": "ping",
                                         "time": datetime.now().isoformat()}) + '\n\n'
        yield 'data: ' + json.dumps({"type": "bye",
                                     "reason": "bounded_heartbeat"}) + '\n\n'

    return StreamingResponse(gen(), media_type="text/event-stream")
