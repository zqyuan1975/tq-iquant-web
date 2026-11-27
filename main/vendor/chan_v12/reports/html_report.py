"""
HTML可视化报告 — 纯SVG零依赖K线图
==================================
生成带K线图（蜡烛+MA5/20/60+缠论笔/中枢/买卖点标注）的HTML复盘报告。
技术：纯Python生成SVG，无外部绘图依赖，浏览器直接打开。
"""
import os
from datetime import datetime
from typing import Dict, List, Any, Optional

import pandas as pd

REPORT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")

# SVG画布尺寸
W, H, PAD_L, PAD_R, PAD_T, PAD_B = 900, 420, 60, 20, 30, 30

# 中国习惯：红涨绿跌
COLOR_UP = "#e64545"
COLOR_DOWN = "#2e9e4f"
COLOR_MA5 = "#f5a623"
COLOR_MA20 = "#4a90d9"
COLOR_MA60 = "#9b59b6"


def _to_svg_rgb(hex_color: str) -> str:
    return hex_color


def render_kline_svg(df: pd.DataFrame, bi_list: Optional[List[Dict]] = None,
                     zs_list: Optional[List[Dict]] = None,
                     buy_points: Optional[Dict] = None,
                     sell_points: Optional[Dict] = None,
                     show_ma: bool = True) -> str:
    """
    渲染K线SVG。
    df: 日线K线（date/open/high/low/close/volume）
    bi_list: 缠论笔列表（start_idx/end_idx/start_price/end_price/type）
    zs_list: 中枢列表（zg/zd/start_idx/end_idx）
    buy_points/sell_points: classify_buy_points 输出的买/卖点dict
    """
    if df is None or len(df) < 5:
        return "<p>K线数据不足，无法绘图</p>"

    n = len(df)
    # 只绘制最近120根（避免过密）
    start = max(0, n - 120)
    df = df.iloc[start:].reset_index(drop=True)
    n = len(df)

    highs = df["high"].astype(float)
    lows = df["low"].astype(float)
    closes = df["close"].astype(float)
    ymax = float(highs.max())
    ymin = float(lows.min())
    pad = (ymax - ymin) * 0.06 or 1.0
    ymax += pad
    ymin -= pad

    plot_w = W - PAD_L - PAD_R
    plot_h = H - PAD_T - PAD_B
    x_of = lambda i: PAD_L + plot_w * (i + 0.5) / n
    y_of = lambda p: PAD_T + plot_h * (1 - (p - ymin) / (ymax - ymin))
    cw = max(2.0, plot_w / n * 0.6)

    parts = []
    parts.append(f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" '
                 f'style="background:#fff;border:1px solid #ddd;font-family:Consolas,monospace;">')

    # 网格线
    for gy in range(4):
        yy = PAD_T + plot_h * gy / 3
        price = ymax - (ymax - ymin) * gy / 3
        parts.append(f'<line x1="{PAD_L}" y1="{yy:.1f}" x2="{W-PAD_R}" y2="{yy:.1f}" stroke="#eee" stroke-width="1"/>')
        parts.append(f'<text x="{PAD_L-6}" y="{yy+4:.1f}" font-size="10" fill="#999" text-anchor="end">{price:.2f}</text>')

    # K线蜡烛
    for i in range(n):
        o, c = float(df["open"].iloc[i]), float(closes.iloc[i])
        h, l = float(highs.iloc[i]), float(lows.iloc[i])
        x = x_of(i)
        color = COLOR_UP if c >= o else COLOR_DOWN
        # 影线
        parts.append(f'<line x1="{x:.1f}" y1="{y_of(h):.1f}" x2="{x:.1f}" y2="{y_of(l):.1f}" '
                     f'stroke="{color}" stroke-width="1"/>')
        # 实体
        top, bot = max(y_of(o), y_of(c)), min(y_of(o), y_of(c))
        if abs(bot - top) < 1:
            bot = top + 1
        parts.append(f'<rect x="{x-cw/2:.1f}" y="{top:.1f}" width="{cw:.1f}" height="{max(1,bot-top):.1f}" '
                     f'fill="{color}"/>')

    # MA均线
    if show_ma and len(df) >= 5:
        from core.indicators import ma
        for period, color in ((5, COLOR_MA5), (20, COLOR_MA20), (60, COLOR_MA60)):
            ma_series = ma(closes, period)
            pts = []
            for i in range(n):
                v = ma_series.iloc[i]
                if pd.notna(v):
                    pts.append(f"{x_of(i):.1f},{y_of(float(v)):.1f}")
            if len(pts) >= 2:
                parts.append(f'<polyline points="{" ".join(pts)}" fill="none" stroke="{color}" stroke-width="1.2" opacity="0.85"/>')

    # 中枢：半透明矩形（y=zg→zd）
    if zs_list:
        for zs in zs_list[-3:]:
            x1 = x_of(max(0, zs["start_idx"] - start))
            x2 = x_of(min(n - 1, zs["end_idx"] - start))
            y1 = y_of(float(zs["zg"]))
            y2 = y_of(float(zs["zd"]))
            parts.append(f'<rect x="{min(x1,x2):.1f}" y="{min(y1,y2):.1f}" '
                         f'width="{abs(x2-x1):.1f}" height="{max(2,abs(y2-y1)):.1f}" '
                         f'fill="#4a90d9" opacity="0.12" stroke="#4a90d9" stroke-width="0.8" stroke-dasharray="3,2"/>')

    # 缠论笔：虚线连接
    if bi_list:
        pts = []
        for bi in bi_list:
            i1 = bi.get("start_idx", 0) - start
            i2 = bi.get("end_idx", 0) - start
            if 0 <= i1 < n and 0 <= i2 < n:
                pts.append(f"{x_of(i1):.1f},{y_of(float(bi['start_price'])):.1f}")
                pts.append(f"{x_of(i2):.1f},{y_of(float(bi['end_price'])):.1f}")
        if len(pts) >= 4:
            parts.append(f'<polyline points="{" ".join(pts)}" fill="none" stroke="#8e44ad" '
                         f'stroke-width="1.5" stroke-dasharray="5,3" opacity="0.7"/>')

    # 买卖点标注
    def _mark_point(px_idx, price, label, color, dy=0):
        i = px_idx - start
        if 0 <= i < n:
            x, y = x_of(i), y_of(float(price))
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{color}" stroke="#fff" stroke-width="1"/>')
            parts.append(f'<text x="{x:.1f}" y="{y-6+dy:.1f}" font-size="11" font-weight="bold" '
                         f'fill="{color}" text-anchor="middle">{label}</text>')

    if buy_points:
        _mark_point(buy_points.get("latest_fractal_idx", 0), buy_points.get("low", 0) or float(closes.iloc[-1]),
                    "B", "#e64545", dy=-12) if buy_points.get("buy_1") or buy_points.get("buy_2") or buy_points.get("buy_2class") else None
    if sell_points:
        _mark_point(sell_points.get("latest_fractal_idx", 0), float(closes.iloc[-1]), "S", "#2e9e4f", dy=14)

    # 最新价线
    last_close = float(closes.iloc[-1])
    parts.append(f'<line x1="{PAD_L}" y1="{y_of(last_close):.1f}" x2="{W-PAD_R}" y2="{y_of(last_close):.1f}" '
                 f'stroke="#333" stroke-width="0.8" stroke-dasharray="4,3"/>')
    parts.append(f'<text x="{W-PAD_R-4}" y="{y_of(last_close)-4:.1f}" font-size="10" fill="#333" '
                 f'text-anchor="end">{last_close:.2f}</text>')

    # 日期标注
    if "date" in df.columns:
        d_first, d_last = str(df["date"].iloc[0]), str(df["date"].iloc[-1])
        parts.append(f'<text x="{PAD_L}" y="{H-8}" font-size="10" fill="#999">{d_first} → {d_last}（最近{len(df)}根）</text>')

    parts.append('</svg>')
    return "\n".join(parts)


def render_index_svg(df: pd.DataFrame, title: str = "上证指数") -> str:
    """渲染指数收盘价折线图（小图）"""
    if df is None or len(df) < 5:
        return "<p>指数数据不足</p>"
    iw, ih, ip = 900, 200, 50
    n = len(df)
    start = max(0, n - 120)
    df = df.iloc[start:].reset_index(drop=True)
    n = len(df)
    closes = df["close"].astype(float)
    ymax, ymin = float(closes.max()), float(closes.min())
    pad = (ymax - ymin) * 0.08 or 1.0
    ymax, ymin = ymax + pad, ymin - pad
    pw, ph = iw - ip * 2, ih - 40
    pts = []
    for i in range(n):
        x = ip + pw * i / (n - 1) if n > 1 else ip
        y = 25 + ph * (1 - (float(closes.iloc[i]) - ymin) / (ymax - ymin))
        pts.append(f"{x:.1f},{y:.1f}")
    parts = [f'<svg viewBox="0 0 {iw} {ih}" xmlns="http://www.w3.org/2000/svg" style="background:#fff;border:1px solid #ddd;">']
    parts.append(f'<polyline points="{" ".join(pts)}" fill="none" stroke="#4a90d9" stroke-width="1.5"/>')
    parts.append(f'<text x="{ip}" y="14" font-size="11" fill="#666">{title}（最近{len(df)}根）</text>')
    parts.append(f'<text x="{ip+pw}" y="{25+ph}" font-size="10" fill="#999" text-anchor="end">{df["date"].iloc[-1]}</text>')
    parts.append('</svg>')
    return "\n".join(parts)


def build_html_report(stock_code: str, df_day: pd.DataFrame, chan_result: Dict[str, Any],
                      quote: Optional[Dict[str, Any]] = None,
                      index_df: Optional[pd.DataFrame] = None,
                      report_md: str = "") -> str:
    """
    构建单票HTML可视化报告并写文件。
    返回HTML文件路径。
    """
    _ensure_dir()
    code = str(stock_code).zfill(6)
    name = (quote or {}).get("name", code)
    price = (quote or {}).get("price", float(df_day["close"].iloc[-1]) if len(df_day) else 0)

    # K线SVG
    bi_list = chan_result.get("bi_list", []) if isinstance(chan_result.get("bi_list"), list) else []
    zs_list = chan_result.get("zhongshu_list", []) if isinstance(chan_result.get("zhongshu_list"), list) else []
    bp = chan_result.get("buy_points", {}) if isinstance(chan_result.get("buy_points"), dict) else {}
    sp = chan_result.get("sell_points", {}) if isinstance(chan_result.get("sell_points"), dict) else {}
    kline_svg = render_kline_svg(df_day, bi_list, zs_list, bp, sp)

    # 指数图
    index_svg = render_index_svg(index_df) if index_df is not None and len(index_df) > 5 else ""

    # 基本信息
    info = f"<h1>📈 {name}（{code}） 技术分析</h1>"
    info += f"<p style='font-size:15px;color:#555'>现价 <b>{price:.2f}</b>"
    if quote:
        info += f" | 总市值 {(quote.get('total_mv') or 0)/1e8:.0f}亿 | PE {(quote.get('pe') or 0):.1f} | 换手 {(quote.get('turnover_rate') or 0):.2f}% | 量比 {(quote.get('volume_ratio') or 0):.2f}"
    info += "</p>"

    # 缠论/威科夫摘要
    c = chan_result.get("chan_status", "")
    summary = f"<p><b>缠论状态：</b>{c} | 笔数：{chan_result.get('bi_count', 0)} | 中枢数：{chan_result.get('zhongshu_count', 0)}</p>"

    # Markdown正文嵌入（用pre保留格式）
    md_html = ""
    if report_md:
        md_html = f"<h2>复盘报告</h2><div style='background:#f8f8f8;border:1px solid #eee;padding:12px;border-radius:6px;max-height:500px;overflow-y:auto;white-space:pre-wrap;font-family:Consolas,monospace;font-size:13px;line-height:1.6'>{_escape_html(report_md)}</div>"

    html = f"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="UTF-8">
<title>{name}（{code}）技术分析</title>
<style>
body {{ font-family: -apple-system, "Microsoft YaHei", sans-serif; max-width: 960px; margin: 20px auto; padding: 0 16px; color: #333; }}
h1 {{ font-size: 22px; border-bottom: 2px solid #4a90d9; padding-bottom: 8px; }}
h2 {{ font-size: 17px; color: #4a90d9; margin-top: 28px; }}
.svg-wrap {{ margin: 12px 0; }}
</style>
</head>
<body>
{info}
{summary}
<div class="svg-wrap">{kline_svg}</div>
{index_svg}
{md_html}
<hr>
<p style="color:#999;font-size:12px">生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} | 数据来源：通达信行情 | ⚠️ 仅供学习研究，不构成投资建议</p>
</body>
</html>"""

    path = os.path.join(REPORT_DIR, f"report_{code}_{datetime.now().strftime('%Y%m%d')}.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path


def _escape_html(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _ensure_dir():
    os.makedirs(REPORT_DIR, exist_ok=True)
