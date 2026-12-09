"""缠论 v1.2 投研/实盘线 API（纯增量，不碰 /api/backtest 与 /api/live）。

所有端点挂 /api/chan，统一 envelope。
"""
from __future__ import annotations

import functools
import html
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse

from core.api.response import err, ok
from core.db import SessionLocal
from core.chan.adapter import VendorUnavailable, require_discipline
from core.chan import chan_review_service as review
from core.chan import chan_backtest_service as backtest
from core.chan import chan_execution_service as execution
from core.chan import chan_holdings_service as holdings
from core.chan import chan_data_service as data_svc
from core.chan.chan_codes import norm_code


def _require_vendor() -> None:
    """缠论端点统一闸：vendored 依赖缺失时给明确 503，而不是 NoneType 500。"""
    try:
        require_discipline()
    except VendorUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _vendor_guarded(fn):
    """vendored 子进程失败（RuntimeError）→ 可读 envelope，不再裸 500。

    2026-11-30 实机日志：``GET /api/chan/signals`` 因 ``run_signals`` 抛 RuntimeError
    直穿 FastAPI，前端只看到 ``Request failed with status code 500``（access.log 13 次
    500 全部落在这个接口）。子进程失败属于「依赖不可用」而不是服务端代码缺陷，改为
    code=503 的 envelope，message 带上真实原因（含 traceback 末行）。
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except RuntimeError as exc:
            return err(503, str(exc))
    return wrapper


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
    """可查询日期：交易日历 × 缓存覆盖区间，逐日带 has_report/in_cache/rebuildable。"""
    return ok({"dates": review.list_dates(), "items": review.date_items(),
               **review.coverage()})


@router.get("/pools")
@_vendor_guarded
def chan_pools(date: str = Query(..., description="YYYYMMDD")):
    """三套口径并列（只读）：报告核心池 / 报告补充自选池 / 实盘出池。"""
    return ok(review.pool_views(date))


@router.get("/review/intraday")
@_vendor_guarded
def review_intraday(date: str = Query(..., description="YYYYMMDD"),
                    mode: Optional[str] = Query(
                        default=None,
                        description="确认口径对照预览：last_bar/any_bar/state_bar/alive_bar；"
                                    "不传＝跟随全局（与实盘同源）")):
    """盘中 30 分钟信号复核：该日候选池在次日 14:30 收线根的判定/建单/成交。

    ``mode`` 只做**只读对照**（不写配置、不影响实盘）；不传时与实盘同源。
    """
    return ok(review.intraday_review(date, mode=mode))


@router.get("/confirm-mode")
def confirm_mode_get():
    """30 分钟确认口径（全局开关）：当前值 + 四种口径说明 + 与实盘同源标记。"""
    from core.chan import chan_confirm_mode as cm
    return ok(cm.describe())


@router.post("/confirm-mode")
def confirm_mode_set(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """切换 30 分钟确认口径（复盘/实盘共用同一份配置，切换即继承）。

    必须填操作人与原因：连同 from→to 写入审计台账。只影响之后的判定，
    已有命令单按建单时口径执行。
    """
    from core.chan import chan_audit
    from core.chan import chan_confirm_mode as cm
    operator = str(payload.get("operator") or "").strip()
    bad = chan_audit.text_len_error(operator, "操作人", 2, 40)
    if bad:
        return err(400, bad)
    reason = str(payload.get("reason") or "").strip()
    if not reason:
        return err(400, "必须填写切换原因（审计留痕用）")
    try:
        out = cm.set_mode(db, payload.get("confirm_mode"), operator, reason)
    except ValueError as exc:
        return err(400, str(exc))
    return ok(out)


@router.get("/drill")
@_vendor_guarded
def drill(date: Optional[str] = Query(default=None, description="选票日 YYYYMMDD（默认最近链路留档）"),
          total_asset: Optional[float] = Query(default=None, description="演练用账户总资产"),
          hit_code: str = Query(default="000596", description="命中示例代码"),
          miss_code: str = Query(default="000333", description="未命中示例代码"),
          db=Depends(_db)):
    """演练模式数据（纯只读）：选票链路 / 逐根判定 / 仓位与价格 / 两种下单路径。

    不写任何实盘表、不创建 dispatcher、不调用真实下单通道；模拟弹窗完全在前端。
    """
    from core.chan import chan_drill_service
    return ok(chan_drill_service.build_drill(
        db=db, date=date, total_asset=total_asset,
        hit_code=hit_code, miss_code=miss_code))


@router.get("/review")
def review_get(date: str = Query(..., description="YYYYMMDD")):
    data = review.get_review(date)
    # 2026-12-02 建笔口径修正：原归档不改写，旁路重算只加一行提示（接口层拼接，
    # 不落盘、不影响归档文件）；前端沿用现有 markdown 渲染即可看到。
    from core.chan import chan_recalc_service as recalc

    rec = recalc.info(date)
    if rec:
        data["recalc"] = rec
        if data.get("markdown"):
            data["markdown"] = recalc.prepend_hint(data["markdown"], date)
    return ok(data)


@router.get("/review/recalc")
def review_recalc(date: str = Query(..., description="YYYYMMDD")):
    """旁路重算报告（只读）：返回纯文本预览，便于从复盘页一行提示点开。"""
    from core.chan import chan_recalc_service as recalc

    text = recalc.read(date)
    if text is None:
        return err(404, "该日没有旁路重算报告")
    escaped = html.escape(text)
    return HTMLResponse(
        status_code=200,
        content=(
            "<!doctype html><meta charset='utf-8'><title>旁路重算报告</title>"
            "<body style='margin:0;background:#111;color:#ddd;"
            "font:13px/1.6 ui-monospace,Consolas,monospace'>"
            "<pre style='white-space:pre-wrap;word-break:break-word;padding:16px'>"
            f"{escaped}</pre>"
        ),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/review/caliber")
@_vendor_guarded
def review_caliber(date: str = Query(..., description="YYYYMMDD")):
    """后版口径并列视图（只读对照）：缓存池候选 vs 后版 liquidity+risk 筛后候选。

    不改主线候选、不写任何缓存；差异票逐只给剔除阶段与原因。阈值全部由
    vendored ``screening`` 读配置执行，本接口不复制阈值。

    冷算可能 1–3 分钟：页面已改用异步任务（``POST /review/caliber/job`` +
    ``GET /review/caliber/job/{job_id}``），本同步接口保留给脚本/兼容调用。
    """
    from core.chan import chan_caliber_service as caliber
    return ok(caliber.compare(date))


@router.post("/review/caliber/job")
@_vendor_guarded
def review_caliber_job(payload: Dict[str, Any] = Body(default={})):
    """提交对照计算任务（异步）：同一日期并发只跑一份，命中结果缓存立即返回。

    返回 ``job_id``（= 归一化日期）、``status``（queued/running/done/failed）、
    当前阶段与已等待秒数；前端按 2 秒轮询状态接口。
    """
    from core.chan import chan_caliber_service as caliber
    day = str(payload.get("date") or "")
    if len(day.replace("-", "")) != 8:
        return err(422, "date 须为 YYYYMMDD")
    return ok(caliber.submit_compare(day, refresh=bool(payload.get("refresh"))))


@router.get("/review/caliber/job/{job_id}")
def review_caliber_job_status(job_id: str):
    """对照任务状态：排队/计算中/完成/失败 + 当前阶段 + 已等待秒数。"""
    from core.chan import chan_caliber_service as caliber
    out = caliber.job_status(job_id)
    if out is None:
        return err(404, "对照任务不存在或已过期：重新提交会复用结果缓存，通常秒级返回")
    return ok(out)


@router.get("/review/chain")
@_vendor_guarded
def review_chain(date: str = Query(default="", description="YYYYMMDD（默认今日）")):
    """链路现状：本次走 legacy 还是 market_first、池子来源与规模、各阶段耗时/失败票。

    只读：market_first 的历史结果来自 ``data/chan/market_first_<day>.json``。
    """
    from core.chan import chan_caliber_service as caliber
    return ok(caliber.chain_status(date or None))


@router.post("/review/chain/run")
@_vendor_guarded
def review_chain_run(payload: Dict[str, Any] = Body(default={})):
    """手动跑一次全市场链路（``chan.caliber_mode=market_first`` 才执行，否则 skipped）。

    分批 + 断点续跑：中断后再次调用从 ``data/chan/*_progress.json`` 的断点继续；
    同一时刻只允许一条链路在跑（并发调用返回上一次结果 + running=True）。
    """
    from core.chan import chan_caliber_service as caliber
    if caliber.mode() != "market_first":
        return ok({"ok": True, "skipped": True,
                   "reason": (f"chan.caliber_mode={caliber.mode()}：未启用全市场链路，"
                              "主线仍走缓存票池（改配置后无需重启即生效）")})
    day = str(payload.get("date") or "") or None
    return ok(caliber.market_first(day))


@router.post("/review/rebuild")
def review_rebuild(payload: Dict[str, Any] = Body(...)):
    day = str(payload.get("date") or "")
    if len(day.replace("-", "")) != 8:
        return err(422, "date 须为 YYYYMMDD")
    return ok(review.rebuild_review(day))


@router.get("/signals")
@_vendor_guarded
def signals(date: str = Query(...), codes: Optional[str] = Query(default=None)):
    code_list = [c.strip() for c in codes.split(",") if c.strip()] if codes else None
    from core.chan.chan_review_service import sanitize_json_floats
    # 响应序列化前再净化一次：NaN 不是合法 JSON，漏出去就是整页 500。
    return ok(sanitize_json_floats(review.get_signals(date, code_list)))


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


@router.post("/data/min30/backfill")
def data_min30_backfill(payload: Dict[str, Any] = Body(default={})):
    """显式补 30 分钟K（**只动 30 分钟缓存，不碰日线/命令单/业务表**）。

    幂等：只扫未就绪的票，``retries`` 可配置重试轮数（0–3，默认 1），
    返回按原因分档的完整名单（无当日根 / 少于 8 根 / 占位 / 与日线不符 /
    TQ 未就绪 / 历史根数不足），不笼统说「失败」。
    """
    from core.chan import chan_universe_service as universe

    day = str(payload.get("date") or "").replace("-", "")
    if day:
        if len(day) != 8 or not day.isdigit():
            return err(422, "date 须为 YYYYMMDD")
        day = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    else:
        day = None
    codes = payload.get("codes")
    if isinstance(codes, str):
        codes = [c.strip() for c in codes.split(",") if c.strip()]
    elif codes is not None and not isinstance(codes, list):
        return err(422, "codes 须为字符串或数组")
    try:
        retries = max(0, min(int(payload.get("retries", 1)), 3))
    except (TypeError, ValueError):
        retries = 1
    try:
        batch_size = max(1, min(int(payload.get("batch_size", 60)), 200))
    except (TypeError, ValueError):
        batch_size = 60
    return ok(universe.backfill_minutes(day=day, codes=codes, retries=retries,
                                        batch_size=batch_size))


# ---------------- 候选票池（缠论自有筛选口径） ----------------

@router.get("/universe")
def universe_status():
    """票池现状：来源/规模/缠论自有筛选阈值（只讲缠论自己怎么筛）。

    ``enabled=false``（默认）时票池 = 缓存标的集合；``source=tq_full_market``
    且盘后重建过时，返回重建选出的标的数与上一次重建的各级数量。
    """
    from core.chan import chan_caliber_service as caliber
    from core.chan import chan_universe_service as universe
    status = universe.pool_status()
    status["chain"] = caliber.chain_status()
    status["caliber_mode"] = status["chain"].get("caliber_mode")
    return ok(status)


@router.post("/universe/rebuild")
@_vendor_guarded
def universe_rebuild(payload: Dict[str, Any] = Body(default={})):
    """手动触发一次盘后重建（同样受 chan.universe.enabled 闸门约束）。

    默认关闭时返回 ``reason_code=disabled``，不会覆盖任何缓存或票池。
    """
    from core.chan import chan_universe_service as universe
    day = str(payload.get("date") or "").replace("-", "")
    if day:
        if len(day) != 8 or not day.isdigit():
            return err(422, "date 须为 YYYYMMDD")
        day = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    else:
        day = None
    return ok(universe.rebuild(day))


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
        codes=codes, include_forming=bool(payload.get("include_forming")),
        expected_bar=payload.get("expected_bar") or None,
        confirm_mode=payload.get("confirm_mode") or None))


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


# ---------------- 入场口径档位（strict / loose，2026-12-02） ----------------

@router.get("/entry-profile")
def entry_profile_get(db=Depends(_db)):
    """当前入场口径档位：六道入场闸 + 两个持仓减半开关 + 在途旧口径单数量。

    热读配置（切档不重启生效）；``in_flight`` 只统计 draft/approved，
    已成交/已作废的单不再提示。
    """
    from core.chan import chan_entry_profile as entry_profile
    out = entry_profile.describe()
    out["in_flight"] = entry_profile.in_flight(db)
    return ok(out)


@router.post("/entry-profile")
def entry_profile_set(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """切换入场口径档位（只影响新信号；在途单按建单时口径继续执行）。

    必须填操作人与切换原因：两者连同 from→to 一并写审计台账。
    """
    from core.chan import chan_audit
    from core.chan import chan_entry_profile as entry_profile
    operator = str(payload.get("operator") or "").strip()
    bad = chan_audit.text_len_error(operator, "操作人", 2, 40)
    if bad:
        return err(400, bad)
    reason = str(payload.get("reason") or "").strip()
    if not reason:
        return err(400, "必须填写切换原因（审计留痕用）")
    try:
        out = entry_profile.set_profile(
            db, payload.get("entry_profile"), operator, reason)
    except ValueError as exc:
        return err(400, str(exc))
    return ok(out)


# ---------------- 交易引擎在线与账户持仓（下单前 fail-closed 校验） ----------------

@router.get("/engine-status")
def engine_status(mode: Optional[str] = Query(default=None)):
    """引擎在线台账（只读内存，**绝不新发探针**——TDX/TQ 忙时页面也不会卡）。

    返回各引擎的 online / 最近成功 / 最近失败原因 / 离线起点，以及账户持仓
    同步状态（ok=False 表示读取失败＝未知，不是空仓）。
    """
    from core.chan import chan_engine_probe as probe
    return ok(probe.status(mode))


@router.post("/engine-probe")
def engine_probe(payload: Dict[str, Any] = Body(default={})):
    """显式探测一次（页面「探测」按钮）：只读探活 + 账户持仓快照，不下单。"""
    from core.chan import chan_engine_probe as probe
    from core.chan.chan_execution_service import ALLOWED_ENGINES
    engine = str(payload.get("engine") or probe.default_engine())
    if engine not in ALLOWED_ENGINES:
        return err(422, f"不支持的引擎 {engine}（可选 {sorted(ALLOWED_ENGINES)}）")
    return ok(probe.probe_with_positions(engine, payload.get("mode")))


@router.get("/accounts")
def list_accounts(engine: Optional[str] = Query(default=None),
                  mode: Optional[str] = Query(default=None)):
    """拉取账户：从柜台/桥枚举候选账户（只读，不写配置、不下单）。"""
    from core.chan import chan_broker
    from core.chan.chan_execution_service import ALLOWED_ENGINES
    eng = str(engine or chan_broker.default_engine())
    if eng not in ALLOWED_ENGINES:
        return err(422, f"不支持的引擎 {eng}（可选 {sorted(ALLOWED_ENGINES)}）")
    try:
        return ok(chan_broker.list_accounts(eng, str(mode or "live")))
    except Exception as exc:  # noqa: BLE001 — 枚举失败照实回，不装作没账户
        return err(500, f"账户枚举失败：{exc}")


@router.get("/account")
def account_binding(engine: Optional[str] = Query(default=None),
                    mode: Optional[str] = Query(default=None)):
    """当前生效的账户绑定（只读，含「是否与平台同一账户」三态判定）。

    ``platform_scope.state``：same=同一账户 / different=已隔离 / unknown=无法判定
    （任一侧账号为空）；``shared_with_platform`` 只由该三态推导。
    """
    from core.chan import chan_broker
    from core.chan.chan_execution_service import ALLOWED_ENGINES
    eng = str(engine or chan_broker.default_engine())
    if eng not in ALLOWED_ENGINES:
        return err(422, f"不支持的引擎 {eng}（可选 {sorted(ALLOWED_ENGINES)}）")
    try:
        return ok(chan_broker.binding(eng, str(mode or "live")))
    except Exception as exc:  # noqa: BLE001 — 解析失败照实回，不装作已隔离
        return err(500, f"账户绑定解析失败：{exc}")


@router.post("/account/bind")
def bind_account(payload: Dict[str, Any] = Body(default={})):
    """锁定账户：先校验、通过才写盘（config.chan.account），写盘即生效、无需重启。

    校验失败返回 422 且**不写配置**——不把打不通的账号写进 config。
    """
    from core.chan import chan_broker
    from core.chan.chan_execution_service import ALLOWED_ENGINES
    eng = str(payload.get("engine") or chan_broker.default_engine())
    if eng not in ALLOWED_ENGINES:
        return err(422, f"不支持的引擎 {eng}（可选 {sorted(ALLOWED_ENGINES)}）")
    account = str(payload.get("account") or "").strip()
    if not account:
        return err(422, "account 不能为空；如需解除锁定，请直接编辑 config.chan.account")
    try:
        return ok(chan_broker.bind_account(eng, account, str(payload.get("mode") or "live")))
    except ValueError as exc:            # 校验未通过 → 未落盘
        return err(422, str(exc))
    except Exception as exc:  # noqa: BLE001
        return err(500, f"写入账户绑定失败：{exc}")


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
        db, start, end, codes, payload.get("name"),
        fill_mode=payload.get("fill_mode"),
        confirm_mode=payload.get("confirm_mode")))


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


@router.delete("/backtest/{run_id}")
def backtest_delete(run_id: int, operator: str = Query(default=""),
                    reason: str = Query(default=""), db=Depends(_db)):
    """删除回测记录：级联清落盘报告 + 审计留痕（running 状态返回 409）。"""
    result = backtest.delete_run(run_id, db, operator=operator, reason=reason)
    if result.get("ok"):
        return ok(result)
    return err(int(result.get("code") or 500), result.get("error") or "删除失败",
               result.get("detail"))



# ---------------- 命令单 ----------------

@router.get("/sheet")
def sheet_list(status: Optional[str] = Query(default=None),
               include_hidden: bool = Query(default=False), db=Depends(_db)):
    """命令单列表：默认不含已隐藏（归档）的单，include_hidden=true 时一并返回。

    列表给每行标注 ``blocked``（是否在人工利空阻断名单内），页面据此标红；
    阻断只禁止新建/加仓，不改历史单状态。
    """
    data = execution.list_sheets(db, status, include_hidden=include_hidden)
    try:
        from core.chan.chan_blacklist_service import active_map
        blocked = active_map()
        for row in data if isinstance(data, list) else data.get("rows") or []:
            row["blocked"] = norm_code(row.get("code") or "") in blocked
    except Exception:  # noqa: BLE001
        pass
    return ok(data)


@router.delete("/sheet/{sheet_id}")
def sheet_delete(sheet_id: int, operator: str = Query(default=""),
                 reason: str = Query(default=""), db=Depends(_db)):
    """删除命令单：仅草稿/被拒/已撤销；已提交或已成交返回 409（改用隐藏）。"""
    result = execution.delete_sheet(sheet_id, db, operator=operator, reason=reason)
    if result.get("ok"):
        return ok(result)
    return err(int(result.get("code") or 500), result.get("error") or "删除失败",
               result.get("detail"))


@router.post("/sheet/{sheet_id}/void")
def sheet_void(sheet_id: int, payload: Dict[str, Any] = Body(default={}),
               db=Depends(_db)):
    """作废已批准（approved、未提交、无 order_ref）的命令单：approved → canceled。

    作废后按 canceled 规则可删；已提交/已成交仍只能隐藏（不放开）。
    """
    result = execution.void_sheet(
        sheet_id, db,
        operator=str(payload.get("operator") or ""),
        reason=str(payload.get("reason") or ""),
    )
    if result.get("ok"):
        return ok(result)
    return err(int(result.get("code") or 500), result.get("error") or "作废失败",
               result.get("detail"))


@router.post("/sheet/{sheet_id}/hide")
def sheet_hide(sheet_id: int, payload: Dict[str, Any] = Body(default={}),
               db=Depends(_db)):
    """隐藏/归档命令单（hidden=false 即恢复）：只允许已提交/已成交的单。"""
    result = execution.set_sheet_hidden(
        sheet_id, db,
        hidden=bool(payload.get("hidden", True)),
        operator=str(payload.get("operator") or ""),
        reason=str(payload.get("reason") or ""),
    )
    if result.get("ok"):
        return ok(result)
    return err(int(result.get("code") or 500), result.get("error") or "操作失败",
               result.get("detail"))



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
        test_bypass=payload.get("test_bypass"),
        confirm=payload.get("confirm"),
    )
    return ok(result) if result.get("ok") else err(422, result.get("error", "执行失败"), result)


@router.post("/sheet/{sheet_id}/retry")
def sheet_retry(sheet_id: int, payload: Dict[str, Any] = Body(default={}),
                db=Depends(_db)):
    """重试「弹窗已填单、等人工点发送」（pending_send）的命令单。

    先看本单行是否还在客户端「交易信号」窗口：已消失且柜台有单 → submitted；
    仍在待发送 → 只有显式传 auto_send=true（或配置已开）才补点『发送』；
    行状态不可判 → 如实回报原因，不改状态（绝不静默当成功）。
    """
    auto_send = payload.get("auto_send")
    result = execution.retry_pending_send(
        sheet_id, db, auto_send=None if auto_send is None else bool(auto_send))
    return ok(result) if result.get("ok") else err(422, result.get("error", "重试失败"), result)


# ---------------- 持仓期止盈止损（独立线） ----------------

@router.get("/holdings")
@_vendor_guarded
def holdings_evaluate(asof: Optional[str] = Query(default=None), db=Depends(_db)):
    """按 vendored 判据评估独立线已成交持仓；asof 缺省为今天。

    同时把当日未处理的对账差异挂到对应行（``reconcile``），供页面标红——
    对账本身只告警不改账，这里也不改动任何数量。
    """
    data = holdings.evaluate(db, asof)
    try:
        from core.chan import chan_reconcile_service as reconcile
        st = reconcile.status()
        diffs = {str(x.get("code")): x for x in st.get("open") or []}
        for row in data.get("rows") or []:
            hit = diffs.get(norm_code(row.get("code")))
            if hit:
                row["reconcile"] = {
                    "kind": hit.get("kind"), "kind_text": hit.get("kind_text"),
                    "chan_qty": hit.get("chan_qty"),
                    "broker_qty": hit.get("broker_qty"),
                    "diff": hit.get("diff"), "days": hit.get("days"),
                    "allow_fix": hit.get("allow_fix"),
                }
        data["reconcile"] = {"last_run_at": st.get("last_run_at"),
                             "n_open": st.get("n_open")}
    except Exception:  # noqa: BLE001 — 对账附件失败不影响持仓判定
        pass
    # 人工利空阻断：已阻断但仍持仓的标的单独提示（止损止盈默认继续生效，不停止损）
    try:
        from core.chan.chan_blacklist_service import active_map
        blocked = active_map()
        for row in data.get("rows") or []:
            hit = blocked.get(norm_code(row.get("code") or ""))
            if hit:
                row["blocked"] = {"reason": hit.get("reason"),
                                  "until_date": hit.get("until_date"),
                                  "created_at": hit.get("created_at")}
        data["blocked_holdings"] = sorted(
            str(r.get("code")) for r in (data.get("rows") or []) if r.get("blocked"))
    except Exception:  # noqa: BLE001
        pass
    return ok(data)


# ---------------- 持仓对账（缠论台账 ⇄ 柜台，只告警不改账） ----------------

@router.get("/reconcile")
def reconcile_status():
    """最近一次对账时间/结果/差异条数/未处理差异清单。"""
    from core.chan import chan_reconcile_service as reconcile
    return ok(reconcile.status())


# ---------------- 人工利空阻断名单（纯人工复核，无外部数据源） ----------------

@router.get("/monitor")
def monitor_snapshot(db=Depends(_db)):
    """运行监控聚合（只读）：调度脉搏 / 数据新鲜度 / 候选漏斗 / 命令单生命线 /
    持仓守护 / 拦截闸门 / 当日汇总。前端 15s 轮询，无 SSE。"""
    from core.chan import chan_monitor_service as monitor
    return ok(monitor.snapshot(db))


@router.get("/blacklist")
def blacklist_status(day: Optional[str] = Query(default=None)):
    """阻断名单（代码/原因/有效期/状态/操作人时间）+ 生效条数。"""
    from core.chan import chan_blacklist_service as blacklist
    return ok(blacklist.status(day))


@router.post("/blacklist/block")
def blacklist_block(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """加入阻断名单并立即生效：作废存量未提交买单、尝试撤在途买单（卖出单不动）。"""
    from core.chan import chan_blacklist_service as blacklist
    result = blacklist.block(
        db, payload.get("code"), payload.get("reason"), payload.get("operator"),
        until_mode=str(payload.get("until_mode") or blacklist.UNTIL_FOREVER),
        until_date=payload.get("until_date"), name=payload.get("name"),
        cancel_inflight=bool(payload.get("cancel_inflight", True)))
    return ok(result) if result.get("ok") else err(
        422, result.get("error") or "加入阻断名单失败", result)


@router.post("/blacklist/release")
def blacklist_release(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """手动解除阻断（留痕：操作人/时间/原因/期间跳过的轮次）。"""
    from core.chan import chan_blacklist_service as blacklist
    result = blacklist.release(db, payload.get("code"), payload.get("operator"),
                              str(payload.get("reason") or ""))
    return ok(result) if result.get("ok") else err(
        422, result.get("error") or "解除阻断失败", result)


@router.post("/blacklist/liquidate")
def blacklist_liquidate(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """「连同清仓」二次确认：生成清仓草稿单（默认口径是继续持仓+止损止盈生效）。"""
    from core.chan import chan_blacklist_service as blacklist
    result = blacklist.liquidate(
        db, payload.get("code"), payload.get("operator"),
        str(payload.get("reason") or ""), confirm=bool(payload.get("confirm")))
    return ok(result) if result.get("ok") else err(
        422, result.get("error") or "清仓单生成失败", result)


@router.post("/reconcile/run")
def reconcile_run(payload: Dict[str, Any] = Body(default={}), db=Depends(_db)):
    """立即对账一次（读柜台持仓，只读；命中差异写审计 + 命令单 note）。"""
    from core.chan import chan_reconcile_service as reconcile
    result = reconcile.run(db, engine=payload.get("engine"),
                           mode=payload.get("mode"), source="api")
    return ok(result) if result.get("ok") else err(
        422, result.get("error") or "对账失败", result)


@router.post("/reconcile/fix")
def reconcile_fix(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """人工「以柜台为准」修正（同一差异连续两日以上才允许；必须留痕）。"""
    from core.chan import chan_reconcile_service as reconcile
    raw_price = payload.get("price")
    try:
        price = float(raw_price) if raw_price not in (None, "") else None
    except (TypeError, ValueError):
        return err(422, "price 必须为数值")
    result = reconcile.apply_broker_truth(
        db, payload.get("code"), payload.get("operator"), payload.get("reason"),
        price=price, engine=payload.get("engine"), mode=payload.get("mode"))
    return ok(result) if result.get("ok") else err(
        422, result.get("error") or "修正失败", result)


@router.get("/holdings-curve")
def holdings_curve(days: int = Query(default=60), db=Depends(_db)):
    """独立线持仓市值曲线（逐成交日净持仓 × 当日收盘，历史仓位复现小图）。"""
    return ok(holdings.daily_curve(db, days=days))


# ---------------- 复盘第七节：当前接入账户的持仓（结构化） ----------------

@router.get("/holdings/account")
def holdings_account(date: Optional[str] = Query(default=None, description="YYYYMMDD（缺省今天）"),
                     refresh: bool = Query(default=False, description="true=显式刷新柜台持仓"),
                     db=Depends(_db)):
    """复盘报告第七节「持仓信号监控」：**当前缠论接入账户的真实持仓**。

    数据源只有两条：柜台只读探测（``chan_engine_probe``）+ 缠论已成交命令单；
    不读 vendored ``state/portfolio.json``，也不读平台实盘会话持仓快照。
    历史日期返回 ``mode=archive`` 且不带持仓（归档 markdown 由前端展示并标注）。
    """
    from core.chan import chan_account_holdings as account_holdings
    return ok(account_holdings.view(db, date, refresh=refresh))


@router.get("/holdings/scope")
def holdings_scope_list(engine: Optional[str] = Query(default=None),
                        mode: Optional[str] = Query(default=None)):
    """外部持仓授权台账（逐票 enabled/时间/操作人；撤回行保留可见）。"""
    from core.chan import chan_position_scope as scope
    return ok(scope.status(engine, mode))


@router.post("/holdings/scope")
def holdings_scope_set(payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """外部持仓逐个授权 / 撤回（授权后才纳入缠论实盘风控，未授权只展示不执行）。"""
    from core.chan import chan_position_scope as scope
    if payload.get("enabled") is None:
        return err(422, "enabled 必填（true=授权纳入风控 / false=撤回）")
    try:
        result = scope.set_enabled(
            db, payload.get("code"), bool(payload.get("enabled")),
            engine=payload.get("engine"), mode=payload.get("mode"),
            operator=str(payload.get("operator") or ""),
            reason=str(payload.get("reason") or ""))
    except ValueError as exc:
        return err(422, str(exc))
    return ok(result)



@router.get("/chart")
def chart(code: str = Query(...), date: Optional[str] = Query(default=None)):
    """单票缠论结构 HTML 图（K线+笔+中枢+买卖点+指数，vendored build_html_report）。"""
    result = review.chart_html(code, date)
    if result.get("error") or not result.get("html"):
        return err(422, result.get("error") or "图表生成失败")
    # 历史日期图不变，允许浏览器缓存；当日图不缓存（盘中会变）。
    cache = "public, max-age=3600" if date else "no-store"
    return HTMLResponse(content=result["html"], headers={"Cache-Control": cache})


@router.post("/sheet/{sheet_id}/reconcile-frozen")
def sheet_reconcile_frozen(sheet_id: int,
                           payload: Dict[str, Any] = Body(default={}),
                           db=Depends(_db)):
    """冻结单核销（人工触发）：先查柜台事实再分流。

    柜台有成交 → filled（持仓纳入）；无成交且 confirm=true → canceled；
    柜台仍在途 → 保持 frozen；非交易时段不碰柜台、返回提示。
    """
    result = execution.reconcile_frozen_sheet(
        sheet_id, db,
        operator=str(payload.get("operator") or ""),
        confirm=bool(payload.get("confirm")))
    if result.get("ok"):
        return ok(result)
    return err(int(result.get("code") or 422),
               result.get("error") or "核销失败", result)


@router.post("/sheet/{sheet_id}/fill")
def sheet_fill(sheet_id: int, payload: Dict[str, Any] = Body(...), db=Depends(_db)):
    """成交回执：submitted → filled，写回成交数量/价格/券商单号。

    frozen 单**不许**走本手工回执入口：必须经 ``reconcile-frozen`` 先查柜台，
    否则可绕过柜台核对直接改库，造成持仓漏计。
    """
    from core.models import ChanOrderSheet
    row = db.get(ChanOrderSheet, sheet_id)
    if row is None:
        return err(422, f"命令单 #{sheet_id} 不存在")
    if str(row.status or "") != "submitted":
        return err(409, (f"状态 {row.status} 不可手工回执：冻结单(frozen)"
                         "请走「核对柜台」核销，先查柜台事实再分流"))
    try:
        qty = int(payload.get("filled_qty") or 0)
        price = float(payload.get("filled_price") or 0)
    except (ValueError, TypeError):
        return err(422, "filled_qty / filled_price 必须为数值")
    result = holdings.fill_sheet(
        sheet_id, db, qty, price, payload.get("broker_order_id"))
    return ok(result) if result.get("ok") else err(422, result.get("error", "回执失败"))



