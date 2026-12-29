# -*- coding: utf-8 -*-
"""指数增强（ETF 核心 + hybrid 卫星）组合配置与回测编排服务。

编排链路：
1. 配置绑定既有卫星 PortfolioStrategy（备选股池 / TQ 公式 / 子策略 / PIT）与 ETF 核心参数；
2. 调用真实 run_backtest 跑卫星腿（exit_mode / time_stop_bars / pool_pit_enabled 生效），
   产出可下钻的 BacktestRecord；
3. 同窗口取 ETF（后复权含分红再投）与基准行情，按目标权重无前视再平衡合成净值；
4. 计算 TE / IR / 主动收益 / 换手 / 权重漂移，连同日序列落库，供前端展示与复现。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from typing import Optional

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from core.api.backtest import BacktestRequest
from core.engine.index_enhancement import (
    PRESET_TIERS, compose_core_satellite, derive_relative_metrics,
    normalize_config, tier_label,
)
from core.engine.index_enhancement_catalog import (
    catalog, category_of_benchmark, get_category, resolve_category_defaults,
    unsupported_categories,
)
from core.models import (
    BacktestRecord, Formula, IndexEnhancementConfig, IndexEnhancementRun,
    PortfolioStrategy, Strategy,
)
from core.services.backtest_service import (
    PARAMS_SNAPSHOT_FIELDS, _snapshot_value, _strategy_snapshot_rows,
    get_record_detail, run_backtest,
)
from core.tq.data import TQData

logger = logging.getLogger(__name__)
# 跨进程运行锁（2026-12-22）：原 threading.Lock 只在单进程内互斥，多 worker
# 部署下会并发跑同一批指增编排（重复回测 + 重复写 run）。改用 runtime 目录
# 的独占文件锁，进程退出（含强杀）由操作系统释放。
_RUN_LOCK_FILE = "index_enhancement.lock"


def _acquire_run_lock():
    """尝试拿跨进程运行锁；成功返回锁对象，失败返回 None。"""
    from core.runtime import InstanceLock, runtime_dir
    lock = InstanceLock(runtime_dir() / _RUN_LOCK_FILE)
    return lock if lock.acquire() else None


def _loads(raw: Optional[str]):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def serialize_config(row: IndexEnhancementConfig) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "portfolio_strategy_id": row.portfolio_strategy_id,
        "etf_code": row.etf_code,
        "benchmark_index": row.benchmark_index,
        "total_return_index": row.total_return_index,
        "core_weight": float(row.core_weight),
        "tier": tier_label(float(row.core_weight)),
        "rebalance_mode": row.rebalance_mode,
        "rebalance_threshold": float(row.rebalance_threshold),
        "satellite_exit_mode": row.satellite_exit_mode,
        "satellite_time_stop_bars": row.satellite_time_stop_bars,
        "satellite_params": _loads(row.satellite_params_json) or {},
        "etf_commission_rate": float(row.etf_commission_rate),
        "etf_slippage": float(row.etf_slippage),
        "enabled": bool(row.enabled),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def serialize_run(row: IndexEnhancementRun, include_series: bool = False) -> dict:
    """序列化 run。失败原因统一在 ``error`` 键（与批量内联失败项同契约）。

    ``error_message`` 保留为落库列名兼容；调用方只需读 ``error``。
    """
    metrics = _loads(row.metrics_json) or {}
    series = _loads(row.daily_series_json) if include_series else None
    # 老 run 落库早于相对收益指标扩展：从日序列按同公式补齐缺失键（不覆盖已有值）
    # initial_capital 取落库快照，保证 active_cumulative 与 total_return - benchmark_return 勾稽
    if include_series and series and len(series) >= 2 and "active_win_rate" not in metrics:
        derived = derive_relative_metrics(series, initial_capital=metrics.get("initial_capital"))
        for key, val in derived.items():
            metrics.setdefault(key, val)
    out = {
        "id": row.id,
        "config_id": row.config_id,
        "config_snapshot": _loads(row.config_snapshot),
        "satellite_record_id": row.satellite_record_id,
        "start_date": row.start_date.isoformat() if row.start_date else None,
        "end_date": row.end_date.isoformat() if row.end_date else None,
        "status": row.status,
        "error": row.error_message,
        "error_message": row.error_message,
        "metrics": metrics,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    if include_series:
        out["daily_series"] = series
    return out


def list_configs(db: Session) -> list:
    return [serialize_config(r) for r in db.query(IndexEnhancementConfig)
            .order_by(IndexEnhancementConfig.id).all()]


def get_config(db: Session, config_id: int) -> Optional[dict]:
    row = db.get(IndexEnhancementConfig, config_id)
    return serialize_config(row) if row else None


def create_config(db: Session, data: dict) -> tuple[Optional[dict], Optional[tuple[int, str]]]:
    patch, err = normalize_config(data)
    if err:
        return None, err
    if not patch.get("name"):
        return None, (400, "name 不能为空")
    if not db.get(PortfolioStrategy, patch["portfolio_strategy_id"]):
        return None, (404, "卫星组合不存在")
    row = IndexEnhancementConfig(**patch)
    db.add(row)
    db.commit()
    db.refresh(row)
    return serialize_config(row), None


def index_catalog(db: Session) -> dict:
    """指数增强可选指数类别与 ETF 目录（附平台股池匹配状态，只读）。"""
    from core.models import StockPool

    pools = {
        str(r.index_code or r.code): {
            "pool_id": r.id, "pool_name": r.name,
            "member_count": r.member_count,
            "synced_at": r.synced_at.isoformat() if r.synced_at else None,
        }
        for r in db.query(StockPool).filter(
            StockPool.index_code.isnot(None), StockPool.dynamic_membership == 1
        ).all()
    }
    cats = catalog()
    for c in cats:
        c["pool"] = pools.get(c["index_code"])
    return {
        "categories": cats,
        "unsupported": unsupported_categories(),
        "benchmark_caliber": "price",
        "note": "TQ 本地 vipdoc 无 H*.CSI 全收益序列，主基准为价格指数；"
                "ETF 核心按后复权含分红再投，主动收益含约 2%~3%/年股息差。",
    }


def preset_configs(index_code: str = "000905") -> list[dict]:
    """研究定稿四档「核心 ETF : 动态卫星」模板（不写库），可指定指数类别。"""
    defaults = resolve_category_defaults(index_code)
    cat = get_category(index_code)
    index_name = (cat or {}).get("name", "中证500")
    out = []
    for label, w in PRESET_TIERS:
        out.append({
            "tier": label,
            "index_code": defaults["index_code"],
            "name": "%s指增 %s（核心:卫星）" % (index_name, label),
            "core_weight": w,
            "etf_code": defaults["etf_code"],
            "benchmark_index": defaults["benchmark_index"],
            "total_return_index": defaults["total_return_index"],
            "rebalance_mode": "daily",
            "rebalance_threshold": 0.02,
            "satellite_exit_mode": "hybrid",
            "satellite_time_stop_bars": 20,
            "etf_commission_rate": 0.00025,
            "etf_slippage": 0.0002,
        })
    return out


def _default_preset_portfolio_id(db: Session) -> Optional[int]:
    row = db.query(IndexEnhancementConfig).order_by(IndexEnhancementConfig.id).first()
    if row is not None:
        return row.portfolio_strategy_id
    ps = db.get(PortfolioStrategy, 1)
    if ps is not None:
        return ps.id
    first = db.query(PortfolioStrategy).order_by(PortfolioStrategy.id).first()
    return first.id if first is not None else None


def ensure_preset_configs(db: Session, portfolio_strategy_id: Optional[int] = None,
                          index_code: str = "000905") -> list[dict]:
    """幂等部署指定指数类别的四档指增预设（9:1 / 8:2 / 7.5:2.5 / 7:3）。

    同名配置只校正研究口径参数（特别是把老 buy_hold 切到 daily 防核心权重漂移），
    不改动其卫星组合绑定与历史运行记录；新档位按指定/现有卫星组合创建。
    """
    if get_category(index_code) is None:
        raise ValueError("指数类别 %s 暂无可核验的场内 ETF 映射" % index_code)
    ps_id = portfolio_strategy_id or _default_preset_portfolio_id(db)
    if not ps_id or db.get(PortfolioStrategy, ps_id) is None:
        raise ValueError("卫星组合不存在，无法部署四档指增预设")
    for preset in preset_configs(index_code):
        data = {k: v for k, v in preset.items() if k not in ("tier", "index_code")}
        data["portfolio_strategy_id"] = ps_id
        row = (db.query(IndexEnhancementConfig)
               .filter_by(name=data["name"])
               .order_by(IndexEnhancementConfig.id).first())
        if row is None:
            db.add(IndexEnhancementConfig(**data))
        else:
            for k, v in data.items():
                if k != "portfolio_strategy_id":
                    setattr(row, k, v)
    db.commit()
    by_name = {c["name"]: c for c in list_configs(db)}
    return [by_name[p["name"]] for p in preset_configs(index_code)
            if p["name"] in by_name]


def _satellite_params_key(raw: Optional[str]) -> str:
    """卫星回测参数指纹（忽略仅用于展示的记录名）。"""
    try:
        d = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(d, dict) or not d:
        return ""
    d.pop("name", None)
    return json.dumps(d, sort_keys=True, ensure_ascii=False, default=str)


def _satellite_snapshot_unchanged(db: Session, ps: PortfolioStrategy,
                                  rec: BacktestRecord, params: dict) -> bool:
    """卫星组合 / 子策略 / 公式在上次回测后是否被改动。

    新记录（params_snapshot 含 strategies）按回测冻结字段逐项严格比对，能捕获
    子策略参数与组合字段变化；老记录（缺 strategies 键）沿用时间戳近似判据。
    公式内容/引擎的更新不触碰 Strategy.updated_at，因此额外核对 Formula.updated_at。
    """
    if "strategies" in params:
        for key in PARAMS_SNAPSHOT_FIELDS:
            if key in params and params[key] != _snapshot_value(getattr(ps, key, None)):
                return False
        rows = (db.query(Strategy).filter(Strategy.portfolio_id == ps.id)
                .order_by(Strategy.id).all())
        if params.get("strategies") != _strategy_snapshot_rows(rows):
            return False
    stamps = [ps.updated_at] if ps.updated_at is not None else []
    strategies = db.query(Strategy).filter(Strategy.portfolio_id == ps.id).all()
    for st in strategies:
        if st.updated_at is not None:
            stamps.append(st.updated_at)
        formula = db.get(Formula, st.formula_id)
        if formula is not None and formula.updated_at is not None:
            stamps.append(formula.updated_at)
    if rec.created_at is None:
        return False
    return all(str(rec.created_at) >= str(stamp) for stamp in stamps)


def _override_value_equal(a, b) -> bool:
    """卫星覆盖参数与回测 params_snapshot 中落库值的等价比较（允许数值类型差异）。"""
    if a == b:
        return True
    if isinstance(a, dict) or isinstance(b, dict):
        try:
            return json.loads(json.dumps(a, sort_keys=True, default=str)) == \
                json.loads(json.dumps(b, sort_keys=True, default=str))
        except (TypeError, ValueError):
            return False
    try:
        if isinstance(a, (int, float, bool)) and isinstance(b, (int, float, bool, str)):
            return abs(float(a) - float(b)) <= 1e-9
    except (TypeError, ValueError):
        return False
    return False


def _find_reusable_satellite(db: Session, ps: PortfolioStrategy, req,
                             overrides: Optional[dict] = None) -> Optional[int]:
    """同卫星组合 + 同窗口 + 同退出/复权/PIT 口径的已完成 BacktestRecord 直接复用。

    四档指增仅核心权重不同，卫星腿完全一致；复用可把四档编排从 4 次 TQ 公式全量
    计算降为 1 次，同时保证每档仍关联真实可下钻的卫星回测记录。
    """
    rows = (db.query(BacktestRecord)
            .filter_by(portfolio_strategy_id=ps.id, status="completed",
                       start_date=req.start_date, end_date=req.end_date)
            .order_by(BacktestRecord.id.desc()).all())
    baseline = None
    for rec in rows:
        raw_key = _satellite_params_key(rec.params_snapshot)
        if not raw_key:
            continue
        try:
            params = json.loads(rec.params_snapshot)
        except (TypeError, ValueError):
            continue
        if (params.get("exit_mode") != req.exit_mode
                or params.get("time_stop_bars") != req.time_stop_bars
                or params.get("dividend_mode") != req.dividend_mode):
            continue
        if bool((params.get("pool_timeline") or {}).get("enabled")) != bool(req.pool_pit_enabled):
            continue
        # 卫星腿自定义 run 级参数必须逐项命中快照，否则不得复用旧记录（防口径漂移）
        if any(key not in params or not _override_value_equal(params[key], val)
               for key, val in (overrides or {}).items()):
            continue
        if abs(float(params.get("initial_capital") or 0) - float(ps.initial_capital)) > 1e-6:
            continue
        # 策略/组合/公式参数若在上次卫星回测后被改动，不得复用旧记录
        if not _satellite_snapshot_unchanged(db, ps, rec, params):
            continue
        if baseline is None:
            baseline = raw_key
        elif raw_key != baseline:
            continue
        detail = get_record_detail(db, rec.id) or {}
        warnings = (detail.get("record") or {}).get("warnings") or []
        if any("公式执行失败" in str(w) for w in warnings):
            continue
        return rec.id
    return None


def update_config(db: Session, config_id: int, data: dict) -> tuple[Optional[dict], Optional[tuple[int, str]]]:
    row = db.get(IndexEnhancementConfig, config_id)
    if row is None:
        return None, (404, "指增配置不存在")
    patch, err = normalize_config(data)
    if err:
        return None, err
    for k, v in patch.items():
        setattr(row, k, v)
    db.commit()
    db.refresh(row)
    return serialize_config(row), None


def delete_config(db: Session, config_id: int) -> tuple[bool, Optional[str]]:
    row = db.get(IndexEnhancementConfig, config_id)
    if row is None:
        return False, "指增配置不存在"
    # 历史运行记录是研究资产，且 config_id 为 RESTRICT 外键：有 run 时禁止删除，
    # 改为编辑配置并关闭 enabled 停用；不级联删历史（避免误删可复现结果）。
    run_count = db.query(IndexEnhancementRun).filter_by(config_id=config_id).count()
    if run_count:
        return False, "该配置已有 %d 条运行记录，不能删除；请编辑并将 enabled 关闭" % run_count
    db.delete(row)
    db.commit()
    return True, None


def list_runs(db: Session, config_id: Optional[int] = None, limit: int = 50) -> list:
    q = db.query(IndexEnhancementRun)
    if config_id is not None:
        q = q.filter(IndexEnhancementRun.config_id == config_id)
    return [serialize_run(r) for r in q.order_by(IndexEnhancementRun.id.desc()).limit(limit).all()]


def get_run(db: Session, run_id: int) -> Optional[dict]:
    row = db.get(IndexEnhancementRun, run_id)
    return serialize_run(row, include_series=True) if row else None


def _frame_to_series(df: pd.DataFrame, code: str) -> dict[date, float]:
    if df is None or code not in df.columns:
        return {}
    s = pd.to_numeric(df[code], errors="coerce").dropna()
    return {d.date() if hasattr(d, "date") else d: float(v)
            for d, v in s.items() if float(v) > 0}


def _fetch_market(codes: list[str], start: date, end: date) -> tuple[dict, dict]:
    raw = TQData().get_history_raw(
        stocks=codes, periods=["1d"],
        start=start.strftime("%Y%m%d"), end=end.strftime("%Y%m%d"),
        dividend_type="back", count=-1,
    )
    block = raw.get("1d") or {}
    opens = block.get("Open")
    closes = block.get("Close")
    return (
        {c: _frame_to_series(opens, c) for c in codes} if opens is not None else {},
        {c: _frame_to_series(closes, c) for c in codes} if closes is not None else {},
    )


#: stale 判据（2026-12-24 重写）：全收益日收益视为「恒 0」的容差
_STALE_TR_RET = 1e-12
#: stale 判据：同日价格指数日收益绝对值须超过 0.1%
_STALE_PX_RET = 0.001


def _truncate_stale_index(series: dict[date, float],
                          price_series: Optional[dict[date, float]] = None
                          ) -> dict[date, float]:
    """截断全收益指数的停更段（内部冻结块也能识别），避免虚假 active。

    判据：某交易日全收益指数日收益恒为 0，而同日对应价格指数日收益绝对值
    > 0.1% → 该日全收益指数已失真（分红再投本该让它继续走），从第一个这样
    的交易日（stale 日）起整段截断，只保留其之前有效段。

    旧判据（「末值恒定 → 截到最后一次真实变动」）只认尾部冻结：H00905.CSI
    这类全收益指数若内部被冻结成常数、尾端又有跳动，旧判据会认为它一直有效，
    把假数据当基准用。

    ``price_series`` 为同日历的价格指数（如 000905.SH）；未提供或两者无重叠
    交易日的场合退回旧判据（末值恒定 → 截到最后一根真实变动）。
    """
    if len(series) < 2:
        return series
    items = sorted(series.items())
    px = price_series or {}
    overlap = sum(1 for d, _v in items if d in px)
    if overlap >= 2:
        for (d0, v0), (d1, v1) in zip(items, items[1:]):
            if not v0:
                continue
            # 全收益「日收益恒 0」= 该指数当日没被更新（含内部冻结块）
            if abs(v1 / v0 - 1.0) > _STALE_TR_RET:
                continue
            p0, p1 = px.get(d0), px.get(d1)
            if not p0 or not p1:
                continue
            # 同日价格指数确实在动 → 全收益的 0 收益不是「市场没动」
            if abs(p1 / p0 - 1.0) > _STALE_PX_RET:
                return {d: v for d, v in items if d < d1}
        return dict(items)
    last_live = items[0][0]
    prev = None
    for d, v in items:
        if prev is not None and abs(v - prev) > 1e-9:
            last_live = d
        prev = v
    return {d: v for d, v in items if d <= last_live}


def _satellite_turnover(trades: list, equity: dict[date, float], years: float) -> float:
    sell_amount = 0.0
    for t in trades:
        if str(t.get("trade_type")) == "SELL":
            sell_amount += float(t.get("price") or 0) * float(t.get("quantity") or 0)
    avg = sum(equity.values()) / len(equity) if equity else 0.0
    return sell_amount / avg / max(years, 1.0 / 365.25) if avg > 0 else 0.0


def _satellite_pool_mismatch(db: Session, ps: PortfolioStrategy,
                             cfg: IndexEnhancementConfig) -> Optional[str]:
    """卫星组合股池与指增所选指数不一致时显式告警（不硬拦，保留自定义灵活性）。"""
    from core.models import StockPool

    cat = category_of_benchmark(cfg.benchmark_index, cfg.etf_code)
    if cat is None or not ps.stock_pool_id:
        return None
    pool = db.get(StockPool, ps.stock_pool_id)
    if pool is None:
        return None
    pool_code = str(pool.index_code or pool.code or "").upper()
    if not pool_code:
        return None
    pool_code6 = pool_code[:6]
    if pool_code6 == cat["index_code"]:
        return None
    return ("卫星组合「%s」绑定股池为 %s（%s），与所选指增指数 %s（%s）不一致："
            "合成结果含风格/成分偏离，不等同于纯 %s 指数增强"
            % (ps.name, pool.name, pool_code, cat["name"], cat["index_code"],
               cat["name"]))


def run_index_enhancement(db: Session, config_id: int,
                          start_date: date, end_date: date) -> dict:
    """同步编排一次指增回测（复用 run_backtest 主链路，返回 run dict）。

    失败返回契约统一：无论锁/参数/执行哪一步失败，都返回
    ``{"status": "failed", "error": <原因>, ...}``；成功返回 run dict，
    其中 ``error`` 恒为 None。批量只是一次串行调用，逐项同契约。
    """
    run_lock = _acquire_run_lock()
    if run_lock is None:
        return {"status": "failed", "error": "已有指增编排运行中，请稍后重试"}
    try:
        cfg = db.get(IndexEnhancementConfig, config_id)
        if cfg is None:
            return {"status": "failed", "error": "指增配置不存在"}
        if start_date >= end_date:
            return {"status": "failed", "error": "开始日期须早于结束日期"}
        ps = db.get(PortfolioStrategy, cfg.portfolio_strategy_id)
        if ps is None:
            return {"status": "failed", "error": "卫星组合不存在"}

        cfg_snapshot = serialize_config(cfg)
        run = IndexEnhancementRun(
            config_id=cfg.id,
            config_snapshot=json.dumps(cfg_snapshot, ensure_ascii=False),
            start_date=start_date,
            end_date=end_date,
            status="running",
        )
        db.add(run)
        db.commit()
        run_id = run.id

        try:
            # 1) 卫星腿：真实回测主链路（PIT / TQ 公式 / hybrid 退出 / 真实撮合）
            # 卫星覆盖参数为空时，req 与默认口径逐字一致（零行为变更）；
            # 非空时仅透传白名单字段，exit_mode/time_stop_bars/dividend_mode/
            # pool_pit_enabled 仍由指增专属字段与 PIT 前提唯一控制。
            sat_overrides = _loads(cfg.satellite_params_json) or {}
            req = BacktestRequest(
                portfolio_strategy_id=ps.id,
                name="%s·卫星" % cfg.name,
                start_date=start_date,
                end_date=end_date,
                dividend_mode="exact",
                pool_pit_enabled=True,
                exit_mode=cfg.satellite_exit_mode,
                time_stop_bars=cfg.satellite_time_stop_bars,
                **sat_overrides,
            )
            sat_record_id = _find_reusable_satellite(db, ps, req, sat_overrides)
            satellite_reused = sat_record_id is not None
            if not sat_record_id:
                sat_result = run_backtest(db, ps, req)
                sat_record_id = sat_result.get("record_id")
                if not sat_record_id:
                    raise RuntimeError(sat_result.get("error") or "卫星回测未产出记录")
            detail = get_record_detail(db, sat_record_id) or {}
            # 卫星公式执行失败（如 ErrorId=19 部分结果被拒）时，回测记录仍可能
            # status=completed 且有全现金快照，合成会产出「零成交伪完整」指增结果。
            # 直接在编排层拒绝，避免污染 run 历史。
            sat_warnings = (detail.get("record") or {}).get("warnings") or []
            formula_failed = [w for w in sat_warnings
                              if "公式执行失败" in str(w)]
            if formula_failed:
                raise RuntimeError("卫星腿" + str(formula_failed[0]))
            sat_equity = {
                date.fromisoformat(str(s["snap_date"])[:10]): float(s["total_value"])
                for s in (detail.get("snapshots") or [])
                if s.get("snap_date") and s.get("total_value") is not None
            }
            if len(sat_equity) < 2:
                raise RuntimeError("卫星回测快照不足，无法合成指增净值")

            # 2) 行情：ETF（后复权含分红） + 主口径基准（全收益） + 价格指数对照
            # 2026-12-22：主口径基准改用全收益指数（含分红再投，与 ETF 核心腿的
            # 后复权口径一致）；价格指数只留在对照位，避免「分红被算成超额」。
            codes = sorted({cfg.etf_code, cfg.benchmark_index}
                           | ({cfg.total_return_index} if cfg.total_return_index else set()))
            opens, closes = _fetch_market(codes, start_date, end_date)
            etf_open = opens.get(cfg.etf_code, {})
            etf_close = closes.get(cfg.etf_code, {})
            bench_code = cfg.total_return_index or cfg.benchmark_index
            price_close = closes.get(cfg.benchmark_index, {})
            # 停更判据需要同日价格指数对照（内部冻结块 + 尾端跳动也能识别）
            bench_close = _truncate_stale_index(
                closes.get(bench_code, {}),
                price_close if cfg.total_return_index else None)
            # 本地 vipdoc 不含 H*.CSI 全收益序列（如 H00905.CSI 在 2024/2025
            # 均为空）：全收益基准无有效行情时透明回退价格指数并留痕，避免
            # 中证500 默认四档预设一跑就报「ETF 或基准行情缺失」。
            benchmark_fallback = None
            if cfg.total_return_index and len(bench_close) < 2:
                bench_code = cfg.benchmark_index
                bench_close = price_close
                benchmark_fallback = (
                    "全收益基准 %s 无有效行情（TQ 本地数据不含该序列），"
                    "已回退价格指数 %s；主动收益含约 2%%~3%%/年股息差"
                    % (cfg.total_return_index, cfg.benchmark_index))
                logger.warning("index enhancement: %s", benchmark_fallback)
            if not etf_open or not etf_close or not bench_close:
                raise RuntimeError("ETF 或基准行情缺失，请检查代码与日期区间")

            dates = sorted(set(etf_open) & set(etf_close) & set(sat_equity) & set(bench_close))
            if len(dates) < 2:
                raise RuntimeError("ETF/基准/卫星共同交易日不足，无法合成指增净值")
            years = max((dates[-1] - dates[0]).days / 365.25, 1.0 / 365.25)
            sat_turn = _satellite_turnover(detail.get("trades") or [], sat_equity, years)

            # 3) 合成核心-卫星净值与指增指标
            rows, metrics = compose_core_satellite(
                dates, sat_equity, etf_open, etf_close, bench_close,
                initial_capital=float(ps.initial_capital),
                core_weight=float(cfg.core_weight),
                rebalance_mode=cfg.rebalance_mode,
                rebalance_threshold=float(cfg.rebalance_threshold),
                etf_commission_rate=float(cfg.etf_commission_rate),
                etf_slippage=float(cfg.etf_slippage),
                compare_close=price_close if cfg.total_return_index else None,
                satellite_turnover=sat_turn,
            )
            if not rows or "error" in metrics:
                raise RuntimeError(metrics.get("error") or "核心-卫星合成失败")
            has_tr = bool(cfg.total_return_index) and benchmark_fallback is None
            cat = category_of_benchmark(cfg.benchmark_index, cfg.etf_code)
            pool_mismatch = _satellite_pool_mismatch(db, ps, cfg)
            metrics.update({
                "config_id": cfg.id,
                "config_name": cfg.name,
                "tier": tier_label(float(cfg.core_weight)),
                "index_category": cat["index_code"] if cat else None,
                "index_category_name": cat["name"] if cat else None,
                "satellite_reused": satellite_reused,
                "etf_code": cfg.etf_code,
                # 主口径基准 = 全收益指数（未配置/不可用则回退价格指数并标明口径）；
                # 价格指数单列对照（老 run 的 benchmark_index 是价格指数，跨新旧
                # run 比较先看 benchmark_caliber）
                "benchmark_index": bench_code,
                "benchmark_caliber": "total_return" if has_tr else "price",
                "benchmark_source": (
                    "total_return_index" if has_tr else "benchmark_index"),
                "benchmark_valid_until": dates[-1].isoformat(),
                "benchmark_fallback_reason": benchmark_fallback,
                "compare_index": cfg.benchmark_index if has_tr else None,
                "compare_caliber": "price" if has_tr else None,
                "satellite_record_id": sat_record_id,
                "satellite_params": sat_overrides,
                "satellite_params_customized": bool(sat_overrides),
                "warnings": ([benchmark_fallback] if benchmark_fallback else [])
                            + ([pool_mismatch] if pool_mismatch else [])
                            + (["卫星腿已启用 %d 项自定义回测参数（%s），与默认四档口径不完全可比"
                                % (len(sat_overrides), ", ".join(sorted(sat_overrides)))]
                               if sat_overrides else []),
                "caliber": (
                    "ETF 后复权含分红再投 + 卫星 exact 不复权公司行为记账；"
                    + ("主基准为全收益指数（价格指数见对照）" if has_tr
                       else "主基准为价格指数（不含分红再投，主动收益含约 2%~3%/年股息差）")
                    + "；T 日收盘决策、T+1 开盘再平衡；卫星账户按比例缩放"),
            })

            run = db.get(IndexEnhancementRun, run_id)
            run.satellite_record_id = sat_record_id
            run.status = "completed"
            run.metrics_json = json.dumps(metrics, ensure_ascii=False)
            run.daily_series_json = json.dumps(rows, ensure_ascii=False)
            db.commit()
            return get_run(db, run_id)
        except Exception as exc:  # noqa: BLE001 — 落库失败原因，供前端与排障读取
            logger.warning("指增编排失败（config=%s）：%s", config_id, exc, exc_info=True)
            run = db.get(IndexEnhancementRun, run_id)
            if run is not None:
                run.status = "failed"
                run.error_message = str(exc)[:1000]
                db.commit()
            return get_run(db, run_id) or {"status": "failed", "error": str(exc)}
    finally:
        run_lock.release()


def run_batch(db: Session, config_ids: list[int],
              start_date: date, end_date: date) -> list[dict]:
    """按档位顺序编排多配置；卫星腿参数一致时只算一次，其余档位复用真实回测记录。"""
    return [run_index_enhancement(db, cid, start_date, end_date) for cid in config_ids]

