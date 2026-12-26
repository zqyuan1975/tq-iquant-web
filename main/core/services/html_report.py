"""单文件离线 HTML 回测分析报告（FR-21 / FR-22 / AC-9，Task 19）。

数据同源：入参 detail 必须是 services.get_record_detail 的返回 dict，
本模块只做 HTML 拼装与从快照派生净值/回撤曲线，**不重跑回测、不新增统计口径、
不手写数字**。产物为单个 .html：ECharts 运行时（web/node_modules vendored 副本）
与全部图表 option/JSON 内联，无任何外部资源引用（白名单见 ALLOWED_EXTERNAL_URLS，
均为 ECharts 压缩库自带的许可证/SVG 命名空间字符串）。
"""

import html as _html
import json
import math
import sys
from bisect import bisect_right
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.engine.risk_manager import is_time_stop_mode

_ECHARTS_PATH = (
    Path(__file__).resolve().parents[3]
    / "web" / "node_modules" / "echarts" / "dist" / "echarts.min.js"
)

# 仅允许 vendored ECharts 压缩库自身携带的 URL（Apache 许可 + W3C SVG 命名空间 +
# zrender LICENSE）。报告模板/CSS/数据本身不允许出现任何 http(s) 链接。
ALLOWED_EXTERNAL_URLS: Tuple[str, ...] = (
    "http://www.apache.org/licenses/LICENSE-2.0",
    "http://www.w3.org/1999/xlink",
    "http://www.w3.org/2000/svg",
    "http://www.w3.org/2000/xmlns/",
    "http://www.w3.org/XML/1998/namespace",
    "https://github.com/ecomfe/zrender/blob/master/LICENSE",
)

_RED = "#c0392b"
_GREEN = "#1e7e4f"
_GREY = "#6b7280"


# ---------------------------------------------------------------------------
# 格式化
# ---------------------------------------------------------------------------
def esc(v: Any) -> str:
    return _html.escape("" if v is None else str(v))


def pct(v: Any, digits: int = 2) -> str:
    if v is None:
        return "—"
    return f"{float(v) * 100:.{digits}f}%"


def pct1(v: Any) -> str:
    return pct(v, 1)


def pct_signed(v: Any, digits: int = 2) -> str:
    if v is None:
        return "—"
    return f"{'+' if float(v) >= 0 else ''}{float(v) * 100:.{digits}f}%"


def num(v: Any, digits: int = 2) -> str:
    if v is None:
        return "—"
    return f"{float(v):.{digits}f}"


def money(v: Any) -> str:
    """金额：千分位 + 2 位小数（非数值返回 —）。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return "—"
    return f"{v:,.2f}"


def cls(v: Any) -> str:
    """A 股配色：正红负绿。"""
    if v is None:
        return ""
    return "pos" if float(v) >= 0 else "neg"


# ---------------------------------------------------------------------------
# HTML 原语
# ---------------------------------------------------------------------------
def _kpi(label: str, value: str, sub: str = "", value_cls: str = "") -> str:
    return (
        '<div class="kpi"><div class="kpi-label"></div>'
        f'<div class="kpi-label">{esc(label)}</div>'
        f'<div class="kpi-value {value_cls}">{esc(value)}</div>'
        f'<div class="kpi-sub">{esc(sub)}</div></div>'
    )


def _table(headers: List[str], rows: List[List[str]],
           row_classes: Optional[List[List[Optional[str]]]] = None) -> str:
    thead = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = []
    for i, row in enumerate(rows):
        tds = []
        for j, cell in enumerate(row):
            c = row_classes[i][j] if row_classes and row_classes[i] else None
            tds.append(f'<td class="{c or ""}">{cell}</td>')
        body.append("<tr>" + "".join(tds) + "</tr>")
    return (
        '<table><thead><tr>' + thead + '</tr></thead><tbody>'
        + "".join(body) + '</tbody></table>'
    )


def _empty(text: str) -> str:
    return f'<div class="empty">🏭 {esc(text)}</div>'


def _chart(cid: str, height: int = 320) -> str:
    # 外层 chart-box 承担窄窗口下的横向滚动：图表本身保底 760px 宽，
    # 避免窗口 <900px 时 12 个月热力图/多序列折线的文字被压扁重叠。
    return (f'<div class="chart-box">'
            f'<div id="{cid}" class="chart" style="height:{height}px"></div>'
            f'</div>')


# ---------------------------------------------------------------------------
# 图表 option（与前端同口径，静态序列化为 JSON 交给内联 ECharts 渲染）
# ---------------------------------------------------------------------------
def _nav_chart(snapshots: List[dict]) -> Optional[Tuple[str, dict]]:
    # 只按「有没有该键」过滤：total_value==0 的日子也是真实交易日（清仓/记账
    # 归零），用真值判断会把它从净值曲线上抹掉，回撤看起来比实际小。
    pts = [(s.get("snap_date"), s.get("total_value"), s.get("benchmark_value"))
           for s in snapshots
           if s.get("snap_date") and s.get("total_value") is not None]
    if len(pts) < 2:
        return None
    dates = [p[0] for p in pts]
    # 归一基准取首个非零总资产（即老口径的首点）；基准为 0 无法归一 → 不出图。
    base = next((float(p[1]) for p in pts if float(p[1])), 0.0)
    if base == 0:
        return None
    nav = [round(float(p[1]) / base, 4) for p in pts]
    # 回撤（%，负值）
    peak = base
    dd = []
    for p in pts:
        v = float(p[1])
        peak = max(peak, v)
        dd.append(round((v / peak - 1) * 100, 2))
    series = [{
        "name": "策略净值", "type": "line", "data": nav,
        "showSymbol": False, "xAxisIndex": 0, "yAxisIndex": 0,
        "color": _RED, "lineWidth": 1.5,
    }]
    bench_pts = [(d, b) for d, _, b in pts if b is not None]
    if len(bench_pts) >= 2:
        b0 = float(bench_pts[0][1])
        bench_map = {d: round(float(b) / b0, 4) for d, b in bench_pts}
        series.append({
            "name": "基准净值", "type": "line",
            "data": [bench_map.get(d) for d in dates],
            "connectNulls": True, "showSymbol": False,
            "xAxisIndex": 0, "yAxisIndex": 2, "color": "#4a7ec4",
        })
    series.append({
        "name": "回撤", "type": "line", "data": dd, "areaStyle": {"opacity": 0.25},
        "showSymbol": False, "xAxisIndex": 1, "yAxisIndex": 1,
        "color": _GREEN,
    })
    option = {
        "tooltip": {"trigger": "axis"},
        "legend": {"bottom": 0, "data": ["策略净值", "基准净值", "回撤"]},
        "grid": [
            {"left": 70, "right": 84, "top": 34, "height": "52%"},
            {"left": 70, "right": 84, "top": "74%", "height": "16%"},
        ],
        "xAxis": [
            {"type": "category", "data": dates, "boundaryGap": False,
             "axisLabel": {"formatter": "__DATEFMT__", "fontSize": 11}},
            {"type": "category", "data": dates, "gridIndex": 1,
             "boundaryGap": False, "show": False},
        ],
        "yAxis": [
            # 左轴：策略净值（归一化）；轴名竖排居中，避免顶部被裁切
            {"type": "value", "scale": True, "gridIndex": 0, "name": "策略净值",
             "nameLocation": "middle", "nameRotate": 90, "nameGap": 54,
             "nameTextStyle": {"fontSize": 12}},
            # 网格1 的左轴：回撤（%）；子图只有 16% 高度，刻度限 3 段避免文字叠成一团
            {"type": "value", "gridIndex": 1, "max": 0, "splitNumber": 3,
             "axisLabel": {"formatter": "{value}%"}},
            # 右轴：基准净值（独立刻度，避免与策略净值量级不同被压平）
            {"type": "value", "scale": True, "gridIndex": 0, "position": "right",
             "name": "基准净值", "nameLocation": "middle", "nameRotate": 90,
             "nameGap": 54, "nameTextStyle": {"fontSize": 12},
             "splitLine": {"show": False}},
        ],
        "series": series,
    }
    return "chart-nav", option


def _dispersion_chart(d: dict) -> Optional[Tuple[str, dict]]:
    series = d.get("series") or []
    if not series:
        return None
    option = {
        "tooltip": {"trigger": "axis"},
        # 轴名竖排居中：默认 nameLocation='end' 会把「截面标准差」挤在左上角
        # 与刻度挤在一起（顶部 top=28 时被裁掉半截）
        "grid": {"left": 66, "right": 24, "top": 30, "bottom": 40},
        "xAxis": {"type": "category", "data": [p["date"] for p in series],
                  "boundaryGap": False,
                  "axisLabel": {"formatter": "__DATEFMT__"}},
        "yAxis": {"type": "value", "name": "截面标准差",
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 46,
                  "nameTextStyle": {"fontSize": 12},
                  "axisLabel": {"formatter": "{value}"},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": [{"name": "宽基分化度", "type": "line", "showSymbol": False,
                    "color": "#7c3aed",
                    "data": [round(float(p["dispersion"]), 4) for p in series]}],
    }
    return "chart-disp", option


_IA_PALETTE = ['#4a7ec4', '#1f6e4f', '#d6403a', '#f0a429', '#7c3aed',
               '#0e7490', '#b45309', '#9d174d', '#6b7280', '#9ca3af']


def _industry_chart(ia: dict) -> Optional[Tuple[str, dict]]:
    exp = ia.get("exposure")
    if not exp:
        return None
    series = []
    for i, s in enumerate(exp.get("series", [])):
        series.append({
            "name": s["name"], "type": "line", "stack": "ia",
            "areaStyle": {"opacity": 0.75}, "symbol": "none", "smooth": True,
            "lineStyle": {"width": 0.5}, "color": _IA_PALETTE[i % len(_IA_PALETTE)],
            "data": [round(float(w) * 100, 2) for w in s.get("weights", [])],
        })
    series.append({
        "name": "现金", "type": "line", "stack": "ia",
        "areaStyle": {"opacity": 0.5}, "symbol": "none", "smooth": True,
        "lineStyle": {"width": 0.5}, "color": "#e5e7eb",
        "data": [round(float(w) * 100, 2) for w in exp.get("cash", [])],
    })
    option = {
        "tooltip": {"trigger": "axis"},
        # 图例平铺换行（不用 scroll）：打印/PDF 里翻页箭头不可点，会丢掉一半行业
        "legend": {"bottom": 0, "type": "plain", "itemGap": 8,
                   "textStyle": {"fontSize": 10}, "width": "96%"},
        "grid": {"left": 24, "right": 20, "bottom": 96, "top": 24, "containLabel": True},
        "xAxis": {"type": "category", "data": exp.get("dates", []),
                  "boundaryGap": False, "axisLabel": {"formatter": "__DATEFMT__"}},
        # 竖排居中，避免「仓位(%)」在左上角与 100% 刻度重叠
        "yAxis": {"type": "value", "name": "仓位(%)", "min": 0, "max": 100,
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 44,
                  "nameTextStyle": {"fontSize": 12},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": series,
    }
    return "chart-ia", option


def _robustness_chart(rb: dict) -> Optional[Tuple[str, dict]]:
    wins = (rb.get("rolling") or {}).get("windows") or []
    if not wins or wins[0].get("n_samples", 0) == 0:
        return None
    labels = [b["label"] for b in wins[0]["histogram"]]
    option = {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"bottom": 0, "itemGap": 18, "textStyle": {"fontSize": 12}},
        "grid": {"left": 68, "right": 24, "bottom": 54, "top": 34},
        "xAxis": {"type": "category", "data": labels,
                  "axisLabel": {"interval": 0, "fontSize": 11}},
        # 轴名竖排居中：默认 'end' 会与顶部刻度挤在一起，被裁切成半截
        "yAxis": {"type": "value", "name": "窗口数", "minInterval": 1,
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 52,
                  "nameTextStyle": {"fontSize": 12},
                  "axisLabel": {"fontSize": 11},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": [
            {"name": f"{w['window']} 周滚动收益", "type": "bar", "barMaxWidth": 26,
             "color": "#4a7ec4" if i == 0 else "#f0a429",
             "data": [b["count"] for b in w["histogram"]]}
            for i, w in enumerate(wins)
        ],
    }
    return "chart-rb", option


# ---------------------------------------------------------------------------
# 模块渲染
# ---------------------------------------------------------------------------
def _section(title: str, body: str) -> str:
    return f'<section><h2>{esc(title)}</h2>{body}</section>'


def _analysis_unavailable(title: str, block: Optional[dict], requires: str) -> str:
    """分析块缺失/未完成时的占位：必须写清「缺什么数据、需要多少样本」。

    回测完成即自动计算三块分析（市场状态×绩效 / 稳健性 / 持续性），正常记录不会
    走到这里；仍为 None 多半是自动计算上线前创建的老记录或计算被中断。此时给出
    具体原因与补救入口，而不是笼统的「本次回测未计算」。
    """
    if block is None:
        return _section(title, _empty(
            f"该记录暂无本模块结果（多为自动计算上线前创建的回测，或计算被中断）。"
            f"本模块需要{requires}；可在回测详情页点「重新计算」生成。"))
    status = str(block.get("status") or "")
    err = block.get("error") or ""
    if status == "running":
        return _section(title, _empty(
            "正在计算（回测完成即自动计算，派生图表与判定随后补齐），"
            "稍候刷新页面或重新导出即可。"))
    if status == "insufficient":
        return _section(title, _empty(
            f"样本不足，未给出结论：{err or requires}。"))
    if status == "failed":
        return _section(title, _empty(
            f"计算失败：{err or '未记录具体原因'}。本模块需要{requires}；"
            f"可在回测详情页点「重新计算」重试。"))
    return _section(title, _empty(
        f"本模块状态为 {status or '未知'}：{err or requires}。"))


# 各分析块的数据门槛（占位说明里必须写清「缺哪类数据、需要多少样本」）
_ROBUSTNESS_REQUIRES = "组合日快照（≥2 条）+ 成交明细（年度收益、3 年滚动、集中度、样本内外均按快照现算）"
_PERSISTENCE_REQUIRES = (
    "组合日快照 + 主基准指数日线；分年度超额/风险/交易结构按年给出，"
    "正式判定仅使用完整自然年且样本 ≥200 交易日的年度，YTD 仅展示")


def _cost_capacity_section(detail: dict) -> str:
    """二、成本与单笔仓位：显性成本拖累 / 相对收盘偏离 / 单笔仓位集中度。

    数据来自详情序列化时的 cost_capacity 块（按 trades + snapshots 现算，
    不新增落库列），因此历史记录同样可直接出报告。
    """
    title = "二、成本与单笔仓位"
    cc = detail.get("cost_capacity")
    if not cc:
        return _section(title, _empty("本次回测无成交与快照，无法计算成本与单笔仓位"))
    ex = cc.get("explicit") or {}
    sl = cc.get("slippage") or {}
    cap = cc.get("capacity") or {}
    # 有 ref_price = 实现滑点（买卖同源，可与配置滑点直接相减）；
    # 无 = 历史兜底的「相对收盘偏离」，标记不可比。
    is_realized = sl.get("comparable_to_configured") is True
    slip_value = (
        sl.get("realized_slippage_bps") if is_realized
        else sl.get("realized_deviation_bps"))
    ref_missing = sl.get("ref_price_missing") or 0

    cards = [
        _kpi("交易成本合计", money(ex.get("total_cost")), sub="佣金+印花税+过户费"),
        _kpi("成本拖累占比", pct(ex.get("cost_drag_ratio")),
             sub="成本 / 毛利（净收益 = 期末总资产 − 初始本金 + 累计出金）"),
        _kpi("成本 / 成交额", f"{num(ex.get('cost_bps'))} bps", sub="双边换手口径"),
        _kpi("实现滑点（成交额加权）" if is_realized else "相对收盘偏离（成交额加权）",
             f"{num(slip_value)} bps",
             sub=("成交价 vs 滑点前开盘价（买卖同源）" if is_realized
                  else "成交价 vs 持仓快照隐含收盘价")),
        _kpi("单笔仓位集中度", esc(cap.get("pressure_level") or "—"),
             sub=f"最大单笔占净值 {pct(cap.get('max_trade_pct_equity'))}"),
    ]

    cost_rows = [
        ["佣金", money(ex.get("commission"))],
        ["印花税", money(ex.get("stamp_duty"))],
        ["过户费", money(ex.get("transfer_fee"))],
        ["合计", money(ex.get("total_cost"))],
        ["成交额（双边）", money(ex.get("turnover"))],
        ["日均总资产（平均权益）", money(ex.get("avg_equity"))],
        ["成本 / 日均总资产", pct(ex.get("cost_to_avg_equity"))],
    ]
    if ex.get("initial_capital") is not None:
        cost_rows.append(["初始本金", money(ex.get("initial_capital"))])
    if ex.get("total_withdraw"):
        cost_rows.append(["累计出金（回加净收益）", money(ex.get("total_withdraw"))])
    cost_tbl = _table(["项目", "金额 / 数值"], cost_rows)
    slip_rows = [["配置固定滑点（已在成交价内扣除）",
                  f"{num(sl.get('configured_bps'))} bps"]]
    if is_realized:
        slip_rows.append(["实现滑点（成交额加权，成交价 vs 滑点前开盘价）",
                          f"{num(sl.get('realized_slippage_bps'))} bps"])
        slip_rows.append(["与配置滑点差值（正=多付 / 少收）",
                          f"{num(sl.get('excess_bps'))} bps"])
    else:
        slip_rows.append(["相对收盘偏离（成交额加权，负=成交价低于参考价）",
                          f"{num(sl.get('realized_deviation_bps'))} bps"])
    slip_rows.append(["可匹配成交 / 总成交",
                      f"{sl.get('matched_trades') or 0} / "
                      f"{sl.get('trades_count') or 0} 笔"])
    if ref_missing > 0:
        slip_rows.append(["无参考价成交（未计入，不与有参考价样本混算）",
                          f"{ref_missing} 笔"])
    slip_tbl = _table(["项目", "数值"], slip_rows)
    slip_title = "2.2 实现滑点" if is_realized else "2.2 相对收盘偏离"
    cap_tbl = _table(
        ["项目", "数值"],
        [
            ["成交笔数", str(cap.get("trades_count") or 0)],
            ["最大单笔成交额", money(cap.get("max_trade_amount"))],
            ["最大单笔成交额 / 当日总资产",
             pct(cap.get("max_amount_trade_pct_equity"))],
            ["单笔占净值峰值", pct(cap.get("max_trade_pct_equity"))],
            ["平均单笔 / 当日总资产", pct(cap.get("avg_trade_pct_equity"))],
            [f"大额成交笔数（≥{pct(cap.get('large_trade_threshold_pct'))} 净值）",
             str(cap.get("large_trade_count") or 0)],
            ["大额成交额占比", pct(cap.get("large_trade_amount_ratio"))],
            ["单笔仓位集中度等级", esc(cap.get("pressure_level") or "—")],
        ],
    )
    if is_realized:
        slip_note = (
            "口径说明：实现滑点为<b>成交额加权</b>（每笔按成交额占匹配总额加权），"
            "成交价相对「滑点前开盘价」（成交写入时落库，"
            "买卖同一来源）的偏离，已包含配置的固定滑点与规模冲击，可与配置滑点"
            f"直接相减；参考价覆盖 {sl.get('matched_trades') or 0} / "
            f"{sl.get('trades_count') or 0} 笔"
            + (f"，其余 {ref_missing} 笔无参考价未计入（不混算）。"
               if ref_missing > 0 else "。")
            + "成交假设审计里的平均/中位/P95 滑点为逐笔等权，两者口径不同。"
        )
    else:
        slip_note = (
            "口径说明：相对收盘偏离（成交额加权）是成交价相对「持仓快照隐含收盘价（市值/数量）」的偏离——"
            "买入比当日收盘，卖出因当日已清仓回退到前一交易日收盘；负值只表示成交价低于该参考价，"
            "不代表真实成交质量，配置的滑点仍已在成交价里扣过。"
            "历史记录无参考价，不可与配置滑点比较。"
        )
    note = (
        '<div class="meta"><div class="gen">' + slip_note
        + "单笔仓位集中度仅按单笔成交额占当日总资产比例衡量，不含成交量、盘口、参与率或冲击成本；"
        "占比峰值与最大单笔成交额通常不是同一笔；"
        f"≥{pct(cap.get('large_trade_threshold_pct'))} 记为大额。"
        "</div></div>"
    )
    body = (
        '<div class="kpi-grid">' + "".join(cards) + "</div>"
        + "<h3>2.1 显性成本</h3>" + cost_tbl
        + f"<h3>{slip_title}</h3>" + slip_tbl
        + "<h3>2.3 单笔仓位集中度</h3>" + cap_tbl
        + note
    )
    return _section(title, body)


def _rolling_mean(values: List[Optional[float]],
                  window: int = 20) -> List[Optional[float]]:
    """滚动均值（跳过空值），把逐日利用率/持仓数的高频锯齿压成可读趋势线。"""
    out: List[Optional[float]] = []
    buf: List[float] = []
    for value in values:
        if value is None:
            out.append(None)
            continue
        buf.append(float(value))
        if len(buf) > window:
            buf.pop(0)
        out.append(round(sum(buf) / len(buf), 2))
    return out


def _capital_caliber_chart(cc: dict) -> Optional[Tuple[str, dict]]:
    points = cc.get("series") or []
    if len(points) < 2:
        return None
    # 只画封顶生效段：全期净值能到 26,000%，容量口径只有 300%，同轴画会让容量
    # 曲线整条贴底。两条曲线同基期归零后才可比。
    seg_start = cc.get("seg_start")
    if seg_start:
        sliced = [p for p in points if p.get("date") >= seg_start]
        if len(sliced) >= 2:
            points = sliced
    nav_base = float(points[0]["nav"])

    def cumulative(key: str, base: float):
        return [round((float(p[key]) / base - 1) * 100, 4) if base > 0 else None
                for p in points]

    has_capacity = any(p.get("capacity_return") is not None for p in points)
    has_util = any(p.get("capacity_utilization") is not None for p in points)
    max_hold = max(int(cc.get("max_holdings") or 0), 1)

    nav_ret = cumulative("nav", nav_base)
    cap_ret = [round(float(p["capacity_return"]) * 100, 4)
               if p.get("capacity_return") is not None else None for p in points]
    # 主图纵轴按实际数据收紧：默认 nice 刻度会把 -3%~210% 铺成 -50%~250%。
    ret_vals = [v for v in nav_ret + (cap_ret if has_capacity else []) if v is not None]
    lo = min([0.0] + ret_vals)
    hi = max([0.0] + ret_vals)
    pad = max((hi - lo) * 0.06, 1.0)
    # 利用率/持仓数逐日跳动是 0~100%/0~N 的密集竖线；统一改 20 日均值，
    # 主图只留两条收益线，副图放「持仓数 + 利用率」。
    util = _rolling_mean(
        [float(p["capacity_utilization"]) * 100
         if p.get("capacity_utilization") is not None else None
         for p in points], 20)
    holdings = _rolling_mean([p.get("holdings") for p in points], 20)

    y_axis: List[dict] = [{
        "type": "value", "name": "累计收益(%)", "gridIndex": 0,
        "min": math.floor(lo - pad), "max": math.ceil(hi + pad),
        "axisLabel": {"formatter": "{value}%"},
    }]
    if not has_util:
        y_axis.append({
            "type": "value", "gridIndex": 0, "min": 0, "max": max_hold,
            "minInterval": 1, "position": "right", "splitLine": {"show": False},
            "axisLabel": {"formatter": "{value}", "color": _GREY},
        })
    else:
        y_axis.append({
            "type": "value", "gridIndex": 1, "min": 0, "max": max_hold,
            "minInterval": 1, "splitNumber": 2, "position": "left",
            "splitLine": {"show": False},
            "axisLabel": {"formatter": "{value}", "color": _GREY},
        })
        y_axis.append({
            "type": "value", "gridIndex": 1, "min": 0, "max": 100,
            "splitNumber": 2, "position": "right", "splitLine": {"show": False},
            "axisLabel": {"formatter": "{value}%", "color": _GREEN},
            "axisLine": {"show": True, "lineStyle": {"color": _GREEN}},
            "axisTick": {"lineStyle": {"color": _GREEN}},
        })

    x_axis: List[dict] = [{
        "type": "category", "gridIndex": 0, "boundaryGap": False,
        "data": [p["date"] for p in points],
        "axisLabel": {"show": not has_util, "formatter": "__DATEFMT__"},
    }]
    if has_util:
        x_axis.append({
            "type": "category", "gridIndex": 1, "boundaryGap": False,
            "data": [p["date"] for p in points],
            "axisLabel": {"formatter": "__DATEFMT__", "fontSize": 10},
        })

    # 图面信息：净值在水下的连续区间（只保留深度 ≥3% 且持续 ≥5 日的回撤，否则
    # 日内小回撤会铺成满屏灰条）+ 年度分隔线。
    underwater: List[list] = []
    peak = float("-inf")
    open_at: Optional[int] = None
    low = float("inf")

    def close_range(end_at: int) -> None:
        nonlocal open_at, low
        if open_at is None:
            return
        depth = (1 - low / peak) if peak > 0 else 0
        if depth >= 0.03 and end_at - open_at >= 5:
            underwater.append([{"xAxis": points[open_at]["date"]},
                               {"xAxis": points[end_at]["date"]}])
        open_at = None
        low = float("inf")

    for idx, point in enumerate(points):
        nav_val = float(point["nav"])
        if nav_val >= peak:
            close_range(idx)
            peak = nav_val
        else:
            if open_at is None:
                open_at = idx
            low = min(low, nav_val)
    close_range(len(points) - 1)
    year_lines: List[dict] = []
    last_year = ""
    for idx, point in enumerate(points):
        year = str(point["date"])[:4]
        if year != last_year:
            last_year = year
            # 首年不画分隔线：左边缘那条线会和纵轴名「累计收益(%)」叠在一起。
            if idx > 0:
                year_lines.append({"xAxis": point["date"],
                                   "label": {"formatter": year}})
    util_vals = [v for v in util if v is not None]
    util_mean = round(sum(util_vals) / len(util_vals), 2) if util_vals else None

    series = [
        {"name": "净值口径累计收益", "type": "line", "showSymbol": False,
         "smooth": True, "xAxisIndex": 0, "yAxisIndex": 0, "data": nav_ret,
         "itemStyle": {"color": _RED},
         "lineStyle": {"width": 2, "color": _RED},
         "areaStyle": {"color": "rgba(192,57,43,0.10)"},
         "markArea": {"silent": True,
                      "itemStyle": {"color": "rgba(120,120,120,0.10)"},
                      "data": underwater},
         "markLine": {"silent": True, "symbol": "none",
                      "lineStyle": {"color": _GREY, "type": "dashed",
                                    "width": 1, "opacity": 0.55},
                      "label": {"position": "insideEndTop", "rotate": 0,
                                "distance": 4, "fontSize": 10, "color": _GREY},
                      "data": year_lines},
         "z": 3},
    ]
    if has_capacity:
        series.append({
            "name": "固定容量口径累计收益", "type": "line", "showSymbol": False,
            "smooth": True, "xAxisIndex": 0, "yAxisIndex": 0,
            "itemStyle": {"color": "#8a6d1c"},
            "lineStyle": {"width": 2, "color": "#8a6d1c"}, "z": 4,
            "data": cap_ret})
    series.append({
        "name": "持仓数(20日均)", "type": "line", "showSymbol": False,
        "smooth": True, "xAxisIndex": 1 if has_util else 0, "yAxisIndex": 1,
        "itemStyle": {"color": _GREY},
        "lineStyle": {"width": 1.2, "color": _GREY, "opacity": 0.6}, "z": 1,
        "data": holdings})
    if has_util:
        series.append({
            "name": "固定容量利用率(20日均)", "type": "line", "showSymbol": False,
            "smooth": True, "xAxisIndex": 1, "yAxisIndex": 2,
            "itemStyle": {"color": _GREEN},
            "lineStyle": {"width": 1.6, "color": _GREEN},
            "areaStyle": {"color": "rgba(30,126,79,0.18)"}, "z": 2,
            "markLine": {"silent": True, "symbol": "none",
                         "lineStyle": {"color": _GREEN, "type": "dotted",
                                       "width": 1, "opacity": 0.8},
                         "label": {"position": "insideEndTop", "fontSize": 10,
                                   "color": _GREEN,
                                   "formatter": (f"均值 {util_mean}%"
                                                 if util_mean is not None else "")},
                         "data": ([{"yAxis": util_mean}]
                                  if util_mean is not None else [])},
            "data": util})

    return "chart-capital-caliber", {
        "tooltip": {"trigger": "axis"},
        "axisPointer": {"link": [{"xAxisIndex": "all"}]},
        "legend": {"top": 4, "right": 8, "icon": "roundRect",
                   "itemWidth": 12, "itemHeight": 4, "itemGap": 14},
        "grid": ([{"left": 8, "right": 64, "top": 32, "bottom": "31%",
                   "containLabel": True},
                  {"left": 8, "right": 64, "top": "72.5%", "bottom": 26,
                   "containLabel": True}]
                 if has_util else
                 [{"left": 8, "right": 64, "top": 32, "bottom": 40,
                   "containLabel": True}]),
        "xAxis": x_axis,
        "yAxis": y_axis,
        "dataZoom": [{"type": "inside",
                      "xAxisIndex": [0, 1] if has_util else [0]}],
        "series": series,
    }


def _capital_caliber_section(detail: dict,
                             charts: List[Tuple[str, dict]]) -> str:
    title = "资金效率双口径"
    cc = detail.get("capital_caliber")
    if not cc:
        return _section(title, _empty(
            "未冻结有效的持仓上限与单仓金额上限，无法构造固定实盘容量口径"))
    nav = cc.get("nav") or {}
    nav_full = cc.get("nav_full") or {}
    cap = cc.get("capacity_metrics") or {}
    seg_note = ("净值口径两列：全期为记账口径，同区间为封顶生效段（"
                f"{esc(cc.get('seg_start'))} 起），只有同区间才能和容量列直接比。"
                if nav_full else "")
    body = [
        '<p class="note">'
        f"{esc(cc.get('capacity_note') or '')}；本金达到容量后固定，仅累计绝对盈亏。"
        f"切换日：{esc(cc.get('seg_start') or '全期未达到容量（按原净值）')}。"
        "单仓上限固定，不随净值放大。容量年化 = 区间绝对盈亏 /"
        " 固定容量 ÷ 日历年数（固定本金不复利）；回撤 = 权益峰谷差 / 固定容量；"
        "封顶生效前不计算容量收益。"
        + (f"<br/>{seg_note}" if seg_note else "")
        + "</p>",
    ]
    metric_rows = [
        ["累计收益", pct_signed(nav_full.get("total_return")),
         pct_signed(nav.get("total_return")),
         pct_signed(cap.get("total_return"))],
        ["年化收益", pct_signed(nav_full.get("annual_return")),
         pct_signed(nav.get("annual_return")),
         pct_signed(cap.get("annual_return"))],
        ["最大回撤", pct(nav_full.get("max_drawdown")), pct(nav.get("max_drawdown")),
         pct(cap.get("max_drawdown"))],
        ["夏普", num(nav_full.get("sharpe_ratio")), num(nav.get("sharpe_ratio")),
         num(cap.get("sharpe_ratio"))],
        ["卡玛", num(nav_full.get("calmar_ratio")), num(nav.get("calmar_ratio")),
         num(cap.get("calmar_ratio"))],
        ["区间绝对盈亏", money(nav_full.get("absolute_pnl")),
         money(nav.get("absolute_pnl")), money(cap.get("absolute_pnl"))],
        ["年均绝对盈亏", money(nav_full.get("annual_absolute_pnl")),
         money(nav.get("annual_absolute_pnl")),
         money(cap.get("annual_absolute_pnl"))],
    ]
    # 强调色：收益/盈亏/夏普/卡玛按正红负绿；回撤是风险项，统一用金色关注。
    metric_classes = [
        [None, cls(nav_full.get("total_return")), cls(nav.get("total_return")),
         cls(cap.get("total_return"))],
        [None, cls(nav_full.get("annual_return")), cls(nav.get("annual_return")),
         cls(cap.get("annual_return"))],
        [None, "warn", "warn", "warn"],
        [None, cls(nav_full.get("sharpe_ratio")), cls(nav.get("sharpe_ratio")),
         cls(cap.get("sharpe_ratio"))],
        [None, cls(nav_full.get("calmar_ratio")), cls(nav.get("calmar_ratio")),
         cls(cap.get("calmar_ratio"))],
        [None, cls(nav_full.get("absolute_pnl")), cls(nav.get("absolute_pnl")),
         cls(cap.get("absolute_pnl"))],
        [None, cls(nav_full.get("annual_absolute_pnl")),
         cls(nav.get("annual_absolute_pnl")),
         cls(cap.get("annual_absolute_pnl"))],
    ]
    body.append(_table(
        ["指标", "净值口径（全期）", "净值口径（同区间）",
         f"固定容量口径（{money(cc.get('capacity'))}）"],
        metric_rows, metric_classes))
    chart = _capital_caliber_chart(cc)
    if chart:
        charts.append(chart)
        body.append(_chart(chart[0], 420))
        body.append('<p class="note">图注：累计收益自封顶生效日起算，两条曲线同基期'
                    "可比；灰色为回撤区间，竖虚线为年度分隔；副图为持仓数与容量"
                    "利用率（20 日均值），绿色虚线为区间均值。</p>")
    year_rows = []
    year_classes = []
    for row in cc.get("yearly") or []:
        avg_holdings = row.get("avg_holdings")
        capacity_partial = row.get("capacity_partial")
        year_rows.append([
            esc(row.get("year")) + ("（部分）" if capacity_partial else ""),
            str(row.get("trading_days") or 0),
            pct_signed(row.get("nav_return")), pct_signed(row.get("capacity_return")),
            pct(row.get("nav_max_drawdown")), pct(row.get("capacity_max_drawdown")),
            money(row.get("capacity_pnl")), pct(row.get("avg_capacity_utilization")),
            (f"{float(avg_holdings):.1f}" if avg_holdings is not None else "—")
            + f" / {esc(cc.get('max_holdings'))}",
        ])
        year_classes.append([
            None, None, cls(row.get("nav_return")), cls(row.get("capacity_return")),
            "warn", "warn", cls(row.get("capacity_pnl")), None, None,
        ])
    body.append("<h3>分年度双口径</h3>")
    body.append(_table(
        ["年份", "交易日", "净值收益", "容量收益", "净值回撤", "容量回撤",
         "容量绝对盈亏", "容量利用率", "平均持仓/上限"], year_rows, year_classes))
    body.append('<p class="note">配色：收益/盈亏为正红负绿，回撤为金色风险项。'
                "年度收益起点为上一交易日快照（首年用初始本金），年度回撤为年内"
                "峰谷（含上一年末净值）。容量利用率 = 当日持仓市值 / 固定容量；"
                "封顶生效前不计算（显示 —），跨段的年份标注「部分」。持仓数由成交"
                "明细重建，仅用于历史只读分析。</p>")
    return _section(title, "".join(body))


def _drawdown_episode_section(detail: dict) -> str:
    episodes = detail.get("drawdown_episodes") or []
    if not episodes:
        return ""
    rows = []
    row_classes = []
    for ep in episodes:
        applicable = ep.get("attribution_applicable", True)
        contributors = "<br>".join(
            f"{esc(c.get('key'))}："
            f'<span class="{cls(c.get("realized_pnl"))}">'
            f"{money(c.get('realized_pnl'))}</span>"
            f"（卖 {int(c.get('sell_count') or 0)} 笔）"
            for c in (ep.get("contributors") or [])[:3])
        strategies = "<br>".join(
            f"策略 {esc(c.get('key'))}："
            f'<span class="{cls(c.get("realized_pnl"))}">'
            f"{money(c.get('realized_pnl'))}</span>"
            for c in (ep.get("strategy_contributors") or [])[:3])
        if not applicable:
            contributors = strategies = "区间内无卖出成交，已实现归因不适用"
        recovery = ("未修复" if ep.get("recovery_days") is None else
                    f"{ep['recovery_days']} 天（{esc(ep.get('recovery_date'))}）")
        rows.append([
            f"{esc(ep.get('peak_date'))} → {esc(ep.get('trough_date'))}",
            f"{pct(ep.get('depth'))} / {money(ep.get('absolute_pnl'))}",
            f"{esc(ep.get('duration_days'))} 天 / {recovery}",
            contributors or "—", strategies or "—",
        ])
        row_classes.append([None, "warn", None, None, None])
    body = ('<p class="note">按净值峰谷识别完整回撤段（持续/修复按自然日计）；个股/策略'
            "贡献仅为区间内卖出成交的 FIFO 已实现盈亏，不是浮动盈亏分解；短促回撤"
            "（无卖出成交）标注「不适用」，不给伪贡献。深度/绝对回撤为金色风险项，"
            "贡献为正红负绿。</p>")
    body += _table(
        ["峰值日 → 谷底日", "深度 / 绝对回撤", "持续 / 修复",
         "个股已实现贡献（前 3）", "策略已实现贡献"], rows, row_classes)
    return _section("主要回撤段与归因", body)


def _reconciliation_section(detail: dict) -> str:
    reconciliation = detail.get("reconciliation")
    if not reconciliation:
        return ""
    status = reconciliation.get("status")
    status_label = {"error": "异常", "warning": "有提示"}.get(status, "通过")
    body = [f'<p class="{"error" if status == "error" else "note"}">'
            f"自检状态：{status_label}</p>"]
    rows = []
    row_classes = []
    for check in reconciliation.get("checks") or []:
        passed = check.get("passed")
        result = ("无样本" if passed is None else
                  '<span class="pass">通过</span>' if passed else
                  '<span class="warn">需复核</span>' if check.get("severity") == "info" else
                  '<span class="fail">重点复核</span>' if check.get("severity") == "warning" else
                  '<span class="fail">失败</span>')
        max_error = check.get("max_error")
        rows.append([
            esc(check.get("label")), result,
            "—" if max_error is None else f"{float(max_error):.3e}",
            esc(check.get("tolerance_label") or f"{float(check.get('tolerance') or 0):.1e}"),
            str(check.get("samples") or 0), esc(check.get("note") or "—"),
        ])
        failed = passed is False and check.get("severity") == "error"
        row_classes.append(["error"] * 6 if failed else None)
    body.append(_table(["检查", "结果", "最大误差", "容差", "样本", "说明"],
                       rows, row_classes))
    return _section("勾稽自检", "".join(body))


def _signal_funnel_section(detail: dict) -> str:
    funnel = detail.get("signal_funnel")
    if not funnel:
        return ""
    legacy = funnel.get("candidates") is None
    note = ("旧记录无名额分配事件：候选数/分配数留空；闸门拒绝与成交仍按现有明细统计。"
            if legacy else
            "候选与分配覆盖本 bar 至少一个 OPEN 候选的全部 bar（含单候选），"
            "因此两个比率同口径；名额→成交率 = 成交笔数 / 已分配订单数。")
    if funnel.get("fill_rate_scope_mismatch"):
        note += "本记录按旧口径落事件（仅竞争 bar），名额→成交率跨口径，已停用。"
    if funnel.get("fill_rate_over_one"):
        note += ("名额→成交率 >100%：同一名额因部分成交续跑/容量切片产生多笔成交，"
                 "分母是名额数、分子是成交笔数。")
    body = [f'<p class="note">{note}</p>']
    _alloc = funnel.get("allocation_rate")
    _fill = funnel.get("fill_rate")
    body.append(_table(
        ["竞争候选", "获得订单名额", "被名额闸门拒绝", "OPEN 买入成交",
         "分配率", "名额→成交率"],
        [[str(funnel.get("candidates") if funnel.get("candidates") is not None else "—"),
          str(funnel.get("allocated") if funnel.get("allocated") is not None else "—"),
          str(funnel.get("slot_rejected") or 0), str(funnel.get("open_fills") or 0),
          pct(_alloc), pct(_fill)]],
        [[None, None, "warn" if funnel.get("slot_rejected") else None, None,
          "warn" if _alloc is not None and _alloc < 0.999999 else None,
          ("error" if _fill is not None and _fill > 1.000001 else
           "warn" if _fill is not None and _fill < 0.999999 else None)]]))
    gate_rows = [
        [f"{esc(_gate_label(row.get('gate')))}"
         f'<span class="gate-code">{esc(row.get("gate"))}</span>',
         str(row.get("count") or 0)]
        for row in funnel.get("blocked_by_gate") or []
    ]
    if gate_rows:
        body.append("<h3>OPEN 拦截闸门分布</h3>")
        body.append(_table(["闸门", "拦截/拒绝次数"], gate_rows))
    counterfactuals = funnel.get("counterfactuals")
    if counterfactuals:
        body.append(
            '<p class="note">反事实仅统计 max_holdings / max_positions_full 拒绝的 OPEN；'
            "建仓基准 = 决策日之后第一个交易日的开盘价（T 日信号、T+1 开盘才是真实"
            "可成交点），终点为之后第 N 个交易日收盘；同一 (gate, 策略, 代码) 在 20 "
            "个交易日内的连续拒绝只保留首条，避免前向窗口重叠。只用于诊断，不改回测；"
            f"原始拒绝样本 {esc(counterfactuals.get('rejected_samples'))} 个，"
            f"去重后有效样本 {esc(counterfactuals.get('effective_samples'))} 个。</p>")
        groups = [("全部", counterfactuals.get("overall") or {})]
        groups.extend((counterfactuals.get("by_gate") or {}).items())
        forward_rows = []
        for name, horizons in groups:
            cells = [esc(name)]
            for horizon in ("5", "10", "20"):
                stat = horizons.get(horizon) or {}
                cells.append(
                    f"{int(stat.get('n') or 0)} / "
                    f'<span class="{cls(stat.get("mean"))}">'
                    f"{pct_signed(stat.get('mean'))}</span> / "
                    f'<span class="{cls(stat.get("median"))}">'
                    f"{pct_signed(stat.get('median'))}</span> / "
                    f"{pct(stat.get('win_rate'))}")
            forward_rows.append(cells)
        body.append(_table(
            ["范围", "5 日：样本 / 均值 / 中位 / 胜率",
             "10 日：样本 / 均值 / 中位 / 胜率",
             "20 日：样本 / 均值 / 中位 / 胜率"], forward_rows))
    return _section("OPEN 名额漏斗与反事实", "".join(body))


def _execution_audit_section(detail: dict) -> str:
    audit = detail.get("execution_audit")
    if not audit:
        return ""
    body = []
    slippage = (detail.get("cost_capacity") or {}).get("slippage") or {}
    if slippage.get("comparable_to_configured") is False:
        body.append('<p class="error">本记录缺少滑点前 ref_price，当前显示的是相对隐含'
                    "收盘价的偏离，不可用于检验配置滑点。</p>")
    rows = [
        ["成交笔数", str(audit.get("fills") or 0)],
        ["延期事件 / 延期率", f"{audit.get('defer_events') or 0} / {pct(audit.get('defer_rate'))}"],
        ["涨跌停延期", str(audit.get("price_limit_defer") or 0)],
        ["涨跌停放行（新股 fail-open）", str(audit.get("price_limit_allow") or 0)],
        ["无行情延期", str(audit.get("no_market_data_defer") or 0)],
        ["成交量延期", str(audit.get("volume_cap_defer") or 0)],
        ["限价未成交", str(audit.get("limit_not_filled") or 0)],
        ["限价未成交率 / 限价成交模型",
         "%s / %s" % (
             "—" if audit.get("limit_fill_unfilled_rate") is None
             else ("%.2f%%" % (audit.get("limit_fill_unfilled_rate") * 100)),
             "开启" if audit.get("limit_fill_enabled") else "关闭")],
        ["平均滑点（逐笔等权） / 中位 / P95 (bps)",
         "样本 %s：%s" % (
             audit.get("slippage_samples") or 0,
             " / ".join(
                 "—" if audit.get(k) is None else "%.2f" % audit.get(k)
                 for k in ("slippage_avg_bps", "slippage_median_bps",
                           "slippage_p95_bps")))],
        ["成交量缩量 / 缩量率",
         f"{audit.get('volume_cap_shrink') or 0} / {pct(audit.get('volume_reduction_ratio'))}"],
        ["金额上限命中订单 / 占唯一买单",
         f"{audit.get('amount_cap_hits') or 0} / {pct(audit.get('amount_cap_hit_rate'))}"],
        ["单仓预算守卫命中订单 / 占唯一买单",
         f"{audit.get('single_open_budget_hits') or 0} / {pct(audit.get('single_open_budget_hit_rate'))}"],
        ["在途过期", str(audit.get("pending_order_expired") or 0)],
        ["部分成交续跑 / 容量切片",
         f"{audit.get('partial_fill_carry') or 0} / {audit.get('capacity_slice') or 0}"],
    ]
    # 审计强调：偏离「按委托价全额即时成交」假设的项用金色，0 次不染色。
    audit_flags = {
        "涨跌停放行（新股 fail-open）": audit.get("price_limit_allow"),
        "无行情延期": audit.get("no_market_data_defer"),
        "成交量缩量 / 缩量率": audit.get("volume_cap_shrink"),
        "金额上限命中订单 / 占唯一买单": audit.get("amount_cap_hits"),
        "单仓预算守卫命中订单 / 占唯一买单": audit.get("single_open_budget_hits"),
        "在途过期": audit.get("pending_order_expired"),
    }
    row_classes = [[None, "warn" if audit_flags.get(row[0]) else None]
                   for row in rows]
    body.append(_table(["审计项", "次数 / 比率"], rows, row_classes))
    overlap = audit.get("cap_hit_overlap_note")
    if overlap:
        body.append(f'<p class="note">{esc(overlap)}</p>')
    limit_caliber = audit.get("limit_fill_caliber_note")
    if audit.get("limit_fill_enabled") and limit_caliber:
        body.append(f'<p class="note">{esc(limit_caliber)}</p>')
    slip_caliber = audit.get("slippage_caliber_note")
    if audit.get("slippage_samples") and slip_caliber:
        body.append(f'<p class="note">{esc(slip_caliber)}</p>')
    caliber = audit.get("backtest_fill_caliber_note")
    if caliber:
        body.append(f'<p class="note">{esc(caliber)}</p>')
    gap = audit.get("open_gap_histogram") or {}
    if gap.get("samples"):
        body.append("<h3>成交日开盘跳空（ref_price / 昨收）</h3>")
        body.append(_table(
            ["样本"] + [esc(label) for label in gap.get("labels") or []] + ["均值"],
            [[str(gap.get("samples"))]
             + [str(value) for value in gap.get("counts") or []]
             + [f'<span class="{cls(gap.get("mean"))}">'
                f"{pct_signed(gap.get('mean'))}</span>"]]))
    else:
        body.append(_empty("无 ref_price 与昨收配对样本，跳空分布不可计算"))
    return _section("成交假设审计", "".join(body))


def _participation_section(detail: dict) -> str:
    """每日参与率成交模型（成交现实性）：与详情页同口径。

    数据来自 ``validation_json["participation"]``（引擎 ``ParticipationBook.result()``
    原样冻结），报告只做格式化，不另算任何指标；未开启该模型的记录（或老记录）
    没有该键，整块不渲染。
    """
    stats = ((detail.get("record") or {}).get("validation") or {}).get("participation")
    if not isinstance(stats, dict) or not stats:
        return ""

    def _int(v: Any) -> str:
        if v is None or v == "":
            return "—"
        try:
            return f"{int(float(v)):,}"
        except (TypeError, ValueError):
            return "—"

    def _of(v: Any, unit: str, digits: int = 0) -> str:
        return "—" if v is None or v == "" else f"{num(v, digits)} {unit}"

    def _ratio(a: Any, b: Any) -> str:
        try:
            a_f, b_f = float(a), float(b)
        except (TypeError, ValueError):
            return "—"
        return pct(a_f / b_f) if b_f > 0 else "—"

    def _rng(prefix: str, digits: int = 3) -> str:
        return " / ".join(
            pct(stats.get(f"{prefix}{k}"), digits) for k in ("p50", "p90", "max"))

    gran = str(stats.get("intraday_granularity") or "")
    signals_total = stats.get("signals_total")
    sell_signals_total = stats.get("sell_signals_total")

    param_rows = [
        ["日级参与率", pct(stats.get("daily_participation_ratio"))],
        ["日内粒度 / bar 分摊比例",
         "%s / %s" % (esc({"5m": "5 分钟", "1m": "1 分钟"}.get(gran, gran or "—")),
                      pct(stats.get("participation_bar_share")))],
        ["单 bar 物理上限 k / 最小切片金额",
         "%s / %s" % (_of(stats.get("participation_bar_volume_factor"), "×", 2),
                      _of(stats.get("participation_min_slice_amount"), "元", 2))],
        ["残量最大顺延", _of(stats.get("participation_max_days"), "个交易日")],
    ]

    side_rows = [
        ["完成信号 / 完成率（笔）",
         "买入 %s / %s 笔（%s）" % (_int(stats.get("completed_signals")),
                                _int(signals_total),
                                _ratio(stats.get("completed_signals"), signals_total)),
         "卖出 %s / %s 笔（%s）" % (_int(stats.get("sell_completed_signals")),
                                _int(sell_signals_total),
                                _ratio(stats.get("sell_completed_signals"),
                                       sell_signals_total))],
        ["成交笔数 / 成交天数",
         "%s / %s" % (_int(stats.get("fill_trades")), _int(stats.get("fill_days"))),
         "%s / %s" % (_int(stats.get("sell_fill_trades")), _int(stats.get("sell_fill_days")))],
        ["平均成交天数",
         _of(stats.get("avg_fill_days"), "天", 2),
         _of(stats.get("sell_avg_fill_days"), "天", 2)],
        ["完成率（股数）", "—",
         _ratio(stats.get("sell_filled_qty"), stats.get("sell_requested_qty"))],
        ["成交股数", _of(stats.get("filled_qty"), "股"),
         _of(stats.get("sell_filled_qty"), "股")],
        ["残量过期（笔 / 股）",
         "%s / %s" % (_int(stats.get("expired_signals")), _int(stats.get("expired_qty"))),
         "%s / %s" % (_int(stats.get("sell_expired_signals")),
                      _int(stats.get("sell_expired_qty")))],
        ["作废（卖出/风控/清仓） / 不可卖",
         "%s 笔" % _int(stats.get("cancelled_signals")),
         "%s 笔 / %s 订单·日" % (_int(stats.get("sell_cancelled_signals")),
                              _int(stats.get("sell_blocked_days")))],
        ["跨日顺延信号", _of(stats.get("carried_signals"), "笔"),
         _of(stats.get("sell_carried_signals"), "笔")],
        ["逐日参与率 P50 / P90 / max",
         _rng("daily_participation_"),
         _rng("sell_daily_participation_")],
    ]

    missing = stats.get("missing_files") or {}
    missing_text = ("、".join("%s %s 只" % (esc(g), _int(n))
                            for g, n in missing.items())
                    if isinstance(missing, dict) and missing else "—")
    price_src = stats.get("price_source") or {}
    dirty_rows = [
        ["退化成交（无分钟数据）日 / 订单·日",
         "%s / %s" % (_int(stats.get("fallback_days")),
                      _int(stats.get("fallback_order_days")))],
        ["无分钟数据日（订单·日）", _int(stats.get("no_data_days"))],
        ["脏根跳过（订单·日 / 根）",
         "%s / %s" % (_int(stats.get("minute_slice_rejected_days")),
                      _int(stats.get("minute_slice_rejected_bars")))],
        ["当日额度用尽（买 / 卖，单·日）",
         "%s / %s" % (_int(stats.get("day_cap_exhausted")),
                      _int(stats.get("sell_day_cap_exhausted")))],
        ["成交价来源（vwap / ohlc4 / 开盘价）",
         "%s / %s / %s" % (_int(price_src.get("vwap")), _int(price_src.get("ohlc4")),
                          _int(price_src.get("open")))],
        ["缺失分钟文件", missing_text],
        ["未释放预留（笔）", _int(stats.get("open_reservations"))],
    ]
    dirty_flags = {
        "退化成交（无分钟数据）日 / 订单·日": stats.get("fallback_days"),
        "脏根跳过（订单·日 / 根）": stats.get("minute_slice_rejected_bars"),
        "当日额度用尽（买 / 卖，单·日）": stats.get("day_cap_exhausted"),
        "未释放预留（笔）": stats.get("open_reservations"),
    }
    dirty_classes = [[None, "warn" if dirty_flags.get(row[0]) else None]
                     for row in dirty_rows]

    body = [
        _table(["生效参数", "值"], param_rows),
        '<h3>买卖两侧的完成度与作废</h3>',
        _table(["指标", "买入（BUY）", "卖出（SELL）"], side_rows),
        '<h3>降级与脏数据观测</h3>',
        _table(["观测项", "计数"], dirty_rows, dirty_classes),
        f'<p class="note">{esc(stats.get("note") or "")}</p>'
        if stats.get("note") else "",
    ]
    return _section("每日参与率成交模型", "".join(body))


#: 退出原因中文（与详情页 Backtest.vue EXIT_REASON_LABEL 同词表）；
#: 未收录的原因码原样展示，不猜语义。
_EXIT_REASON_LABEL = {
    "stop_loss": "止损", "take_profit": "止盈", "trailing_stop": "移动止损",
    "time_stop": "时间止损", "corporate_action": "公司行为",
}
#: 只有这四类闸门有决策事件计数（公式 CLOSE 等退出没有「触发次数」）
_TRIGGER_COUNT_REASONS = ("stop_loss", "take_profit", "trailing_stop", "time_stop")


def _exit_reason_section(detail: dict) -> str:
    """退出归因（与详情页同口径：SELL.signal_name + FIFO 拆批，唯一真源）。

    数据取 detail["exit_reason_stats"]（详情接口现算，不改库结构），因此离线报告
    与页面看到的行/合计逐项一致：一行一原因，合计 = 已实现净利 = 100%。
    """
    stats = detail.get("exit_reason_stats") or {}
    reasons = stats.get("reasons") or []
    if not reasons:
        return ""
    total_pnl = stats.get("total_realized_pnl")
    rows: List[List[str]] = []
    classes: List[List[Optional[str]]] = []
    for r in reasons:
        reason = str(r.get("reason") or "")
        label = _EXIT_REASON_LABEL.get(reason)
        name = (f"{esc(label)}<span class='gate-code'>{esc(reason)}</span>"
                if label else esc(reason or "—"))
        share = r.get("share_of_realized_pnl")
        pnl = r.get("realized_pnl")
        if share is None and total_pnl:
            share = (float(pnl or 0) / float(total_pnl)) if total_pnl else None
        trigger = (r.get("trigger_events")
                   if reason in _TRIGGER_COUNT_REASONS else None)
        rows.append([
            name,
            "—" if trigger is None else str(trigger),
            "—" if r.get("sell_fills") is None else str(r.get("sell_fills")),
            str(r.get("closed_lots") or 0),
            money(pnl),
            pct(share) if share is not None else "—",
            pct_signed(r.get("avg_return")),
            f"{num(r.get('avg_holding_days'))} 天",
        ])
        classes.append([None, None, None, None, cls(pnl), None,
                        cls(r.get("avg_return")), None])
    rows.append([
        "<b>合计 = 已实现净利</b>",
        "—" if stats.get("total_trigger_events") is None
        else str(stats.get("total_trigger_events")),
        "—" if stats.get("total_sell_fills") is None else str(stats.get("total_sell_fills")),
        str(stats.get("total_closed_lots") or 0),
        money(stats.get("total_realized_pnl")),
        "100.00%" if total_pnl is not None else "—",
        pct_signed(stats.get("total_avg_return")),
        (f"{num(stats.get('total_avg_holding_days'))} 天"
         if stats.get("total_avg_holding_days") is not None else "—"),
    ])
    classes.append([None] * 8)
    body = [
        _table(["退出原因", "触发次数", "归因成交笔数", "FIFO 平仓批次",
                "已实现净利", "占已实现净利", "平均净收益", "平均持仓（自然日）"],
               rows, classes),
        '<p class="note">归因以每笔卖出成交的 signal_name 为唯一真源（不用闸门事件与'
        "成交做时间窗口匹配），已实现净利按 FIFO 逐笔匹配（佣金/印花税/过户费按股"
        "分摊到买卖两端），与「已实现净利」指标同源；各原因之和 = 合计 = 100.00%。"
        "触发次数只统计风控闸门事件（公式 CLOSE 等退出显示「—」），归因成交笔数按"
        "SELL 成交笔数计，FIFO 平仓批次按买入批次拆分计，两者不必相等。"
        "合计行的触发次数只累加上述出货方向（止损/止盈/移动止损/时间止损），"
        "可逐行相加。</p>",
    ]
    if stats.get("all_gate_events") is not None:
        # 全部闸门事件单列：避免读者把拦截类（成交量/名额/风控拦截）事件当成退出触发
        body.append(
            f'<p class="note">全部闸门事件 {int(stats.get("all_gate_events") or 0)} 条'
            "（含拦截类事件，如成交量闸门/名额分配/风控拦截），不计入上表「触发次数」"
            "合计；该数等于本记录 backtest_decision_events 中带闸门标记的事件数。</p>")
    return _section("退出归因", "".join(body))


def _data_quality_section(detail: dict) -> str:
    """数据质量（与详情页「🧹 数据质量」卡同口径：只观测，不影响回测结果）。

    数据取 record.data_quality（回测时落库的 data_quality_json），含逐周期
    覆盖率/缺根/剔除假 bar、空日三分类与首根 bar 推断的上市日（仅诊断）。
    """
    dq = (detail.get("record") or {}).get("data_quality") or {}
    if not dq:
        return ""
    summary = dq.get("summary") or {}
    window = dq.get("window") or {}
    body = [
        f'<p class="note">窗口 {esc(window.get("start"))} ~ {esc(window.get("end"))}：'
        "取数覆盖率 / 缺根 / 剔除假 bar，只观测不影响回测。</p>",
        _table(
            ["覆盖率", "有数据股票", "缺根", "剔除伪影价", "剔除无成交假 bar"],
            [[pct(summary.get("coverage_ratio")),
              f'{dq.get("stocks_with_data") or 0}/{dq.get("requested_stocks") or 0}',
              str(summary.get("missing_bars") or 0),
              str(summary.get("dropped_artifact_bars") or 0),
              str(summary.get("dropped_no_trade_bars") or 0)]]),
    ]
    periods = dq.get("periods") or {}
    if periods:
        rows = [[
            esc(p), str(q.get("union_bars") or 0), str(q.get("expected_bars") or 0),
            str(q.get("kept_bars") or 0), str(q.get("missing_bars") or 0),
            pct(q.get("coverage_ratio")), str(q.get("dropped_artifact_bars") or 0),
            str(q.get("dropped_no_trade_bars") or 0),
        ] for p, q in periods.items()]
        body.append(_table(
            ["周期", "池并集", "应有", "实有", "缺根", "覆盖率",
             "伪影剔除", "假 bar 剔除"], rows))
        # 空日三分类（窗口内没有任何股票有 bar 的日期）：区分休市/全停牌/未发布，
        # 是「缺根」里最容易被误读成数据缺失的一块。
        empty_rows = []
        for p, q in periods.items():
            ec = (q or {}).get("empty_day_classification") or {}
            if not ec:
                continue
            samples = "、".join(
                f'{s.get("day")}（{s.get("kind")}）' for s in (ec.get("samples") or [])[:5])
            empty_rows.append([
                esc(p), str(ec.get("non_trading_days") or 0),
                str(ec.get("all_halted_days") or 0),
                str(ec.get("not_published_days") or 0), esc(samples or "—"),
            ])
        if empty_rows:
            body.append("<h3>空日分类（窗口内无任何标的 bar 的日期）</h3>")
            body.append(_table(
                ["周期", "非交易日", "全停牌日", "未发布日", "样例（前 5）"],
                empty_rows))
    missing = dq.get("missing_stocks") or []
    if missing:
        body.append(
            f'<p class="note">整只无行情（{len(missing)}）：'
            f'{esc("、".join(missing[:20]))}{" 等" if len(missing) > 20 else ""}</p>')
    listing = dq.get("listing_inferred") or {}
    if listing:
        dates = listing.get("dates") or {}
        preview = "、".join(f"{k} {v}" for k, v in list(dates.items())[:10])
        body.append(
            f'<p class="note">上市日推断（{esc(listing.get("source") or "first_bar")}，'
            f'共 {len(dates)} 只）：{esc(preview or "—")}'
            f'{" 等" if len(dates) > 10 else ""}。'
            f'{esc(listing.get("note") or "")}</p>')
    return _section("数据质量", "".join(body))


def _overview(detail: dict) -> str:
    rec = detail.get("record") or {}
    ev = detail.get("evaluations") or {}
    ca = detail.get("crisis_alpha") or {}
    ca_data = ca.get("data") or {}
    q = ca_data.get("quadrant") or {}
    cards = [
        _kpi("总收益", pct(ev.get("total_return")), value_cls=cls(ev.get("total_return"))),
        _kpi("年化收益", pct(ev.get("annual_return")), value_cls=cls(ev.get("annual_return"))),
        _kpi("最大回撤", pct(ev.get("max_drawdown")), value_cls="neg"),
        _kpi("夏普比率", num(ev.get("sharpe_ratio")), value_cls=""),
        _kpi("年化波动率", pct(ev.get("volatility"))),
        _kpi("卡玛比率", num(ev.get("calmar_ratio"))),
    ]
    if ca.get("status") == "completed":
        cards.append(_kpi("危机Alpha占比", pct(q.get("alpha_ratio")),
                          sub=esc(ca_data.get("alpha_rating") or ""),
                          value_cls=cls(q.get("alpha_ratio"))))
    mr = detail.get("market_regime") or {}
    strategy_name = (
        ca_data.get("strategy_name")
        or ((mr.get("data") or {}).get("meta") or {}).get("strategy_name")
        or "")
    # P0 名额分配口径：与详情页报告头同一标记；旧记录缺指纹则标不可比
    rank_version = detail.get("open_rank_version")
    rank_mode = detail.get("open_rank_mode")
    rank_stale = detail.get("open_rank_stale")
    rank_text = ""
    if rank_version or rank_stale:
        mode_label = {
            "code_order": "到达顺序（池内代码升序）",
            "random": "随机（固定种子）",
            "industry": "行业强弱排序",
            "signal_strength": "信号强度排序",
        }.get(rank_mode or "", str(rank_mode or "未记录"))
        rank_text = (
            f"　名额口径：{esc(mode_label)}"
            + (f"（{esc(rank_version)}）" if rank_version else "（口径未记录）")
            + ("，旧记录不可比" if rank_stale else ""))
    caliber_bits = []
    _legacy_calibers = []
    liq = detail.get("liquidity_caliber")
    if liq:
        if liq == "prev5d_avg":
            caliber_bits.append("流动性 prev5d_avg（前5日均量，严格不含成交日）")
        else:
            caliber_bits.append("流动性 same_day_bar（成交当根 bar 全天量）")
            _legacy_calibers.append("流动性")
    slip = detail.get("slippage_caliber")
    if slip:
        if slip == "prev5d_avg":
            caliber_bits.append("滑点 prev5d_avg（前5日均量，严格不含成交日）")
        else:
            caliber_bits.append("滑点 same_day_bar（成交当根 bar 全天量）")
            _legacy_calibers.append("滑点")
    if _legacy_calibers:
        # 口径释义（2026-12-08 核查）：same_day_bar 的分母含成交日全天量，对
        # 「开盘成交」而言是轻度未来信息；但它只喂成交量闸门与自适应滑点，
        # 对应开关关闭时对结果零影响，故必须写清「是否真正生效」。
        caliber_bits.append(
            "／".join(_legacy_calibers) + "为旧口径（分母含成交日全天量）："
            "仅当成交量闸门/自适应滑点开启时才影响结果，且方向偏乐观")
    cap_ver = detail.get("capacity_model_version")
    if cap_ver:
        caliber_bits.append(f"容量模型 {esc(cap_ver)}")
    # 时点股票池（PIT，J7）：报告需自证「是否按历史成分回测」，否则跨口径记录无法识别
    pit = detail.get("pool_timeline") or {}
    if pit:
        if pit.get("enabled"):
            src = {"run_override": "本次回测覆盖",
                   "portfolio": "跟随组合"}.get(pit.get("source") or "")
            digest = str(pit.get("digest") or "")[:8]
            count = int(pit.get("interval_count") or 0)
            if count <= 0:
                # 开了但没有历史区间 = 全程 fail-open，结果等同旧口径，必须写明
                caliber_bits.append(
                    "时点股票池：开但无历史成分区间（等同旧口径，需先导入成分表）")
            else:
                cov = pit.get("coverage_from")
                # 口径（2026-12-24）：四态互不合并——month_end_snapshot 是「月末
                # 快照反推调样日」的已知口径（时滞是已知代价），只有都给不出线索
                # 才是口径未知，且不得静默当成完整区间。
                quality = {
                    "complete": "，完整区间口径（纳入/调出日齐全）",
                    "tq_snapshot": "，TQ 同步推算口径（按同步日开区间、消失日闭合）",
                    "month_end_snapshot": "，月末快照推算口径（调样日存在时滞）",
                    "in_date_only": "，仅纳入日口径（已调出的老成分仍按在池处理）",
                }.get(pit.get("quality"), "，口径未知")
                caliber_bits.append(
                    "时点股票池：开（%d 段成分区间%s%s%s%s）" % (
                        count,
                        (f"，覆盖自 {esc(cov)}" if cov else ""),
                        (f"，digest {esc(digest)}" if digest else ""),
                        (f"，{esc(src)}" if src else ""),
                        quality))
        else:
            caliber_bits.append("时点股票池：关（按当前成分）")
    # 口径待更新：与详情页同一判定（容量模型 v1 / 流动性 / 滑点 三维），
    # 并给出重跑建议——只写「不可混比」用户不知道下一步该做什么。
    old_dims = []
    if (detail.get("capacity_model_version") or "v1") == "v1":
        old_dims.append("容量模型 v1")
    if (detail.get("liquidity_caliber") or "same_day_bar") != "prev5d_avg":
        old_dims.append("流动性 same_day_bar")
    if (detail.get("slippage_caliber") or "same_day_bar") != "prev5d_avg":
        old_dims.append("滑点 same_day_bar")
    if old_dims:
        caliber_bits.append(
            "口径待更新：" + esc(" / ".join(old_dims))
            + "（不可与新口径结果混比；需可比请用 prev5d_avg 重跑）")
    elif rec.get("caliber_stale"):
        caliber_bits.append("口径待更新（旧记录，不可混比）")
    meta = (
        f'<div class="meta"><b>{esc(rec.get("name"))}</b>'
        f'（记录 #{rec.get("id")}）　{esc(rec.get("start_date"))} ~ '
        f'{esc(rec.get("end_date"))}'
        + (f'　策略：{esc(strategy_name)}' if strategy_name else "")
        + f'　基准：{esc(ca.get("benchmark_name") or mr.get("benchmark_name") or "—")}'
        + rank_text
        + (f'<div class="gen">口径：{esc(" ｜ ".join(caliber_bits))}</div>'
           if caliber_bits else "")
        + f'<div class="gen">报告生成时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'
        "（离线单文件，数字与平台详情接口同源）</div></div>"
    )
    # 回测告警（行情跳过/公式报错/输出线缺失/区间零信号）——置顶，解释"为什么没有交易"
    warning_block = ""
    warnings = rec.get("warnings") or []
    if warnings:
        items = "".join(f"<li>{esc(w)}</li>" for w in warnings)
        warning_block = (
            '<div class="spb"><div class="spb-t">'
            f'⚠️ 回测告警 {len(warnings)} 项'
            "<span>（回测已完成，但可能存在行情数据或信号问题）</span></div>"
            f"<ul>{items}</ul></div>"
        )
    return meta + warning_block + '<div class="kpi-grid">' + "".join(cards) + "</div>" + (
        '<p class="note">口径：年化收益/最大回撤/卡玛按日历天折算（365.25 天/年），'
        "夏普/索提诺按「年化收益扣减 2% 无风险利率 ÷ 年化波动率」计算；与按 252 "
        "交易日折算的结果会有小幅差异（示例：同一条记录年化 34.03% 对 34.25%）。</p>"
    )


def _ca_nav_chart(d: dict) -> Optional[Tuple[str, dict]]:
    nav = d.get("nav") or {}
    dates, strategy, benchmark = nav.get("dates"), nav.get("strategy"), nav.get("benchmark")
    if not dates or not strategy:
        return None
    series = [{
        "name": "策略净值", "type": "line", "data": strategy,
        "showSymbol": False, "color": _RED, "yAxisIndex": 0,
    }]
    if benchmark:
        series.append({
            "name": "基准净值", "type": "line", "data": benchmark,
            "showSymbol": False, "color": "#4a7ec4", "yAxisIndex": 1,
        })
    option = {
        "tooltip": {"trigger": "axis"},
        "legend": {"bottom": 0},
        "grid": {"left": 74, "right": 92, "top": 34, "bottom": 46},
        "xAxis": {"type": "category", "data": dates, "boundaryGap": False,
                  "axisLabel": {"formatter": "__DATEFMT__", "fontSize": 11}},
        "yAxis": [
            # 左轴=策略净值、右轴=基准净值：两者量级差异大时同一刻度会把曲线压平；
            # 轴名均竖排居中，避免顶部横排被裁切
            {"type": "value", "scale": True, "name": "策略净值",
             "nameLocation": "middle", "nameRotate": 90, "nameGap": 54,
             "nameTextStyle": {"fontSize": 12}, "axisLabel": {"fontSize": 11}},
            {"type": "value", "scale": True, "name": "基准净值", "position": "right",
             "nameLocation": "middle", "nameRotate": 90, "nameGap": 54,
             "nameTextStyle": {"fontSize": 12}, "axisLabel": {"fontSize": 11},
             "splitLine": {"show": False}},
        ],
        "series": series,
    }
    return "chart-ca-nav", option


def _ca_scatter_chart(d: dict) -> Optional[Tuple[str, dict]]:
    weeks = d.get("weekly_detail") or []
    data = [(float(w["基准收益"]), float(w["策略收益"]))
            for w in weeks if w.get("基准收益") is not None and w.get("策略收益") is not None]
    if not data:
        return None
    option = {
        "tooltip": {"trigger": "item", "formatter": "基准 {c}"},
        # 轴名放轴中点（nameLocation=middle）：默认 'end' 会把「策略周收益」挤在左上角被
        # 裁切；grid 手动让出轴名与刻度的空间（containLabel 不再兜底，避免双重挤压）。
        "grid": {"left": 68, "right": 40, "top": 34, "bottom": 58},
        "xAxis": {"type": "value", "name": "基准周收益(%)", "scale": True,
                  "nameLocation": "middle", "nameGap": 30,
                  "nameTextStyle": {"fontSize": 12},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "yAxis": {"type": "value", "name": "策略周收益(%)", "scale": True,
                  "nameLocation": "middle", "nameGap": 46,
                  "nameTextStyle": {"fontSize": 12},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": [{
            "type": "scatter", "symbolSize": 8,
            "data": [[round(x * 100, 2), round(y * 100, 2)] for x, y in data],
            "itemStyle": {"color": "rgba(192,57,43,.55)"},
            "markLine": {"silent": True, "symbol": "none",
                         "data": [{"xAxis": 0}, {"yAxis": 0}],
                         "lineStyle": {"type": "dashed", "color": "#9ca3af"}},
        }],
    }
    return "chart-ca-scatter", option


def _ca_corr_chart(d: dict) -> Optional[Tuple[str, dict]]:
    rc = d.get("rolling_corr") or []
    ec = d.get("expanding_corr") or []
    if not rc:
        return None
    dates = []
    seen = set()
    for p in list(ec) + list(rc):
        if p.get("date") not in seen:
            seen.add(p["date"])
            dates.append(p["date"])
    pos = {v: i for i, v in enumerate(dates)}
    early = [None] * len(dates)
    for p in ec:
        early[pos[p["date"]]] = p.get("value")
    roll = [None] * len(dates)
    for p in rc:
        roll[pos[p["date"]]] = p.get("value")
    option = {
        # 四位小数：JSON 不能放函数，boot 里把 '__FMT4__' 替换成数值格式化函数
        "tooltip": {"trigger": "axis", "valueFormatter": "__FMT4__"},
        "legend": {"bottom": 0, "itemGap": 18,
                   "data": ["扩展窗口相关（不足52周）", "滚动52周相关"]},
        "grid": {"left": 72, "right": 64, "top": 34, "bottom": 46},
        "xAxis": {"type": "category", "data": dates, "boundaryGap": False,
                  "axisLabel": {"formatter": "__DATEFMT__", "fontSize": 11}},
        # 轴名放轴中点并竖排：默认 nameLocation='end' 会把「相关系数」挤到左上角被裁切
        "yAxis": {"type": "value", "name": "相关系数",
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 52,
                  "nameTextStyle": {"fontSize": 12}, "min": -1, "max": 1,
                  "interval": 0.25,
                  "axisLabel": {"fontSize": 11},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": [
            {"name": "扩展窗口相关（不足52周）", "type": "line", "data": early,
             "showSymbol": False, "connectNulls": True,
             "lineStyle": {"color": "#9ca3af", "width": 1.4, "type": "dashed"},
             "itemStyle": {"color": "#9ca3af"}},
            {"name": "滚动52周相关", "type": "line", "data": roll,
             "showSymbol": False, "connectNulls": False, "z": 3,
             "lineStyle": {"color": "#4a7ec4", "width": 2.2},
             "itemStyle": {"color": "#4a7ec4"},
             # 与详情页一致：面积渐变 + 末端标注（四位小数）+ 0 轴以下对冲区
             "areaStyle": {"origin": 0, "color": {
                 "type": "linear", "x": 0, "y": 0, "x2": 0, "y2": 1,
                 "colorStops": [
                     {"offset": 0, "color": "rgba(74,126,196,0.30)"},
                     {"offset": 1, "color": "rgba(74,126,196,0.02)"},
                 ]}},
             "endLabel": {"show": True, "color": "#4a7ec4", "fontSize": 11,
                          "distance": 6, "formatter": "__FMT4P__"},
             "markArea": {
                 "silent": True,
                 "itemStyle": {"color": "rgba(30,126,79,0.06)"},
                 "label": {"show": True, "position": "insideBottomLeft",
                           "color": "rgba(30,126,79,0.85)", "fontSize": 11,
                           "formatter": "0 轴以下：反向对冲区"},
                 "data": [[{"yAxis": -1}, {"yAxis": 0}]]}},
        ],
    }
    return "chart-ca-corr", option


def _ca_multi_chart(d: dict) -> Optional[Tuple[str, dict]]:
    rows = d.get("multi_bench") or []
    if not rows:
        return None
    option = {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        # left 需让出竖排轴名（nameGap 46）：containLabel 只兜轴刻度，不兜轴名
        "grid": {"left": 56, "right": 24, "top": 24, "bottom": 40, "containLabel": True},
        "xAxis": {"type": "category",
                  "data": [r["name"] + ("（主）" if r.get("is_main") else "") for r in rows]},
        # 竖排居中：默认 'end' 会把「危机Alpha占比」挤在左上角被裁切
        "yAxis": {"type": "value", "name": "危机Alpha占比",
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 46,
                  "nameTextStyle": {"fontSize": 12},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": [{"type": "bar", "barMaxWidth": 40,
                    "data": [{"value": round(r.get("alpha_ratio", 0) * 100, 2),
                              "itemStyle": {"color": _RED if r.get("is_main") else "#f0a429"}}
                             for r in rows]}],
    }
    return "chart-ca-multi", option


def _ca_annual_bar(d: dict) -> Optional[Tuple[str, dict]]:
    rows = d.get("annual") or []
    if not rows:
        return None
    option = {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        # left 需让出竖排轴名（nameGap 42），否则打印时左侧轴名被画布裁掉
        "grid": {"left": 56, "right": 24, "top": 24, "bottom": 40, "containLabel": True},
        "xAxis": {"type": "category",
                  "data": [f"{r['年份']}{'*' if not r.get('完整') else ''}" for r in rows]},
        # 竖排居中，避免「危机Alpha」轴名与顶部刻度重叠
        "yAxis": {"type": "value", "name": "危机Alpha",
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 42,
                  "nameTextStyle": {"fontSize": 12},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": [{"type": "bar", "barMaxWidth": 34,
                    "data": [{"value": (round(r["危机Alpha"] * 100, 2)
                                         if r.get("危机Alpha") is not None else None),
                              "itemStyle": {"color": ("#9ca3af" if r.get("危机Alpha") is None
                                                      else _RED if r["危机Alpha"] * 100 >= 85 else "#f0a429")}}
                             for r in rows]}],
    }
    return "chart-ca-annual", option


def _crisis_section(detail: dict, charts: List[Tuple[str, dict]]) -> str:
    ca = detail.get("crisis_alpha")
    title = "一、危机Alpha 防守专项"
    if ca is None:
        return _section(title, _empty("本次回测未计算危机 Alpha 专项"))
    if ca.get("status") != "completed":
        return _section(title, _empty(f"专项状态：{esc(ca.get('status'))}；{esc(ca.get('error') or '')}"))
    d = ca.get("data") or {}
    q = d.get("quadrant") or {}
    body = []

    # 一、核心结论
    cards = "".join([
        _kpi("危机评级", esc(d.get("alpha_rating") or "—"), "基准下跌周中的综合表现"),
        _kpi("危机Alpha占比", pct(q.get("alpha_ratio")), "（逆势上涨 + 跌得少）/ 基准下跌周",
             cls(q.get("alpha_ratio"))),
        _kpi("危机周胜率", pct(q.get("hit_rate", q.get("up_rate"))),
             f"样本 {q.get('n_crisis', 0)} 周"),
        _kpi("跟跌比", pct(q.get("follow_ratio"))),
        _kpi("下跌周策略均值", pct(q.get("down_avg_s")), f"基准 {pct(q.get('down_avg_b'))}",
             cls(q.get("down_avg_s"))),
    ])
    body.append("<h3>1.1 核心结论</h3>")
    body.append(f'<div class="kpi-grid">{cards}</div>')

    # 二、产品与基准走势
    c = _ca_nav_chart(d)
    if c:
        charts.append(c)
        body.append("<h3>1.2 产品与基准走势</h3>" + _chart(c[0], 320))

    # 三、四档分类
    cats = ["逆势上涨", "跌得少", "跟着跌", "跌更多"]
    counts = q.get("counts") or {}
    avg_ret = q.get("avg_ret") or {}
    avg_bench = q.get("avg_bench") or {}
    cat_rows, cat_cls = [], []
    for cat in cats:
        # b 取分档基准均值（缺该字段的历史记录回退到 down_avg_b 之外仅在
        # 合计行使用；此处缺失即显示 —，不再误填策略均值）。
        b = avg_bench.get(cat)
        s = avg_ret.get(cat)
        cat_rows.append([
            esc(cat), str(counts.get(cat, 0)),
            pct_signed(b), pct_signed(s),
            pct_signed(s - b) if s is not None and b is not None else "—",
        ])
        cat_cls.append([None, None, cls(b), cls(s),
                        cls(s - b) if s is not None and b is not None else None])
    total_s = q.get("down_avg_s")
    total_b = q.get("down_avg_b")
    cat_rows.append(["危机Alpha合计", str(q.get("n_down", 0)),
                     pct_signed(total_b), pct_signed(total_s),
                     pct_signed(total_s - total_b) if total_s is not None and total_b is not None else "—"])
    cat_cls.append([None, None, cls(total_b), cls(total_s),
                    cls(total_s - total_b) if total_s is not None and total_b is not None else None])
    body.append("<h3>1.3 危机Alpha四档分类</h3>")
    body.append(_table(["分类", "周数", "基准平均", "策略平均", "超额"],
                       cat_rows, cat_cls))

    # 四、极端下跌周 TOP
    top = d.get("extreme_top") or []
    if top:
        top_rows, top_cls = [], []
        for e in top:
            top_rows.append([esc(e.get("日期")), pct_signed(e.get("基准")),
                             pct_signed(e.get("策略")), pct_signed(e.get("超额")),
                             esc(e.get("分类"))])
            top_cls.append([None, cls(e.get("基准")), cls(e.get("策略")), cls(e.get("超额")), None])
        body.append(f"<h3>1.4 极端下跌周 TOP{len(top)}</h3>")
        body.append(_table(["日期", "基准", "策略", "超额", "分类"], top_rows, top_cls))

    # 五、全周期四象限
    c = _ca_scatter_chart(d)
    if c:
        charts.append(c)
        body.append("<h3>1.5 全周期四象限分布</h3>" + _chart(c[0], 420))

    # 六、深度回撤事件
    events = d.get("deep_dd_events") or []
    if events:
        ev_rows = []
        for e in events:
            # 与前端「缠论投研 → 深度回撤事件独立性」表保持同口径（6 列）：
            # 期间最大回撤恒等于基准涨跌（区间按基准回撤切分，终点即谷底），
            # 属重复列；天数前端也不展示。数据层 max_dd 字段保留（测试/审计在用）。
            ev_rows.append([
                esc(e.get("start")), esc(e.get("end")),
                pct_signed(e.get("benchmark_ret")), pct_signed(e.get("strategy_ret")),
                pct_signed(e.get("excess")), esc(e.get("verdict")),
            ])
        body.append("<h3>1.6 深度回撤事件独立性</h3>")
        body.append(_table(["起点", "终点", "基准涨跌", "策略涨跌", "超额", "判定"],
                           ev_rows))

    # 七、多宽基一致性
    multi = d.get("multi_bench") or []
    if multi:
        mb_rows, mb_cls = [], []
        for r in multi:
            mb_rows.append([esc(r["name"]) + ("（主）" if r.get("is_main") else ""),
                            str(r.get("n_down", 0)), pct(r.get("alpha_ratio")),
                            pct(r.get("up_rate"))])
            mb_cls.append([None, None, cls(r.get("alpha_ratio")), None])
        body.append("<h3>1.7 多宽基一致性</h3>")
        body.append(_table(["基准", "下跌周数", "危机Alpha", "逆势上涨比例"], mb_rows, mb_cls))
        c = _ca_multi_chart(d)
        if c:
            charts.append(c)
            body.append(_chart(c[0], 280))

    # 八、月度视角
    monthly = d.get("monthly") or {}
    states = monthly.get("states") or {}
    ms_rows, ms_cls = [], []
    for s in ["大涨", "小涨", "小跌", "大跌"]:
        st = states.get(s)
        if not st:
            continue
        ms_rows.append([esc(s), str(st.get("n", 0)), pct_signed(st.get("b_avg")),
                        pct_signed(st.get("s_avg")), pct1(st.get("win_rate"))])
        ms_cls.append([None, None, cls(st.get("b_avg")), cls(st.get("s_avg")), None])
    big_down = monthly.get("big_down") or []
    body.append("<h3>1.8 月度视角</h3>")
    body.append(_table(["市场状态", "月数", "基准月均", "策略月均", "正收益比例"],
                       ms_rows, ms_cls) if ms_rows else "")
    if big_down:
        bd_rows, bd_cls = [], []
        for r in big_down:
            bd_rows.append([esc(r.get("日期")), pct_signed(r.get("基准")),
                            pct_signed(r.get("策略"))])
            bd_cls.append([None, cls(r.get("基准")), cls(r.get("策略"))])
        body.append('<p class="note">大跌月明细（基准月跌 ≥5%）</p>')
        body.append(_table(["月份", "基准", "策略"], bd_rows, bd_cls))
    body.append(f'<p class="note">下跌月份共 {pct1(monthly.get("hedge_ratio"))} 实现危机对冲（月度口径）。</p>')

    # 九、动态相关性与年度趋势
    c = _ca_corr_chart(d)
    if c:
        charts.append(c)
        body.append("<h3>1.9 动态相关性与年度趋势</h3>" + _chart(c[0], 300))
    annual = d.get("annual") or []
    if annual:
        an_rows, an_cls = [], []
        for r in annual:
            an_rows.append([f"{r.get('年份')}{'*' if not r.get('完整') else ''}",
                            str(r.get("下跌周", 0)),
                            "无样本" if r.get("危机Alpha") is None else pct(r.get("危机Alpha")),
                            pct_signed(r.get("策略收益")), pct_signed(r.get("基准收益"))])
            an_cls.append([None, None, cls(r.get("危机Alpha")),
                           cls(r.get("策略收益")), cls(r.get("基准收益"))])
        body.append(_table(["年度", "下跌周", "危机Alpha", "策略收益", "基准收益"],
                           an_rows, an_cls))
        body.append('<p class="note">标 * 的年度为数据区间首尾的非完整年度（有效收益周不足 40 周）。</p>')
        c = _ca_annual_bar(d)
        if c:
            charts.append(c)
            body.append(_chart(c[0], 280))

    # 十、代价检验
    cost = d.get("cost") or {}
    cost_rows = [
        ["上涨周拖后腿比例", pct(cost.get("drag"))],
        ["上涨周同步上涨比例", pct(cost.get("sync_up"))],
        ["收益弹性比", num(cost.get("elasticity"))],
        ["下尾相关（下跌周内）", "—" if cost.get("tail_corr") is None else num(cost.get("tail_corr"))],
        ["Q1分位相关（最差25%周）", "—" if cost.get("q1_corr") is None else num(cost.get("q1_corr"))],
        ["上涨周数", str(cost.get("n_up", 0))],
    ]
    if cost:
        body.append("<h3>1.10 代价检验（上涨周表现）</h3>")
        body.append(_table(["指标", "数值"], cost_rows, [[None, None]] * len(cost_rows)))

    # 十一、综合危机保护评分
    score = d.get("score") or {}
    dims = score.get("dimensions") or []
    if dims:
        dim_rows, dim_cls = [], []
        for dim in dims:
            dim_rows.append([esc(dim.get("维度")), esc(dim.get("类型")),
                             pct(dim.get("权重")), num(dim.get("得分")),
                             esc(dim.get("评级")), num(dim.get("贡献"))])
            dim_cls.append([None, None, None, cls(dim.get("得分")), None, cls(dim.get("贡献"))])
        dim_rows.append(["综合评分", "", "", num(score.get("total_score")),
                         esc(score.get("rating")), ""])
        dim_cls.append([None, None, None, None, None, None])
        body.append("<h3>1.11 综合危机保护评分</h3>")
        body.append(_table(["维度", "类型", "权重", "得分", "评级", "贡献"], dim_rows, dim_cls))

    # 十二、全部下跌周明细
    down = d.get("down_weeks") or []
    if down:
        dn_rows, dn_cls = [], []
        for r in down:
            dn_rows.append([esc(r.get("日期")), pct_signed(r.get("基准收益")),
                            pct_signed(r.get("策略收益")), pct_signed(r.get("超额")),
                            esc(r.get("分类"))])
            dn_cls.append([None, cls(r.get("基准收益")), cls(r.get("策略收益")),
                           cls(r.get("超额")), None])
        body.append(f"<h3>1.12 全部下跌周明细（{len(down)} 周）</h3>")
        body.append(f'<div class="scroll-tbl">{_table(["日期", "基准", "策略", "超额", "分类"], dn_rows, dn_cls)}</div>')
    return _section(title, "".join(body))


_STATE_ORDER = ("bull", "bear", "range", "rebound")


def _regime_states(d: dict) -> str:
    rt = d.get("regime_table") or {}
    rows, row_cls = [], []
    for k in _STATE_ORDER:
        r = rt.get(k)
        if not r:
            continue
        rows.append([
            esc(r.get("label_cn")), str(r.get("weeks", 0)), pct1(r.get("ratio")),
            pct_signed(r.get("strategy_return")),
            pct_signed(r.get("benchmark_return")),
            pct_signed(r.get("excess_return")),
            pct1(r.get("win_rate")), pct(r.get("max_drawdown")),
            f"{num(r.get('turnover'))}x", pct1(r.get("cost_ratio")),
        ])
        row_cls.append([None, None, None, cls(r.get("strategy_return")),
                        None, cls(r.get("excess_return")), None, "neg",
                        None, None])
    return _table(
        ["市场状态", "周数", "占比", "策略收益", "基准收益", "超额",
         "周胜率", "最大回撤", "换手（双边）", "成本/日均总资产"], rows, row_cls)


def _opportunity(d: dict) -> str:
    o = d.get("opportunity") or {}
    cards = "".join([
        _kpi("趋势上涨周数", str(o.get("n_bull_weeks", 0))),
        _kpi("上涨捕获率", pct1(o.get("up_capture"))),
        _kpi("踏空比例", pct1(o.get("miss_ratio"))),
    ])
    big = o.get("big_up_tests") or []
    tables = ""
    if big:
        tables = _table(
            ["基准大涨阈值", "次数", "策略平均", "基准平均", "策略胜率"],
            [[f"≥ +{round(float(t['threshold']) * 100)}%", str(t.get("n", 0)),
              pct_signed(t.get("avg_strategy")), pct_signed(t.get("avg_benchmark")),
              pct1(t.get("win_rate"))] for t in big])
    cats = o.get("cats") or {}
    if cats:
        tables += _table(
            ["上涨分类", "次数", "策略平均收益"],
            [[esc(name), str(c.get("count", 0)), pct_signed(c.get("avg_strategy"))]
             for name, c in cats.items()])
    return f'<div class="kpi-grid">{cards}</div>{tables}'


def _rebound(d: dict) -> str:
    rb = d.get("rebound") or {}
    cards = "".join([
        _kpi("反弹段数", str(rb.get("n_segments", 0))),
        _kpi("平均反弹弹性", num(rb.get("avg_elasticity"))),
    ])
    segs = rb.get("segments") or []
    table = ""
    if segs:
        rows = []
        for s in segs:
            rows.append([
                esc(s.get("start_date")), esc(s.get("trough_date")),
                esc(s.get("end_date")), str(s.get("weeks", 0)),
                pct_signed(s.get("benchmark_rebound_pct")),
                pct_signed(s.get("strategy_rebound_pct")),
                f"{num(s.get('elasticity'))}x",
                (f"{s.get('benchmark_recover_days')}天"
                 if s.get("benchmark_recovered") else "未收复"),
                (f"{s.get('strategy_recover_days')}天"
                 if s.get("strategy_recovered") else "未收复"),
            ])
        table = _table(
            ["起点", "谷底", "终点", "周数", "基准反弹", "策略反弹", "弹性",
             "基准收复", "策略收复"], rows)
    return f'<div class="kpi-grid">{cards}</div>{table}'


def _neutral(d: dict) -> str:
    n = d.get("neutral") or {}
    cards = "".join([
        _kpi("震荡周数", str(n.get("n_range_weeks", 0))),
        _kpi("震荡周占比", pct(n.get("range_ratio"))),
        _kpi("区间累计收益", pct_signed(n.get("cumulative_return")),
             value_cls=cls(n.get("cumulative_return"))),
        _kpi("筛选周拼接等效年化", pct_signed(n.get("annualized_return")),
             sub="按 52/n 外推，非自然日历年化"),
        _kpi("周胜率", pct1(n.get("win_rate"))),
        _kpi("月均交易", num(n.get("monthly_trades"), 1)),
        _kpi("年化换手（双边）", "-" if n.get("annual_turnover") is None
             else f"{num(n.get('annual_turnover'))}×/年"),
        _kpi("成本/毛利", pct1(n.get("cost_gross_ratio"))),
        _kpi("假突破磨损", f"{n.get('whipsaw_count', 0)} 次",
             f"{n.get('whipsaw_days', 0)} 个交易日"),
    ])
    return f'<div class="kpi-grid">{cards}</div>'


def _window_note(d: dict, dates: Optional[List[str]]) -> str:
    """披露实际统计窗口；窗口短于回测区间时写明被指数历史长度截断。

    五/六/七/七-B 均对「全体指数求交集」取周（regime_alpha._exposure_block），
    科创50(000688.SH) 等历史较短的指数会把窗口整体截断——不写明用户无从判断
    数字只覆盖了回测区间的一部分。口径与前端 weekWindowText 一致。
    """
    if not dates:
        return ""
    n = len(dates)
    total = ((d.get("meta") or {}).get("n_weeks_labeled"))
    base = f"实际统计窗口 {dates[0]} ~ {dates[n - 1]}（{n} 周）"
    if isinstance(total, int) and n < total:
        return f'<p class="note">{esc(base)}；短于回测区间 {total} 周' \
               "（受宽基指数历史长度限制，仅在该窗口内计算）</p>"
    return f'<p class="note">{esc(base)}</p>'


def _style_block(d: dict) -> str:
    st = d.get("style") or {}
    matrix = st.get("matrix") or {}
    rows, row_cls = [], []
    for r in matrix.values():
        rows.append([
            esc(r.get("label")), str(r.get("weeks", 0)), pct1(r.get("ratio")),
            pct_signed(r.get("strategy_return")),
            pct_signed(r.get("leader_return")),
            pct_signed(r.get("excess_return")),
            pct1(r.get("win_rate")), pct(r.get("max_drawdown")),
        ])
        row_cls.append([None, None, None, cls(r.get("strategy_return")),
                        None, cls(r.get("excess_return")), None, "neg"])
    out = _table(["领涨风格", "周数", "占比", "策略收益", "领涨指数",
                  "超额", "胜率", "最大回撤"], rows, row_cls) if rows else _empty(
        "风格行情样本不足")
    out += _window_note(d, [w.get("date") for w in (st.get("weeks") or [])])
    if st.get("skipped"):
        out += f'<p class="note">跳过指数：{esc("、".join(st["skipped"]))}</p>'
    return out


def _dispersion_block(d: dict, charts: List[Tuple[str, dict]]) -> str:
    dp = d.get("dispersion") or {}
    chart = _dispersion_chart(dp)
    out = _window_note(d, [s.get("date") for s in (dp.get("series") or [])])
    out += _chart("chart-disp") if chart else ""
    if chart:
        charts.append(chart)
    buckets = dp.get("buckets") or {}
    rows = []
    labels = {"low": "低分化", "mid": "中分化", "high": "高分化"}
    for k in ("low", "mid", "high"):
        b = buckets.get(k) or {}
        rows.append([labels[k], str(b.get("count", 0)),
                     pct_signed(b.get("mean_excess")), pct1(b.get("win_rate"))])
    if rows:
        out += _table(["分化档位", "周数", "平均超额", "胜率"], rows)
    if dp.get("skipped"):
        out += f'<p class="note">跳过指数：{esc("、".join(dp["skipped"]))}</p>'
    return out or _empty("宽基数据不足，分化度不可用")


def _exposure_table(ex: dict, first_col: str, empty_text: str,
                    window_note: str = "") -> str:
    names = ex.get("available_names") or []
    codes = ex.get("available_codes") or []
    corr = ex.get("corr") or {}
    beta = ex.get("beta") or {}
    rows = []
    for i, code in enumerate(codes):
        name = names[i] if i < len(names) else code
        cvals = corr.get(code) or []
        bvals = beta.get(code) or []
        last_corr = next((v for v in reversed(cvals) if v is not None), None)
        last_beta = next((v for v in reversed(bvals) if v is not None), None)
        rows.append([esc(name), num(last_corr), num(last_beta)])
    out = _table([first_col, f"最新滚动相关（{ex.get('window', 52)}周）",
                  "最新 OLS Beta"], rows) if rows else _empty(empty_text)
    out += window_note
    if ex.get("skipped"):
        out += f'<p class="note">跳过指数：{esc("、".join(ex["skipped"]))}</p>'
    return out


def _exposure_block(d: dict) -> str:
    ex = d.get("exposure") or {}
    return _exposure_table(ex, "宽基指数", "宽基样本不足", _window_note(d, ex.get("dates")))


def _quadrant_block(d: dict) -> str:
    """增强A：巨潮四象限纯风格暴露。老记录 payload 无此键 → 空态不报错。"""
    ex = d.get("quadrant_exposure")
    if ex is None:
        return _empty("该记录暂无四象限暴露数据（老记录重算后可用）")
    return _exposure_table(ex, "风格指数", "四象限指数样本不足",
                           _window_note(d, ex.get("dates")))


def _industry_block(d: dict, charts: List[Tuple[str, dict]]) -> str:
    ia = d.get("industry_attribution")
    if not ia or ia.get("status") == "needs_rerun":
        reason = (ia or {}).get("reason") or "该记录回测时未保存持仓明细，重新回测后可用"
        return _empty(reason)
    if ia.get("status") == "failed":
        return _empty(f"行业归因不可用：{ia.get('error', '')}")
    hr = ia.get("hit_rate") or {}
    cards = []
    for key, label in (("weekly", "周度领涨命中率"), ("monthly", "月度领涨命中率")):
        p = hr.get(key) or {}
        cards.append(_kpi(label, pct1(p.get("hit_rate")),
                          f"{p.get('hits', 0)}/{p.get('periods_holding', 0)} 期命中（Top{p.get('top_n', 3)}）"))
    out = f'<div class="kpi-grid">{"".join(cards)}</div>'
    chart = _industry_chart(ia)
    if chart:
        charts.append(chart)
        out += _chart("chart-ia", 360)
    unmapped = ia.get("unmapped_codes") or []
    if unmapped:
        out += f'<p class="note">未匹配行业（计入未分类）：{esc("、".join(unmapped))}</p>'
    contrib = ia.get("contribution") or {}
    if not contrib.get("available"):
        out += _empty("行业指数不可得，仅展示暴露与命中率")
    else:
        rows, row_cls = [], []
        for r in contrib.get("rows") or []:
            rows.append([esc(r.get("name")), pct1(r.get("avg_weight")),
                         pct_signed(r.get("index_return")),
                         pct_signed(r.get("contribution"))])
            row_cls.append([None, None, cls(r.get("index_return")),
                            cls(r.get("contribution"))])
        out += "<h3>行业收益贡献分解（期初权重 × 行业日收益）</h3>" + _table(
            ["行业", "平均权重", "行业区间涨跌", "配置贡献"], rows, row_cls)
    out += ('<p class="note">贡献为行业配置项（Σ 期初行业权重 × 行业日收益），'
            "不含行业内个股选择 alpha。</p>")
    return out


def _robustness_block(d: dict, charts: List[Tuple[str, dict]]) -> str:
    rb = d.get("robustness")
    if not rb or rb.get("status") != "ok":
        reason = (rb or {}).get("error") or "稳健性分析不可用"
        return _empty(reason)
    w = rb.get("longest_loss_window") or {}
    loss_text = "无（净值持续创新高）"
    if w.get("days") and w.get("start_date"):
        loss_text = f"{w['start_date']} → {w['end_date']}（谷底 {w['trough_date']}）"
    cards = "".join([
        _kpi("最长亏损窗口", f"{w.get('days', 0)} 天", loss_text),
        _kpi("窗口最深回撤", pct1(w.get("drawdown")), "峰值日到收复日的谷底幅度",
             "neg"),
        _kpi("分析样本", f"{rb.get('n_days', 0)} 个交易日",
             f"{rb.get('start_date', '')} ~ {rb.get('end_date', '')}"),
    ])
    out = f'<div class="kpi-grid">{cards}</div>'

    hy_rows, hy_cls = [], []
    for r in rb.get("half_year_matrix") or []:
        hy_rows.append([
            esc(r.get("period")), pct_signed(r.get("strategy_return")),
            pct_signed(r.get("benchmark_return")),
            pct_signed(r.get("excess_return")),
            pct1(r.get("max_drawdown")), num(r.get("sharpe")),
        ])
        hy_cls.append([None, cls(r.get("strategy_return")),
                       cls(r.get("benchmark_return")),
                       cls(r.get("excess_return")), "neg", None])
    out += "<h3>逐半年指标矩阵</h3>" + _table(
        ["区间", "策略收益", "基准收益", "超额", "最大回撤", "夏普"],
        hy_rows, hy_cls)

    win_rows = []
    for win in (rb.get("rolling") or {}).get("windows") or []:
        if win.get("n_samples", 0) == 0:
            win_rows.append([f"{win['window']} 周", "0",
                             f"周频样本不足 {win['window']} 周，无法计算", "", "",
                             "", "", "", ""])
            continue
        rdist, sdist = win.get("returns") or {}, win.get("sharpe") or {}
        win_rows.append([
            f"{win['window']} 周", str(win.get("n_samples", 0)),
            pct_signed(rdist.get("median")), pct_signed(rdist.get("min")),
            pct_signed(rdist.get("max")), pct1(rdist.get("negative_ratio")),
            num(sdist.get("median")), num(sdist.get("min")),
            pct1(sdist.get("negative_ratio")),
        ])
    out += "<h3>滚动 26/52 周收益与夏普分布</h3>" + _table(
        ["窗口", "样本数", "收益中位", "最差", "最好", "负收益占比",
         "夏普中位", "夏普最差", "夏普为负占比"], win_rows)
    chart = _robustness_chart(rb)
    if chart:
        charts.append(chart)
        out += _chart("chart-rb", 300)

    sens_rows, sens_cls = [], []
    for r in rb.get("benchmark_sensitivity") or []:
        name = r.get("name") + ("（主）" if r.get("is_primary") else "")
        if not r.get("available"):
            sens_rows.append([esc(name),
                              f"对齐交易日不足（{r.get('n_days', 0)} 日），无法计算",
                              "", "", "", "", "", "", ""])
            sens_cls.append([None] * 9)
            continue
        sens_rows.append([
            esc(name), num(r.get("beta")), pct_signed(r.get("jensen_alpha")),
            pct_signed(r.get("excess_annual_return")),
            pct1(r.get("tracking_error")), num(r.get("information_ratio")),
            pct1(r.get("up_capture_ratio")), pct1(r.get("down_capture_ratio")),
            pct1(r.get("excess_max_drawdown")),
        ])
        sens_cls.append([None, None, cls(r.get("jensen_alpha")),
                         cls(r.get("excess_annual_return")), None,
                         cls(r.get("information_ratio")), None, None, "neg"])
    out += "<h3>基准替换敏感性（FR-1 相对指标逐基独立计算）</h3>" + _table(
        ["基准", "β", "Jensen α(年化)", "年化超额", "跟踪误差", "信息比率",
         "上行捕获", "下行捕获", "超额回撤"], sens_rows, sens_cls)
    out += ('<p class="note">全部统计仅基于每日净值快照与基准日线；滚动收益按周末'
            "净值几何累乘，夏普按周收益年化（×√52）。</p>")
    return out


_MARKET_REGIME_TITLE = "三、市场状态×绩效（机遇/中性Alpha · 风格 · 行业 · 稳健性）"
# 市场状态×绩效的数据门槛（与 backtest_service._MARKET_REGIME_MIN_DAYS 同源）
_MARKET_REGIME_MIN_DAYS = 210
_MARKET_REGIME_REQUIRES = (
    f"组合日快照 + 基准/宽基指数日线（且策略与基准有 ≥{_MARKET_REGIME_MIN_DAYS} "
    f"个共同交易日）")


def _market_regime_section(detail: dict,
                           charts: List[Tuple[str, dict]]) -> str:
    mr = detail.get("market_regime")
    if mr is None or mr.get("status") != "completed":
        return _analysis_unavailable(
            _MARKET_REGIME_TITLE, mr, _MARKET_REGIME_REQUIRES)
    d = mr.get("data") or {}
    body = ["<h3>3.1 市场状态×绩效总表</h3>", _regime_states(d),
            "<h3>3.2 机遇 Alpha（上涨捕获）</h3>", _opportunity(d),
            "<h3>3.3 反弹弹性（下跌后反弹段）</h3>", _rebound(d),
            "<h3>3.4 中性 Alpha（震荡磨损）</h3>", _neutral(d),
            "<h3>3.5 风格×绩效矩阵（结构性行情）</h3>", _style_block(d),
            "<h3>3.6 市场分化度（宽基截面标准差）</h3>",
            _dispersion_block(d, charts),
            "<h3>3.7 隐含风格暴露（滚动相关 / OLS Beta）</h3>",
            _exposure_block(d),
            "<h3>3.7-B 巨潮四象限·纯风格暴露（规模×成长/价值）</h3>",
            _quadrant_block(d),
            f"<h3>3.8 行业归因（{esc((d.get('industry_attribution') or {}).get('taxonomy') or '通达信二级行业')}）</h3>",
            _industry_block(d, charts),
            "<h3>3.9 稳健性体检 🔬（只读快照计算，不重跑回测）</h3>",
            _robustness_block(d, charts)]
    return _section(_MARKET_REGIME_TITLE, "".join(body))


def _robustness_section(detail: dict) -> str:
    """四、稳健性检验：年度/3年滚动/个股集中度/样本内外（纯后处理）。"""
    title = "四、稳健性检验（年度 / 3年滚动 / 集中度 / 样本内外）"
    rb = detail.get("robustness")
    if rb is None or rb.get("status") != "completed":
        return _analysis_unavailable(title, rb, _ROBUSTNESS_REQUIRES)
    d = rb.get("data") or {}
    cards = "".join([
        _kpi("总收益", pct(d.get("total_return")), value_cls=cls(d.get("total_return"))),
        _kpi("基准收益", pct(d.get("benchmark_return")),
             value_cls=cls(d.get("benchmark_return"))),
        _kpi("正收益年", esc(d.get("years_positive") or "—"),
             "全部年份中正收益年份占比"),
    ])
    body = [f'<div class="kpi-grid">{cards}</div>']

    annual = d.get("annual") or []
    ann_rows, ann_cls = [], []
    for a in annual:
        ann_rows.append([esc(a.get("year")), pct_signed(a.get("return")),
                         pct(a.get("max_drawdown"))])
        ann_cls.append([None, cls(a.get("return")), "neg"])
    body.append("<h3>4.1 年度收益与年内最大回撤</h3>")
    body.append(_table(["年度", "收益", "年内最大回撤"], ann_rows, ann_cls)
                if ann_rows else _empty("无年度数据"))

    r3 = d.get("rolling_3y") or []
    r3_rows, r3_cls = [], []
    for w in r3:
        r3_rows.append([f"{esc(w.get('start_date') or w.get('start'))} → {esc(w.get('end_date') or w.get('end'))}",
                        pct_signed(w.get("cagr")), pct(w.get("max_drawdown"))])
        r3_cls.append([None, cls(w.get("cagr")), "neg"])
    body.append("<h3>4.2 3年滚动窗口（CAGR / 窗口内最大回撤）</h3>")
    body.append(_table(["窗口", "CAGR", "窗口内最大回撤"], r3_rows, r3_cls)
                if r3_rows else _empty("区间不足 3 年，无滚动窗口"))

    conc = d.get("concentration") or {}
    top = conc.get("top") or []
    # 口径：已实现净利按 FIFO 逐笔匹配（双边费用按股分摊）；期末未平仓单列为
    # 未实现，不混入已实现；占比同时给毛利/净利两个分母。
    gp, gl = conc.get("gross_profit"), conc.get("gross_loss")
    conc_rows, conc_cls = [], []
    for i, t in enumerate(top, 1):
        pnl = t.get("pnl")
        share_g = t.get("share_gross", t.get("share"))
        share_n = t.get("share_net", t.get("share"))
        conc_rows.append([str(i), esc(t.get("code")), money(pnl),
                          pct(share_g), pct(share_n)])
        conc_cls.append([None, None, cls(pnl), None, None])
    summary = (
        f"已实现净利 {money(conc.get('total_realized_pnl'))}"
        + (f"（毛利 {money(gp)} − 毛亏 {money(gl)}）" if gp is not None else "")
        + f"　盈利个股 {conc.get('profitable_stocks', 0)} / {conc.get('total_stocks', 0)}"
    )
    if conc.get("top20_share_gross") is not None:
        summary += (f"　前20只占毛利 {pct(conc.get('top20_share_gross'))}"
                    f" ／ 占净利 {pct(conc.get('top20_share'))}")
    else:
        summary += f"　前20只占总净利 {pct(conc.get('top20_share'))}"
    body.append("<h3>4.3 盈利贡献分布（已实现 / 未实现 / 单笔）</h3>")
    body.append(f'<p class="note">{esc(summary)}</p>')
    body.append(_table(["#", "代码", "已实现净 P&L", "占毛利", "占净利"],
                       conc_rows, conc_cls)
                if conc_rows else _empty("无成交记录"))

    unreal = conc.get("unrealized") or {}
    u_rows = unreal.get("rows") or []
    if u_rows:
        body.append(
            f'<p class="note">期末未平仓（未实现盈亏单列，不计入已实现净利）：'
            f'{len(u_rows)} 只　成本 {esc(money(unreal.get("cost")))}'
            f'　市值 {esc(money(unreal.get("market_value")))}'
            f'　浮动合计 {esc(money(unreal.get("total_pnl")))}</p>')
        u_body, u_cls = [], []
        for u in u_rows:
            pnl = u.get("pnl")
            u_body.append([esc(u.get("code")), num(u.get("quantity"), 0),
                           money(u.get("cost")), money(u.get("market_value")),
                           money(pnl), pct(u.get("share_net"))])
            u_cls.append([None, None, None, None, cls(pnl), None])
        body.append(_table(["代码", "持股数", "成本", "市值", "浮动盈亏", "占已实现净利"],
                           u_body, u_cls))

    lots = conc.get("lots") or {}
    if lots.get("count"):
        hhi = lots.get("hhi")
        lots_note = (f"单笔贡献分布（FIFO 平仓批次 {lots.get('count')} 笔，"
                     f"盈利 {lots.get('winners', 0)} 笔）")
        if hhi is not None:
            lots_note += (f"　盈利集中度 HHI {num(hhi, 4)}"
                          f"　等效盈利贡献批次 ≈ {num(lots.get('effective_sources'), 1)} 笔")
        body.append(f'<p class="note">{esc(lots_note)}</p>')
        cum_rows = []
        for k in (lots.get("cumulative") or []):
            cum_rows.append([f"前 {esc(k.get('n'))} 笔", pct(k.get("pct_of_lots")),
                             money(k.get("pnl")), pct(k.get("share_gross")),
                             pct(k.get("share_net"))])
        if cum_rows:
            body.append(_table(["累计笔数", "占批次", "累计盈利", "占毛利", "占净利"],
                               cum_rows))
        lot_rows, lot_cls = [], []
        for l in (lots.get("top") or []):
            pnl = l.get("pnl")
            lot_rows.append([str(l.get("rank")), esc(l.get("code")),
                             f"{esc(str(l.get('buy_date') or '')[:10])} → "
                             f"{esc(str(l.get('sell_date') or '')[:10])}",
                             num(l.get("quantity"), 0), money(pnl),
                             pct(l.get("share_gross")), pct(l.get("share_net"))])
            lot_cls.append([None, None, None, None, cls(pnl), None, None])
        if lot_rows:
            body.append(_table(["#", "代码", "买入 → 卖出", "股数", "盈亏", "占毛利", "占净利"],
                               lot_rows, lot_cls))

    body.append("<h3>4.4 样本内 / 样本外对比（默认 75/25 自动切分）</h3>")
    oos = d.get("oos")
    if not oos:
        body.append(_empty("区间不足 2 年，无法切分样本内/样本外"))
    else:
        def _seg(label: str, seg: dict) -> list:
            return [
                f"{label}（{esc(seg.get('start') or '—')} → {esc(seg.get('end') or '—')}）",
                pct_signed(seg.get("return")), pct_signed(seg.get("cagr")),
                pct(seg.get("max_drawdown")), pct(seg.get("benchmark_return")),
            ]
        in_seg = oos.get("in_sample") or {}
        out_seg = oos.get("out_of_sample") or {}
        oos_rows = [_seg("样本内", in_seg), _seg("样本外", out_seg)]
        oos_cls = [
            [None, cls(in_seg.get("return")), cls(in_seg.get("cagr")), "neg", cls(in_seg.get("benchmark_return"))],
            [None, cls(out_seg.get("return")), cls(out_seg.get("cagr")), "neg", cls(out_seg.get("benchmark_return"))],
        ]
        body.append(f'<p class="note">断点年份：{esc(oos.get("split_year"))}。样本内外年化仅作阈值化比较；'
                    "低于配置门槛可触发采纳结论，但不表示统计显著，也不直接证明 Alpha 衰减。</p>")
        body.append(f'<p class="note">{esc(oos.get("caveat") or "OOS 仅防时段崩塌，不防全样本调参")}</p>')
        if out_seg.get("benchmark_return") is None:
            body.append('<p class="note">基准未覆盖 OOS 段首和段末的共同交易日，相对表现及采纳门槛未评估。</p>')
        body.append(_table(["区间", "累计收益", "年化", "最大回撤", "基准"],
                           oos_rows, oos_cls))
    return _section(title, "".join(body))


# ---------------------------------------------------------------------------
# 收益分布（月度热力图 / 年度箱线图 / 年收益柱）
# ---------------------------------------------------------------------------
def _boxplot_data(values: list):
    """[min, Q1, median, Q3, max]（与前端 boxplotData 同口径，线性插值分位）。

    样本 <5 无法构成箱体（前端同口径剔除），返回 None。
    """
    if not values or len(values) < 5:
        return None
    import statistics
    v = sorted(values)
    n = len(v)

    def q(p):
        pos = p * (n - 1)
        lo = int(pos)
        hi = min(lo + 1, n - 1)
        frac = pos - lo
        return v[lo] + (v[hi] - v[lo]) * frac

    return [round(v[0], 4), round(q(0.25), 4), round(q(0.5), 4),
            round(q(0.75), 4), round(v[-1], 4)]


def _monthly_heat_chart(rb: dict) -> Optional[Tuple[str, dict]]:
    m = rb.get("monthly_matrix") or {}
    years, months, matrix = m.get("years"), m.get("months"), m.get("matrix")
    if not years or not months or not matrix:
        return None
    data = [[ci, ri, val] for ri, row in enumerate(matrix)
            for ci, val in enumerate(row) if val is not None]
    if not data:
        return None
    abs_max = max(max(abs(d[2]) for d in data), 5)
    # 标签文本预先算好写成纯字符串：
    # ECharts 的 `{@[2]:+.1f}` 格式化在本报告内置的运行时里不解析数值（只渲染出“%”），
    # 逐项 label.formatter 传字面量最稳。
    # 关键：value 必须保持 [x, y, 数值] 三维，第 4 维若塞文本，visualMap 默认维度会取
    # 「最后一维」（即字符串）→ 取不到数值，整张图不着色（颜色条与格子不匹配的根因）。
    items = []
    for ci, ri, val in data:
        txt = f"{val:+.1f}%"
        # 仅最深的红/绿两档用白字，其余浅色档用深字
        strong = abs(val) >= abs_max * 2 / 3
        items.append({
            "name": f"{years[ri]}年 {months[ci]}",
            "value": [ci, ri, round(val, 2)],
            "label": {
                "formatter": txt,
                "fontSize": 12,
                "color": "#ffffff" if strong else "#111827",
            },
        })

    def _edge(k: float) -> float:
        return abs_max * k

    # 分段色阶：图例是离散档位并带区间文字，与格子颜色一一对应；
    # 连续渐变在数据整体偏正时（如本月度矩阵 -0.2%~+15%）会让大多数格子停留在
    # 浅橙中间色，用户观感就是「右侧颜色条与图形对不上」。
    pieces = [
        {"min": -abs_max, "max": -_edge(2 / 3), "color": "#1e7e4f",
         "label": f"≤ -{_edge(2 / 3):.1f}%"},
        {"min": -_edge(2 / 3), "max": -_edge(1 / 3), "color": "#5da283",
         "label": f"-{_edge(2 / 3):.1f}% ~ -{_edge(1 / 3):.1f}%"},
        {"min": -_edge(1 / 3), "max": 0, "color": "#b9d8c8",
         "label": f"-{_edge(1 / 3):.1f}% ~ 0"},
        {"min": 0, "max": _edge(1 / 3), "color": "#f3c7b9",
         "label": f"0 ~ +{_edge(1 / 3):.1f}%"},
        {"min": _edge(1 / 3), "max": _edge(2 / 3), "color": "#d98873",
         "label": f"+{_edge(1 / 3):.1f}% ~ +{_edge(2 / 3):.1f}%"},
        {"min": _edge(2 / 3), "max": abs_max, "color": "#c0392b",
         "label": f"≥ +{_edge(2 / 3):.1f}%"},
    ]
    option = {
        # 报告内联运行时不解析 ECharts 的 {@[2]} 数值模板（会原样显示占位符），
        # 用占位符交给 boot 脚本替换成读取 value[2] 的 formatter 函数。
        "tooltip": {"trigger": "item", "formatter": "__TT_HEAT__"},
        "grid": {"left": 64, "right": 132, "top": 26, "bottom": 34},
        "xAxis": {"type": "category", "data": months,
                  "axisLabel": {"fontSize": 12}},
        "yAxis": {"type": "category", "data": [str(y) for y in years], "inverse": True,
                  "axisLabel": {"fontSize": 12}},
        "visualMap": {
            "type": "piecewise",
            # 显式指定取数值维（index=2），不依赖 default 的「最后一维」
            "dimension": 2,
            "orient": "vertical", "right": 0, "top": "center",
            "itemWidth": 20, "itemHeight": 14, "itemGap": 6,
            "textStyle": {"fontSize": 11},
            "pieces": pieces,
        },
        "series": [{
            "type": "heatmap", "data": items,
            "encode": {"x": 0, "y": 1, "value": 2},
            # 白色描边分隔每个年度×月份格子，避免相邻色块糊成一片
            "itemStyle": {"borderColor": "#ffffff", "borderWidth": 1},
            "label": {"show": True, "fontSize": 11, "fontWeight": "bold"},
            "emphasis": {"itemStyle": {"shadowBlur": 8,
                                       "shadowColor": "rgba(0,0,0,0.4)"}},
        }],
    }
    return "chart-return-heat", option


def _box_chart(rb: dict, key: str, name: str) -> Optional[Tuple[str, dict]]:
    yearly = rb.get("yearly") or []
    # 先配对（年份, 箱体, 均值）再统一过滤：<5 样本年份整年剔除，
    # categories 与 box_data 始终保持一一对齐，避免箱体与年份轴错位。
    raw_pairs = [
        (str(y.get("year")),
         [round(r * 100, 4) for r in (y.get(key) or [])])
        for y in yearly
    ]
    pairs = [(c, vals) for c, vals in raw_pairs if len(vals) >= 5]
    if not pairs:
        return None
    categories = [c for c, _ in pairs]
    box_data = [_boxplot_data(vals) for _, vals in pairs]
    means = [round(sum(vals) / len(vals), 4) for _, vals in pairs]
    cid = "chart-box-daily" if key == "daily_returns" else "chart-box-month"
    color = "#4a7ec4" if key == "daily_returns" else _GREEN
    option = {
        "tooltip": {
            "trigger": "item",
            # {c1}~{c5} 是「系列索引」模板，箱线图只有 1 个 boxplot 系列，
            # 内联运行时会把它们原样显示；改由 boot 脚本按 value 数组逐项格式化。
            "formatter": "__TT_BOX_DAILY__" if name == "日" else "__TT_BOX_MONTH__",
        },
        "grid": {"left": 56, "right": 24, "top": 30, "bottom": 30, "containLabel": True},
        "xAxis": {"type": "category", "data": categories},
        # 竖排居中：默认 'end' 会把「日收益率(%)」等轴名挤到左上角被裁切
        "yAxis": {"type": "value", "name": f"{name}收益率(%)",
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 46,
                  "nameTextStyle": {"fontSize": 12},
                  "splitLine": {"show": True}},
        "series": [
            {"name": "箱体", "type": "boxplot", "data": box_data,
             "itemStyle": {"color": color, "borderColor": color}},
            # 零轴参考线（虚线）：正红负绿的分界
            {"name": "零轴", "type": "line", "markLine": {
                "silent": True, "symbol": "none",
                "lineStyle": {"type": "dashed", "color": "#999", "width": 1},
                "data": [{"yAxis": 0}],
            }},
            # 均值点：金色菱形，常驻可见
            {"name": "均值", "type": "scatter", "data": means,
             "symbol": "diamond", "symbolSize": 10,
             "itemStyle": {"color": "#d4a017"},
             "label": {"show": True, "position": "top", "fontSize": 10,
                       "formatter": "{c}%", "color": "#d4a017"}},
        ],
    }
    return cid, option


def _box_stats_table(rb: dict, key: str) -> str:
    """箱线图下方常驻统计表：与图表同一份计算逻辑，保证口径一致。"""
    yearly = rb.get("yearly") or []
    rows = []
    for y in yearly:
        vals = [round(r * 100, 4) for r in (y.get(key) or [])]
        if len(vals) < 5:
            continue
        b = _boxplot_data(vals)
        mean = sum(vals) / len(vals)
        pos = sum(1 for v in vals if v > 0)
        rows.append((
            str(y.get("year")), len(vals),
            f"{mean:+.2f}", f"{b[2]:+.2f}", f"{b[1]:+.2f}",
            f"{b[3]:+.2f}", f"{b[0]:+.2f}", f"{b[4]:+.2f}",
            f"{pos / len(vals) * 100:.0f}%",
        ))
    if not rows:
        return ""
    head = ["年份", "样本数", "均值", "中位数", "Q1", "Q3", "最小", "最大", "正值占比"]
    body = ["<table class='data-table' style='font-size:12px;margin-top:8px'><thead><tr>"
            + "".join(f"<th>{h}</th>" for h in head) + "</tr></thead><tbody>"]
    for r in rows:
        def cell(v, i):
            # 均值/中位/Q1/Q3/最小/最大 按正负着色（正红负绿，A股口径）
            if 2 <= i <= 7:
                num = float(v)
                color = _RED if num > 0 else _GREEN if num < 0 else "inherit"
                return f"<td style='color:{color}'>{v}%</td>"
            return f"<td>{v}</td>"
        body.append("<tr>" + "".join(cell(v, i) for i, v in enumerate(r)) + "</tr>")
    body.append("</tbody></table>")
    return "".join(body)


def _annual_bar_chart(rb: dict) -> Optional[Tuple[str, dict]]:
    yearly = rb.get("yearly") or []
    data = [{"value": round((y.get("annual_return") or 0) * 100, 2),
             "itemStyle": {"color": _RED if (y.get("annual_return") or 0) >= 0 else _GREEN}}
            for y in yearly]
    if not data:
        return None
    option = {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "grid": {"left": 56, "right": 24, "top": 30, "bottom": 30, "containLabel": True},
        "xAxis": {"type": "category", "data": [str(y.get("year")) for y in yearly]},
        # 竖排居中，避免「年收益(%)」与顶部刻度挤在一起
        "yAxis": {"type": "value", "name": "年收益(%)",
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 46,
                  "nameTextStyle": {"fontSize": 12},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": [{"type": "bar", "data": data, "barMaxWidth": 30}],
    }
    return "chart-return-annual", option


def _persistence_rolling_chart(d: dict) -> Optional[Tuple[str, dict]]:
    """持续性检验：滚动年化曲线（策略 6M/12M vs 基准 12M）。值×100 → %，避免 lambda 不可序列化。"""
    r = d.get("rolling") or {}
    dates = r.get("dates") or []
    if not dates:
        return None

    def scale(vals):
        return [round(v * 100, 2) if v is not None else None for v in (vals or [])]

    return "chart-p-rolling", {
        "tooltip": {"trigger": "axis"},
        "legend": {"bottom": 0, "itemGap": 20, "textStyle": {"fontSize": 12}},
        # bottom 46→72：底部图例独占一行，避免窄版式（A4 正文宽）压住日期刻度
        "grid": {"left": 70, "right": 24, "bottom": 72, "top": 46},
        "xAxis": {"type": "category", "data": dates,
                  "axisLabel": {"formatter": "__DATEFMT__", "fontSize": 11}},
        # 竖排居中：默认 'end' 会把「滚动年化(%)」挤在左上角被裁切
        "yAxis": {"type": "value", "name": "滚动年化(%)",
                  "nameLocation": "middle", "nameRotate": 90, "nameGap": 52,
                  "nameTextStyle": {"fontSize": 12},
                  "axisLabel": {"fontSize": 11},
                  "splitLine": {"lineStyle": {"type": "dashed"}}},
        "series": [
            {"name": "策略 6M", "type": "line", "data": scale(r.get("strat_6m")),
             "symbol": "none", "lineStyle": {"color": "#5a8fc0", "width": 1.2}},
            {"name": "策略 12M", "type": "line", "data": scale(r.get("strat_12m")),
             "symbol": "none", "lineStyle": {"color": "#e06550", "width": 2}},
            {"name": "基准 12M", "type": "line", "data": scale(r.get("bench_12m")),
             "symbol": "none", "lineStyle": {"color": "#c9a24a", "width": 1.4, "type": "dashed"}},
        ],
    }


def _persistence_section(detail: dict, charts: List[Tuple[str, dict]]) -> str:
    """五、持续性检验（阿尔法衰减 vs 风格钟摆）：分年度超额/风险/交易结构 + 滚动年化。"""
    title = "五、持续性检验（阿尔法衰减 vs 风格钟摆）"
    pp = detail.get("persistence")
    if pp is None or pp.get("status") != "completed":
        return _analysis_unavailable(title, pp, _PERSISTENCE_REQUIRES)
    d = pp.get("data") or {}
    v = d.get("verdict") or {}
    level_label = {
        "alpha_decay": "疑似阿尔法衰减",
        "style_pendulum": "风格钟摆（观察特征）",
        "stable": "原始净值未见三重共振",
        "mixed": "信号混合",
        "insufficient": "未评估（数据不足）",
    }.get(v.get("level"), v.get("level") or "—")
    main_name = ""
    for b in d.get("benchmarks") or []:
        if b.get("is_main"):
            main_name = b.get("name") or b.get("code") or ""
            break
    window = v.get("window_years") or []
    window_text = f"{window[0]}–{window[-1]}（{len(window)} 个完整自然年）" if window else "—"
    cards = "".join([
        _kpi("判定", level_label, value_cls="lv-" + str(v.get("level") or "")),
        _kpi("主基准", esc(main_name) if main_name else "—"),
        _kpi("判定窗口", esc(window_text)),
        _kpi("计算时间", esc(str(pp.get("computed_at") or ""))[:19] or "—"),
    ])
    body = [f'<div class="kpi-grid">{cards}</div>']
    body.append(f'<p class="note">{esc(v.get("summary") or "")}</p>')
    signals = v.get("signals") or []
    if signals:
        s_rows, s_cls = [], []
        for s in signals:
            st = s.get("status")
            s_rows.append([
                f"<b>{esc(s.get('label') or '')}</b>",
                esc(s.get("detail") or "—"),
                f'<span class="sig-{st}">{esc(s.get("word") or "")}</span>' if st in ("bad", "mixed", "good", "na")
                else f'<span>{esc(s.get("word") or "")}</span>',
            ])
            s_cls.append([None, None, None])
        body.append("<h3>5.0 判定信号（判定窗口实测 → 结论）</h3>")
        body.append(_table(["维度", "实测", "判定"], s_rows, s_cls))
    elif v.get("reasons"):
        body.append('<ul class="note">')
        body += [f'<li>{esc(r)}</li>' for r in v["reasons"]]
        body.append('</ul>')
    body.append(f'<p class="note">{esc(v.get("caveat") or "")}</p>')
    if v.get("capacity_note"):
        body.append(f'<p class="note">容量观察：{esc(v.get("capacity_note"))}；该观察不替代固定容量口径指标。</p>')

    years = d.get("years") or []
    m_rows, m_cls = [], []
    for y in years:
        calendar_complete = y.get("is_calendar_year_complete")
        if calendar_complete is None:
            calendar_complete = not y.get("is_partial")
        enough_sample = y.get("has_enough_sample")
        if enough_sample is None:
            enough_sample = not y.get("is_partial")
        year_label = (esc(str(y.get("year"))) + (" *" if not calendar_complete else "")
                      + (" †" if not enough_sample else ""))
        period_start = y.get("anchor_date") or y.get("first_date")
        period = (f"{esc(period_start)} → {esc(y.get('last_date'))}"
                  if period_start and y.get("last_date") else "—")
        m_rows.append([
            year_label, period,
            pct_signed(y.get("nav_return")), pct(y.get("max_drawdown")),
            num(y.get("sharpe")), num(y.get("calmar")),
            pct(y.get("win_rate")), num(y.get("profit_factor")),
            ("-" if y.get("turnover") is None else f"{num(y.get('turnover'))}×"),
            pct(y.get("cost_ratio")), pct(y.get("avg_position_utilization")),
        ])
        m_cls.append([None, None, cls(y.get("nav_return")), "neg"] + [None] * 7)
    body.append("<h3>5.1 分年度指标矩阵（* 非完整自然年/YTD；† 样本不足 200 日；均不参与判定）</h3>")
    body.append(_table(["年份", "收益区间", "收益（YTD不年化）", "最大回撤", "夏普", "卡玛", "胜率", "盈亏比", "换手×（双边）", "成本/日均总资产", "仓位利用率"],
                       m_rows, m_cls) if m_rows else _empty("无年度数据"))
    body.append('<p class="note">收益、回撤与夏普从上年最后快照起算，包含跨年首个交易日；首个年度无更早快照时从本年首个快照起算。YTD 收益不年化。</p>')

    benchs = d.get("benchmarks") or []
    head = ["年份"] + [b.get("name") + ("（主）" if b.get("is_main") else "")
                       + ("（无数据）" if not b.get("available") else "") for b in benchs]
    e_rows, e_cls = [], []
    for y in years:
        row, rc = [str(y.get("year"))], [None]
        for b in benchs:
            ex = y.get("excess") or {}
            val = ex.get(b.get("code"))
            row.append(pct_signed(val) if val is not None else "—")
            rc.append(cls(val) if val is not None else None)
        e_rows.append(row)
        e_cls.append(rc)
    body.append("<h3>5.2 分年度超额收益（vs 组合基准 + 宽基）</h3>")
    body.append(_table(head, e_rows, e_cls) if e_rows else _empty("无超额数据"))

    roll_opt = _persistence_rolling_chart(d)
    if roll_opt:
        charts.append(roll_opt)
        body.append("<h3>5.3 滚动年化收益（策略 6M/12M vs 基准 12M）</h3>")
        body.append(_chart(roll_opt[0], 340))
        body.append('<p class="note">观察线索（非判定规则）：策略与基准 12M 同步回落只提示检查风格/贝塔；策略单独下坠只提示进一步排查。正式结论统一由上方三条件判定，并受完整自然年、数据可得性与固定容量稀释限制；6M 波动大于 12M 属正常。</p>')
    return _section(title, "".join(body))


def _returns_bucket_section(detail: dict, charts: List[Tuple[str, dict]]) -> str:
    rb = detail.get("returns_buckets")
    if not rb:
        return ""
    body = []
    for builder, title, height, stat_key in (
        (_monthly_heat_chart, "月度收益热力图", 420, None),
        (lambda r: _box_chart(r, "daily_returns", "日"), "年度日收益箱线图", 300, "daily_returns"),
        (lambda r: _box_chart(r, "monthly_returns", "月"), "各年月收益箱线图", 300, "monthly_returns"),
        (_annual_bar_chart, "各年年收益柱状图", 300, None),
    ):
        c = builder(rb)
        if c is None:
            continue
        cid, option = c
        charts.append(c)
        body.append(f"<h3>{esc(title)}</h3>{_chart(cid, height)}")
        if stat_key:
            body.append(_box_stats_table(rb, stat_key))
    if not body:
        return ""
    return _section("七、收益分布",
                    "".join(body) + '<p class="note">月度热力图红涨绿跌、数值常驻显示；'
                    "箱线图方块为 Q1~Q3 四分位区间、中线为中位数、金色菱形◆为均值、"
                    "灰色虚线为零轴；下方统计表与图表同口径，正红负绿（A股口径）。"
                    "样本不足 5 个的年份不构成箱体，已整年剔除。</p>")


# ---------------------------------------------------------------------------
# 风控与拦截统计 + 下钻明细
# ---------------------------------------------------------------------------
_GATE_LABELS = {
    "stop_loss": "止损", "take_profit": "止盈", "trailing_stop": "移动止损",
    "max_drawdown": "回撤熔断", "daily_loss": "当日亏损暂停",
    "max_positions_full": "持仓数上限", "halted_buy_strip": "熔断剥单",
    "halted_bar_no_price": "停牌无价", "open_already_holding": "已持仓忽略开仓",
    "insufficient_funds": "资金不足拒单", "order_shrunk": "资金不足缩量",
    "t1_insufficient": "T+1可卖不足", "t1_clamp": "T+1钳量",
    "bridge_rejected": "桥拒单", "risk_recover": "熔断恢复",
    "missing_strategy_risk": "风控未注入", "after_close_block": "收盘后拦单",
    "inflight_skip": "在途跳单",
    # 时点股票池（PIT）：持仓被调出成分只留痕、不强平（pool_exit_policy=risk_only）
    "pool_exit_holding": "持仓调出成分（只留痕）",
}


def _gate_label(g: str) -> str:
    return _GATE_LABELS.get(g, g or "—")


def _gate_val(v) -> str:
    """闸门参数值固定单位展示（P1-6）：不再按量级猜百分数。

    param_value 语义随闸门不同（阈值/价格/手数），无法统一推断单位，
    因此统一按原始数值展示 4 位小数；百分比语义在字段名/说明里标注。
    """
    if v is None:
        return "—"
    try:
        return f"{float(v):.4f}"
    except (TypeError, ValueError):
        return str(v)


#: 会真实出货的闸门：只有它们能对应到一笔卖出成交（其余为拦截/跳过类）。
_EXIT_GATES = ("stop_loss", "take_profit", "trailing_stop")
_EXIT_GATE_LABEL = {"stop_loss": "止损", "take_profit": "止盈",
                    "trailing_stop": "移动止损"}
#: 触发 → 成交的匹配上限（**交易日**，2026-12-12）。风控在 T 日收盘触发、T+1
#: 开盘成交；按交易日计数而不是自然日，避免春节/国庆长假把「隔日成交」误判成
#: 「未成交」。语义 = 触发后的第 1~5 个交易日内出现的第一笔同代码同策略卖出。
_FILL_MATCH_TRADE_DAYS = 5


def _as_date(v: Any) -> Optional[date]:
    """``date``/``datetime``/ISO 字符串 → date（取不到返回 None）。"""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    parsed = _as_datetime(v)
    return parsed.date() if parsed else None


def _as_datetime(v: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None


def _trading_calendar(detail: dict) -> List[date]:
    """交易日序：快照日期 ∪ 成交日期 ∪ 闸门事件日期。

    报告里的「5 个交易日」必须按这条序列数，否则跨长假（如春节 9 天休市）
    会把 T+1 的正常成交算成「未成交」。
    """
    days = set()
    for src, key in ((detail.get("snapshots") or [], "snap_date"),
                     (detail.get("trades") or [], "bar_time"),
                     (detail.get("decisions") or [], "bar_time")):
        for row in src:
            d = _as_date(row.get(key))
            if d is not None:
                days.add(d)
    return sorted(days)


def _trading_days_between(calendar: List[date], start: date,
                          end: date) -> int:
    """``end`` 距 ``start`` 的第几个交易日（不含 start、含 end；start 之前为 0）。"""
    if not calendar or end <= start:
        return 0
    i0 = bisect_right(calendar, start)
    i1 = bisect_right(calendar, end)
    return max(0, i1 - i0)


def _exit_fills(trades: List[dict]) -> Dict[tuple, dict]:
    """成交 FIFO 配对 → ``{(代码, 卖出时间): 该次卖出的已实现盈亏}``。

    口径与「4.3 已实现净利」一致：佣金/印花税/过户费按股分摊到买卖两端。
    同一卖出跨多批买入时合并为该次卖出的合计（报告按「一次卖出」展示）。

    送转（``trade_type=SPLIT``）按**零成本批次**入队：股数与摊薄后均价已在内核
    改好，成交明细里补的这条 0 价/0 金额成交只用来让 FIFO 看到「调整后股数」，
    从而把「触发成本」和「净盈亏成本」并成一套口径；``split_pnl`` 单独记录这部分
    批次贡献的已实现盈亏（第八章「送转股未归因收益」用）。
    """
    def _f(v) -> float:
        try:
            return float(v or 0.0)
        except (TypeError, ValueError):
            return 0.0

    fifo: Dict[str, list] = {}
    out: Dict[tuple, dict] = {}
    for t in sorted(trades or [], key=lambda x: str(x.get("bar_time") or "")):
        code = str(t.get("stock_code") or "")
        qty = _f(t.get("quantity"))
        ttype = t.get("trade_type")
        if ttype == "SPLIT":
            if code and qty > 0:
                fifo.setdefault(code, []).append([0.0, qty, 0.0, True])
            continue
        price = _f(t.get("price"))
        if not code or qty <= 0 or price <= 0:
            continue
        fee_ps = ((_f(t.get("commission")) + _f(t.get("stamp_duty"))
                   + _f(t.get("transfer_fee"))) / qty)
        if ttype == "BUY":
            fifo.setdefault(code, []).append([price, qty, fee_ps, False])
            continue
        if ttype != "SELL":
            continue
        remaining, pnl, cost, split_pnl = qty, 0.0, 0.0, 0.0
        while remaining > 0 and fifo.get(code):
            bp, bq, bcp, from_split = fifo[code][0]
            taken = min(remaining, bq)
            lot_pnl = (price - bp - bcp - fee_ps) * taken
            pnl += lot_pnl
            if from_split:
                split_pnl += lot_pnl
            cost += (bp + bcp) * taken
            remaining -= taken
            if taken >= bq:
                fifo[code].pop(0)
            else:
                fifo[code][0][1] = bq - taken
        key = (code, str(t.get("bar_time") or ""))
        agg = out.setdefault(
            key, {"qty": 0, "pnl": 0.0, "cost": 0.0, "split_pnl": 0.0,
                  "price": price, "strategy_id": t.get("strategy_id")})
        agg["qty"] += qty
        agg["pnl"] += pnl
        agg["split_pnl"] += split_pnl
        agg["cost"] += cost
    return out


def _match_exit_fill(event: dict, sells_by_code: Dict[str, list],
                     calendar: List[date]):
    """风控触发 → 其后最近一笔同标的卖出（``(时间, 汇总)`` 或 None）。

    匹配窗口 = 触发后 **5 个交易日**（交易日序见 ``_trading_calendar``）。
    """
    code = str(event.get("stock_code") or "")
    t0 = _as_datetime(event.get("bar_time"))
    if t0 is None:
        return None
    for ts, info in sells_by_code.get(code, []):
        t1 = _as_datetime(ts)
        if t1 is None:
            continue
        if t1 <= t0:
            continue
        # 多策略同标的并行时按策略区分，避免把别家的卖出算到本条触发上。
        sid, tsid = event.get("strategy_id"), info.get("strategy_id")
        if sid is not None and tsid is not None and sid != tsid:
            continue
        if _trading_days_between(calendar, t0.date(), t1.date()) > \
                _FILL_MATCH_TRADE_DAYS:
            return None
        return ts, info
    return None


def _exit_gate_summary(detail: dict, fills: Dict[tuple, dict],
                       sells_by_code: Dict[str, list],
                       calendar: List[date]) -> str:
    """三方向汇总：**按已实现净利聚合**（不是明细表求和）+ 送转未归因 + 勾稽。

    勾稽关系：三方向小计 + 其他卖出（开仓/加仓/减仓/清仓/退市强平）
    = 合计 = 第九章逐笔 FIFO 的已实现净利 = 4.3 已实现净利（同源同口径）。
    「送转股零成本批次收益」是其中项（memo 行），不再加总，否则重复计。
    """
    total_pnl = sum(float(i.get("pnl") or 0.0) for i in fills.values())
    total_sells = len(fills)
    split_batches = [t for t in (detail.get("trades") or [])
                     if t.get("trade_type") == "SPLIT"]
    split_pnl = sum(float(i.get("split_pnl") or 0.0) for i in fills.values())

    agg = {g: {"events": 0, "sells": 0, "pnl": 0.0} for g in _EXIT_GATES}
    events = [e for e in (detail.get("decisions") or [])
              if e.get("gate") in agg]
    # **全局**按触发时间归因：一笔卖出只归给最早命中的那个触发（跨闸门也不重复
    # 计利润），否则「止损」和「移动止损」同一天各命中一次会把同一笔卖出算两遍，
    # 三方向小计反而超过合计、勾稽出负数。
    claimed = set()
    for e in sorted(events, key=lambda x: str(x.get("bar_time") or "")):
        gate = e.get("gate")
        agg[gate]["events"] += 1
        fill = _match_exit_fill(e, sells_by_code, calendar)
        if fill is None:
            continue
        ts, info = fill
        # 归因粒度 = FIFO 的「一次卖出」键（代码 + 卖出时间）：同一笔卖出即便被
        # 多个策略/多个闸门的触发同时命中，也只算一次，否则三方向小计会超过合计。
        key = (str(e.get("stock_code") or ""), ts)
        if key in claimed:
            continue
        claimed.add(key)
        agg[gate]["sells"] += 1
        agg[gate]["pnl"] += float(info.get("pnl") or 0.0)

    def _share(v: float) -> str:
        return f"{v / total_pnl * 100:.2f}%" if total_pnl else "—"

    rows, row_cls = [], []
    sub_pnl = sub_events = sub_sells = 0
    for gate in _EXIT_GATES:
        r = agg[gate]
        sub_pnl += r["pnl"]
        sub_events += r["events"]
        sub_sells += r["sells"]
        rows.append([_EXIT_GATE_LABEL[gate], str(r["events"]), str(r["sells"]),
                     money(r["pnl"]), _share(r["pnl"])])
        row_cls.append([None, None, None, cls(r["pnl"]), None])
    other_pnl = total_pnl - sub_pnl
    rows.append(["<b>三方向小计</b>", f"<b>{sub_events}</b>", f"<b>{sub_sells}</b>",
                 f"<b>{money(sub_pnl)}</b>", f"<b>{_share(sub_pnl)}</b>"])
    row_cls.append([None, None, None, cls(sub_pnl), None])
    rows.append(["其他卖出（开仓/加仓/减仓/清仓/退市强平，非三方向）", "—",
                 str(max(0, total_sells - sub_sells)), money(other_pnl),
                 _share(other_pnl)])
    row_cls.append([None, None, None, cls(other_pnl), None])
    rows.append(["<b>合计 = 4.3 已实现净利</b>", "—", f"<b>{total_sells}</b>",
                 f"<b>{money(total_pnl)}</b>", "<b>100.00%</b>"])
    row_cls.append([None, None, None, cls(total_pnl), None])
    # 送转行：有零成本批次就报收益；老回测（明细分不清送转）必须显式标注，
    # 否则「0 笔 / 0.00」会被误读成「本次没有送转」，勾稽也就无从对上。
    split_events = sum(
        1 for e in (detail.get("decisions") or [])
        if e.get("gate") == "corporate_action"
        and "送转" in str(e.get("message") or ""))
    if split_batches:
        rows.append(["<i>其中：送转股零成本批次收益（已含在上方归因中，不再加总）</i>",
                     "—", f"<i>{len(split_batches)}</i>",
                     f"<i>{money(split_pnl)}</i>", f"<i>{_share(split_pnl)}</i>"])
        row_cls.append([None, None, None, cls(split_pnl), None])
    elif split_events:
        rows.append(["<i>其中：送转股（本回测跑在新口径之前，明细未写入零成本批次）</i>",
                     "—", f"<i>{split_events} 次送转</i>", "<i>—</i>", "<i>—</i>"])
        row_cls.append([None, None, None, None, None])
    else:
        rows.append(["<i>其中：送转股零成本批次收益（本次回测无送转事件）</i>",
                     "—", "<i>0</i>", "<i>0.00</i>", "<i>0.00%</i>"])
        row_cls.append([None, None, None, None, None])
    table = _table(["出货方向", "触发次数", "归因成交笔数", "已实现净利",
                    "占已实现净利"], rows, row_cls)
    note = (
        '<p class="note">口径：<b>已实现净利</b>按 FIFO 逐笔匹配（佣金/印花税/过户费'
        '按股分摊到买卖两端），与 4.3 已实现净利、第九章逐笔明细同源；'
        '<b>不是把明细表各行相加</b>（明细按成交展示，一笔卖出可能对应多条触发，'
        '相加会重复计利润）。勾稽：<b>三方向小计 + 其他卖出 = 合计 = 100.00%</b>；'
        '「其他卖出」是净亏损时其占比为负，因此三方向小计占比会略高于 100%'
        '——这是勾稽成立的结果，不是错账。</p>')
    if not split_batches and split_events:
        note += (
            '<p class="note" style="color:#c0392b">注意：本回测记录产生于「送转写入'
            f'零成本成交批次」之前，{split_events} 次送转只改了持仓股数、没有进成交'
            '明细，因此送转收益无法单列，已按旧口径混在上方各方向的卖出盈亏里；'
            '<b>用它替换历史结论前请先重跑回测</b>（重跑后这一行会显示具体收益）。</p>')
    elif split_batches:
        note += (
            f'<p class="note">送转股按「零成本批次」写入成交明细，因此这部分收益'
            f'（{len(split_batches)} 笔送转）已随卖出归因到对应方向，'
            '单列一行只为勾稽，不再重复加总。</p>')
    return ('<h3>三方向汇总（按已实现净利勾稽）</h3>' + table + note)


def _decision_section(detail: dict, for_pdf: bool = False) -> str:
    summary = detail.get("decision_summary") or []
    decisions = detail.get("decisions") or []
    title = "八、风控与拦截统计（调参可观测性）"
    if not summary and not decisions:
        return _section(title, _empty("本次回测无闸门拦截/触发记录"))
    rows, row_cls = [], []
    for s in sorted(summary, key=lambda x: -x.get("count", 0)):
        rows.append([
            f"{esc(_gate_label(s.get('gate')))}<span class='gate-code'>{esc(s.get('gate'))}</span>",
            esc(s.get("layer")), esc(s.get("action")),
            esc(s.get("param_name") or "—"), _gate_val(s.get("param_value")),
            str(s.get("count", 0)), esc(str(s.get("first_bar_time") or "")[:16]),
            esc(str(s.get("last_bar_time") or "")[:16]), str(s.get("stock_count", 0)),
        ])
        row_cls.append([None, None, None, None, None, None, None, None, None])
    body = ["<h3>闸门聚合（按触发次数降序）</h3>"]
    body.append(_table(["闸门", "层", "动作", "参数", "阈值/参数值", "触发次数", "首次", "末次", "涉及股票"],
                       rows, row_cls) if rows else _empty("无聚合记录"))
    # 下钻：按 gate 分组，每个 gate 一个折叠明细
    by_gate = {}
    for e in decisions:
        by_gate.setdefault((e.get("gate"), e.get("param_name")), []).append(e)
    if by_gate:
        # 出货闸门（止损/止盈/移动止损）追加「实际成交 + 本笔已实现盈亏」，
        # 避免「触发值」被误读成收益（P1-7）。
        fills = _exit_fills(detail.get("trades") or [])
        sells_by_code: Dict[str, list] = {}
        for (code, ts), info in fills.items():
            sells_by_code.setdefault(code, []).append((ts, info))
        for v in sells_by_code.values():
            v.sort()
        calendar = _trading_calendar(detail)
        body.append(_exit_gate_summary(detail, fills, sells_by_code, calendar))
        body.append("<h3>逐笔下钻明细</h3>")
        gates_sorted = sorted(by_gate.items(), key=lambda kv: -len(kv[1]))
        if for_pdf:
            body.append(
                f'<p class="note">印刷版仅列前 {_PDF_GATE_GROUPS} 类闸门、'
                f'每类前 {_PDF_GATE_ROWS} 条；完整明细请导出 HTML 报告。</p>')
        for (gate, pname), evs in gates_sorted[:(
                _PDF_GATE_GROUPS if for_pdf else 20)]:
            shown = evs[:_PDF_GATE_ROWS] if for_pdf else evs
            ev_rows, ev_cls = [], []
            for e in shown:
                fill = (_match_exit_fill(e, sells_by_code, calendar)
                        if e.get("gate") in _EXIT_GATES else None)
                if fill:
                    sell_ts, info = fill
                    pnl = float(info.get("pnl") or 0.0)
                    cost = float(info.get("cost") or 0.0)
                    ret = (pnl / cost * 100.0) if cost else 0.0
                    cells = [esc(str(sell_ts)[:16]), f"{info.get('price', 0):.3f}",
                             f"{pnl:+,.2f}".replace("-", "−"),
                             f"{ret:+.2f}%".replace("-", "−")]
                    colors = [None, None, cls(pnl), cls(pnl)]
                else:
                    cells = ["—", "—", "—", "—"]
                    colors = [None, None, None, None]
                ev_rows.append([
                    esc(str(e.get("bar_time") or "")[:16]),
                    f"#{e.get('strategy_id')}" if e.get("strategy_id") else "组合",
                    esc(e.get("stock_code") or "—"),
                    _gate_val(e.get("param_value")), _gate_val(e.get("actual_value")),
                ] + cells + [esc(e.get("message") or "—")])
                ev_cls.append([None] * 5 + colors + [None])
            body.append(
                f"<details><summary>{esc(_gate_label(gate))}"
                f"{(' · ' + esc(str(pname))) if pname else ''} — {len(evs)} 条"
                + (f"（印刷版显示前 {len(shown)} 条）" if for_pdf and len(shown) < len(evs) else "")
                + "</summary>"
                f'<div class="scroll-tbl">'
                + _table(["时间", "策略", "代码", "阈值", "触发值",
                          "成交时间", "成交价", "净盈亏", "收益率", "原因"],
                         ev_rows, ev_cls)
                + "</div></details>")
        body.append(
            '<p class="note">「触发值」是触发当日的判据原值——止损=相对成本的亏损比例、'
            '止盈=相对成本的盈利比例、移动止损=相对持仓峰值的回撤比例，'
            '<b>不是交易收益</b>；右侧「成交时间/成交价/净盈亏/收益率」才是对应出货卖出的'
            '已实现结果（费用含佣金、印花税、过户费；成交为信号次日开盘，滑点已计入成交价）。'
            f'触发后 {_FILL_MATCH_TRADE_DAYS} 个交易日内没有对应卖出的'
            '（停牌、T+1 可卖不足、桥拒单等）显示「—」；窗口按交易日计，'
            '跨长假不会被误判。</p>')
    return _section(title, "".join(body))


# ---------------------------------------------------------------------------
# 交易明细
# ---------------------------------------------------------------------------
_SIGNAL_TYPE_LABEL = {
    "OPEN": "开仓", "ADD": "加仓", "REDUCE": "减仓", "CLOSE": "清仓",
    "STOP_LOSS": "止损", "TAKE_PROFIT": "止盈", "TRAILING_STOP": "移动止损",
}
# 风控触发的卖出（signal_name 只是内部规则名，来源就是风控规则本身）
_RISK_SIGNAL_TYPES = ("STOP_LOSS", "TAKE_PROFIT", "TRAILING_STOP")
_TRADE_TYPE_LABEL = {"BUY": "买入", "SELL": "卖出", "SPLIT": "送转"}

# 印刷版（PDF）明细行上限：避免 6000+ 成交 / 13000+ 事件打出数百页
_PDF_TRADE_ROWS = 300
_PDF_GATE_ROWS = 40
_PDF_GATE_GROUPS = 8


def _signal_source(t: dict) -> str:
    """成交的「信号来源」：公式信号 → 开仓·动量1号；风控 → 风控·止损；
    送转批次 → 公司行为·送转；取不到信号名 → 未知（表格下方统一说明原因）。"""
    if t.get("trade_type") == "SPLIT":
        return "公司行为 · 送转"
    name = str(t.get("signal_name") or "").strip()
    stype = str(t.get("signal_type") or "").strip()
    label = _SIGNAL_TYPE_LABEL.get(stype, stype)
    if not name:
        return "未知"
    if stype in _RISK_SIGNAL_TYPES or not stype:
        return f"风控 · {label}" if label else f"风控 · {name}"
    return f"{label or '信号'} · {name}"


def _trades_section(detail: dict, for_pdf: bool = False) -> str:
    trades = detail.get("trades") or []
    title = "九、交易明细"
    if not trades:
        return _section(title, _empty("本次回测无成交记录"))
    ordered = sorted(trades, key=lambda x: str(x.get("bar_time") or ""))
    # 印刷版只保留最近 N 笔（长周期回测 6000+ 笔会打出数百页，完整明细走成交 CSV）
    if for_pdf and len(ordered) > _PDF_TRADE_ROWS:
        ordered = ordered[-_PDF_TRADE_ROWS:]
    rows, row_cls = [], []
    unknown = 0
    for t in ordered:
        source = _signal_source(t)
        if source == "未知":
            unknown += 1
        rows.append([
            esc(str(t.get("bar_time") or "")[:16]),
            esc(t.get("strategy_name") or f"#{t.get('strategy_id')}"),
            esc(source),
            esc(t.get("stock_code")), esc(_TRADE_TYPE_LABEL.get(
                str(t.get("trade_type") or ""), t.get("trade_type"))),
            f"{t['price']:.3f}" if t.get("price") is not None else "—",
            str(t.get("quantity", 0)),
            f"{t['amount']:,.2f}" if t.get("amount") is not None else "—",
            f"{t['commission']:,.2f}" if t.get("commission") is not None else "—",
            f"{t['stamp_duty']:,.2f}" if t.get("stamp_duty") is not None else "—",
            f"{t['transfer_fee']:,.2f}" if t.get("transfer_fee") is not None else "—",
        ])
        ttype = str(t.get("trade_type") or "")
        row_cls.append([None, None, None, None,
                        {"BUY": "pos", "SELL": "neg"}.get(ttype),
                        None, None, None, None, None, None])
    split_count = sum(1 for t in trades if t.get("trade_type") == "SPLIT")
    body = []
    if for_pdf and len(ordered) < len(trades):
        body.append(
            f'<p class="note">印刷版仅列最近 {len(ordered)} 笔成交'
            f'（本次共 {len(trades)} 笔）；完整明细请导出「成交 CSV」。</p>')
    body.append(f'<div class="scroll-tbl">{_table(["时间", "策略", "信号来源", "代码", "类型", "价格", "数量", "金额", "佣金", "印花税", "过户费"], rows, row_cls)}</div>')
    body.append(
        f'<p class="note">共 {len(trades)} 笔成交'
        + (f'（含 {split_count} 笔送转零成本批次，价格为 0、金额/费用为 0，'
           '股数已按摊薄后均价口径计入持仓）' if split_count else '')
        + '。费用含佣金、印花税、过户费；买卖红涨绿跌为 A 股口径（买入红、卖出绿）。</p>')
    body.append('<p class="note">信号来源 = 触发该笔成交的信号：公式信号显示「信号类型 · 公式名」'
                '（开仓/加仓/减仓/清仓），风控卖出显示「风控 · 止损/止盈/移动止损」。'
                + (f'其中 {unknown} 笔未记录信号名，标为「未知」（旧记录或非信号来源的成交，'
                   '如强平/人工干预，无法追溯到具体信号）。' if unknown else '')
                + '</p>')
    return _section(title, "".join(body))


# ---------------------------------------------------------------------------
# 采纳验收（B6）与门控释放/召回时间轴
# ---------------------------------------------------------------------------
_GATE_RELEASE_STATUS_TEXT = {
    "IDLE": "空闲", "PENDING_RELEASE": "待释放（延迟期）",
    "RELEASED": "已释放", "REOPENING": "召回中",
}


def _acceptance_section(detail: dict) -> str:
    """B6 采纳验收：与详情页「采纳验收」同表（绝对/相对收益口径）。

    报告此前缺这块——详情页有「通过/未通过」的逐项检查，离线报告里看不到，
    等于考核结论无法归档。
    """
    title = "采纳验收（B6 考核口径）"
    acc = detail.get("acceptance") or {}
    checks = acc.get("checks") or []
    if not checks:
        return _section(title, _empty("该记录无验收结论（旧记录未计算）"))
    profile = "相对收益" if acc.get("profile") == "relative" else "绝对收益"
    verdict = {True: "通过", False: "未通过", None: "数据不足"}.get(acc.get("pass"))
    rows, row_cls = [], []
    for c in checks:
        v = c.get("value")
        th = c.get("threshold")
        passed = c.get("pass")
        rows.append([
            esc(c.get("label") or c.get("metric")),
            esc(f"{c.get('op') or ''}{float(th):.4f}" if th is not None else "—"),
            "—" if v is None else f"{float(v):.4f}",
            {True: "通过", False: "未通过", None: "数据不足"}.get(passed),
        ])
        row_cls.append([None, None,
                        (cls(1) if passed else cls(-1)) if passed is not None else None,
                        None])
    body = [
        f"<p>口径：<b>{profile}</b>；总体结论：<b>{verdict}</b>"
        "（与详情页「采纳验收」同一套检查；切换口径结论可能不同）。</p>",
        _table(["检查项", "门槛", "实际值", "结论"], rows, row_cls),
    ]
    return _section(title, "".join(body))


def _gate_release_section(detail: dict, for_pdf: bool = False) -> str:
    """资金池门控释放/召回时间轴（只读）：详情页有、报告此前缺失。"""
    title = "门控释放/召回时间轴（只读）"
    gr = detail.get("gate_release") or {}
    if not gr:
        return _section(title, _empty(
            "本次回测未启用门控释放/召回建模（gate_release_plan）"))
    events = gr.get("events") or []
    budgets = "、".join(f"#{esc(k)} {esc(v)}"
                       for k, v in (gr.get("final_budgets") or {}).items())
    head = (f"版本 {esc(gr.get('version') or '—')}；"
            f"出借方 #{esc(gr.get('lender_strategy_id'))} → "
            f"借款方 #{esc(gr.get('borrower_strategy_id'))}"
            + (f"；最终额度 {budgets}" if budgets else ""))
    if not events:
        return _section(title, f"<p>{head}</p>"
                        + _empty("区间内没有释放/召回动作（门控未关闭或资金池未启用）"))
    shown = events[:_PDF_GATE_ROWS * 5] if for_pdf else events
    rows = []
    for e in shown:
        recalled = e.get("recalled") or []
        due = e.get("due_recalled") or []
        shortfall = e.get("shortfall")
        rows.append([
            esc(str(e.get("day") or "")[:10]),
            esc(e.get("gate")),
            esc(_GATE_RELEASE_STATUS_TEXT.get(str(e.get("status")), e.get("status"))),
            esc("、".join(e.get("reasons") or []) or "—"),
            esc(e.get("release_amount") or "—"),
            (f"{len(recalled)} 笔" + ("（含到期）" if due else "")) if recalled else "—",
            esc(shortfall) if shortfall and str(shortfall) not in ("0", "0.00") else "—",
        ])
    body = [f"<p>{head}</p>"]
    if for_pdf and len(shown) < len(events):
        body.append(f'<p class="note">印刷版仅列前 {len(shown)} 条'
                    f'（共 {len(events)} 条）；完整内容请导出 HTML 报告。</p>')
    body.append(_table(["日期", "门控", "状态", "原因码", "释放额", "召回", "缺口"], rows))
    body.append(
        '<p class="note">口径：T+1 确认关闭 → T+2 释放闲置额度；恢复确认后立即召回并'
        '冻结对方额度；已持仓不强制卖出，只禁止新增。本区块只读，不改变既有回测结果。</p>')
    return _section(title, "".join(body))


# ---------------------------------------------------------------------------
# 附录：参数与口径快照（离线归档 / 复现）
# ---------------------------------------------------------------------------
def _num_money(v: Any) -> str:
    try:
        return money(float(v))
    except (TypeError, ValueError):
        return "—"


def _params_snapshot_section(detail: dict) -> str:
    """只读 params_snapshot，列出本次回测的全局参数 / 策略参数 / 股票池规模。

    报告此前完全没有参数区：拿一份 PDF 无法确认公式、风控阈值、执行档位与
    时点股票池口径，也就无法复现。这里只展示快照里已冻结的值，缺键写「—」。
    """
    title = "附录：参数与口径快照"
    snap = detail.get("params_snapshot") or {}
    if not snap:
        return _section(title, _empty("该记录无参数快照（旧记录），无法列出参数明细"))

    def _txt(v, default: str = "—") -> str:
        return esc(v) if v is not None and v != "" else default

    def _eval_periods_cell(s) -> str:
        """风控评估周期：NULL=跟随本策略周期；旧快照没有该键（口径未知）写「—」。"""
        if "risk_eval_periods" not in s:
            return "—"
        return _txt(s.get("risk_eval_periods"), "跟随周期")

    def _exit_mode_profile(s) -> str:
        mode = s.get("exit_mode") or "live"
        bars = s.get("time_stop_bars")
        desc = {
            "live": "完整风控（止损/止盈/移动止损，与实盘一致）",
            "signal": "关全部风控，固定持有 %s 个交易日（测信号 alpha 衰减）",
            "trailing": "仅移动止损",
            "hybrid": "三段风控 + 时间止损（%s 个交易日）",
        }
        text = desc.get(mode, "未知模式")
        if is_time_stop_mode(mode) and bars:
            text = text % esc(bars)
        return _txt(mode) + "：" + text

    pit = snap.get("pool_timeline") or {}
    rank = snap.get("open_rank") or {}
    exe = snap.get("execution") or {}
    ca = snap.get("corporate_actions") or {}
    # 2026-12-18：legacy 档 + run 级覆盖时，profile 单看会误判为「全关」；
    # 把实际生效的开关一并列出（老记录缺键时不显示，保持旧报告逐字不变）。
    exe_profile = _txt(exe.get("profile"))
    _exe_label = {
        "price_limit_check_enabled": "涨跌停校验",
        "volume_limit_enabled": "成交量约束",
        "volume_limit_ratio": "成交量占比",
        "adaptive_slippage_enabled": "自适应滑点",
        "daily_close_peak_enabled": "日末峰值保护",
    }
    _effective = [_exe_label.get(k, k) for k in (exe.get("effective_flags") or [])]
    if _effective:
        exe_profile += "（生效覆盖：" + "、".join(_effective) + "）"
    rows = [
        ["基准指数", _txt(snap.get("benchmark_index"))],
        ["初始资金", _num_money(snap.get("initial_capital"))],
        ["复权模式", _txt(snap.get("dividend_mode"))],
        ["执行档位", exe_profile],
        ["名额分配", (f"{esc(rank.get('mode'))}（{esc(rank.get('version'))}）"
                  if rank.get("mode") else "—")],
        ["市场门控", "开" if snap.get("market_gate_enabled") else "关"],
        ["公司行为", (f"开（{esc(ca.get('event_count'))} 个事件）"
                  if ca.get("enabled") else "关")],
        ["时点股票池", (f"开（{esc(pit.get('interval_count'))} 段成分区间）"
                    if pit.get("enabled") else "关")],
        ["容量模型", _txt(snap.get("capacity_model_version"), "v1")],
        ["退出模式", _exit_mode_profile(snap)],
        ["流动性口径", _txt(snap.get("liquidity_caliber"), "same_day_bar")],
        ["滑点口径", _txt(snap.get("slippage_caliber"), "same_day_bar")],
    ]
    body = ["<h3>全局参数</h3>", _table(["项目", "取值"], rows)]
    strat_rows = []
    for s in (snap.get("strategies") or []):
        strat_rows.append([
            f"#{esc(s.get('id'))} {esc(s.get('name') or '')}",
            _txt(s.get("formula_id")), _txt(s.get("period")),
            _eval_periods_cell(s),
            _txt(s.get("max_positions")),
            _txt(s.get("stop_loss_ratio")), _txt(s.get("take_profit_ratio")),
            _txt(s.get("trailing_stop_ratio")), _txt(s.get("capital_ratio")),
        ])
    if strat_rows:
        body.append("<h3>策略参数</h3>")
        body.append(_table(
            ["策略", "公式", "周期", "风控评估周期", "最大持仓", "止损", "止盈",
             "移动止损", "资金占比"],
            strat_rows))
    pools = snap.get("stock_pool_codes") or {}
    if pools:
        body.append("<h3>股票池成分规模</h3>")
        body.append(_table(
            ["策略 ID", "成分数量"],
            [[esc(str(k)), str(len(v or []))] for k, v in sorted(pools.items())]))
    body.append(
        '<p class="note">本附录只读回测开始时冻结的参数快照（只读展示，不参与计算）；'
        '「—」表示该记录生成时尚未冻结该维度——口径未知，不可与新记录混比。</p>')
    return _section(title, "".join(body))


# ---------------------------------------------------------------------------
# 策略绩效评估（组合 + 各策略指标）
# ---------------------------------------------------------------------------
_EVAL_ROWS = [
    ("total_return", "总收益", "pct"), ("annual_return", "年化收益", "pct"),
    ("max_drawdown", "最大回撤", "pct"), ("volatility", "年化波动率", "pct"),
    ("sharpe_ratio", "夏普比率", "num"), ("sortino_ratio", "索提诺比率", "num"),
    ("downside_volatility", "年化下行波动率", "pct"),
    ("calmar_ratio", "卡玛比率", "num"), ("win_rate", "胜率", "pct"),
    ("profit_factor", "盈亏比", "num"), ("total_trades", "交易次数", "int"),
    ("benchmark_return", "基准收益", "pct"), ("avg_holding_days", "平均持仓天数", "num"),
    ("beta", "Beta", "num"), ("jensen_alpha", "Jensen α(年化)", "pct"),
    ("excess_annual_return", "年化超额", "pct"), ("tracking_error", "跟踪误差", "pct"),
    ("information_ratio", "信息比率", "num"), ("up_capture_ratio", "上行捕获", "pct"),
    ("down_capture_ratio", "下行捕获", "pct"), ("excess_max_drawdown", "超额回撤", "pct"),
    ("excess_calmar_ratio", "超额卡玛", "num"),
    ("annual_turnover", "年化换手（双边）", "turnover"), ("total_cost_ratio", "交易成本/日均总资产", "pct"),
    ("avg_position_utilization", "平均仓位利用率", "pct"), ("empty_days_ratio", "空仓日占比", "pct"),
    ("max_single_weight", "最大单票权重", "pct"), ("hhi", "持仓集中度 HHI", "num"),
    ("max_consecutive_loss_days", "最长连亏天数", "int"),
    ("max_consecutive_profit_days", "最长连盈天数", "int"),
    ("worst_daily_return", "最差单日收益", "pct"), ("worst_weekly_return", "最差单周收益", "pct"),
    ("return_skewness", "收益偏度", "num"), ("return_kurtosis", "收益峰度", "num"),
]


def _eval_rows(ev: dict) -> List[List[str]]:
    out = []
    for key, label, kind in _EVAL_ROWS:
        v = ev.get(key)
        if v is None:
            continue
        if kind == "pct":
            out.append([label, pct(v), cls(v)])
        elif kind == "int":
            out.append([label, str(int(v)), ""])
        elif kind == "turnover":
            out.append([label, f"{num(v)}×/年", cls(v)])
        else:
            out.append([label, num(v), cls(v)])
    return out


def _contribution_map(detail: dict) -> dict:
    """策略级收益贡献归因字段（主口径，与详情页 strategyCards 同源）。

    优先取 ``strategy_contributions``（含期初分账/期末分账净值等全字段），
    再用 ``strategy_evaluations`` 中 get_record_detail 注入的贡献字段补齐，
    兼容只含评估条目的详情 payload。
    """
    out: dict = {}
    for c in detail.get("strategy_contributions") or []:
        sid = c.get("strategy_id")
        if sid is not None:
            out[sid] = dict(c)
    for s in detail.get("strategy_evaluations") or []:
        sid = s.get("strategy_id")
        if sid is None:
            continue
        entry = dict(out.get(sid) or {})
        for k in ("strategy_name", "contribution_rate", "contribution_amount",
                  "overdrawn", "min_ledger_cash", "no_equity_curve"):
            if entry.get(k) is None and s.get(k) is not None:
                entry[k] = s[k]
        entry.setdefault("strategy_name", s.get("strategy_name"))
        out[sid] = entry
    return out


def _contribution_block(c: dict) -> str:
    """单个策略的「收益贡献（主口径）」表 + 负现金透支警示（与详情页同文案）。"""
    if not c:
        return ""
    rate = c.get("contribution_rate")
    amount = c.get("contribution_amount")
    min_cash = c.get("min_ledger_cash")
    overdrawn = c.get("overdrawn") is True
    rows = [
        ["贡献收益率", pct_signed(rate) if rate is not None else "—"],
        ["贡献金额(元)", money(amount)],
        ["期初分账资金(元)", money(c.get("initial_allocation"))],
        ["期末分账净值(元)", money(c.get("ending_ledger_value"))],
        ["分账现金最低值(元)", money(min_cash)],
    ]
    classes = [[None, cls(rate)], [None, cls(amount)], [None, None],
               [None, None], [None, "fail" if overdrawn else None]]
    parts = ['<div class="sub-h">收益贡献（主口径）</div>',
             _table(["指标", "数值"], rows, classes)]
    if overdrawn:
        parts.append(
            '<div class="spb"><div class="spb-t">⚠ 分账现金曾透支'
            + (f'至 {money(min_cash)} 元' if min_cash is not None else '')
            + '</div><ul><li>该策略占用了其他策略的现金（无息融资），已产生隐含杠杆；'
            '下方「分账净值口径」指标含杠杆放大，不可作为该策略独立绩效或与组合收益直接比较。'
            '</li></ul></div>')
    if c.get("no_equity_curve"):
        parts.append('<p class="note">该策略在回测区间内 0 成交且无持仓，'
                     '对组合收益贡献为 0，不产出策略级曲线与指标。</p>')
    return "".join(parts)


def _strategy_eval_section(detail: dict) -> str:
    ev = detail.get("evaluations")
    sevs = detail.get("strategy_evaluations") or []
    cmap = _contribution_map(detail)
    if not ev and not sevs and not cmap:
        return ""
    title = "六、策略绩效评估"
    body = [
        '<p class="note">总收益、累计收益与回撤从回测初始权益起算，包含首日盈亏；'
        '超额最大回撤采用几何相对净值 (1+策略日收益)/(1+基准日收益) 累乘。</p>'
    ]
    if cmap:
        body.append(
            '<p class="note">策略绩效以<b>收益贡献（主口径）</b>为准：把组合每日盈亏精确分解到各策略'
            '（Σ贡献收益率 = 组合总收益率）；<b>分账净值口径</b>含跨策略融资（负现金=无息借款），'
            '仅作辅助参考，不可作为独立绩效或与组合收益直接比较。</p>')
    if ev:
        cards = "".join([
            _kpi("总收益", pct(ev.get("total_return")), value_cls=cls(ev.get("total_return"))),
            _kpi("年化收益", pct(ev.get("annual_return")), value_cls=cls(ev.get("annual_return"))),
            _kpi("最大回撤", pct(ev.get("max_drawdown")), value_cls="neg"),
            _kpi("夏普比率", num(ev.get("sharpe_ratio"))),
            _kpi("年化波动率", pct(ev.get("volatility"))),
            _kpi("卡玛比率", num(ev.get("calmar_ratio"))),
        ])
        body.append(f'<div class="kpi-grid">{cards}</div>')
        body.append("<h3>组合整体指标</h3>")
        evs = _eval_rows(ev)
        rows = [[label, value] for label, value, _ in evs]
        body.append(_table(["指标", "数值"], rows, [[None, c] for _, _, c in evs]))
    if sevs:
        for s in sevs:
            sid = s.get("strategy_id")
            body.append(f"<h3>策略 #{sid}：{esc(s.get('strategy_name'))}</h3>")
            c = cmap.get(sid)
            if c:
                body.append(_contribution_block(c))
            srows = _eval_rows(s)
            if srows:
                body.append('<div class="sub-h">分账净值口径指标（辅助参考，含跨策略融资）</div>')
                rows = [[label, value] for label, value, _ in srows]
                body.append(_table(["指标", "数值"], rows,
                                   [[None, c2] for _, _, c2 in srows]))
            elif not c:
                body.append(_empty("无评估数据"))
    elif cmap:
        for c in detail.get("strategy_contributions") or []:
            sid = c.get("strategy_id")
            body.append(f"<h3>策略 #{sid}：{esc(c.get('strategy_name'))}</h3>")
            body.append(_contribution_block(cmap.get(sid, c)))
    return _section(title, "".join(body))


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _echarts_source() -> str:
    return _find_echarts_source().read_text(encoding="utf-8")


def _find_echarts_source() -> Path:
    """定位 echarts.min.js 的完整路径。

    dev 环境用 __file__ 推算 web/node_modules（源码仓库内存在）；打包后
    (Nuitka standalone) __file__ 指向 _internal，仓库不存在于 exe 目录，
    因此回退到 argv[0]（启动的 exe）同级目录——build_package.py 会把
    echarts.min.js 复制到分发根目录（与 config.yaml 同级，定位口径与
    core/config.py 一致）。
    """
    candidates: List[Path] = [_ECHARTS_PATH]
    if sys.argv:
        exe_dir = Path(sys.argv[0]).resolve().parent
        candidates.append(
            exe_dir / "web" / "node_modules" / "echarts" / "dist" / "echarts.min.js")
        candidates.append(exe_dir / "echarts.min.js")
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        "未找到 echarts.min.js（离线报告需内联 ECharts 运行时），已尝试："
        + ", ".join(str(p) for p in candidates))


_CSS = """
body{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;margin:0;background:#f5f6f8;color:#1f2937}
.wrap{max-width:1080px;margin:0 auto;padding:24px 28px 64px}
h1{font-size:22px;margin:0 0 6px} h2{font-size:17px;border-left:4px solid #4a7ec4;padding-left:10px;margin:28px 0 12px}
h3{font-size:14px;color:#374151;margin:18px 0 8px}
.sub-h{font-size:13px;color:#374151;font-weight:700;margin:10px 0 6px}
section{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:16px 20px;margin-top:18px}
.meta{font-size:13px;color:#4b5563;line-height:1.9;margin-bottom:14px}.gen{color:#9ca3af;font-size:12px}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin:10px 0}
.kpi{background:#f9fafb;border:1px solid #eef0f3;border-radius:6px;padding:10px 12px}
.kpi-label{font-size:12px;color:#6b7280}.kpi-value{font-size:19px;font-weight:700;margin-top:2px}
.kpi-sub{font-size:11px;color:#9ca3af;margin-top:3px;min-height:14px}
table{border-collapse:collapse;width:100%;font-size:12.5px;margin:8px 0 12px}
th,td{border:1px solid #e5e7eb;padding:6px 8px;text-align:right;white-space:normal;overflow-wrap:break-word}
th:first-child,td:first-child{text-align:left}th{background:#f3f4f6;color:#374151;white-space:nowrap}
.pos{color:#c0392b}.neg{color:#1e7e4f}.error{color:#c0392b;font-weight:700}
/* 勾稽自检「结果」列强调：通过=绿、需复核=琥珀、重点复核/失败=红 */
.pass{color:inherit}.warn{color:#b45309;font-weight:700}.fail{color:#c0392b;font-weight:700}
/* 持续性检验判定色（与涨跌红绿解耦，与前端 Backtest.vue 同口径）：
   蓝=原始净值未见恶化/风格观察特征、金=关注(信号混合)、红=疑似衰减、灰=未评估 */
.kpi-value.lv-alpha_decay{color:#c0392b}.kpi-value.lv-style_pendulum{color:#2b5c8a}
.kpi-value.lv-mixed{color:#8a6d1c}.kpi-value.lv-stable{color:#2b5c8a}
.kpi-value.lv-insufficient{color:#9ca3af}
.sig-bad{color:#c0392b;font-weight:700}.sig-mixed{color:#8a6d1c;font-weight:700}.sig-good{color:#2b5c8a;font-weight:700}.sig-na{color:#9ca3af;font-weight:700}
.empty{background:#f9fafb;border:1px dashed #d1d5db;border-radius:6px;padding:18px;text-align:center;color:#6b7280;font-size:13px}
.note{font-size:12px;color:#9ca3af;margin:6px 0}
.spb{background:rgba(180,83,9,.10);border:1px solid #e29b4f;border-left:4px solid #b45309;border-radius:6px;padding:12px 16px;margin:12px 0}
.spb-t{color:#b45309;font-weight:700;font-size:13.5px;margin-bottom:6px}
.spb-t span{font-weight:400;color:#6b7280;font-size:12px;margin-left:6px}
.spb ul{margin:0;padding-left:20px;color:#374151;font-size:12.5px;line-height:1.7}
.chart{width:100%;min-width:760px;margin:8px 0}
.chart-box{width:100%;overflow-x:auto;overflow-y:hidden}
details{margin:8px 0}summary{cursor:pointer;font-size:13px;color:#4b5563}
.scroll-tbl{max-height:72vh;overflow:auto}
.gate-code{color:#9ca3af;font-size:10px;margin-left:4px}
pre.json-dump{background:#0f172a;color:#e2e8f0;border-radius:6px;padding:12px;font-size:11px;line-height:1.5;max-height:480px;overflow:auto;white-space:pre-wrap;word-break:break-all}

/* ===== 打印版式（A4）：仅作用于 @media print，不影响屏幕预览 ===== */
@media print{
  html,body{background:#fff}
  body{font-size:10pt;line-height:1.5;color:#111827;
       -webkit-print-color-adjust:exact;print-color-adjust:exact}
  .wrap{max-width:none;margin:0;padding:0}
  h1{font-size:18pt;line-height:1.3;margin:0 0 8pt;padding-bottom:6pt;
     border-bottom:1.5pt solid #4a7ec4;break-after:avoid}
  h2{font-size:13pt;line-height:1.35;margin:0 0 8pt;padding-left:8pt;
     border-left:3pt solid #4a7ec4;break-after:avoid}
  h3{font-size:10.5pt;line-height:1.4;margin:8pt 0 4pt;break-after:avoid}
  /* 章节强制分页：封面（标题/概览/净值图）之后每章新起一页 */
  section{background:none;border:0;border-radius:0;padding:0;margin:0;
          break-inside:auto;break-before:page}
  section:first-of-type{break-before:auto}
  .meta{font-size:9pt;line-height:1.7;margin:0 0 8pt}
  .gen{font-size:8pt}
  .kpi-grid{grid-template-columns:repeat(3,1fr);gap:6pt;margin:6pt 0 10pt;
            break-inside:avoid}
  .kpi{padding:6pt 8pt}
  .kpi-label{font-size:8pt}.kpi-value{font-size:13pt}.kpi-sub{font-size:7.5pt}
  /* 表格：正文宽度内自适应换行，禁止横向溢出；跨页重复表头，行不拆断 */
  table{font-size:8.5pt;margin:4pt 0 8pt;width:100%;table-layout:auto}
  th,td{padding:3pt 4pt;white-space:normal;overflow-wrap:break-word}
  th{background:#f3f4f6!important;color:#374151;white-space:nowrap}
  thead{display:table-header-group;break-after:avoid}
  tfoot{display:table-footer-group}
  tr{break-inside:avoid}
  /* 屏幕上的滚动容器在打印时展开，避免只打出可视区（成交明细被截断） */
  .scroll-tbl{max-height:none;overflow:visible}
  .chart-box{overflow:visible;break-inside:avoid}
  .chart{min-width:0;width:100%;margin:4pt 0}
  /* ECharts 画布按屏幕宽度初始化，打印时等比缩进正文宽度，不横向溢出 */
  .chart canvas{max-width:100%!important;height:auto!important}
  .spb,.empty{break-inside:avoid}
  /* details 下钻明细：导出/PDF 直接展开铺出，不再只留一行「点击展开」
     （::details-content 是 Chromium 131+ 的 details 内容槽，仅在打印媒体下可见） */
  details{break-inside:auto;margin:4pt 0}
  details::details-content{content-visibility:visible;display:block}
  details:not([open])>*:not(summary){display:block!important}
  details>summary{list-style:none;font-size:9pt;font-weight:600;
                  color:#374151;break-after:avoid}
  details>summary::-webkit-details-marker{display:none}
  .spb ul{font-size:9pt}
  .note{font-size:8pt;margin:4pt 0;break-before:avoid}
  pre.json-dump{max-height:none;overflow:visible}
}
"""


def _css_string(value: Any) -> str:
    """把任意文本转成可安全放进 CSS 字符串（@page 页眉/页脚）的形式。"""
    text = " ".join(str(value or "").split())
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _print_page_css(rec: dict) -> str:
    """按报告生成 A4 页面规则：纸张/页边距 + 页眉（报告名）+ 页脚（页码）。

    Chromium(≥131) 支持 @page 外边距盒，由 PDF 打印时直接渲染页眉页脚；
    旧版浏览器不支持时静默忽略，不影响正文排版。
    """
    name = _css_string(rec.get("name")) or "未命名"
    return (
        "@page{size:A4 portrait;margin:16mm 14mm 16mm 14mm;"
        '@top-left{content:"回测分析报告";font-size:8pt;color:#6b7280}'
        f'@top-right{{content:"{name}";font-size:8pt;color:#6b7280}}'
        '@bottom-right{content:"第 " counter(page) " 页 / 共 " '
        'counter(pages) " 页";font-size:8pt;color:#6b7280}'
        "}"
    )


def build_html_report(detail: dict, for_pdf: bool = False) -> str:
    """离线单文件报告。

    ``for_pdf=True`` 时裁剪明细表（成交/逐闸门下钻）：记录 4 这类长周期回测有
    6000+ 成交、13000+ 决策事件，全量进 PDF 会打出 700+ 页、80MB+，实际不可用。
    印刷版只保留最近成交与每个闸门前若干条，完整数据仍走 HTML / CSV。
    """
    charts: List[Tuple[str, dict]] = []
    nav = _nav_chart(detail.get("snapshots") or [])
    nav_html = ""
    if nav:
        charts.append(nav)
        nav_html = _section("净值 / 基准 / 回撤", _chart("chart-nav", 380))

    body = (
        _overview(detail)
        + _acceptance_section(detail)
        + nav_html
        + _capital_caliber_section(detail, charts)
        + _drawdown_episode_section(detail)
        + _reconciliation_section(detail)
        + _crisis_section(detail, charts)
        + _cost_capacity_section(detail)
        + _market_regime_section(detail, charts)
        + _robustness_section(detail)
        + _persistence_section(detail, charts)
        + _strategy_eval_section(detail)
        + _returns_bucket_section(detail, charts)
        + _signal_funnel_section(detail)
        + _execution_audit_section(detail)
        + _participation_section(detail)
        + _exit_reason_section(detail)
        + _data_quality_section(detail)
        + _decision_section(detail, for_pdf=for_pdf)
        + _gate_release_section(detail, for_pdf=for_pdf)
        + _trades_section(detail, for_pdf=for_pdf)
        + _params_snapshot_section(detail)
    )
    options = {cid: opt for cid, opt in charts}
    options_json = json.dumps(options, ensure_ascii=False).replace("</", "<\\/")
    boot = """
<script>
var __CHARTS__ = __OPTIONS__;
// 日期轴标签只显示月-日，避免拥挤
function __datefmt(v){ return v ? String(v).slice(5) : v; }
// JSON 无法携带函数：option 里写占位符，这里递归替换成函数。
// '__FMT4__'/'__FMT4P__' → 四位小数（与详情页 tooltip/endLabel 同口径）；
// tooltip 占位符 → 直接读 data.value 的 formatter，避免 ECharts 字符串模板把
// {c1}~{c5} 当系列索引、把 {@[2]} 原样显示。
function __fmt4(v){ return typeof v === 'number' ? v.toFixed(4) : v; }
function __fmt4p(p){ var v = p && p.value; return typeof v === 'number' ? v.toFixed(4) : (v == null ? '' : v); }
function __ttHeat(p){
  var v = p && p.data && p.data.value;
  var n = Array.isArray(v) ? v[2] : null;
  var s = typeof n === 'number' ? ((n > 0 ? '+' : '') + n.toFixed(1) + '%') : '—';
  return (p && p.name ? p.name : '') + '<br/>收益率：' + s;
}
function __ttBox(label){
  return function(p){
    var d = p && p.data;
    var v = d && (d.value || d);
    if (!Array.isArray(v)) v = [];
    var f = function(x){ return typeof x === 'number' ? x.toFixed(1) + '%' : '—'; };
    // ECharts boxplot 数值顺序：[最小, Q1, 中位数, Q3, 最大]
    return (p && p.name ? p.name : '') + '（' + label + '收益）<br/>'
      + '最大值：' + f(v[4]) + '<br/>'
      + '上四分位 Q3：' + f(v[3]) + '<br/>'
      + '中位数：' + f(v[2]) + '<br/>'
      + '下四分位 Q1：' + f(v[1]) + '<br/>'
      + '最小值：' + f(v[0]);
  };
}
function __fixFmt(node){
  if (!node || typeof node !== 'object') return node;
  Object.keys(node).forEach(function(k){
    var v = node[k];
    if (v === '__FMT4__') node[k] = __fmt4;
    else if (v === '__FMT4P__') node[k] = __fmt4p;
    else if (v === '__TT_HEAT__') node[k] = __ttHeat;
    else if (v === '__TT_BOX_DAILY__') node[k] = __ttBox('日');
    else if (v === '__TT_BOX_MONTH__') node[k] = __ttBox('月');
    else if (v && typeof v === 'object') __fixFmt(v);
  });
  return node;
}
var __INSTANCES__ = [];
document.querySelectorAll('.chart').forEach(function(el){
  var opt = __CHARTS__[el.id];
  if(!opt) return;
  opt = __fixFmt(opt);
  // 离线报告是静态快照：关闭入场动画，避免打印瞬间截到画到一半的图表
  opt.animation = false;
  [opt.xAxis].flat().forEach(function(ax){
    if(ax && ax.axisLabel && ax.axisLabel.formatter === '__DATEFMT__'){
      ax.axisLabel.formatter = __datefmt;
    }
  });
  var ch = echarts.init(el, null, {renderer:'canvas', devicePixelRatio: 2});
  ch.setOption(opt);
  __INSTANCES__.push(ch);
});
// 窗口尺寸变化/缩放后重算布局，避免 canvas 停在初始化时的宽度导致文字挤压
window.addEventListener('resize', function(){
  __INSTANCES__.forEach(function(ch){ ch.resize(); });
});
// 打印/导出 PDF 前后按版式宽度重排一次，保证 canvas 不被拉伸模糊
window.addEventListener('beforeprint', function(){
  __INSTANCES__.forEach(function(ch){ ch.resize(); });
});
window.addEventListener('afterprint', function(){
  __INSTANCES__.forEach(function(ch){ ch.resize(); });
});
</script>
""".replace("__OPTIONS__", options_json)
    rec = detail.get("record") or {}
    return (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>回测分析报告 - {esc(rec.get('name'))}</title>"
        f"<style>{_CSS}{_print_page_css(rec)}</style></head><body><div class=\"wrap\">"
        f"<h1>回测分析报告：{esc(rec.get('name'))}</h1>"
        f"<script>{_echarts_source()}</script>"
        f"{body}{boot}</div></body></html>"
    )
