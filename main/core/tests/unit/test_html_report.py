"""TR-19 单文件离线 HTML 报告：自包含/无外链/数字同源（FR-21/FR-22）。"""
import json
import re
import sys

import pytest

from core.services.html_report import (
    build_html_report,
    ALLOWED_EXTERNAL_URLS,
)
import core.services.html_report as _hr


def _detail(**overrides):
    detail = {
        "record": {
            "id": 11, "name": "17",
            "start_date": "2024-01-01", "end_date": "2026-09-23",
            "status": "completed",
        },
        "snapshots": [
            {"snap_date": "2024-01-02", "total_value": 1_000_000.0,
             "benchmark_value": 1000.0},
            {"snap_date": "2024-01-03", "total_value": 1_010_000.0,
             "benchmark_value": 1005.0},
            {"snap_date": "2024-01-04", "total_value": 998_000.0,
             "benchmark_value": 996.0},
        ],
        "evaluations": {
            "total_return": 0.3521,
            "annual_return": 0.1234,
            "max_drawdown": -0.0876,
            "sharpe_ratio": 1.23,
            "volatility": 0.21,
            "calmar_ratio": 0.77,
        },
        "crisis_alpha": {
            "status": "completed", "error": None,
            "benchmark_code": "000300.SH", "benchmark_name": "沪深300",
            "data": {
                "alpha_rating": "较强",
                "n_weeks": 12,
                "quadrant": {
                    "n_crisis": 5, "hit_rate": 0.8, "up_rate": 0.8,
                    "alpha_ratio": 0.6253, "follow_ratio": 0.4,
                    "odds": 2.1,
                },
                "multi_bench": [
                    {"name": "沪深300", "alpha_ratio": 0.6253,
                     "up_rate": 0.8, "n_down": 5, "is_main": True},
                ],
                "deep_dd_events": [],
            },
        },
        "market_regime": {
            "status": "completed", "error": None,
            "benchmark_code": "000300.SH", "benchmark_name": "沪深300",
            "data": {
                "meta": {"strategy_name": "热点精选", "benchmark_name": "沪深300",
                         "n_weeks_labeled": 12, "n_weeks_total": 12,
                         "state_week_counts": {}},
                "regime_table": {
                    "bull": {"label_cn": "趋势上涨", "weeks": 4, "ratio": 0.33,
                             "strategy_return": 0.08, "benchmark_return": 0.06,
                             "excess_return": 0.02, "win_rate": 0.7,
                             "max_drawdown": -0.02, "turnover": 1.2,
                             "cost_ratio": 0.003},
                },
                "opportunity": {"n_bull_weeks": 4, "up_capture": 0.9,
                                "miss_ratio": 0.1, "big_up_tests": [],
                                "cats": {}},
                "rebound": {"n_segments": 1, "avg_elasticity": 1.3,
                            "segments": []},
                "neutral": {"n_range_weeks": 3, "range_ratio": 0.01,
                            "cumulative_return": 0.02, "annualized_return": 0.04,
                            "win_rate": 0.6, "n_range_days": 15,
                            "monthly_trades": 2.0, "annual_turnover": 3.2,
                            "cost_gross_ratio": 0.1, "whipsaw_count": 1,
                            "whipsaw_days": 5,
                            "avg_trade_pnl": {"trend": None, "trend_count": 0,
                                              "range": None, "range_count": 0}},
                "style": {"available_codes": [], "skipped": [], "weeks": [],
                          "matrix": {}},
                "dispersion": {"available_codes": [], "skipped": [],
                               "series": [], "buckets": {}},
                "exposure": {"available_codes": [], "available_names": [],
                             "skipped": [], "dates": [], "corr": {}, "beta": {},
                             "window": 52},
                "industry_attribution": {
                    "status": "needs_rerun",
                    "taxonomy": "通达信二级行业(881)",
                    "reason": "该记录回测时未保存持仓明细，重新回测后可用",
                },
                "robustness": {
                    "status": "insufficient", "n_days": 12,
                    "error": "策略与基准共同交易日不足30天（12），稳健性无法分析",
                },
            },
        },
    }
    detail.update(overrides)
    return detail


def _robustness_payload():
    """稳健性检验 data 区（年度/3年滚动/集中度/样本内外）。"""
    return {
        "total_return": 10.0847, "benchmark_return": 0.8593,
        "years_positive": "13/13",
        "annual": [{"year": "2014", "return": 0.814, "max_drawdown": -0.079},
                   {"year": "2026", "return": 0.048, "max_drawdown": -0.005}],
        "rolling_3y": [{"start": "2014", "end": "2016", "cagr": 0.532,
                        "max_drawdown": -0.079}],
        "concentration": {
            "total_realized_pnl": 1000000,
            "gross_profit": 1400000, "gross_loss": 400000,
            "top": [{"code": "000408.SZ", "pnl": 338874, "share": 0.3389,
                     "share_gross": 0.2421, "share_net": 0.3389}],
            "top20_share": 0.42, "top20_share_gross": 0.30,
            "unrealized": {
                "total_pnl": 5845.01, "cost": 200404.99, "market_value": 206250,
                "rows": [{"code": "002230.SZ", "quantity": 5500,
                          "cost": 200404.99, "market_value": 206250,
                          "pnl": 5845.01, "share_net": 0.0058}],
            },
            "profitable_stocks": 195, "total_stocks": 262,
            "lots": {
                "count": 314, "winners": 177,
                "top": [{"rank": 1, "code": "002843.SZ", "buy_date": "2026-02-10",
                         "sell_date": "2026-03-03", "quantity": 10900,
                         "pnl": 115144.07, "share_gross": 0.0401,
                         "share_net": 0.0513}],
                "cumulative": [{"n": 5, "pct_of_lots": 0.0159, "pnl": 495833,
                                "share_gross": 0.1728, "share_net": 0.2209}],
                "hhi": 0.0145, "effective_sources": 69.0,
            },
        },
        "oos": {
            "split_year": "2023",
            "in_sample": {"start": "2014-01-02", "end": "2023-12-29",
                          "return": 8.145, "cagr": 0.248,
                          "max_drawdown": -0.079, "benchmark_return": 0.478},
            "out_of_sample": {"start": "2024-01-02", "end": "2026-10-09",
                              "return": 0.212, "cagr": 0.066,
                              "max_drawdown": -0.008, "benchmark_return": 0.275},
        },
    }


def test_tr19_1_html_self_contained_with_inline_echarts():
    html = build_html_report(_detail())
    assert html.lstrip().lower().startswith("<!doctype html>")
    # 内联 ECharts 运行时（压缩库体积约 1MB，内联后 HTML 同量级）
    assert len(html) > 500_000
    assert "exports.echarts" in html or "echarts" in html
    # 单文件：无 <script src>/<link href> 外链标签
    assert not re.search(r"<script[^>]+\ssrc=", html, re.I)
    assert not re.search(r"<link[^>]+href=", html, re.I)


def test_tr19_1_no_external_links_outside_whitelist():
    html = build_html_report(_detail())
    urls = set(re.findall(r"https?://[^\s\"'<>)]+", html))
    allowed = set(ALLOWED_EXTERNAL_URLS)
    # 白名单本身是 vendored ECharts 内自带的 6 个 URL
    assert allowed.issuperset({
        "http://www.apache.org/licenses/LICENSE-2.0",
        "http://www.w3.org/2000/svg",
        "https://github.com/ecomfe/zrender/blob/master/LICENSE",
    })
    illegal = [u for u in urls if not any(
        u == a or u.startswith(a) for a in allowed)]
    assert illegal == []


def test_tr19_2_core_numbers_match_detail_payload():
    html = build_html_report(_detail())
    # 与详情接口 evaluations/crisis payload 同值（FR-22，禁止手写猜测）
    assert "35.21%" in html   # 总收益
    assert "12.34%" in html   # 年化
    assert "8.76%" in html    # 最大回撤（取绝对值展示）
    assert "62.53%" in html   # 危机Alpha占比
    assert "较强" in html     # 危机评级
    assert "热点精选" in html


def test_overview_note_documents_annualization_and_sharpe_caliber():
    """指标区须写明年化（日历天 365.25）与夏普（扣减 2% 无风险）口径及差异示例。"""
    html = build_html_report(_detail())
    assert "365.25" in html
    assert "无风险利率" in html
    assert "252" in html
    assert "34.03% 对 34.25%" in html


def test_exit_reason_section_separates_all_gate_events():
    """合计行触发次数只含出货方向；全部闸门事件（含拦截类）另起一行标注。"""
    detail = _detail(exit_reason_stats={
        "version": "exit_reason_v1",
        "total_trigger_events": 6,
        "all_gate_events": 29,
        "total_sell_fills": 2,
        "total_closed_lots": 3,
        "total_avg_return": 0.01,
        "total_avg_holding_days": 4.0,
        "total_realized_pnl": 1234.56,
        "reasons": [
            {"reason": "stop_loss", "trigger_events": 2, "sell_fills": 1,
             "closed_lots": 1, "avg_return": -0.02, "avg_holding_days": 3.0,
             "realized_pnl": -200.0, "share_of_realized_pnl": -0.16},
            {"reason": "trailing_stop", "trigger_events": 4, "sell_fills": 1,
             "closed_lots": 2, "avg_return": 0.03, "avg_holding_days": 5.0,
             "realized_pnl": 1434.56, "share_of_realized_pnl": 1.16},
        ],
    })
    html = build_html_report(detail)
    assert "全部闸门事件 29 条" in html
    assert "含拦截类事件" in html


def test_annual_crisis_alpha_without_down_weeks_shows_no_sample():
    detail = _detail()
    detail["crisis_alpha"]["data"]["annual"] = [{
        "年份": 2026, "下跌周": 0, "危机Alpha": None,
        "策略收益": 0.05, "基准收益": 0.08, "完整": False,
    }]
    html = build_html_report(detail)
    assert "无样本" in html
    _, option = _hr._ca_annual_bar(detail["crisis_alpha"]["data"])
    assert option["series"][0]["data"][0]["value"] is None


def test_deep_dd_events_table_matches_frontend_six_columns():
    """1.6 深度回撤事件表与前端同口径（6 列）：删冗余的「期间最大回撤」「天数」。

    期间最大回撤恒等于基准涨跌（区间按基准回撤切分、终点即谷底），属重复列；
    删展示列不影响数据层 max_dd 字段（crisis_alpha 测试/审计仍在用）。
    """
    detail = _detail()
    detail["crisis_alpha"]["data"]["deep_dd_events"] = [{
        "start": "2025-10-09", "end": "2025-11-21",
        "benchmark_ret": -0.0759, "strategy_ret": 0.0237,
        "excess": 0.0996, "verdict": "逆势对冲",
        "max_dd": -0.0759, "days": 43,
    }]
    html = build_html_report(detail)
    assert "1.6 深度回撤事件独立性" in html
    assert "期间最大回撤" not in html
    assert "43天" not in html
    # 保留的 6 列表头齐全，且事件行数据仍渲染
    for h in ("起点", "终点", "基准涨跌", "策略涨跌", "超额", "判定"):
        assert f"<th>{h}</th>" in html
    assert "逆势对冲" in html
    assert "2025-10-09" in html


def test_report_contains_all_modules_and_gate_states():
    html = build_html_report(_detail())
    # 老记录门禁与稳健性不足原样呈现
    assert "该记录回测时未保存持仓明细，重新回测后可用" in html
    assert "策略与基准共同交易日不足30天（12），稳健性无法分析" in html
    # 四态表行
    assert "趋势上涨" in html


def test_uncomputed_modules_show_specific_reason():
    """分析块缺失时写清「缺什么数据/需要多少样本」，不再笼统「本次回测未计算」。"""
    detail = _detail(crisis_alpha=None, market_regime=None, robustness=None,
                     persistence=None)
    html = build_html_report(detail)
    assert "本次回测未计算市场状态分析" not in html
    assert "本次回测未计算稳健性检验" not in html
    assert "本次回测未计算持续性检验" not in html
    # 三块都给出数据门槛与补救入口
    assert "本模块需要组合日快照 + 基准/宽基指数日线" in html
    assert "≥210 个共同交易日" in html
    assert "组合日快照（≥2 条）+ 成交明细" in html
    assert "完整自然年且样本 ≥200 交易日" in html
    assert "可在回测详情页点「重新计算」" in html


def test_uncomputed_modules_report_failed_and_running_states():
    """计算失败写明原因；计算中说明会自动补齐，不误导为「未计算」。"""
    detail = _detail(
        market_regime={"status": "failed", "error": "基准指数无数据（TQ 取数失败）"},
        robustness={"status": "running", "error": None},
        persistence={"status": "insufficient",
                     "error": "有效满年不足 2 年，仅展示分年度数据"},
    )
    html = build_html_report(detail)
    assert "计算失败：基准指数无数据（TQ 取数失败）" in html
    assert "正在计算（回测完成即自动计算" in html
    assert "样本不足，未给出结论：有效满年不足 2 年" in html


def test_trades_section_has_signal_source_column():
    """交易明细补「信号来源」列：公式信号写明类型+公式名，风控写明规则，
    取不到信号名的写「未知」并在表下说明原因。"""
    detail = _detail()
    detail["trades"] = [
        {"bar_time": "2024-01-02T09:30:00", "strategy_id": 1, "strategy_name": "s1",
         "signal_name": "动量1号", "signal_type": "OPEN",
         "stock_code": "000001.SZ", "trade_type": "BUY", "price": 10.0,
         "quantity": 1000, "amount": 10000.0, "commission": 5.0, "stamp_duty": 0.0,
         "transfer_fee": 1.00},
        {"bar_time": "2024-01-05T09:30:00", "strategy_id": 1, "strategy_name": "s1",
         "signal_name": "trailing_stop", "signal_type": "TRAILING_STOP",
         "stock_code": "000001.SZ", "trade_type": "SELL", "price": 11.0,
         "quantity": 1000, "amount": 11000.0, "commission": 5.0, "stamp_duty": 5.5,
         "transfer_fee": 1.10},
        {"bar_time": "2024-01-06T09:30:00", "strategy_id": 1, "strategy_name": "s1",
         "stock_code": "000002.SZ", "trade_type": "BUY", "price": 8.0,
         "quantity": 500, "amount": 4000.0, "commission": 5.0, "stamp_duty": 0.0,
         "transfer_fee": 0.40},
    ]
    html = build_html_report(detail)
    assert "信号来源" in html
    assert "开仓 · 动量1号" in html
    assert "风控 · 移动止损" in html
    assert "未知" in html
    assert "其中 1 笔未记录信号名" in html


def test_robustness_ok_renders_tables_and_chart():
    detail = _detail()
    detail["market_regime"]["data"]["robustness"] = {
        "status": "ok", "n_days": 600,
        "start_date": "2024-01-02", "end_date": "2026-06-30",
        "half_year_matrix": [
            {"period": "2024H1", "start_date": "2024-01-02",
             "end_date": "2024-06-28", "strategy_return": 0.08,
             "benchmark_return": 0.05, "excess_return": 0.03,
             "max_drawdown": 0.04, "sharpe": 1.2}],
        "rolling": {"weekly_points": 130, "windows": [
            {"window": 26, "n_samples": 80,
             "returns": {"median": 0.06, "min": -0.08, "max": 0.15,
                         "negative_ratio": 0.2},
             "sharpe": {"median": 0.8, "min": -0.5, "max": 1.6,
                        "negative_ratio": 0.25},
             "histogram": [{"label": "0%~5%", "count": 30}]},
        ]},
        "longest_loss_window": {"start_date": "2024-09-10",
                                "trough_date": "2024-10-18",
                                "end_date": "2024-12-05", "days": 86,
                                "drawdown": 0.09},
        "benchmark_sensitivity": [
            {"code": "000300.SH", "name": "沪深300", "is_primary": True,
             "available": True, "n_days": 600, "strategy_total_return": 0.25,
             "benchmark_total_return": 0.12, "beta": 0.72,
             "jensen_alpha": 0.06, "excess_annual_return": 0.05,
             "tracking_error": 0.08, "information_ratio": 0.62,
             "up_capture_ratio": 0.8, "down_capture_ratio": 0.5,
             "excess_max_drawdown": 0.07}],
    }
    html = build_html_report(detail)
    assert "2024H1" in html
    assert "86 天" in html
    assert "基准替换敏感性" in html
    # 图表 JSON 中含稳健性直方图容器 id
    assert "chart-rb" in html


def test_robustness_check_section_renders():
    """离线报告含「稳健性检验」：年度/3年滚动/集中度/样本内外表。"""
    detail = _detail()
    detail["robustness"] = {
        "status": "completed", "computed_at": "2026-10-12T10:00:00",
        "data": _robustness_payload(),
    }
    html = build_html_report(detail)
    for token in ["稳健性检验", "年度收益与年内最大回撤", "3年滚动窗口",
                  "盈利贡献分布（已实现 / 未实现 / 单笔）", "样本内 / 样本外对比",
                  "000408.SZ", "断点年份", "13/13", "2014 → 2016",
                  "2024-01-02 → 2026-10-09"]:
        assert token in html, f"报告缺少 {token!r}"


def test_robustness_concentration_new_blocks_render():
    """3.3 节新版：未实现单列 + 单笔贡献分布（累计表 + Top 明细 + HHI）。"""
    detail = _detail()
    detail["robustness"] = {"status": "completed", "data": _robustness_payload()}
    html = build_html_report(detail)
    for token in ["已实现净利 1,000,000.00", "毛利 1,400,000.00",
                  "前20只占毛利 30.00%", "占净利 42.00%",
                  "期末未平仓（未实现盈亏单列，不计入已实现净利）",
                  "FIFO 平仓批次 314 笔", "HHI 0.0145", "69.0 笔",
                  "前 5 笔", "2026-02-10 → 2026-03-03"]:
        assert token in html, f"报告缺少 {token!r}"
    # 002230.SZ 必须出现在未实现表里（旧口径会把它当负贡献进个股 Top 表）
    assert "002230.SZ" in html


def test_persistence_check_section_renders():
    """离线报告含「持续性检验」：判定横幅 + 分年度指标/超额矩阵 + 滚动年化。"""
    detail = _detail()
    detail["persistence"] = {
        "status": "completed", "computed_at": "2026-10-21T10:00:00",
        "data": {
            "years": [
                {"year": 2024, "is_partial": False, "nav_return": 0.6, "max_drawdown": 0.08,
                 "sharpe": 2.5, "calmar": 7.0, "win_rate": 0.6, "profit_factor": 1.9,
                 "turnover": 22.5, "cost_ratio": 0.001,
                 "excess": {"000300.SH": 0.30}, "bench_returns": {"000300.SH": 0.30}},
                {"year": 2025, "is_partial": False, "nav_return": 0.3, "max_drawdown": 0.2,
                 "sharpe": 1.0, "calmar": 1.5, "win_rate": 0.45, "profit_factor": 1.2,
                 "turnover": 34.7, "cost_ratio": 0.002,
                 "excess": {"000300.SH": 0.05}, "bench_returns": {"000300.SH": 0.25}},
            ],
            "rolling": {"dates": ["2024-06-01", "2025-06-01"],
                        "strat_6m": [0.12, 0.08], "strat_12m": [0.10, 0.06],
                        "bench_12m": [0.06, 0.05]},
            "benchmarks": [{"code": "000300.SH", "name": "沪深300", "is_main": True, "available": True}],
            "verdict": {
                "level": "alpha_decay", "reasons": ["超额收敛", "风险恶化", "结构退化"],
                "summary": "疑似阿尔法衰减", "caveat": "结论供参考，非自动判定",
                "signals": [
                    {"key": "excess", "label": "超额 vs 沪深300",
                     "detail": "2024 +30.00% → 2025 +5.00%", "status": "bad", "word": "收敛"},
                    {"key": "risk", "label": "风险指标",
                     "detail": "夏普 2.50→1.00 · 卡玛 7.00→1.50 · 回撤 8.0%→20.0%",
                     "status": "bad", "word": "恶化"},
                    {"key": "struct", "label": "交易结构",
                     "detail": "胜率 60.0%→45.0% · 盈亏比 1.90→1.20 · 换手 22.50→34.70×",
                     "status": "bad", "word": "退化"},
                ],
                "window_years": [2024, 2025],
            },
        },
    }
    html = build_html_report(detail)
    for token in ["持续性检验", "疑似阿尔法衰减", "分年度指标矩阵", "分年度超额收益",
                  "滚动年化收益", "结论供参考，非自动判定", "沪深300", "34.7", "chart-p-rolling",
                  "判定信号", "判定窗口", "夏普 2.50→1.00", "收敛", "退化"]:
        assert token in html, f"报告缺少 {token!r}"


def test_new_sections_returns_buckets_decisions_trades_strategy_eval():
    """收益分布/风控统计/交易明细/策略评估四区块在新版离线报告完整渲染。"""
    detail = _detail()
    detail["returns_buckets"] = {
        "monthly_matrix": {
            "years": [2024, 2025], "months": ["1月", "2月"],
            "matrix": [[1.5, -0.8], [2.0, 0.6]],
            "text": [["+1.50%", "-0.80%"], ["+2.00%", "+0.60%"]],
        },
        "yearly": [
            # 日/月收益样本均 ≥5（样本 <5 无法构成箱体，整年剔除——与前端同口径）
            {"year": 2024, "daily_returns": [0.01, -0.02, 0.03, 0.005, -0.01, 0.02],
             "monthly_returns": [0.05, -0.03, 0.02, 0.01, -0.01], "annual_return": 0.25},
            {"year": 2025, "daily_returns": [0.02, 0.01, -0.01, 0.03, -0.02],
             "monthly_returns": [0.03, 0.04, -0.02, 0.01, 0.005], "annual_return": 0.08},
        ],
    }
    detail["decision_summary"] = [{
        "gate": "stop_loss", "layer": "strategy_risk", "action": "trigger",
        "param_name": "stop_loss_ratio", "param_value": 0.05,
        "count": 3, "stock_count": 2,
        "first_bar_time": "2024-01-02T09:30:00", "last_bar_time": "2024-01-05T09:30:00",
    }]
    detail["decisions"] = [{
        "gate": "stop_loss", "param_name": "stop_loss_ratio",
        "bar_time": "2024-01-02T09:30:00", "strategy_id": 1,
        "stock_code": "000001.SZ", "param_value": 0.05, "actual_value": 0.062,
        "message": "止损：成本 10.000 现价 9.380 亏 6.20%",
    }]
    detail["trades"] = [
        {"bar_time": "2024-01-02T09:30:00", "strategy_id": 1, "strategy_name": "s1",
         "stock_code": "000001.SZ", "trade_type": "BUY", "price": 10.0,
         "quantity": 1000, "amount": 10000.0, "commission": 5.0, "stamp_duty": 0.0,
         "transfer_fee": 1.00},
        {"bar_time": "2024-01-05T09:30:00", "strategy_id": 1, "strategy_name": "s1",
         "stock_code": "000001.SZ", "trade_type": "SELL", "price": 11.0,
         "quantity": 1000, "amount": 11000.0, "commission": 5.0, "stamp_duty": 5.5,
         "transfer_fee": 1.10},
    ]
    detail["strategy_evaluations"] = [{
        "strategy_id": 1, "strategy_name": "s1",
        "total_return": 0.3, "annual_return": 0.12, "max_drawdown": -0.06,
        "sharpe_ratio": 1.1,
    }]
    html = build_html_report(detail)
    for token in ["收益分布", "月度收益热力图", "年度日收益箱线图", "各年年收益柱状图",
                  "风控与拦截统计", "止损", "交易明细", "000001.SZ",
                  "策略绩效评估", "组合整体指标", "策略 #1：s1", "买入", "过户费"]:
        assert token in html, f"报告缺少 {token!r}"
    # 第九章逐笔渲染过户费数值（买卖双边）
    trades_sec = html.split("九、交易明细", 1)[1].split("</section>", 1)[0]
    assert "1.00" in trades_sec and "1.10" in trades_sec
    assert "chart-return-heat" in html
    assert "chart-box-daily" in html
    assert "chart-return-annual" in html


def test_market_regime_window_disclosure():
    """五/六/七/七-B 披露实际统计窗口；短于回测区间时写明被指数历史截断。

    背景：_exposure_block 对全体指数求交集，科创50(000688.SH) 仅 2019-12-31 起，
    会把窗口整体截断（如 651 周回测只剩 343 周）而不告知用户。
    """
    detail = _detail()
    data = detail["market_regime"]["data"]
    data["meta"]["n_weeks_labeled"] = 651
    data["style"]["weeks"] = [{"date": "2020-01-10"}, {"date": "2020-01-17"}]
    data["dispersion"]["series"] = [
        {"date": "2020-01-10", "dispersion": 0.02},
        {"date": "2020-01-17", "dispersion": 0.03},
    ]
    data["exposure"].update({
        "available_codes": ["000300.SH"], "available_names": ["沪深300"],
        "dates": ["2020-01-10", "2020-01-17"],
        "corr": {"000300.SH": [0.4, 0.5]}, "beta": {"000300.SH": [0.3, 0.35]},
    })
    # 七-B 覆盖全区间（651 周）→ 不应被标为截断
    full_dates = ["2014-01-10"] + [f"2014-01-{17 + i}" for i in range(649)] + ["2026-09-18"]
    assert len(full_dates) == 651
    data["quadrant_exposure"] = {
        "available_codes": ["399372.SZ"], "available_names": ["大盘成长"],
        "skipped": [], "dates": full_dates,
        "corr": {"399372.SZ": [0.4] * 651}, "beta": {"399372.SZ": [0.3] * 651},
        "window": 52,
    }
    html = build_html_report(detail)
    assert "实际统计窗口 2020-01-10 ~ 2020-01-17（2 周）" in html
    assert "短于回测区间 651 周" in html
    # 七-B 全区间窗口只报窗口，不报截断
    assert "实际统计窗口 2014-01-10 ~ 2026-09-18（651 周）" in html
    assert "实际统计窗口 2014-01-10 ~ 2026-09-18（651 周）；短于" not in html


def test_appendix_raw_json_removed():
    """附录原始 JSON 已移除（1.8M 字符噪声不再出现在报告中）。"""
    html = build_html_report(_detail())
    assert "附录 · 原始数据 JSON" not in html
    assert 'class="json-dump"' not in html


def _rb():
    return {
        "monthly_matrix": {
            "years": [2024, 2025], "months": ["1月", "2月"],
            "matrix": [[1.5, -0.8], [2.0, 0.6]],
            "text": [["+1.50%", "-0.80%"], ["+2.00%", "+0.60%"]],
        },
        "yearly": [
            {"year": 2024, "daily_returns": [0.01, -0.02, 0.03, 0.005, -0.01, 0.02],
             "monthly_returns": [0.05, -0.03, 0.02, 0.01, -0.01], "annual_return": 0.25},
            {"year": 2025, "daily_returns": [0.02, 0.01, -0.01, 0.03, -0.02],
             "monthly_returns": [0.03, 0.04, -0.02, 0.01, 0.005], "annual_return": 0.08},
        ],
    }


def test_heatmap_labels_show_values_on_blocks():
    """月度收益热力图条块上常驻显示数值（带 % 符号）。

    ECharts 数值模板在本报告内联运行时下不解析，故每个数据项自带字面量 formatter；
    同时深浅底色对应白/深灰字，保证可读。
    """
    out = _hr._monthly_heat_chart(_rb())
    assert out is not None
    _, opt = out
    series = opt["series"][0]
    assert series["label"]["show"] is True
    items = series["data"]
    assert items
    for it in items:
        assert "%" in it["label"]["formatter"]
        assert it["label"]["color"] in ("#ffffff", "#111827")
        # value 必须保持 [x, y, 数值] 三维：多加一维文本会让 visualMap 取错维度而不着色
        assert len(it["value"]) == 3
    # visualMap 显式取数值维 index=2，tooltip 由 boot 脚本替换成读取 value[2] 的函数
    assert opt["visualMap"]["dimension"] == 2
    assert opt["tooltip"]["formatter"] == "__TT_HEAT__"


def test_box_chart_has_zero_axis_and_mean_markers():
    """箱线图含零轴虚线、金色菱形均值点、中位数富 tooltip。"""
    out = _hr._box_chart(_rb(), "daily_returns", "日")
    assert out is not None
    _, opt = out
    series_types = [s["type"] for s in opt["series"]]
    assert "boxplot" in series_types
    assert "scatter" in series_types  # 均值菱形
    markline = next(s for s in opt["series"] if s.get("markLine"))
    assert markline["markLine"]["data"][0] == {"yAxis": 0}
    assert opt["tooltip"]["formatter"] == "__TT_BOX_DAILY__"  # 中位数由函数取 value[2]


def test_box_chart_month_uses_month_tooltip_placeholder():
    """月收益箱线图 tooltip 用「月」标签占位符，不再残留 {c1}~{c5}。"""
    out = _hr._box_chart(_rb(), "monthly_returns", "月")
    assert out is not None
    _, opt = out
    assert opt["tooltip"]["formatter"] == "__TT_BOX_MONTH__"


def test_exported_html_replaces_tooltip_placeholders_and_wraps_long_table_text():
    """导出 HTML：tooltip 占位符在 boot 脚本里换成函数；长表格文本可换行。"""
    html = build_html_report(_detail())
    assert "function __ttHeat" in html
    assert "function __ttBox" in html
    assert "v === '__TT_HEAT__'" in html
    assert "__ttBox('日')" in html
    assert "__ttBox('月')" in html
    cfg = re.search(r"var __CHARTS__ = (.*?);\n// 日期轴", html, re.S)
    assert cfg is not None
    for bad in ("{@[2]}", "{c5}", "{c3}"):
        assert bad not in cfg.group(1)
    # 屏幕样式与打印样式一致：长说明列不再 nowrap 溢出容器
    assert "white-space:normal;overflow-wrap:break-word" in _hr._CSS


def test_box_stats_table_renders_per_year():
    """箱线图下方常驻统计表：每年一行，含均值/中位/Q1/Q3/极值/正值占比。"""
    table = _hr._box_stats_table(_rb(), "daily_returns")
    assert table
    assert "样本数" in table
    assert "正值占比" in table


def test_signal_preflight_warnings_render_at_top():
    """record.warnings 非空 → 报告顶部渲染信号预检警告条及每条警告（转义）。"""
    detail = _detail()
    detail["record"]["warnings"] = [
        '策略「s1」(1d) 的开仓信号「买」（触发值=2）在回测区间内从未触发。',
        '<img src=x onerror=alert(1)>',
    ]
    html = build_html_report(detail)

    assert 'class="spb"' in html
    assert "回测告警 2 项" in html
    assert "从未触发" in html
    # 警告文案中的 HTML 必须转义
    assert "<img src=x" not in html
    assert "&lt;img src=x" in html
    # 警告条必须在首个 KPI 网格之前（置顶）
    assert html.index('class="spb"') < html.index('class="kpi-grid"')


def test_no_signal_preflight_banner_when_warnings_empty():
    """record.warnings 为空/缺省 → 不渲染警告条。"""
    assert 'class="spb"' not in build_html_report(_detail())


def test_echarts_source_falls_back_to_exe_dir(monkeypatch, tmp_path):
    """打包环境（__file__ 推算路径缺失 + 无 node_modules）回退到 exe 同级 echarts.min.js。

    回归：打包后 /export/html 曾 500——报告需内联 ECharts 运行时，却只从
    __file__.parents 推算 web/node_modules（包内不存在）。"""
    from core.services import html_report as hr

    fake_exe = tmp_path / "tq-iquant.exe"
    fake_exe.write_bytes(b"")
    (tmp_path / "echarts.min.js").write_text(
        "window.echarts = { version: '5' };", encoding="utf-8")
    monkeypatch.setattr(hr, "_ECHARTS_PATH",
                        tmp_path / "not-exist" / "echarts.min.js")
    monkeypatch.setattr(sys, "argv", [str(fake_exe)])
    hr._echarts_source.cache_clear()
    try:
        # 回退命中 exe 同级清单文件
        assert "window.echarts" in hr._echarts_source()
    finally:
        hr._echarts_source.cache_clear()


def test_echarts_source_all_candidates_missing_raises_clear(monkeypatch, tmp_path):
    """所有候选都缺失 → 抛出带候选清单的 FileNotFoundError，便于定位。"""
    from core.services import html_report as hr

    monkeypatch.setattr(hr, "_ECHARTS_PATH",
                        tmp_path / "none" / "echarts.min.js")
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "x.exe")])
    hr._echarts_source.cache_clear()
    try:
        with pytest.raises(FileNotFoundError) as ei:
            _hr._echarts_source()
        assert "echarts.min.js" in str(ei.value)
        assert "已尝试" in str(ei.value)
    finally:
        hr._echarts_source.cache_clear()


def test_boxplot_data_requires_min_5_samples():
    """样本 <5 无法构成箱体（与前端 boxplotData 同口径），返回 None。"""
    assert _hr._boxplot_data([]) is None
    assert _hr._boxplot_data([0.1, -0.2, 0.3, 0.05]) is None
    five = _hr._boxplot_data([0.1, -0.2, 0.3, 0.05, 0.0])
    assert five is not None and len(five) == 5


def test_box_chart_drops_sparse_year_without_axis_misalignment():
    """<5 样本年份整年剔除，且年份轴与箱体一一对齐（不错位）。

    回归：旧实现先对全量年份生成 categories、再过滤 box_data 空值，
    中间年份缺箱体时后续箱体整体左移，与年份标签错位。
    """
    yearly = [
        {"year": 2022, "daily_returns": [0.001 * i for i in range(10)]},
        # 3 个样本（夹在中间）→ 整年剔除
        {"year": 2023, "daily_returns": [0.001, -0.002, 0.003]},
        {"year": 2024, "daily_returns": [-0.001 * i for i in range(8)]},
    ]
    out = _hr._box_chart({"yearly": yearly}, "daily_returns", "日")
    assert out is not None
    _, option = out
    cats = option["xAxis"]["data"]
    boxes = option["series"][0]["data"]
    assert cats == ["2022", "2024"]
    assert len(boxes) == len(cats) == 2


def test_cost_capacity_section_renders_numbers():
    """K5：成本与单笔仓位章节随详情 cost_capacity 块渲染（历史记录同样可用）。"""
    detail = _detail()
    detail["trades"] = []
    detail["cost_capacity"] = {
        "explicit": {
            "total_cost": 1234.5, "commission": 1000.0, "stamp_duty": 200.0,
            "transfer_fee": 34.5, "turnover": 2_000_000.0, "cost_bps": 6.17,
            "avg_equity": 1_000_000.0, "cost_to_avg_equity": 0.001234,
            "net_profit": 50_000.0, "gross_profit": 51_234.5,
            "cost_drag_ratio": 0.0241,
        },
        "slippage": {
            "configured_bps": 10.0, "realized_deviation_bps": 12.5,
            "excess_bps": 2.5, "excess_cost_amount": 500.0,
            "matched_trades": 40, "trades_count": 50, "matched_amount": 2_000_000.0,
        },
        "capacity": {
            "trades_count": 50, "max_trade_amount": 120_000.0,
            "max_trade_pct_equity": 0.12, "avg_trade_pct_equity": 0.02,
            "large_trade_threshold_pct": 0.02, "large_trade_count": 12,
            "large_trade_amount_ratio": 0.45, "pressure_level": "高",
        },
    }
    html = build_html_report(detail)
    assert "成本与单笔仓位" in html
    assert "1,234.50" in html
    assert "12.50 bps" in html
    assert "12 / 50" not in html  # 匹配笔数是 40/50
    assert "40 / 50" in html
    assert "相对收盘偏离" in html
    # 口径同步：日均总资产命名、滑点成交额加权
    assert "日均总资产（平均权益）" in html
    assert "日均净值" not in html
    assert "成交额加权" in html
    # 误导性口径已移除：不再展示「固定滑点无法解释」与其折算金额
    assert "固定滑点无法解释" not in html
    assert "500.00" not in html
    assert "单笔仓位集中度等级" in html


def test_cost_capacity_section_shows_initial_capital_and_withdraw():
    """成本拖累新基数：报告 2.1 展示初始本金与累计出金（回加净收益）。"""
    detail = _detail()
    detail["trades"] = []
    detail["cost_capacity"] = {
        "explicit": {
            "total_cost": 100.0, "avg_equity": 500_000.0,
            "cost_to_avg_equity": 0.0002, "initial_capital": 500_000.0,
            "total_withdraw": 20_000.0, "net_profit": 5_000.0,
            "gross_profit": 5_100.0, "cost_drag_ratio": 0.0196,
        },
        "slippage": {"comparable_to_configured": False},
        "capacity": {"large_trade_threshold_pct": 0.02, "pressure_level": "低"},
    }
    html = build_html_report(detail)
    assert "初始本金" in html
    assert "累计出金（回加净收益）" in html
    assert "20,000.00" in html
    assert "净收益 = 期末总资产 − 初始本金 + 累计出金" in html


def test_execution_audit_labels_equal_weight_slippage():
    """成交审计滑点表头标注逐笔等权，与成本栏的成交额加权区分。"""
    detail = _detail()
    detail["cost_capacity"] = {
        "explicit": {"total_cost": 100.0},
        "slippage": {"comparable_to_configured": True,
                     "realized_slippage_bps": 12.0},
        "capacity": {},
    }
    detail["execution_audit"] = {
        "fills": 10, "slippage_samples": 2, "slippage_avg_bps": 55.0,
        "slippage_median_bps": 55.0, "slippage_p95_bps": 55.0,
    }
    html = build_html_report(detail)
    assert "平均滑点（逐笔等权）" in html
    assert "逐笔等权" in html
    # 同页成本栏仍为成交额加权，两个口径不混用
    assert "成交额加权" in html


def test_cost_capacity_section_renders_realized_slippage_form():
    """有 ref_price：报告第二节切「实现滑点」并展示与配置差值 / 覆盖率。"""
    detail = _detail()
    detail["trades"] = []
    detail["cost_capacity"] = {
        "explicit": {
            "total_cost": 1234.5, "commission": 1000.0, "stamp_duty": 200.0,
            "transfer_fee": 34.5, "turnover": 2_000_000.0, "cost_bps": 6.17,
            "avg_equity": 1_000_000.0, "cost_to_avg_equity": 0.001234,
            "net_profit": 50_000.0, "gross_profit": 51_234.5,
            "cost_drag_ratio": 0.0241,
        },
        "slippage": {
            "source": "ref_price", "comparable_to_configured": True,
            "configured_bps": 10.0,
            "realized_slippage_bps": 12.5, "realized_deviation_bps": 12.5,
            "excess_bps": 2.5, "matched_trades": 40, "trades_count": 50,
            "ref_price_missing": 10, "coverage_ratio": 0.8,
            "matched_amount": 2_000_000.0,
        },
        "capacity": {
            "trades_count": 50, "max_trade_amount": 120_000.0,
            "max_trade_pct_equity": 0.12, "avg_trade_pct_equity": 0.02,
            "large_trade_threshold_pct": 0.02, "large_trade_count": 12,
            "large_trade_amount_ratio": 0.45, "pressure_level": "高",
        },
    }
    html = build_html_report(detail)
    assert "实现滑点" in html
    assert "2.2 实现滑点" in html
    assert "2.2 相对收盘偏离" not in html
    # KPI 与明细表都使用 realzied_slippage_bps
    assert "12.50 bps" in html
    assert "与配置滑点差值" in html
    assert "2.50 bps" in html
    assert "40 / 50" in html
    assert "其余 10 笔无参考价未计入" in html
    assert "历史记录无参考价" not in html


def test_cost_capacity_section_marks_legacy_as_incomparable():
    """无 ref_price：保持「相对收盘偏离」，并明示不可与配置滑点比较。"""
    detail = _detail()
    detail["trades"] = []
    detail["cost_capacity"] = {
        "explicit": {"total_cost": 0.0},
        "slippage": {
            "source": "implied_close", "comparable_to_configured": False,
            "configured_bps": 10.0, "realized_slippage_bps": None,
            "realized_deviation_bps": -26.12, "matched_trades": 8,
            "trades_count": 8, "ref_price_missing": 0,
        },
        "capacity": {"large_trade_threshold_pct": 0.02, "pressure_level": "低"},
    }
    html = build_html_report(detail)
    assert "2.2 相对收盘偏离" in html
    assert "2.2 实现滑点" not in html
    assert "-26.12 bps" in html
    assert "历史记录无参考价，不可与配置滑点比较" in html


def test_cost_capacity_section_empty_when_absent():
    """K5：无 cost_capacity（无成交/快照）时给出空态而不是报错。"""
    detail = _detail()
    assert "cost_capacity" not in detail
    html = build_html_report(detail)
    assert "无法计算成本与单笔仓位" in html


def test_decision_drilldown_lists_realized_trade_for_exit_gates():
    """P1-7：止损/止盈/移动止损下钻同时给出实际成交与本笔已实现盈亏。

    「触发值」只是判据原值（移动止损=相对峰值的回撤比例），收益必须与
    实际出货成交配对后单列，避免把 11.95% 误读成收益。
    """
    detail = _detail()
    detail["decision_summary"] = [{
        "gate": "trailing_stop", "layer": "strategy_risk", "action": "trigger",
        "param_name": "trailing_stop_ratio", "param_value": 0.03,
        "count": 1, "stock_count": 1,
        "first_bar_time": "2026-11-25T15:00:00",
        "last_bar_time": "2026-11-25T15:00:00",
    }]
    detail["decisions"] = [{
        "gate": "trailing_stop", "param_name": "trailing_stop_ratio",
        "bar_time": "2026-11-25T15:00:00", "strategy_id": 1,
        "stock_code": "300324.SZ", "param_value": 0.03, "actual_value": 0.1195,
        "message": "移动止损：整仓成本 4.350 最高 4.770 现价 4.200 回撤 11.95%",
    }]
    detail["trades"] = [
        {"bar_time": "2026-11-24T09:30:00", "strategy_id": 1,
         "stock_code": "300324.SZ", "trade_type": "BUY", "price": 4.349,
         "quantity": 57400, "amount": 249618.27, "commission": 62.40,
         "stamp_duty": 0.0, "transfer_fee": 2.50},
        {"bar_time": "2026-11-26T09:30:00", "strategy_id": 1,
         "stock_code": "300324.SZ", "trade_type": "SELL", "price": 4.271,
         "quantity": 57400, "amount": 245177.98, "commission": 61.29,
         "stamp_duty": 122.59, "transfer_fee": 2.45},
    ]
    html = build_html_report(detail)
    for token in ["触发值", "成交时间", "成交价", "净盈亏", "收益率", "不是交易收益"]:
        assert token in html, f"报告缺少 {token!r}"
    # 触发值仍是回撤比例本身，不冒充收益
    assert "0.1195" in html
    # 本笔净盈亏：买卖两端费用按股分摊（与 4.3 已实现净利同口径）
    buy_fee_ps = (62.40 + 2.50) / 57400
    sell_fee_ps = (61.29 + 122.59 + 2.45) / 57400
    pnl = (4.271 - 4.349 - buy_fee_ps - sell_fee_ps) * 57400
    assert f"{pnl:+,.2f}".replace("-", "−") in html
    assert "2026-11-26T09:30" in html
    assert "4.271" in html


def test_decision_drilldown_non_exit_gate_has_no_trade_columns():
    """拦截类闸门（资金不足等）没有出货成交，成交列显示「—」且不误配。"""
    detail = _detail()
    detail["decision_summary"] = [{
        "gate": "insufficient_funds", "layer": "execution", "action": "reject",
        "param_name": None, "param_value": None, "count": 1, "stock_count": 1,
        "first_bar_time": "2026-11-25T15:00:00",
        "last_bar_time": "2026-11-25T15:00:00",
    }]
    detail["decisions"] = [{
        "gate": "insufficient_funds", "param_name": None,
        "bar_time": "2026-11-25T15:00:00", "strategy_id": 1,
        "stock_code": "300324.SZ", "param_value": None, "actual_value": None,
        "message": "资金不足拒单",
    }]
    detail["trades"] = [
        {"bar_time": "2026-11-26T09:30:00", "strategy_id": 1,
         "stock_code": "300324.SZ", "trade_type": "SELL", "price": 4.271,
         "quantity": 100, "amount": 427.1, "commission": 5.0,
         "stamp_duty": 0.21, "transfer_fee": 0.0},
    ]
    html = build_html_report(detail)
    section = html.split("逐笔下钻明细", 1)[1].split("</details>")[0]
    assert "成交时间" in section
    assert "4.271" not in section


def test_capital_caliber_report_uses_frozen_detail_values():
    """P1：双口径指标、年度对照、利用率和持仓图均直接取详情数据。"""
    detail = _detail()
    detail["capital_caliber"] = {
        "max_holdings": 20, "per_order_cap": 600000.0, "capacity": 12000000.0,
        "seg_start": "2024-01-03",
        "capacity_note": "有效名额 20 × 单仓 60.00 万 = 1200.00 万",
        "nav": {"total_return": 1.2, "annual_return": 0.31,
                "max_drawdown": 0.04, "sharpe_ratio": 1.5, "calmar_ratio": 2.0,
                "absolute_pnl": 200000.0, "annual_absolute_pnl": 50000.0},
        "nav_full": {"total_return": 26.1, "annual_return": 0.4922,
                     "max_drawdown": 0.0632, "sharpe_ratio": 4.34,
                     "calmar_ratio": 7.0, "absolute_pnl": 900000.0,
                     "annual_absolute_pnl": 70000.0},
        "capacity_metrics": {"total_return": 2.1, "annual_return": 0.5963,
                             "max_drawdown": 0.0928, "sharpe_ratio": 1.4,
                             "calmar_ratio": 3.0, "absolute_pnl": 200000.0,
                             "annual_absolute_pnl": 50000.0},
        "series": [
            {"date": "2024-01-02", "nav": 10000000.0, "capacity_nav": 10000000.0,
             "capacity_return": 0.05,
             "capacity_utilization": 0.5, "holdings": 10},
            {"date": "2024-01-03", "nav": 12000000.0, "capacity_nav": 12000000.0,
             "capacity_return": 0.08,
             "capacity_utilization": 0.4, "holdings": 12},
        ],
        "yearly": [{"year": 2024, "trading_days": 2, "nav_return": 0.2,
                    "capacity_return": 0.2, "nav_max_drawdown": 0.01,
                    "capacity_max_drawdown": 0.02, "capacity_pnl": 2000000.0,
                    "avg_capacity_utilization": 0.45, "avg_holdings": 11.0,
                    "capacity_partial": False}],
    }
    html = build_html_report(detail)
    for token in ["资金效率双口径", "12,000,000.00", "+59.63%", "9.28%",
                  "分年度双口径", "45.00%", "11.0 / 20",
                  "chart-capital-caliber", "固定容量口径累计收益",
                  # 三列口径：全期 / 同区间 / 固定容量；全期值来自 nav_full
                  "净值口径（全期）", "净值口径（同区间）", "+2610.00%",
                  "有效名额 20 × 单仓 60.00 万"]:
        assert token in html, f"报告缺少 {token!r}"


def test_report_header_shows_open_rank_caliber():
    """P0 名额口径标记与详情页报告头同源：新版标版本，旧记录标不可比。"""
    detail = _detail()
    detail["open_rank_version"] = "open_rank_v1"
    detail["open_rank_mode"] = "random"
    detail["open_rank_stale"] = False
    detail["liquidity_caliber"] = "prev5d_avg"
    detail["slippage_caliber"] = "same_day_bar"
    detail["capacity_model_version"] = "v2"
    html = build_html_report(detail)
    assert "名额口径：随机（固定种子）" in html
    assert "open_rank_v1" in html
    assert "流动性 prev5d_avg" in html
    assert "滑点 same_day_bar" in html
    assert "容量模型 v2" in html

    # 新增 signal_strength 档须显示中文，不能漏出英文原值
    detail["open_rank_version"] = "open_rank_v1"
    detail["open_rank_mode"] = "signal_strength"
    detail["open_rank_stale"] = False
    html = build_html_report(detail)
    assert "名额口径：信号强度排序" in html
    assert "signal_strength（" not in html


def test_report_appendix_shows_risk_eval_periods():
    """参数附录要能读到风控评估周期：NULL=跟随周期，旧快照缺键=口径未记录。"""
    detail = _detail()
    detail["params_snapshot"] = {"strategies": [
        {"id": 7, "name": "跟随跨度", "formula_id": 3, "period": "1d",
         "risk_eval_periods": None},
        {"id": 8, "name": "指定跨度", "formula_id": 3, "period": "1d",
         "risk_eval_periods": "1m,5m"},
        {"id": 9, "name": "旧快照", "formula_id": 3, "period": "1d"},
    ]}
    html = build_html_report(detail)
    assert "风控评估周期" in html
    assert "跟随周期" in html
    assert "1m,5m" in html


def test_report_appendix_shows_exit_mode():
    """导出报告的全局参数表与详情页报告头同源展示退出模式。"""
    detail = _detail()
    detail["params_snapshot"] = {"exit_mode": "signal", "time_stop_bars": 5}
    html = build_html_report(detail)
    assert "退出模式" in html
    assert "signal：关全部风控，固定持有 5 个交易日" in html

    detail["params_snapshot"] = {"benchmark_index": "000905.SH"}
    html = build_html_report(detail)
    assert "live：完整风控" in html

    detail["open_rank_version"] = None
    detail["open_rank_stale"] = True
    html = build_html_report(detail)
    assert "口径未记录" in html
    assert "旧记录不可比" in html


def test_signal_and_execution_audit_report_include_p2_p3():
    """P2/P3：漏斗、反事实、延期/缩量/跳空与旧记录滑点警示同源输出。"""
    detail = _detail()
    detail["signal_funnel"] = {
        "candidates": 18, "allocated": 10, "slot_rejected": 8, "open_fills": 9,
        "allocation_rate": 10 / 18, "fill_rate": 0.9,
        "blocked_by_gate": [{"gate": "max_positions_full", "count": 8}],
        "counterfactuals": {
            "rejected_samples": 8,
            "overall": {"5": {"n": 8, "mean": 0.012, "median": 0.01,
                              "win_rate": 0.625}},
            "by_gate": {"max_holdings": {"10": {"n": 6, "mean": -0.02,
                                                "median": -0.01, "win_rate": 0.25}}},
        },
    }
    detail["execution_audit"] = {
        "fills": 20, "defer_events": 4, "defer_rate": 1 / 6,
        "price_limit_defer": 1, "no_market_data_defer": 1,
        "volume_cap_defer": 1, "limit_not_filled": 1,
        "volume_cap_shrink": 2, "volume_reduction_ratio": 0.25,
        "amount_cap_hits": 3, "amount_cap_hit_rate": 0.3,
        "pending_order_expired": 2, "partial_fill_carry": 1, "capacity_slice": 1,
        "open_gap_histogram": {"labels": ["≤-5%", "-5~-2%", "-2~0%", "0~2%",
                                           "2~5%", "≥5%"],
                               "counts": [1, 0, 2, 10, 5, 2], "samples": 20,
                               "mean": 0.0123},
    }
    detail["cost_capacity"] = {"slippage": {"comparable_to_configured": False}}
    html = build_html_report(detail)
    for token in ["OPEN 名额漏斗与反事实", "55.56%", "+1.20%", "62.50%",
                  "成交假设审计", "16.67%", "25.00%", "30.00%", "+1.23%",
                  "不可用于检验配置滑点"]:
        assert token in html, f"报告缺少 {token!r}"


def test_drawdown_and_reconciliation_report_marks_hard_failure_red():
    """P4：回撤段带 FIFO 归因，硬性勾稽失败显式标红。"""
    detail = _detail()
    detail["drawdown_episodes"] = [{
        "peak_date": "2024-01-02", "trough_date": "2024-01-04",
        "recovery_date": None, "depth": 0.0928, "absolute_pnl": -92000.0,
        "duration_days": 2, "recovery_days": None,
        "contributors": [{"key": "000001.SZ", "realized_pnl": -12000.0,
                          "sell_count": 2}],
        "strategy_contributors": [{"key": 7, "realized_pnl": -12000.0}],
    }]
    detail["reconciliation"] = {
        "status": "error",
        "checks": [{"label": "净值 = 现金 + 持仓市值", "passed": False,
                    "max_error": 12.5, "tolerance": 0.05, "samples": 3,
                    "severity": "error", "note": "测试硬失败"},
                   {"label": "现金变化 = 成交净现金流", "passed": False,
                    "max_error": 26278.3, "tolerance": 0.05, "samples": 2,
                    "severity": "warning", "note": "外部现金流重点复核"}],
    }
    html = build_html_report(detail)
    for token in ["主要回撤段与归因", "FIFO 已实现盈亏", "000001.SZ",
                  "-12,000.00", "勾稽自检", "1.250e+01", "测试硬失败",
                  "重点复核", '<span class="fail">失败</span>',
                  '<span class="fail">重点复核</span>']:
        assert token in html, f"报告缺少 {token!r}"


def test_report_includes_pit_caliber_and_params_appendix():
    """PIT 口径行 + 参数附录：离线报告要能自证「按历史成分回测、用了哪些参数」。"""
    detail = _detail()
    detail["capacity_model_version"] = "v2"
    detail["liquidity_caliber"] = "prev5d_avg"
    detail["slippage_caliber"] = "prev5d_avg"
    detail["pool_timeline"] = {
        "version": "pool_timeline_v1", "enabled": True,
        "digest": "abcdef1234567890", "interval_count": 12,
        "source": "run_override",
    }
    detail["params_snapshot"] = {
        "benchmark_index": "000905.SH", "initial_capital": 1_000_000,
        "dividend_mode": "exact",
        "execution": {"profile": "realistic"},
        "open_rank": {"version": "open_rank_v1", "mode": "random"},
        "market_gate_enabled": True,
        "corporate_actions": {"enabled": True, "event_count": 3},
        "pool_timeline": {"enabled": True, "interval_count": 12},
        "capacity_model_version": "v2",
        "liquidity_caliber": "prev5d_avg",
        "slippage_caliber": "prev5d_avg",
        "strategies": [{
            "id": 7, "name": "主策略", "formula_id": 3, "period": "1d",
            "max_positions": 5, "stop_loss_ratio": 0.08,
            "take_profit_ratio": 0.2, "trailing_stop_ratio": 0.1,
            "capital_ratio": 1.0,
        }],
        "stock_pool_codes": {"7": ["000001.SZ", "600000.SH"]},
    }
    html = build_html_report(detail)
    assert "时点股票池：开（12 段成分区间" in html
    assert "abcdef12" in html
    assert "本次回测覆盖" in html
    assert "附录：参数与口径快照" in html
    assert "主策略" in html
    assert "0.08" in html
    assert "成分数量" in html


def test_report_execution_profile_shows_effective_overrides():
    """legacy 档 + run 级覆盖：报告执行档位行要列出真实生效开关，防止误读。"""
    detail = _detail()
    detail["params_snapshot"] = {
        "benchmark_index": "000905.SH", "initial_capital": 1_000_000,
        "dividend_mode": "exact",
        "execution": {
            "profile": "legacy",
            "volume_limit_enabled": True,
            "adaptive_slippage_enabled": True,
            "volume_limit_ratio": "0.05",
            "effective_flags": [
                "volume_limit_enabled", "adaptive_slippage_enabled"],
        },
    }
    html = build_html_report(detail)
    assert "执行档位" in html
    assert "legacy（生效覆盖：成交量约束、自适应滑点）" in html
    # 老记录缺 effective_flags 时报告不出现该标注（逐字不变）
    detail["params_snapshot"]["execution"].pop("effective_flags")
    html_old = build_html_report(detail)
    assert "生效覆盖" not in html_old


def test_report_pool_exit_gate_label_is_chinese():
    """持仓被调出成分的留痕事件必须有中文名，不能直接露出英文闸门码。"""
    detail = _detail()
    detail["decision_summary"] = [{
        "gate": "pool_exit_holding", "layer": "signal_gate", "action": "notice",
        "param_name": "pool_pit_enabled", "param_value": 1.0, "count": 2,
        "first_bar_time": "2024-01-02 09:30:00",
        "last_bar_time": "2024-01-03 09:30:00", "stock_count": 1,
    }]
    detail["decisions"] = []
    html = build_html_report(detail)
    assert "持仓调出成分（只留痕）" in html


def test_report_corr_chart_uses_four_decimal_tooltip():
    """第九章相关性图与页面同口径：四位小数占位符 + 图例名 + 0 轴以下对冲区。"""
    detail = _detail()
    ca = detail["crisis_alpha"]
    ca["data"]["rolling_corr"] = [{"date": "2024-01-05", "value": 0.8175423021818369}]
    ca["data"]["expanding_corr"] = [{"date": "2024-01-04", "value": 0.6}]
    html = build_html_report(detail)
    assert "__FMT4__" in html
    assert "滚动52周相关" in html
    assert "0 轴以下：反向对冲区" in html


def test_report_includes_acceptance_and_gate_release():
    """详情页有的「采纳验收」「门控释放/召回时间轴」，报告不能缺。"""
    detail = _detail()
    detail["acceptance"] = {
        "profile": "absolute", "pass": True,
        "checks": [{"metric": "cagr", "op": ">=", "threshold": 0.08,
                    "value": 0.1234, "pass": True, "label": "年化收益"}],
    }
    detail["gate_release"] = {
        "version": "gate_release_v1", "lender_strategy_id": 1,
        "borrower_strategy_id": 2, "final_budgets": {"1": "100000"},
        "events": [{"day": "2024-01-05", "gate": "CLOSED", "status": "RELEASED",
                    "release_amount": "5000", "recalled": [], "shortfall": "0",
                    "reasons": ["release_done"]}],
    }
    html = build_html_report(detail)
    assert "采纳验收（B6 考核口径）" in html
    assert "年化收益" in html
    assert "0.1234" in html
    assert "门控释放/召回时间轴（只读）" in html
    assert "已释放" in html
    assert "release_done" in html


def test_report_acceptance_and_gate_release_placeholders():
    """老记录缺这两块时给出明确占位，而不是整段消失。"""
    detail = _detail()
    detail.pop("acceptance", None)
    detail.pop("gate_release", None)
    html = build_html_report(detail)
    assert "该记录无验收结论" in html
    assert "未启用门控释放/召回建模" in html


def test_report_pit_enabled_but_no_intervals_warns():
    """开了 PIT 但 0 段 = 全程 fail-open（等同旧口径），报告必须写明。"""
    detail = _detail()
    detail["pool_timeline"] = {"enabled": True, "interval_count": 0,
                               "source": "run_override", "digest": None}
    html = build_html_report(detail)
    assert "开但无历史成分区间" in html


def test_report_pit_shows_coverage_from():
    detail = _detail()
    detail["pool_timeline"] = {"enabled": True, "interval_count": 300,
                               "coverage_from": "2026-12-10",
                               "source": "portfolio"}
    html = build_html_report(detail)
    assert "覆盖自 2026-12-10" in html


def test_report_pit_in_date_only_quality():
    """只有纳入日的池（国证等）必须标注口径，否则会被当成完整 PIT 结果。"""
    detail = _detail()
    detail["pool_timeline"] = {"enabled": True, "interval_count": 332,
                               "coverage_from": "2010-01-04",
                               "quality": "in_date_only", "source": "portfolio"}
    html = build_html_report(detail)
    assert "仅纳入日口径" in html


def test_report_pit_complete_quality_explicit():
    """完整区间口径要显式写明，不能只靠「没写仅纳入日」隐含表达。"""
    detail = _detail()
    detail["pool_timeline"] = {"enabled": True, "interval_count": 300,
                               "quality": "complete", "source": "portfolio"}
    html = build_html_report(detail)
    assert "完整区间口径" in html


def test_report_pit_month_end_snapshot_quality_visible():
    """月末快照反推是已知口径（时滞是已知代价），要单独可见、不能并进未知。"""
    detail = _detail()
    detail["pool_timeline"] = {"enabled": True, "interval_count": 300,
                               "quality": "month_end_snapshot",
                               "source": "portfolio"}
    html = build_html_report(detail)
    assert "月末快照推算口径（调样日存在时滞）" in html
    assert "，口径未知）" not in html


def test_report_pit_unknown_quality_not_silent_complete():
    """quality=unknown（quality 与 note 都给不出线索）不得与完整区间渲染成一样。"""
    detail = _detail()
    detail["pool_timeline"] = {"enabled": True, "interval_count": 300,
                               "quality": "unknown", "source": "portfolio"}
    html = build_html_report(detail)
    assert "时点股票池：开（300 段成分区间，跟随组合，口径未知）" in html
    assert "完整区间口径" not in html
    assert "月末快照推算口径" not in html


def test_report_pdf_trims_detail_tables():
    """印刷版必须裁剪明细：记录 4 全量 6744 笔成交会打出 736 页、82MB。"""
    detail = _detail()
    detail["trades"] = [
        {"bar_time": f"2024-01-{i % 28 + 1:02d}T09:30:00",
         "stock_code": "000001.SZ", "strategy_id": 1, "strategy_name": "动量1号",
         "trade_type": "BUY", "price": 10.0, "quantity": 100, "amount": 1000.0,
         "commission": 0.5, "stamp_duty": 0.0, "transfer_fee": 0.01,
         "signal_name": "mom", "signal_type": "OPEN"}
        for i in range(400)
    ]
    full = build_html_report(detail)
    pdf = build_html_report(detail, for_pdf=True)

    assert "印刷版仅列最近" not in full
    assert "印刷版仅列最近 300 笔" in pdf
    assert pdf.count("000001.SZ") < full.count("000001.SZ")


# ---------------- 净值曲线：total_value==0 的日子不得消失（2026-12-24 审计） ----

def test_nav_chart_keeps_zero_total_value_day():
    """total_value==0 的交易日是真实交易日：必须出现在净值/回撤曲线上。"""
    snaps = [
        {"snap_date": "2026-01-05", "total_value": 100.0, "benchmark_value": 10.0},
        {"snap_date": "2026-01-06", "total_value": 0.0, "benchmark_value": 10.0},
        {"snap_date": "2026-01-07", "total_value": 110.0, "benchmark_value": 10.0},
    ]
    cid, option = _hr._nav_chart(snaps)
    assert cid == "chart-nav"
    assert option["xAxis"][0]["data"] == ["2026-01-05", "2026-01-06", "2026-01-07"]
    assert option["series"][0]["data"] == [1.0, 0.0, 1.1]
    assert option["series"][-1]["data"][1] == -100.0


def test_nav_chart_returns_none_when_no_usable_base():
    """基准取首个非零值仍为 0（全零/None）时不出图，不抛 ZeroDivisionError。"""
    assert _hr._nav_chart([
        {"snap_date": "2026-01-05", "total_value": None},
        {"snap_date": "2026-01-06", "total_value": 0.0},
        {"snap_date": "2026-01-07", "total_value": 0.0},
    ]) is None


# ---------------- 每日参与率成交模型块（与详情页同口径，2026-12-24） -------------

def _participation_stats(**overrides):
    stats = {
        "model_version": "daily_participation_v3",
        "enabled": True,
        "daily_participation_ratio": 0.1,
        "intraday_granularity": "5m",
        "participation_bar_share": 0.004,
        "participation_bar_volume_factor": 1.0,
        "participation_max_days": 2,
        "participation_min_slice_amount": 20000.0,
        "signals_total": 40,
        "completed_signals": 30,
        "expired_signals": 3,
        "expired_qty": 1200,
        "cancelled_signals": 2,
        "fill_trades": 120,
        "fill_days": 25,
        "filled_qty": 48000,
        "avg_fill_days": 1.25,
        "carried_signals": 8,
        "sell_signals_total": 10,
        "sell_completed_signals": 8,
        "sell_expired_signals": 1,
        "sell_expired_qty": 500,
        "sell_cancelled_signals": 1,
        "sell_fill_trades": 46,
        "sell_fill_days": 9,
        "sell_filled_qty": 24000,
        "sell_requested_qty": 30000,
        "sell_avg_fill_days": 1.5,
        "sell_carried_signals": 3,
        "sell_blocked_days": 1,
        "day_cap_exhausted": 4,
        "sell_day_cap_exhausted": 2,
        "daily_participation_p50": 0.021,
        "daily_participation_p90": 0.098,
        "daily_participation_max": 0.12,
        "sell_daily_participation_p50": 0.033,
        "sell_daily_participation_p90": 0.077,
        "sell_daily_participation_max": 0.09,
        "fallback_days": 2,
        "fallback_order_days": 5,
        "no_data_days": 2,
        "minute_slice_rejected_days": 1,
        "minute_slice_rejected_bars": 14,
        "price_source": {"vwap": 900, "ohlc4": 87, "open": 5},
        "missing_files": {"5m": 12},
        "open_reservations": 0,
        "note": "v3 分层：日级参与率是唯一总量约束。",
    }
    stats.update(overrides)
    return stats


def test_report_participation_section_matches_detail_stats():
    """报告补「每日参与率成交模型」块：只格式化 validation.participation，不另算。"""
    detail = _detail()
    detail["record"]["validation"] = {"participation": _participation_stats()}
    body = _hr._participation_section(detail)

    assert "每日参与率成交模型" in body
    # 完成率与详情页同口径：30/40 = 75%、8/10 = 80%
    assert "30 / 40 笔（75.00%）" in body
    assert "8 / 10 笔（80.00%）" in body
    # 股数完成率 = sell_filled_qty / sell_requested_qty = 24000/30000
    assert "80.00%" in body
    # 真实过期股数与成交价来源（含 open 段）
    assert "1,200" in body and "500" in body
    assert "vwap / ohlc4 / 开盘价" in body
    assert "900 / 87 / 5" in body
    assert "5m 12 只" in body
    assert "NaN" not in body and "undefined" not in body and "None" not in body
    # 整包报告里同样出现该块
    assert "每日参与率成交模型" in build_html_report(detail)


def test_report_participation_section_hidden_when_not_enabled():
    """未开启参与率（validation 无 participation 键）时整块不渲染，不留空壳。"""
    html = build_html_report(_detail())
    assert "每日参与率成交模型" not in html


def test_report_participation_section_tolerates_missing_keys():
    """老记录只有部分键：缺项一律「—」，不抛异常也不渲染 NaN/None。"""
    detail = _detail()
    detail["record"]["validation"] = {
        "participation": {"enabled": True, "signals_total": 0,
                          "sell_signal_count": 0, "price_source": {"vwap": 3}}}
    body = _hr._participation_section(detail)
    assert "每日参与率成交模型" in body
    assert "NaN" not in body and "undefined" not in body and "None" not in body


def _detail_with_contributions():
    """与详情页 strategyCards 同源的贡献归因 payload（含透支策略与无权益曲线策略）。"""
    detail = _detail()
    detail["strategy_contributions"] = [
        {
            "strategy_id": 1, "strategy_name": "动量",
            "contribution_rate": 0.0801, "contribution_amount": 80100.0,
            "initial_allocation": 500000.0, "ending_ledger_value": 580100.0,
            "min_ledger_cash": -12345.67, "overdrawn": True,
            "no_equity_curve": False,
        },
        {
            "strategy_id": 2, "strategy_name": "空仓策略",
            "contribution_rate": 0.0, "contribution_amount": 0.0,
            "initial_allocation": 500000.0, "ending_ledger_value": 500000.0,
            "min_ledger_cash": 500000.0, "overdrawn": False,
            "no_equity_curve": True,
        },
    ]
    detail["strategy_contribution_summary"] = {
        "caliber": "pnl_contribution", "contribution_sum_rate": 0.0801,
        "has_overdrawn": True,
    }
    detail["strategy_evaluations"] = [
        {
            "strategy_id": 1, "strategy_name": "动量", "total_return": 0.16,
            "contribution_rate": 0.0801, "contribution_amount": 80100.0,
            "overdrawn": True, "min_ledger_cash": -12345.67,
            "ledger_caliber": "notional_cash_ledger",
        },
        {
            "strategy_id": 2, "strategy_name": "空仓策略", "total_return": None,
            "contribution_rate": 0.0, "contribution_amount": 0.0,
            "overdrawn": False, "min_ledger_cash": 500000.0,
        },
    ]
    return detail


@pytest.mark.parametrize("for_pdf", [False, True])
def test_strategy_eval_section_syncs_contribution_caliber(for_pdf):
    """HTML/PDF 同源报告同步「收益贡献（主口径）」、透支警示与辅助分账口径标签。"""
    html = build_html_report(_detail_with_contributions(), for_pdf=for_pdf)
    section = html.split("六、策略绩效评估", 1)[1].split("</section>", 1)[0]
    for token in [
        "收益贡献（主口径）", "贡献收益率", "贡献金额(元)", "期初分账资金(元)",
        "期末分账净值(元)", "分账现金最低值(元)",
        "+8.01%", "80,100.00", "500,000.00", "580,100.00", "-12,345.67",
        "分账现金曾透支至 -12,345.67 元", "无息融资", "隐含杠杆",
        "0 成交且无持仓",
        "分账净值口径指标（辅助参考，含跨策略融资）",
        "Σ贡献收益率 = 组合总收益率",
        "16.00%",  # 原分账口径指标未丢失，仅降级为辅助参考
    ]:
        assert token in section, f"报告缺少 {token!r} (for_pdf={for_pdf})"
    # 负现金最低值用 fail 强调色
    assert 'class="fail">-12,345.67' in section


def test_strategy_eval_section_contribution_fallback_from_evaluations():
    """老 payload 无 strategy_contributions 时，从 strategy_evaluations 注入字段回显。"""
    detail = _detail()
    detail["strategy_evaluations"] = [{
        "strategy_id": 3, "strategy_name": "回退策略", "total_return": 0.25,
        "contribution_rate": 0.125, "contribution_amount": 12500.0,
        "overdrawn": False, "min_ledger_cash": 1000.0,
    }]
    section = build_html_report(detail).split("六、策略绩效评估", 1)[1].split("</section>", 1)[0]
    assert "收益贡献（主口径）" in section
    assert "+12.50%" in section and "12,500.00" in section
    assert "期初分账资金(元)" in section and "—" in section  # 缺项不编造
    assert "分账净值口径指标（辅助参考，含跨策略融资）" in section
