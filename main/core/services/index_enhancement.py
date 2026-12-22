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
import threading
from datetime import date, datetime
from typing import Optional

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from core.api.backtest import BacktestRequest
from core.engine.index_enhancement import (
    compose_core_satellite, derive_relative_metrics, normalize_config,
)
from core.models import (
    BacktestRecord, IndexEnhancementConfig, IndexEnhancementRun, PortfolioStrategy,
)
from core.services.backtest_service import get_record_detail, run_backtest
from core.tq.data import TQData

logger = logging.getLogger(__name__)
_RUN_LOCK = threading.Lock()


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
        "rebalance_mode": row.rebalance_mode,
        "rebalance_threshold": float(row.rebalance_threshold),
        "satellite_exit_mode": row.satellite_exit_mode,
        "satellite_time_stop_bars": row.satellite_time_stop_bars,
        "etf_commission_rate": float(row.etf_commission_rate),
        "etf_slippage": float(row.etf_slippage),
        "enabled": bool(row.enabled),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def serialize_run(row: IndexEnhancementRun, include_series: bool = False) -> dict:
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


def _truncate_stale_index(series: dict[date, float]) -> dict[date, float]:
    """全收益指数可能提前停更（末值恒定）；截到最后一次真实变动，避免虚假 active。"""
    if len(series) < 2:
        return series
    items = sorted(series.items())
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


def run_index_enhancement(db: Session, config_id: int,
                          start_date: date, end_date: date) -> dict:
    """同步编排一次指增回测（复用 run_backtest 主链路，返回 run dict）。"""
    if not _RUN_LOCK.acquire(blocking=False):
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
            req = BacktestRequest(
                portfolio_strategy_id=ps.id,
                name="%s·卫星" % cfg.name,
                start_date=start_date,
                end_date=end_date,
                dividend_mode="exact",
                pool_pit_enabled=True,
                exit_mode=cfg.satellite_exit_mode,
                time_stop_bars=cfg.satellite_time_stop_bars,
            )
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

            # 2) 行情：ETF（后复权含分红） + 主基准 + 可选全收益指数
            codes = sorted({cfg.etf_code, cfg.benchmark_index}
                           | ({cfg.total_return_index} if cfg.total_return_index else set()))
            opens, closes = _fetch_market(codes, start_date, end_date)
            etf_open = opens.get(cfg.etf_code, {})
            etf_close = closes.get(cfg.etf_code, {})
            bench_close = closes.get(cfg.benchmark_index, {})
            tr_close = closes.get(cfg.total_return_index, {}) if cfg.total_return_index else {}
            tr_close = _truncate_stale_index(tr_close)
            if not etf_open or not etf_close or not bench_close:
                raise RuntimeError("ETF 或基准行情缺失，请检查代码与日期区间")

            dates = sorted(set(etf_open) & set(etf_close) & set(sat_equity) & set(bench_close))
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
                total_return_close=tr_close,
                satellite_turnover=sat_turn,
            )
            if not rows or "error" in metrics:
                raise RuntimeError(metrics.get("error") or "核心-卫星合成失败")
            metrics.update({
                "config_id": cfg.id,
                "config_name": cfg.name,
                "etf_code": cfg.etf_code,
                "benchmark_index": cfg.benchmark_index,
                "total_return_index": cfg.total_return_index,
                "satellite_record_id": sat_record_id,
                "caliber": "ETF 后复权含分红再投 + 卫星 exact 不复权公司行为记账；"
                           "T 日收盘决策、T+1 开盘再平衡；卫星账户按比例缩放",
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
        _RUN_LOCK.release()
