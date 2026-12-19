"""
每日复盘报告生成器 — 示例模式
==============================
按用户提供的复盘模式输出：
  一、大盘环境判断（缠论+威科夫双视角）→ 状态评定/仓位/策略
  二、选股系统三步法执行过程（缠论初筛→威科夫评分卡→均线评分）
  三、最终核心自选池（综合排序）
  四、核心标的详细操作策略
  五、次日盘中操作指南（入场触发/仓位/止损/大盘风控底线）
  六、补充自选池（备选观察）
  七、持仓信号监控 / 八、风控状态与绩效 / 九、体系铁律检查 / 十、当日操盘流程执行核对
  核心心法
"""
import os
import json
from datetime import datetime
from typing import Dict, List, Any, Optional

import pandas as pd

from strategy.risk import position_limit, IRON_RULES
from strategy.discipline_config import D  # v1.2 单一权威源

REPORT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reports")

#: 报告 09/10 节结构化上下文（平台进程写，见 core.chan.chan_report_judge_service）
_STATUS_ICON = {"pass": "✅", "violate": "❌", "unknown": "⏳", "not_applicable": "➖"}
_STATUS_TEXT = {"pass": "通过", "violate": "违反", "unknown": "无法判定",
                "not_applicable": "不适用"}


def _load_report_context(tag: str) -> Optional[Dict[str, Any]]:
    """读平台判定上下文：优先环境变量，缺省 state/report_context_<tag>.json。

    读不到返回 None → 09/10 节统一显示「无法判定（缺少平台判定上下文）」，
    绝不回退到静态「待检」或默认全部通过。
    """
    path = str(os.environ.get("CHAN_REPORT_CONTEXT") or "").strip()
    if not path:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "state", "report_context_%s.json" % tag)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f) or {}
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _status_cell(item: Dict[str, Any]) -> str:
    status = str(item.get("status") or "unknown")
    return "%s %s" % (_STATUS_ICON.get(status, "⏳"),
                      item.get("label") or _STATUS_TEXT.get(status, "无法判定"))


def _sub_status_cell(item: Dict[str, Any]) -> str:
    status = str(item.get("status") or "unknown")
    return "%s %s" % (_STATUS_ICON.get(status, "⏳"),
                      _STATUS_TEXT.get(status, "无法判定"))


def _cell(value: Any, dash: str = "—") -> str:
    text = str(value if value not in (None, "") else dash)
    return text.replace("|", "/").replace("\n", " ")


def _evidence_table(lines: List[str], items: List[Dict[str, Any]]) -> None:
    """证据表：首列保持 6 位代码，前端可点击跳信号明细（单号以 #id 展示）。"""
    items = [e for e in items or [] if isinstance(e, dict)]
    if not items:
        return
    lines.append("")
    lines.append("| 代码 | 时间 | 单号 | 数值/依据 | 来源 |")
    lines.append("|---|---|---|---|---|")
    for e in items[:30]:
        code = str(e.get("code") or "").strip() or "—"
        sheet = e.get("sheet_id")
        lines.append("| %s | %s | %s | %s | %s |" % (
            _cell(code), _cell(e.get("at")), "#%s" % sheet if sheet else "—",
            _cell(e.get("value")), _cell(e.get("source"))))


def _ensure_dir():
    os.makedirs(REPORT_DIR, exist_ok=True)


def _fmt_price(v, nd=2):
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return "-"


def _fmt_pct(v, nd=2):
    try:
        return f"{float(v) * 100:.{nd}f}%"
    except (TypeError, ValueError):
        return "-"


def _star_rating(score: float) -> str:
    """综合推荐度 → 星级（示例模式用）"""
    if score >= 14:
        return "⭐⭐⭐⭐⭐"
    if score >= 11:
        return "⭐⭐⭐⭐"
    if score >= 8:
        return "⭐⭐⭐"
    return "⭐⭐"


def _wyckoff_marks(wy_detail: Dict[str, bool]) -> str:
    """威科夫评分卡四项 → ✅/❌ 文本"""
    if not wy_detail:
        return "-"
    marks = []
    for name, ok in (("Spring", wy_detail.get("spring")), ("ST", wy_detail.get("st")),
                     ("努力无结果", wy_detail.get("effort")), ("SOS", wy_detail.get("sos"))):
        marks.append(f"{name}{'✅' if ok else '❌'}")
    return " ".join(marks)


def build_report(
    market: Dict[str, Any],
    watchlist: List[Dict[str, Any]],
    holdings: List[Dict[str, Any]],
    risk_check: Dict[str, Any],
    meta: Optional[Dict[str, Any]] = None,
) -> str:
    """构建每日复盘 Markdown 报告（示例模式）"""
    _ensure_dir()
    lines = []
    today = datetime.now().strftime("%Y-%m-%d %H:%M")

    # meta 扩展数据（由 main.py 组装）
    meta = meta or {}
    index_dual = meta.get("index_dual") or {}          # 大盘双视角
    three_step = meta.get("three_step") or {}          # 三步法结果
    core_pool = three_step.get("core_pool", [])
    backup_pool = three_step.get("backup_pool", [])
    step1 = three_step.get("step1", {})
    step2 = three_step.get("step2", {})
    step3 = three_step.get("step3", {})
    live_perf = meta.get("live_perf")
    screen_notes = meta.get("screen_notes", [])
    filter_diag = meta.get("filter_diag") or {}  # 流动性/风险过滤诊断（2026-11-24）
    asof = meta.get("asof") or ""  # 历史回放截止日（YYYY-MM-DD）；空=实时复盘
    tag = asof.replace("-", "") if asof else datetime.now().strftime("%Y%m%d")

    lines.append(f"# A股实战量化交易体系 · 每日复盘报告")
    lines.append("")
    if asof:
        lines.append(f"> 🔍 **历史回放**：数据截止 {asof}（全部判据仅用该日及之前数据重算）")
        lines.append(f"> 报告生成时间：{today}　|　数据来源：通达信缓存　|　体系：缠论定结构 + 威科夫定背景 · 价量验证 · 多级别共振")
    else:
        lines.append(f"> 生成时间：{today}　|　体系：缠论定结构 + 威科夫定背景 · 价量验证 · 多级别共振")
    lines.append(f"> 数据来源：通达信行情　|　仅供学习研究，不构成投资建议")
    lines.append("")
    lines.append("---")
    lines.append("")

    # ============================================================
    # 一、大盘环境判断
    # ============================================================
    lines.append("## 一、大盘环境判断")
    lines.append("")
    if market:
        close = market.get("close", 0)
        chg = market.get("change_pct", 0)
        lines.append(f"当前上证指数报收 **{_fmt_price(close)}**，当日{'+' if chg >= 0 else ''}{chg:.2f}%")
    lines.append("")
    lines.append("**缠论视角：** " + (index_dual.get("chan_view") or "指数数据不足"))
    lines.append("")
    lines.append("**威科夫视角：** " + (index_dual.get("wyckoff_view") or "指数数据不足"))
    lines.append("")
    lines.append(f"**→ 大盘状态评定：** **{index_dual.get('state', market.get('state', '震荡') if market else '震荡')}**")
    # 仓位上限唯一出口 D；不再信任 index_dual/market 可能携带的旧值，仅用其状态做映射
    _state = index_dual.get("state") or (market or {}).get("state") or "震荡"
    _cap = D.position_cap(_state)
    lines.append(f"**→ 总仓位上限：** **{_fmt_pct(_cap)}**（纪律 v{D.version}）")
    lines.append(f"**→ 操作策略：** {index_dual.get('strategy', '谨慎操作')}")
    lines.append("")
    if index_dual.get("key_levels"):
        kl = index_dual["key_levels"]
        lines.append(f"> 📍 关键位参考：{' | '.join(f'{k}={v}' for k, v in kl.items())}")
        lines.append("")
    lines.append("---")
    lines.append("")

    # ============================================================
    # 二、选股系统三步法执行过程
    # ============================================================
    lines.append("## 二、选股系统三步法执行过程")
    lines.append("")

    # 第一步：缠论结构初筛
    lines.append("### 第一步：缠论结构初筛——构建备选池")
    lines.append("")
    # 选股池来源透明化：区分"当日全市场筛选"与"历史回放（禁选股池）"
    pool_size = meta.get("pool_size")
    after_liq = meta.get("after_liquidity")
    asof = meta.get("asof")
    if asof:
        lines.append(f"> 🕐 历史回放（截止 {asof}）：选股池为当日快照含未来函数，已禁用；候选仅取该日前 K 线缓存标的。")
    elif pool_size:
        lines.append(f"> 🌐 当日全市场选股：通达信条件选股（全市场 {pool_size} 只）→ 流动性/风险过滤后 {after_liq or 0} 只达标票 → **这 {after_liq or 0} 只达标票即为三步法的完整候选源**（不叠加本地缓存、不额外圈定股池），经缠论结构初筛后构建备选池。")
    for note in screen_notes:
        if "回放" not in note:
            lines.append(f"> {note}")
    if asof or pool_size:
        lines.append("")

    # 选股前提：流动性/风险过滤透明化（2026-11-24）
    mf = filter_diag.get("market_liquidity") or {}
    risk_detail = filter_diag.get("risk_detail") or {}
    if mf or risk_detail:
        lines.append("#### 选股前提：流动性与风险过滤（动态口径）")
        lines.append("")
        lt = filter_diag.get("liquidity_tracks") or {}
        if mf.get("dynamic_amt_min"):
            lines.append(f"- **市场量能自适应**：{mf.get('note')}。成交额口径为个股真实近20日日均（非快照估值）。")
            lines.append(f"- **市值分档**：主板≥200亿 / 创业板≥100亿 / 科创板≥150亿。")
            if lt:
                lines.append(
                    f"- **双轨流动性**（高低换手分开判定，命中任一轨即可）："
                    f"① 高换手轨 换手 2%–15% 且近20日均额≥{lt.get('动态门槛亿', 21.9)}亿"
                    f"（入轨 {lt.get('高换手', 0)} 只）；"
                    f"② 低换手蓝筹轨 换手 0.5%–2% 且近20日均额≥{lt.get('蓝筹轨额下限亿', 3.0)}亿、"
                    f"市值≥{lt.get('蓝筹轨市值下限亿', 500.0)}亿（入轨 {lt.get('低换手蓝筹', 0)} 只）。"
                    f"设蓝筹轨是为避免交行/华电等低换手多头蓝筹被动态高门槛误杀。"
                )
            else:
                lines.append("- **流动性**：换手率 2%–15%，近20日均额达动态门槛。")
            excluded = [(c, v) for c, v in risk_detail.items()
                        if str(v.get("判定", "")).startswith("排除")]
            warned = [(c, v) for c, v in risk_detail.items()
                      if str(v.get("判定", "")).startswith("警告")]
            lines.append(f"- **风险过滤**：妖股/暴雷判据共排除 {len(excluded)} 只"
                         f"{'，警告（K线疑似，未硬排除）' + str(len(warned)) + '只' if warned else ''}。")
            if excluded:
                lines.append("")
                lines.append("| 排除代码 | 名称 | 排除原因 |")
                lines.append("|---|---|---|")
                for c, v in excluded[:15]:
                    lines.append(f"| {c} | {v.get('name', c)} | {v.get('判定','').replace('排除:','')} |")
                lines.append("")
                lines.append("> 注：暴雷事件表 `state/event_flags.json` 当前尚未接入 F10/公告补数；"
                             "无事件数据时仅用K线代理信号警告，不硬排除。接入后按公告日期截断，回放无未来函数。")
        lines.append("")

    if not step1:
        lines.append("> ⚠️ 当前候选池无标的通过缠论结构初筛（无明确一买/二买/类二买结构）")
        lines.append("")
    else:
        lines.append("以下个股为当前符合日线级别缠论**一买/二买/类二买**结构的候选标的：")
        lines.append("")
        lines.append("| 代码 | 名称 | 板块 | 缠论买点类型 | 关键结构特征 |")
        lines.append("|---|---|---|---|---|")
        for code, r in step1.items():
            lines.append(f"| {code} | {r.get('name', code)} | {r.get('market', '')} | "
                         f"{r.get('buy_type') or '—'} | {r.get('features', '')[:50]} |")
        lines.append("")
        lines.append(f"> 备选池共 {len(step1)} 只，均满足日线级别缠论结构必要条件。")
        lines.append("")

    # 第二步：威科夫评分卡
    lines.append("### 第二步：威科夫背景验证——评分卡")
    lines.append("")
    if not step2:
        lines.append("> 无标的进入威科夫验证。")
        lines.append("")
    else:
        lines.append("对**全部备选标的**进行四项威科夫吸筹信号验证，每项满足计1分，**≥2分**为该项达标。")
        lines.append("")
        lines.append("> 说明：本步与第三步（均线）为**并联独立评分**，本步不过滤第三步的输入；两者同时达标才进入核心池。")
        lines.append("")
        lines.append("| 代码 | 名称 | ①Spring | ②二次测试缩量 | ③努力无结果 | ④SOS | 总分 | 结论 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for code, r in step2.items():
            wy = r
            name = step1.get(code, {}).get("name", code)
            passed = "✅ 通过" if wy.get("passed") else "❌ 排除"
            lines.append(f"| {code} | {name} | {'✅' if wy['spring'] else '❌'} | {'✅' if wy['st'] else '❌'} | "
                         f"{'✅' if wy['effort'] else '❌'} | {'✅' if wy['sos'] else '❌'} | **{wy['score']}分** | {passed} |")
        lines.append("")

    # 第三步：均线强弱评分
    lines.append("### 第三步：均线强弱评分——排序选出核心池")
    lines.append("")
    if not step3:
        lines.append("> 无标的进入均线评分。")
        lines.append("")
    else:
        lines.append("对**全部备选标的**进行 8 条斐波那契均线（5/13/21/34/55/89/144/233）评分，**≥5分**记为\"均线可操作\"。")
        lines.append("")
        lines.append("> 说明：第二步（威科夫）与第三步（均线）是**并联独立评分**，均基于同一批备选标的，并非串联过滤。")
        lines.append("> \"均线可操作✅\"仅代表均线这一项达标，**不等于通过三步法**；威科夫与均线同时达标只是必要条件。")
        lines.append("> 真正进入核心池/备选池，还须同时具备**结构买点**与**完整 R 字段**（入场价/ATR/止损/目标位/R 倍数）。")
        lines.append("> 本表\"三步法结论\"列以**真实入池结果**为准；\"双达标·未入池\"即因缺买点或 R 字段不全，不构成可交易标的。")
        lines.append("")
        # 真实入池集合：以 core_pool / backup_pool 为准（二者已过 _complete_buy_plan 准入）。
        # 2026-12-19 修复：旧版仅按 (wy_pass and ma_ok) 就标「✅ 双达标·入池」，
        # 与最终 core_pool=0 自相矛盾（缺买点/ATR 的标的被准入闸过滤却仍标入池）。
        core_codes = {str(p.get("code", "")).zfill(6) for p in (core_pool or [])}
        backup_codes = {str(p.get("code", "")).zfill(6) for p in (backup_pool or [])}
        lines.append("| 代码 | 名称 | 均线评分 | 级别 | 均线可操作 | 威科夫(第二步) | 三步法结论 |")
        lines.append("|---|---|---|---|---|---|---|")
        for code, r in step3.items():
            name = step1.get(code, {}).get("name", code)
            wy_pass = bool(step2.get(code, {}).get("passed"))
            ma_ok = bool(r.get("operable"))
            code6 = str(code).zfill(6)
            if code6 in core_codes:
                verdict = "✅ 入核心池"
            elif code6 in backup_codes:
                verdict = "◑ 入补充池（观察）"
            elif wy_pass and ma_ok:
                verdict = "⚠️ 双达标·未入池（缺买点/R字段）"
            elif wy_pass or ma_ok:
                verdict = "⚠️ 单项达标·观察"
            else:
                verdict = "❌ 未达标"
            lines.append(f"| {code} | {name} | **{r.get('score', 0)}/{r.get('max_score', 8)}** | "
                         f"{r.get('level', '')} | {'✅' if ma_ok else '❌'} | "
                         f"{'✅通过' if wy_pass else '❌排除'} | {verdict} |")
        lines.append("")

    lines.append("---")
    lines.append("")

    # ============================================================
    # 三、最终核心自选池
    # ============================================================
    lines.append("## 三、最终核心自选池")
    lines.append("")
    if not core_pool:
        # 2026-12-19 修复：原文案笼统说「无标的同时通过威科夫与均线」，但第三步
        # 表格里存在多只双达标标的，读者会误以为矛盾。真实原因是双达标标的
        # 未同时具备结构买点与完整 R 字段，被准入闸过滤。
        _double = [c for c, v in (step3 or {}).items()
                   if bool((step2 or {}).get(c, {}).get("passed")) and bool(v.get("operable"))]
        if _double:
            lines.append(f"> ⚠️ 今日有 {len(_double)} 只标的威科夫与均线双达标，但均未同时满足"
                         "**结构买点 + 完整 R 字段（入场价/ATR/止损/目标位/R 倍数）**的准入条件，"
                         "故核心池为空。**宁缺毋滥，空仓等待**；双达标≠可交易。")
        else:
            lines.append("> ⚠️ 今日无标的同时通过威科夫验证（≥2分）与均线评分（≥5分），**宁缺毋滥，空仓等待**。")
        lines.append("")
    else:
        lines.append("按**威科夫评分 + 均线评分**综合排序，精选操作标的：")
        lines.append("")
        lines.append("| 排名 | 代码 | 名称 | 买点类型 | 威科夫分 | 均线分 | 综合推荐度 | 操作建议 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        rank_badges = ["🥇", "🥈", "🥉", "4", "5", "6", "7", "8"]
        for i, p in enumerate(core_pool):
            badge = rank_badges[i] if i < len(rank_badges) else str(i + 1)
            lines.append(f"| {badge} | {p.get('code')} | **{p.get('name')}** | {p.get('buy_type') or '—'} | "
                         f"{p.get('wyckoff_score')}分 | {p.get('ma_score')}分 | "
                         f"{_star_rating(p.get('total_score', 0))} | 关注{p.get('buy_type') or '买点'}信号 |")
        lines.append("")

    # ============================================================
    # 四、核心标的详细操作策略
    # ============================================================
    lines.append("## 四、核心标的详细操作策略")
    lines.append("")
    if not core_pool:
        lines.append("> 今日无核心标的。遵循体系铁律：**无量化信号不交易，宁缺毋滥，空仓等待。**")
        lines.append("")
    else:
        for p in core_pool:
            lines.append(f"### {p.get('name')}（{p.get('code')}）")
            lines.append("")
            lines.append(f"- **缠论结构：** {p.get('features', '—')}")
            lines.append(f"- **威科夫信号：** {_wyckoff_marks(p.get('wyckoff_detail'))}（{p.get('wyckoff_score')}分）")
            lines.append(f"- **均线评分：** {p.get('ma_score')}/{p.get('ma_score') and 8} [{p.get('ma_level', '')}]")
            entry_hint = "30分钟底分型 + MACD金叉"
            stop_hint = "近端结构位（1.5×ATR～档位上限夹取）"
            # 核心池已由 three_step._complete_buy_plan 保证 atr_pct 可用；
            # 这里仍做防御，避免历史调用方传入 None 时 float(None) 直接崩报告。
            atr_for_tier = float(p.get("atr_pct") or 0.02)
            tier = D.tier_of(atr_for_tier)
            pos = D.position_by_tier(atr_for_tier)
            lines.append(f"- **入场策略：** 次日若出现**{entry_hint}**则入场；止损=clamp(近端结构位,1.5ATR,档位{tier['name']}上限{_fmt_pct(tier['stop_cap'])})；仓位≤{_fmt_pct(pos)}（单笔风险≤{_fmt_pct(D.risk_per_trade)}）")
            lines.append("")

        # ---- R 倍数校验表（文档六）：缺项不发布 ----
        lines.append("### R 倍数校验表（文档六 · 缺项不发布）")
        lines.append("")
        required = ("entry_price", "atr_pct", "stop_loss", "target1", "r1",
                    "target2", "r2")
        missing = []
        table_rows = []
        for p in core_pool:
            gap = [k for k in required if p.get(k) in (None, "")]
            if gap:
                missing.append(f"{p.get('code')}:{'/'.join(gap)}")
                continue
            entry = float(p.get("entry_price") or 0)
            stop = float(p.get("stop_loss") or 0)
            atr_pct = float(p.get("atr_pct") or 0)
            stop_pct = (entry - stop) / entry if entry > 0 else 0.0
            tier = D.tier_of(atr_pct)
            pos_ratio = D.position_by_tier(atr_pct)
            risk = pos_ratio * stop_pct
            table_rows.append(
                f"| {p.get('name')}（{p.get('code')}） | {_fmt_price(entry)} | "
                f"{_fmt_pct(atr_pct)} | {tier['name']} | {_fmt_price(stop)} | "
                f"{_fmt_pct(-stop_pct)} | {_fmt_price(p.get('target1'))} | "
                f"{p.get('r1')}R | {_fmt_price(p.get('target2'))} | {p.get('r2')}R | "
                f"{_fmt_pct(pos_ratio)} | {_fmt_pct(risk)} |")
        if missing:
            raise ValueError("R 倍数校验表缺项，报告不发布：" + "；".join(missing))
        lines.append("| 标的 | 买点区间 | ATR14 | 档位 | 止损 | 止损幅度 | 第一目标 | R 倍数 | 第二目标 | R 倍数 | 仓位 | 单笔风险 |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        lines.extend(table_rows)
        lines.append("")
        lines.append("> 校验口径：目标位取结构位（20日高/前高/中枢上沿/250日高），"
                     "禁止 +R 整数；第一目标 ≥1.5R（③档 ≥2.0R）、第二目标 ≥2.5R；"
                     "单笔风险 = 仓位 × 止损幅度，须 ≤0.6%。")
        lines.append("")
    lines.append("---")
    lines.append("")

    # ============================================================
    # 五、次日盘中操作指南
    # ============================================================
    lines.append("## 五、次日盘中操作指南")
    lines.append("")
    lines.append("### 核心原则：必须 30 分钟级别触发入场信号方可执行")
    lines.append("")
    lines.append("盘中确认命令（交易时段运行，核心池与备选池**同一判定标准**，核心池优先）：")
    lines.append("")
    lines.append("```bash")
    lines.append("python tools/fetch_min30.py --count 120 --batch 20   # 首次/增量补30分钟K（本机TQ，不占MCP额度）")
    lines.append("python main.py intraday                              # 判定30分MACD金叉+底分型，输出触发清单")
    lines.append("```")
    lines.append("")
    _tiers = D._cfg["volatility_tiers"]
    _t3_atr = _tiers[2].get("atr_max") if len(_tiers) > 2 else None
    _t4_note = f"④档ATR>{_fmt_pct(_t3_atr)}不参与" if _t3_atr else "④档不参与"
    lines.append("| 操作环节 | 具体规则 |")
    lines.append("|---|---|")
    lines.append("| **精确入场触发** | 核心池与备选池**同标准**：出现**30分钟底分型+MACD金叉**（`intraday` 输出 ✅触发者）；核心池优先 |")
    lines.append(f"| **仓位控制** | 按 ATR 四档反推：单票≤{_fmt_pct(_tiers[0]['pos_max'])}（①档）/ {_fmt_pct(_tiers[1]['pos_max'])}（②档）/ {_fmt_pct(_tiers[2]['pos_max'])}（③档）/ 0（{_t4_note}），单笔风险≤{_fmt_pct(D.risk_per_trade)} |")
    lines.append(f"| **止损预设** | 入场即设 d=clamp(近端结构位距离, {D._cfg['stop_atr_mult']}×ATR14, 档位上限)，只上不下 |")
    lines.append("| **若无一触发** | `intraday` 输出0触发时，**宁可空仓等待，不追高**（不因'备选'降标准） |")
    lines.append(f"| **止盈计划** | 第一目标 {D._cfg['take_profit']['first_r']}R 卖 {_fmt_pct(D._cfg['take_profit']['first_fraction'])} → 第二目标 {D._cfg['take_profit']['second_r']}R 再卖 {_fmt_pct(D._cfg['take_profit']['second_fraction'])} → 余 {_fmt_pct(D._cfg['take_profit']['tail_fraction'])} 破MA5或回撤{D._cfg['take_profit']['tail_trail_atr']}ATR离场 |")
    lines.append("")
    kl = index_dual.get("key_levels", {})
    if kl:
        lines.append("### 大盘风控底线")
        lines.append("")
        lines.append("| 风险信号 | 应对措施 |")
        lines.append("|---|---|")
        zs_up = kl.get("中枢上沿")
        zs_dn = kl.get("中枢下沿")
        ma20 = kl.get("20日线")
        # 按价格从高到低排列防线（上沿 → 下沿 → 20日线）
        _c = D.position_cap("震荡")
        levels = [
            (zs_up, "中枢上沿", f"暂缓新开仓，总仓位压至{_fmt_pct(_c)}"),
            (zs_dn, "最近中枢下沿", f"总仓位压至{_fmt_pct(D.position_cap('破位'))}，仅保留盈利持仓"),
            (ma20, "20日线", f"上证生命线 {D._cfg['breakdown_line']:.2f} 破位则清仓观望"),
        ]
        levels = [lv for lv in levels if lv[0] is not None]
        levels.sort(key=lambda x: x[0], reverse=True)
        for price, name, action in levels:
            lines.append(f"| 上证指数有效跌破 **{price:.0f}点**（{name}） | {action} |")
        lines.append("")

    # ============================================================
    # 六、补充自选池（备选观察）
    # ============================================================
    if backup_pool:
        lines.append("## 六、补充自选池（备选观察）")
        lines.append("")
        lines.append("备选池已与核心池**同口径**：均通过流动性/妖股/暴雷风险过滤（PIT 截断），"
                     "且盘中入场判定使用同一套 30 分钟判据，不因“备选”降低标准。")
        lines.append("")
        lines.append("盘中确认命令（补 30 分钟数据后，交易时段运行）：")
        lines.append("")
        lines.append("```bash")
        lines.append("python tools/fetch_min30.py --codes <备选代码>   # 本机TQ补30分钟K，不占MCP额度")
        lines.append("python main.py intraday                          # 核心池+备选池同标准判定")
        lines.append("```")
        lines.append("")
        lines.append("| 代码 | 名称 | 买点类型 | 关键条件 |")
        lines.append("|---|---|---|---|")
        for b in backup_pool:
            lines.append(f"| {b.get('code')} | {b.get('name')} | {b.get('buy_type') or '—'} | "
                         f"威科夫{b.get('wyckoff_score')}分/均线{b.get('ma_score')}分，需30分钟底分型确认 |")
        lines.append("")
        lines.append("> ⚠️ 备选标的需盘中满足缠论+威科夫条件方可介入，**不得因'备选'而降低入场标准**。"
                     "默认只用已收盘的 30 分钟根；加 `--include-forming` 可看实时变化，但信号可能反复。")
        lines.append("")

    # ============================================================
    # 七、持仓信号监控
    # ============================================================
    lines.append("## 七、持仓信号监控")
    lines.append("")
    if not holdings:
        lines.append("> 当前无持仓。")
        lines.append("")
    else:
        lines.append("| 代码 | 名称 | 现价 | 买入价 | 浮盈亏 | 信号 | 操作 |")
        lines.append("|------|------|------|--------|--------|------|------|")
        for h in holdings:
            lines.append(
                f"| {h.get('code', '')} | {h.get('name', '')} | {_fmt_price(h.get('price'))} | "
                f"{_fmt_price(h.get('entry_price') or h.get('entry'))} | {_fmt_pct(h.get('pnl', 0))} | "
                f"{h.get('signal', '持有')} | **{h.get('action', '继续持有')}** |"
            )
        lines.append("")
        for h in holdings:
            if h.get("detail"):
                lines.append(f"- **{h.get('code')}**：{h.get('detail')}")
        lines.append("")

    # ============================================================
    # 八、风控状态与实盘绩效
    # ============================================================
    lines.append("## 八、风控状态与实盘绩效")
    lines.append("")
    if risk_check:
        lines.append("| 检查项 | 状态 |")
        lines.append("|---|---|")
        for k, v in risk_check.items():
            if k == "iron_rules":
                continue
            ok = "✅" if v.get("ok") else "⚠️ 违规"
            lines.append(f"| {v.get('label', k)} | {ok} |")
            for viol in v.get("violations", []):
                lines.append(f"  - ⚠️ {viol}")
        lines.append("")
    if live_perf and live_perf.get("n_trades", 0) > 0:
        lines.append("**实盘绩效统计：**")
        lines.append("")
        lines.append("| 指标 | 数值 | 目标 |")
        lines.append("|---|---|---|")
        win = live_perf.get("win_rate", 0)
        pf = live_perf.get("profit_factor", 0)
        dd = live_perf.get("max_drawdown", 0)
        pf_str = "∞" if pf >= 100 else f"{pf:.2f}"
        lines.append(f"| 交易笔数 | {live_perf.get('n_trades', 0)} | — |")
        lines.append(f"| 胜率 | {win*100:.1f}% | ≥60% {'✅' if win >= 0.6 else '⚠️'} |")
        lines.append(f"| 盈亏比 | {pf_str} | ≥2:1 {'✅' if pf >= 2 else '⚠️'} |")
        lines.append(f"| 最大回撤 | {dd*100:.1f}% | ≤10% {'✅' if dd <= 0.1 else '⚠️'} |")
        lines.append("")

    # ============================================================
    # 九、体系铁律检查（结构化：平台侧算好，子进程只渲染）
    # ============================================================
    lines.append("## 九、体系铁律检查")
    lines.append("")
    ctx = _load_report_context(tag) or {}
    review_rules = ctx.get("rules") or []
    if not ctx.get("ok") or not review_rules:
        reason = ctx.get("error") or "缺少平台判定上下文"
        lines.append(f"> ⚠️ 无法判定（{reason}）：本报告未读到平台侧判定结果，"
                     "八条铁律不显示为通过。")
        lines.append("")
        lines.append("| # | 铁律 | 状态 |")
        lines.append("|---|------|------|")
        for idx, rule in enumerate(IRON_RULES, 1):
            lines.append(f"| {idx} | {rule} | ⏳ 无法判定 |")
        lines.append("")
    else:
        lines.append("| # | 铁律 | 状态 | 说明 |")
        lines.append("|---|------|------|------|")
        for r in review_rules:
            lines.append("| %s | %s | %s | %s |" % (
                r.get("idx"), _cell(r.get("rule")), _status_cell(r),
                _cell(r.get("summary"))))
        lines.append("")
        for r in review_rules:
            subs = r.get("subchecks") or []
            if not subs:
                continue
            lines.append("**%s. %s · 细项**" % (r.get("idx"), _cell(r.get("rule"))))
            lines.append("")
            for s in subs:
                lines.append("- %s %s：%s — %s" % (
                    s.get("key"), _cell(s.get("label")), _sub_status_cell(s),
                    _cell(s.get("detail"), "")))
            lines.append("")
        for r in review_rules:
            if r.get("evidence"):
                lines.append("**%s. 证据**" % r.get("idx"))
                _evidence_table(lines, r.get("evidence") or [])
                lines.append("")
        if ctx.get("data_gaps"):
            lines.append("> 口径缺口（不判通过）：" + "；".join(
                str(x) for x in ctx.get("data_gaps")[:6]))
            lines.append("")

    # ============================================================
    # 十、当日操盘流程执行核对（报告日）
    # ============================================================
    day_label = ctx.get("day") or (
        f"{tag[:4]}-{tag[4:6]}-{tag[6:]}" if len(tag) == 8 else tag)
    lines.append(f"## 十、当日操盘流程执行核对（报告日 {day_label}）")
    lines.append("")
    sessions = ctx.get("sessions") or []
    if not sessions:
        lines.append("> ⚠️ 无法判定（缺少平台判定上下文）：四个时段均未读取到真实数据。")
        lines.append("")
        lines.append("| 时段 | 状态 | 实际时间戳/指标 | 说明 |")
        lines.append("|---|---|---|---|")
        for window, title in (("09:15-09:30", "盘前体检"),
                              ("09:30-14:30", "盘中 30 分钟边界"),
                              ("14:30-14:50", "唯一操作窗口"),
                              ("15:00-15:30", "盘后复盘")):
            lines.append(f"| {window} | ⏳ 无法判定 | — | {title}：无平台数据 |")
        lines.append("")
    else:
        lines.append("| 时段 | 状态 | 实际时间戳/指标 | 说明 |")
        lines.append("|---|---|---|---|")
        for s in sessions:
            metrics = s.get("metrics") or {}
            metric_bits = []
            if s.get("at"):
                metric_bits.append(f"时间 {s.get('at')}")
            for key in ("runs", "n_recorded", "expected", "n_created",
                        "n_executed", "n_filled", "operations", "holdings",
                        "report_mtime"):
                if metrics.get(key) is not None:
                    metric_bits.append(f"{key}={metrics[key]}")
            lines.append("| %s %s | %s | %s | %s |" % (
                s.get("window"), _cell(s.get("title")),
                _status_cell(s), _cell("；".join(metric_bits)),
                _cell(s.get("summary"))))
        lines.append("")
        for s in sessions:
            if s.get("evidence"):
                lines.append("**%s 证据**" % s.get("window"))
                _evidence_table(lines, s.get("evidence") or [])
                lines.append("")
        if any(s.get("unknown_reason") for s in sessions):
            lines.append("> 无法判定原因：" + "；".join(
                f"{s.get('window')}：{s.get('unknown_reason')}"
                for s in sessions if s.get("unknown_reason")))
            lines.append("")

    # ============================================================
    # 核心心法
    # ============================================================
    lines.append("---")
    lines.append("")
    lines.append("## 核心心法")
    lines.append("")
    lines.append("> **宁错过，不做过。** 条件不完全满足时，宁可错过机会，也不勉强入场。A股从来不缺机会，缺的是**确定性**。")
    lines.append("> 结构第一，信号第二；背景定胜率，结构定点位；小级别建仓，小级别止损，大级别持有。")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## 风险提示")
    lines.append("")
    lines.append("> **⚠️ 股市有风险，本系统不保证盈利，仅供参考，不构成投资建议。**")
    lines.append("> 建议先以模拟盘或小资金试错（单次仓位≤5%）熟悉信号，再按正常仓位操作。")
    lines.append("> 交易纪律执行比分析方法更重要：无信号不交易、信号不共振不交易、止损不执行不交易。")

    report = "\n".join(lines)
    # 历史回放用截止日命名单独归档，不覆盖当天实时报告（tag 在函数前部已算）
    path = os.path.join(REPORT_DIR, f"report_{tag}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(report)
    return path
