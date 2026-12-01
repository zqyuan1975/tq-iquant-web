"""缠论 v1.2 独立回测 + 平台结论性可视化复用。

计算引擎：vendored backtest/backtest_engine.py（纪律数值唯一出口 D）。
指标/报告：直接调用平台纯函数 Evaluator().evaluate / build_html_report(detail)，
不查平台表、不写 backtest_records。

口径隔离：
- 仓位/止损/止盈/胜率/盈亏比/回撤/总收益 → v1.2 calc_stats（主结论，覆盖 evaluations 同名字段）
- 夏普/波动/Calmar/VaR 等 v1.2 没有的 → 平台 Evaluator（补充展示，标注口径）
- 成交时序/成本：vendored 引擎按「T 日盘后出池 → T+1 14:30 的 30 分钟根确认 →
  14:31–14:50 的 1 分钟 VWAP 成交」撮合，佣金/印花税/过户费/滑点全部计入 pnl；
  平台 Evaluator 的费用字段仍传 0（成本已在 pnl 里，避免重复扣）。
"""
from __future__ import annotations

import json
import threading
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from .adapter import D, chan_module, vendor_path
from .chan_review_service import coverage, get_codes


def _cache_dir() -> Path:
    return Path(vendor_path()) / "state" / "data_cache"


#: 回测报告落盘目录（单文件 HTML）；测试可 monkeypatch 到临时目录，
#: 避免删除用例误删仓库 data/ 下的真实报告。
_REPORT_DIR = Path("data") / "chan_reports"


def list_runs(db) -> List[Dict[str, Any]]:
    from core.models import ChanBacktestRun
    rows = db.query(ChanBacktestRun).order_by(ChanBacktestRun.id.desc()).all()
    return [{
        "id": r.id, "name": r.name, "start_date": str(r.start_date),
        "end_date": str(r.end_date), "status": r.status,
        "coverage_from": str(r.coverage_from) if r.coverage_from else None,
        "mode": r.mode, "n_symbols": r.n_symbols,
        "created_at": str(r.created_at) if r.created_at else None,
    } for r in rows]


def get_run(run_id: int, db) -> Optional[Dict[str, Any]]:
    from core.models import ChanBacktestRun
    r = db.get(ChanBacktestRun, run_id)
    if r is None:
        return None
    return {
        "id": r.id, "name": r.name, "start_date": str(r.start_date),
        "end_date": str(r.end_date), "status": r.status,
        "error_message": r.error_message,
        "params_snapshot": json.loads(r.params_snapshot) if r.params_snapshot else None,
        "coverage_from": str(r.coverage_from) if r.coverage_from else None,
        "mode": r.mode, "n_symbols": r.n_symbols,
        "detail": json.loads(r.detail_json) if r.detail_json else None,
        "created_at": str(r.created_at) if r.created_at else None,
        "completed_at": str(r.completed_at) if r.completed_at else None,
    }


def get_report(run_id: int, db) -> Optional[str]:
    from core.models import ChanBacktestRun
    r = db.get(ChanBacktestRun, run_id)
    return r.report_html if r else None


def _run_label(r) -> str:
    return f"#{r.id} {r.name or ('%s~%s' % (r.start_date, r.end_date))}"


def _artifact_paths(run_id: int, report_path: Optional[str]) -> List[Path]:
    """该次回测的落盘产物清单（**不含** vendored 全市场 K 线缓存）。

    成交明细/指标没有独立表，全部内联在 ``detail_json``（trades / evaluations），
    随记录行一起删除即级联干净；需要额外清理的只有报告 HTML。
    ``_cache_dir()`` 是 vendored 共享行情缓存（全市场共用），按 run 删会毁数据，
    因此绝不进这里。
    """
    candidates: List[Path] = [Path(_REPORT_DIR) / f"chan_backtest_{run_id}.html"]
    if report_path:
        candidates.insert(0, Path(str(report_path)))
    seen, out = set(), []
    for p in candidates:
        key = str(p.absolute())
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def delete_run(run_id: int, db, operator: str = "", reason: str = "") -> Dict[str, Any]:
    """删除一次回测记录：级联清落盘产物 + 审计留痕。

    状态闸：``running`` 一律拒绝（409）——运行中的引擎仍在往这条记录写结果，
    删掉会留下孤儿产物且无法复现。产物删不掉也**不删库**（否则留下无法定位的
    孤儿文件），返回 500 说明具体路径，可重试。
    """
    from core.models import ChanBacktestRun
    from . import chan_audit

    r = db.get(ChanBacktestRun, run_id)
    if r is None:
        return {"ok": False, "code": 404, "error": f"回测记录 #{run_id} 不存在"}
    if str(r.status) == "running":
        return {"ok": False, "code": 409,
                "error": f"回测 #{run_id} 正在运行，不能删除；等回测结束后再删"}

    label = _run_label(r)
    snapshot = {
        "name": r.name, "start_date": str(r.start_date), "end_date": str(r.end_date),
        "status": r.status, "mode": r.mode, "n_symbols": r.n_symbols,
        "report_path": r.report_path,
        "n_trades": len((json.loads(r.detail_json).get("trades") or []))
        if r.detail_json else 0,
    }
    removed: List[str] = []
    failed: List[str] = []
    for path in _artifact_paths(run_id, r.report_path):
        if not path.exists():
            continue
        try:
            path.unlink()
            removed.append(str(path))
        except OSError as exc:
            failed.append(f"{path}（{exc}）")
    if failed:
        return {"ok": False, "code": 500,
                "error": "落盘报告删除失败，已保留回测记录（可重试）：" + "；".join(failed),
                "detail": {"files_removed": removed, "files_failed": failed}}

    chan_audit.record(
        db, chan_audit.ACTION_BACKTEST_DELETE, chan_audit.TARGET_BACKTEST, run_id,
        label=label, operator=operator, reason=reason,
        detail={**snapshot, "files_removed": removed, "files_failed": []})
    db.delete(r)
    db.commit()
    return {"ok": True, "run_id": run_id, "label": label,
            "deleted": {**snapshot, "files_removed": removed}}



def _load_dfs(start: str, end: str, codes: Optional[List[str]]) -> tuple:
    """按区间读取 vendored 缓存日线，PIT 截断到 end。

    2026-11-28 起**不再按 start 截断**：start 之前的缓存作为判据预热
    （组合回测只在 start 之后开仓），区间短于 80 根也能回测。
    """
    tdx = chan_module("data.tdx_client")
    tdx.set_asof_date(end)
    dfs: Dict[str, Any] = {}
    try:
        selected = codes or get_codes()
        for code in selected:
            df = tdx.load_kline_cache(code, "day")
            if df is None or df.empty:
                continue
            if "date" in df.columns:
                ds = df["date"].astype(str).str[:10]
                df = df[ds <= end].reset_index(drop=True)
            if len(df) >= 80:
                dfs[code] = df
    finally:
        tdx.set_asof_date(None)
    return dfs, selected


def _build_snapshots(trades: List[Dict], dfs: Dict[str, Any], start: str, end: str) -> List[dict]:
    """由成交构造逐日净值序列（v1.2 仓位口径）。

    v1.2 回测按已平仓 pnl_pct 统计。这里把每笔收益按其 sell_date 计入当日权益，
    逐日复利推进，生成平台 Evaluator / build_html_report 需要的 snapshots。
    """
    by_day: Dict[str, float] = {}
    for t in trades:
        day = str(t.get("sell_date") or "")[:10]
        if not day:
            continue
        try:
            by_day[day] = by_day.get(day, 0.0) + float(t.get("pnl_pct") or 0) / 100.0
        except (TypeError, ValueError):
            continue

    # 区间交易日网格：从缓存里任取一只票的交易日，避免依赖平台交易日历
    trade_days: List[str] = []
    for df in dfs.values():
        if "date" in df.columns:
            days = sorted({str(d)[:10] for d in df["date"] if start <= str(d)[:10] <= end})
            if len(days) > len(trade_days):
                trade_days = days
    if not trade_days:
        cur = date.fromisoformat(start)
        stop = date.fromisoformat(end)
        while cur <= stop:
            if cur.weekday() < 5:
                trade_days.append(cur.isoformat())
            cur += timedelta(days=1)

    equity = 1.0
    initial = 1_000_000.0
    snap = []
    for day in trade_days:
        equity *= (1.0 + by_day.get(day, 0.0))
        total = initial * equity
        snap.append({
            # 平台 build_html_report 用 json.dumps 内联图表 option，
            # 故日期必须是 ISO 字符串（Evaluator._daily_rows 排序同样兼容）
            "snap_date": day,
            "total_value": Decimal(round(total, 2)),
            "cash": Decimal(round(total, 2)),
            "market_value": Decimal("0"),
            "benchmark_value": None,
            "positions": [],
        })
    return snap


def _load_index_rows(end: str) -> List[Dict[str, Any]]:
    """上证指数日线缓存（组合回测大盘状态/总仓 PIT 数据源；全历史供预热）。"""
    tdx = chan_module("data.tdx_client")
    try:
        df = tdx.load_kline_cache("000001", "day", market="INDEX")
        if df is None or df.empty:
            df = tdx.load_kline_cache("000001", "day")
        if df is None or df.empty or "date" not in df.columns:
            return []
        ds = df["date"].astype(str).str[:10]
        df = df[ds <= end].reset_index(drop=True)
        return df.to_dict(orient="records")
    except Exception:  # noqa: BLE001
        return []


def _snapshots_from_curve(curve: List[Dict[str, Any]]) -> List[dict]:
    """组合回测的真实逐日净值/持仓快照（历史仓位复现直接进平台报告）。

    净值必须 Decimal(str(round(x, 2)))，不能 Decimal(round(x, 2))：后者把 float 的
    二进制误差带进 Decimal（detail_json 里出现 1002643.199999999953…）。
    """
    def _dec(x) -> Decimal:
        return Decimal(str(round(float(x or 0), 2)))

    return [{
        "snap_date": row.get("date"),
        "total_value": _dec(row.get("equity")),
        "cash": _dec(row.get("cash")),
        "market_value": _dec(row.get("market_value")),
        "benchmark_value": None,
        "positions": [{
            "stock_code": p.get("code"),
            "quantity": int(p.get("shares") or 0),
            "market_value": _dec(p.get("market_value")),
            "price": p.get("close"),
        } for p in row.get("positions") or []],
    } for row in curve]


def _build_trade_objs(trades: List[Dict]) -> List[SimpleNamespace]:
    """把 vendored 成交转成平台 Evaluator FIFO 所需的最小对象契约。

    费用字段留 0：vendored 已在成交价（滑点）与 pnl（佣金/印花税/过户费）里
    扣过成本，Evaluator 再按费率扣一遍就是重复计费。
    """
    out = []
    for i, t in enumerate(trades):
        code = str(t.get("code") or "")
        buy_day = str(t.get("buy_date") or "")[:10]
        sell_day = str(t.get("sell_date") or "")[:10]
        buy_price = t.get("entry_price") or 0
        sell_price = t.get("sell_price") or t.get("exit_price") or 0
        for kind, day, price in (("BUY", buy_day, buy_price), ("SELL", sell_day, sell_price)):
            if not day or not price:
                continue
            out.append(SimpleNamespace(
                strategy_id=900001 + i,
                stock_code=code,
                trade_type=SimpleNamespace(value=kind),
                price=Decimal(str(price)),
                quantity=1,
                amount=Decimal(str(price)),
                commission=Decimal("0"),
                stamp_duty=Decimal("0"),
                transfer_fee=Decimal("0"),
                trade_time=datetime.fromisoformat(day) if "T" in day else datetime.combine(date.fromisoformat(day), datetime.min.time()),
            ))
    return out


def _build_detail(run_id: int, name: str, start: str, end: str,
                  stats: Dict, trades: List[Dict], snapshots: List[dict],
                  ev: Dict, caliber: Dict) -> Dict[str, Any]:
    """组装 build_html_report 的 detail 契约。"""
    portfolio = caliber.get("portfolio_stats") or {}
    # 组合级收益/回撤用净值曲线口径（组合回测的唯一权威账本）；
    # 逐笔 pnl 求和只作交易层参考，混用会把组合收益算错（2026-11-30 修正）。
    total_return = portfolio.get("total_return")
    max_dd = portfolio.get("curve_max_drawdown")
    evaluations = {
        "total_return": (float(total_return) / 100.0) if total_return is not None
        else stats.get("total_return", 0) / 100.0,
        "annual_return": ev.get("annual_return"),
        "max_drawdown": (-abs(float(max_dd) / 100.0)) if max_dd is not None
        else -abs(float(stats.get("max_drawdown", 0))),
        "volatility": ev.get("volatility"),
        "sharpe_ratio": ev.get("sharpe_ratio"),
        "sortino_ratio": ev.get("sortino_ratio"),
        "calmar_ratio": ev.get("calmar_ratio"),
        "win_rate": stats.get("win_rate", 0),
        "profit_factor": stats.get("profit_factor", 0),
        "total_trades": stats.get("n_trades", 0),
        "closed_trades": stats.get("n_trades", 0),
        "avg_holding_days": stats.get("avg_hold_days", 0),
        "var_95": ev.get("var_95"),
        "cvar_95": ev.get("cvar_95"),
        "ulcer_index": ev.get("ulcer_index"),
        # 平台独有补充指标
        "downside_volatility": ev.get("downside_volatility"),
        "return_stability": ev.get("return_stability"),
        "worst_daily_return": ev.get("worst_daily_return"),
    }
    trade_rows = []
    for t in trades:
        trade_rows.append({
            "id": None, "stock_code": t.get("code"), "stock_name": t.get("name") or "",
            "trade_type": "SELL", "bar_time": t.get("sell_date"),
            "price": t.get("sell_price") or t.get("exit_price"),
            "quantity": 1, "amount": None,
            "signal_name": t.get("buy_type") or "",
            "pnl_pct": t.get("pnl_pct"),
        })
    return {
        "record": {
            "id": run_id, "name": name, "start_date": start, "end_date": end,
            "warnings": _dedup([
                "口径声明：仓位/止损/胜率/盈亏比来自 v1.2 纪律引擎；组合收益/回撤取净值曲线口径",
                "组合级 PIT 回测：投研结论逐日复现（三步法闸/档位仓位/大盘总仓/频率闸/熔断）"
                " + 历史仓位与净值重建（逐日快照含现金/市值/持仓）",
                "成交口径：T 日盘后出池 → T+1 14:30 的 30 分钟根收线确认（底分型+MACD金叉，"
                "只认已闭合根）→ 14:31–14:50 的 1 分钟成交量加权均价成交；买入当日不卖出，"
                "当日触发的止损/清仓止盈顺延到下一交易日开盘，分批止盈按 max(次日开盘, 目标价)",
                "成本已计入 pnl：佣金万2.5（最低5元）+ 卖出印花税千0.5 + 过户费十万分之一"
                " + 滑点10bp（可在配置 chan.backtest.cost 覆盖）",
                f"回测引擎: {caliber.get('engine')}; 数据覆盖: {caliber.get('coverage_from')}",
                *[str(n) for n in (caliber.get("notes") or [])],
                *[str(n) for n in (caliber.get("funnel") or [])],
            ]),
        },
        "snapshots": snapshots,
        "evaluations": evaluations,
        "trades": trade_rows,
        # 以下块缠论线不产出，报告会自动显示“未计算”，不报错
        "strategy_evaluations": [], "strategy_snapshots": [],
        "decision_summary": None, "decision_yearly": [], "decisions": [],
        "returns_buckets": [], "crisis_alpha": None, "market_regime": None,
        "robustness": None, "persistence": None, "acceptance": None,
        "cost_capacity": None, "gate_release": None,
    }


def _dedup(items: List[str]) -> List[str]:
    """去重保序（引擎 notes 与平台口径声明有重叠，避免报告里同句出现两遍）。"""
    seen, out = set(), []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _funnel_notes(gates: Dict[str, Any], n_trades: int, n_days: int) -> List[str]:
    """开仓闸漏斗（逐项计数）→ 直接说明「为什么没有成交」。

    缠论回测此前只回一个 total_return=0 的平曲线，用户看不到是哪一道闸把样本
    卡成 0 笔（2026-11-30 实证：2026-08-03~11-27 共 15472 个候选 code-day，
    全部被妖股/威科夫/均线闸拒掉，成交 0 笔，夏普/回撤自然全是空值）。

    2026-11-30 起成交链是两段式：盘后出池（扫描闸）→ 次日 30 分钟确认 + 窗口成交。
    两段各自独立计数，前者之和 = 扫描数，后者之和 = 出池数。
    """
    if not gates:
        return []
    scan_parts = [
        f"扫描 {int(gates.get('scanned', 0))} 个 code-day",
        f"妖股过滤 {int(gates.get('demon', 0))}",
        f"威科夫<2 {int(gates.get('wyckoff', 0))}",
        f"均线<5 {int(gates.get('ma', 0))}",
        f"无买点 {int(gates.get('no_signal', 0))}",
        f"日线数据不一致 {int(gates.get('data_mismatch', 0))}",
        f"出池 {int(gates.get('pending', 0))}",
    ]
    fill_parts = [
        f"出池待执行 {int(gates.get('pending', 0))}",
        f"30分钟未确认 {int(gates.get('no_confirm', 0))}",
        f"无分钟数据 {int(gates.get('no_minute', 0))}",
        f"停牌无当日日线 {int(gates.get('no_session', 0))}",
        f"日线数据不一致 {int(gates.get('data_mismatch_entry', 0))}",
        f"已持有/冷却 {int(gates.get('skip_held', 0))}",
        f"仓位/现金/总仓闸 {int(gates.get('max_pos', 0)) + int(gates.get('cash', 0)) + int(gates.get('market_cap', 0))}",
        f"其它闸 {int(gates.get('lots', 0)) + int(gates.get('bad_stop', 0)) + int(gates.get('freq_day', 0)) + int(gates.get('freq_day_pct', 0))}",
        f"成交 {int(gates.get('entries', 0))}",
    ]
    out = ["开仓闸漏斗（盘后出池）：" + " / ".join(scan_parts),
           "开仓闸漏斗（T+1 确认与成交）：" + " / ".join(fill_parts)]
    fill_1m = int(gates.get("fill_1m", 0))
    fill_30m = int(gates.get("fill_30m", 0))
    fill_daily = int(gates.get("fill_daily", 0))
    if fill_1m + fill_30m + fill_daily:
        out.append(f"成交价来源：1分钟窗口VWAP {fill_1m} / 30分钟开盘降级 {fill_30m}"
                   f" / 日线收盘降级（fill_fallback）{fill_daily}")
    if int(gates.get("sell_blocked", 0)):
        out.append(f"卖出受阻顺延（一字板/停牌）{int(gates.get('sell_blocked', 0))} 次")
    if n_trades == 0:
        out.append(
            "⚠️ 本区间成交 0 笔：净值恒等于本金，因此波动率/夏普/回撤/Calmar 等风险指标"
            "无样本可算（不是指标层故障）。请对照上方两段漏斗确认卡在哪一段："
            "出池段过严可把回测的 wyckoff_window 放宽到 5 个交易日；"
            "T+1 段多为「30 分钟未确认」（底分型+MACD 金叉是硬条件，只认 14:30 已闭合根）。")
    return out


def _engine_config() -> Dict[str, Any]:
    """回测引擎口径覆盖（平台配置 chan.backtest → vendored 引擎 config）。

    默认值即实盘口径：T+1 14:30 的 30 分钟根确认、14:31–14:50 的 1 分钟 VWAP、
    佣金万 2.5（最低 5 元）/ 印花税千 0.5（卖出）/ 过户费十万分之一 / 滑点 10bp。
    ``minute_root`` 留空时用平台 ``tdx_path``/vipdoc。
    """
    from core.config import load_config

    cfg = load_config() or {}
    bt = dict(((cfg.get("chan") or {}).get("backtest")) or {})
    if not bt.get("minute_root"):
        bt["minute_root"] = str(Path(str(cfg.get("tdx_path") or "D:\\zd_zyb")) / "vipdoc")
    out: Dict[str, Any] = {"minute_root": bt.get("minute_root")}
    for key in ("fill", "cost", "confirm_tail_bars"):
        if bt.get(key) is not None:
            out[key] = bt[key]
    return out


def run_backtest(db, start: str, end: str, codes: Optional[List[str]] = None,
                 name: Optional[str] = None) -> Dict[str, Any]:
    """同步执行回测并落 chan_backtest_run。"""
    from core.models import ChanBacktestRun
    from core.engine.evaluator import Evaluator
    from core.services.html_report import build_html_report

    run = ChanBacktestRun(
        name=name or f"缠论v1.2回测 {start}~{end}",
        start_date=date.fromisoformat(start), end_date=date.fromisoformat(end),
        status="running",
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    try:
        dfs, selected = _load_dfs(start, end, codes)
        if not dfs:
            raise RuntimeError("所选区间/标的无有效日线缓存（需 wantNum≥120 且已落盘）")

        # vendored 以顶层 core/data/strategy 命名，与平台 core 包冲突，
        # 必须在干净子进程中运行（见 chan_engine_runner 说明）。
        # 组合级 PIT 回测（2026-11-27）：投研结论逐日复现 + 历史仓位/净值重建。
        from .chan_engine_runner import run_portfolio_engine
        index_rows = _load_index_rows(end)
        result = run_portfolio_engine(dfs, index_rows, asof=end, start=start,
                                      config=_engine_config())
        stats = result.get("stats") or {}
        trades = result.get("trades") or []
        portfolio = result.get("portfolio_stats") or {}
        curve = result.get("equity_curve") or []

        snapshots = _snapshots_from_curve(curve)
        trade_objs = _build_trade_objs(trades)
        if len(snapshots) >= 2:
            # Evaluator 内部用 snap_date 相减求 days，必须传 date 对象；
            # 报告序列化前再转回 ISO 字符串。
            ev_snaps = [dict(s, snap_date=date.fromisoformat(s["snap_date"])) for s in snapshots]
            ev = Evaluator().evaluate(ev_snaps, benchmark_data=None, trades=trade_objs)
        else:
            ev = {}

        cov = coverage()
        gates = portfolio.get("gates") or {}
        funnel = _funnel_notes(gates, len(trades), len(curve))
        detail = _build_detail(
            run.id, run.name, start, end, stats, trades, snapshots, ev or {},
            {"engine": "vendored/chan_v12 run_portfolio_backtest（组合级 PIT）",
             "coverage_from": cov.get("coverage_from"),
             "portfolio_stats": portfolio,
             "notes": result.get("notes") or [],
             "funnel": funnel})
        html = build_html_report(detail)
        report_path = str(Path(_REPORT_DIR) / f"chan_backtest_{run.id}.html")
        rp = Path(report_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(html, encoding="utf-8")

        run.params_snapshot = json.dumps({
            "discipline_version": D.version,
            "codes": selected,
            "n_symbols": len(dfs),
            "engine": "run_portfolio_backtest",
            "portfolio_stats": portfolio,
            "caliber_notes": result.get("notes") or [],
            "caliber": "v1.2 组合级 PIT + 平台 Evaluator 补充指标",
        }, ensure_ascii=False)
        run.coverage_from = date.fromisoformat(cov["coverage_from"]) if cov.get("coverage_from") else None
        run.mode = cov.get("mode")
        run.n_symbols = len(dfs)
        run.detail_json = json.dumps(detail, ensure_ascii=False, default=str)
        run.report_path = report_path
        run.report_html = html
        run.status = "completed"
        run.completed_at = datetime.now()
        db.commit()
        return {"run_id": run.id, "status": "completed", "stats": stats}
    except Exception as exc:  # noqa: BLE001
        run.status = "failed"
        run.error_message = str(exc)
        db.commit()
        return {"run_id": run.id, "status": "failed", "error": str(exc)}
