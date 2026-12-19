"""
选股三步法 — V1.0手册/复盘示例模式
====================================
第一步：缠论结构初筛（构建备选池）——日线一买/二买/类二买结构
第二步：威科夫背景验证评分卡——Spring/二次测试/努力无结果/SOS 四项各1分，≥2分通过
第三步：均线强弱评分——8条斐波那契均线，≥5分保留
→ 综合排序生成核心自选池（前3） + 备选（4-5）

复用现有引擎：core/chan.py（缠论）、core/wyckoff.py（威科夫）、core/indicators.py（均线评分）。
"""
from typing import Dict, List, Any, Optional

import pandas as pd

from core.indicators import macd, macd_bottom_divergence, macd_top_divergence, calc_ma_score
from core.chan import find_bi, find_zhongshu, classify_buy_points
from core.wyckoff import spring_signal, st_signal, sos_signal, effort_result, analyze_wyckoff
from data.tdx_client import load_kline_cache, market_name_of, ensure_week_from_day


#: 报告 R 倍数校验表要求的完整字段（与 reports/report_builder.py 同源）。
#: 缺任一项即不得进核心池：报告侧「缺项不发布」与 ATR 不可用 fail-closed 都以此为准。
_R_REQUIRED_FIELDS = (
    "entry_price", "atr_pct", "stop_loss", "target1", "r1", "target2", "r2",
)


def _complete_buy_plan(rec: Dict[str, Any]) -> bool:
    """核心池准入：必须有结构买点 + 完整可落表的 R 字段。

    2026-12-19 修复：step1_chan_screen 会把所有有足够日线的标的放进初筛字典
    （buy_type 可能为空），旧版仅按威科夫/均线打分就把这些「无买点」标的放进
    核心池，导致 report_builder 对 atr_pct=None 调 float() 崩溃。此处统一收口，
    宁缺毋滥；补充池也必须至少有结构买点。
    """
    if not rec.get("buy_type"):
        return False
    if any(rec.get(k) in (None, "") for k in _R_REQUIRED_FIELDS):
        return False
    try:
        atr = float(rec.get("atr_pct"))
    except (TypeError, ValueError):
        return False
    return atr > 0 and atr == atr  # NaN / 0 / 负数 = ATR 不可用


# ============================================================
# 第一步：缠论结构初筛
# ============================================================

def _classify_one(code: str, df: pd.DataFrame) -> Dict[str, Any]:
    """对单只股票做缠论买卖点分类，返回结构化结果"""
    m = macd(df["close"])
    bi_list = find_bi(df)
    zs_list = find_zhongshu(bi_list)
    div = {"bottom": macd_bottom_divergence(df["close"], m),
           "top": macd_top_divergence(df["close"], m)}
    bp = classify_buy_points(df, bi_list, zs_list, m, div)

    # 确定买点类型
    buy_type = ""
    if bp.get("buy_2") and bp["buy_2"].get("detected"):
        buy_type = "二买"
    elif bp.get("buy_2class") and bp["buy_2class"].get("detected"):
        buy_type = "类二买"
    elif bp.get("buy_1") and bp["buy_1"].get("detected"):
        buy_type = "一买"
    elif bp.get("buy_3") and bp["buy_3"].get("detected"):
        buy_type = "三买"

    # 结构特征摘要
    features = []
    if buy_type:
        key = {"一买": "buy_1", "二买": "buy_2", "类二买": "buy_2class", "三买": "buy_3"}[buy_type]
        features.append(bp[key].get("reason", ""))
    if div.get("bottom"):
        features.append("MACD底背驰")
    if zs_list:
        zs = zs_list[-1]
        features.append(f"中枢[{zs['zd']:.2f}-{zs['zg']:.2f}]")
    if not buy_type:
        features.append(bp.get("chan_status", "无明确买卖点"))

    return {
        "code": code, "buy_type": buy_type,
        "chan_status": bp.get("chan_status", ""),
        "bi_count": len(bi_list), "zhongshu_count": len(zs_list),
        "latest_fractal": bp.get("latest_fractal", ""),
        "features": "; ".join(features),
        "sell_points": {k: v for k, v in bp.items() if k.startswith("sell") and isinstance(v, dict) and v.get("detected")},
    }


def step1_chan_screen(codes: List[str], min_bars: int = 60) -> Dict[str, Dict[str, Any]]:
    """
    第一步：缠论结构初筛。
    对候选池逐只判断缠论买点，返回 {code: chan_result}。
    只要出现 一买/二买/类二买/三买 任一结构即纳入备选池。
    """
    result = {}
    for code in codes:
        code = str(code).zfill(6)
        df = load_kline_cache(code, "day")
        if df is None or len(df) < min_bars:
            continue
        try:
            r = _classify_one(code, df)
            # R 倍数校验表（文档六）：补入场价/ATR/止损/结构目标位/R 倍数，
            # 与买点端同一份 clamp 与结构目标判据（不另算一套口径）。
            if r.get("buy_type"):
                from strategy.buy_points import analyze_buy_signals
                dfw = load_kline_cache(code, "week")
                if dfw is None or len(dfw) < 15:
                    dfw = ensure_week_from_day(code)
                rec = (analyze_buy_signals(df, dfw, None) or {}).get("recommendation") or {}
                r.update({
                    "entry_price": rec.get("entry_price"),
                    "atr": rec.get("atr"), "atr_pct": rec.get("atr_pct"),
                    "stop_loss": rec.get("initial_stop") or rec.get("stop_loss"),
                    "stop_cap": rec.get("stop_cap"),
                    "target1": rec.get("target1"), "target2": rec.get("target2"),
                    "r1": rec.get("r1"), "r2": rec.get("r2"),
                    "target_source": rec.get("target_source"),
                    "target_invalid_below": rec.get("target_invalid_below"),
                    "target_ok": not bool(rec.get("gates_failed") or []),
                    "target_reason": rec.get("reason") if rec.get("action") != "买入" else "",
                })
            result[code] = r
        except Exception:
            continue
    return result


# ============================================================
# 第二步：威科夫背景验证评分卡
# ============================================================

def _platform_config() -> Dict[str, Any]:
    """定位并读取平台 config.yaml（源码 / 封装 / TQ_APP_ROOT 三种布局）。

    2026-12-19 修复：原写死向上 5 层 dirname，只在源码仓库成立；封装版 vendored
    位于 ``<安装根>/vendor/chan_v12/``，向上 5 层会越过安装根，导致 doc 档与
    wyckoff_window 在报告链路读不到（主决策/回测却已生效）。这里按优先级找：
    TQ_APP_ROOT → exe 同级 → 逐级向上，且只认含 ``chan`` 段的配置，避免误读
    vendored 自己的纪律 config.yaml。
    """
    try:
        import os
        import sys
        import yaml

        candidates = []
        app_root = os.environ.get("TQ_APP_ROOT")
        if app_root:
            candidates.append(os.path.join(app_root, "config.yaml"))
        exe = str(getattr(sys, "executable", "") or "")
        if exe and os.path.basename(exe).lower() not in ("python.exe", "pythonw.exe"):
            candidates.append(os.path.join(os.path.dirname(os.path.abspath(exe)), "config.yaml"))
        d = os.path.dirname(os.path.abspath(__file__))
        for _ in range(6):
            candidates.append(os.path.join(d, "config.yaml"))
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
        seen = set()
        for p in candidates:
            if not p or p in seen or not os.path.isfile(p):
                continue
            seen.add(p)
            try:
                with open(p, encoding="utf-8") as f:
                    raw = yaml.safe_load(f) or {}
                if isinstance(raw, dict) and isinstance(raw.get("chan"), dict):
                    return raw
            except Exception:  # noqa: BLE001 - 换下一个候选
                continue
    except Exception:  # noqa: BLE001
        pass
    return {}


def _wyckoff_window() -> int:
    """威科夫评分窗口（交易日）：读 config.chan.wyckoff_window，缺省 5。

    与主决策链路 ``core.chan.chan_review_service.wyckoff_window`` 同口径：
    窗口内任一交易日出现过该信号即计 1 分；传 1 回到严格「同 bar」口径。
    配置定位走 ``_platform_config()``，源码/封装/TQ_APP_ROOT 三态同语义。
    """
    try:
        return max(1, int(((_platform_config().get("chan") or {}).get("wyckoff_window", 5) or 5)))
    except Exception:  # noqa: BLE001
        return 5


def _three_step_gates() -> Dict[str, bool]:
    """三步法前置闸开关（2026-12-19）：doc 文档口径档关闭威科夫/均线闸。

    读平台 config.yaml 的 ``chan.entry_profile``（与 core 同一份），仅 ``doc``
    档返回 False/False，其余（strict/loose/缺失）一律 True = 历史行为逐字不变。
    与主决策 ``chan_entry_profile.switches()`` 同语义但 vendored 不反向依赖 core。
    """
    try:
        profile = str(((_platform_config().get("chan") or {}).get("entry_profile") or "strict")).strip().lower()
    except Exception:  # noqa: BLE001
        profile = "strict"
    off = profile == "doc"
    return {"wyckoff_gate": not off, "ma_gate": not off}


def step2_wyckoff_scorecard(codes: List[str], min_bars: int = 30,
                            window: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """
    第二步：威科夫评分卡。
    四项信号各计1分（≥2分通过）：
      ① Spring（假跌破收回）  ② 二次测试缩量(ST)  ③ 努力无结果  ④ SOS（放量上攻）

    2026-12-19 口径对齐：与主决策链路 ``wyckoff_window_scores`` 一致，在
    ``window`` 个交易日窗口内对四项信号做**并集**（任一日出现即计 1 分），
    不再只看最新一根 K 线。此前单日口径与 5 日窗口主判据不一致，导致报告
    几乎恒为空仓；窗口=1 时行为与旧版逐字相同。

    返回 {code: {spring, st, effort, sos, score, passed, window, window_actual}}
    """
    w = max(1, int(window or _wyckoff_window()))
    result = {}
    for code in codes:
        code = str(code).zfill(6)
        df = load_kline_cache(code, "day")
        if df is None or len(df) < min_bars:
            continue
        # 窗口内逐日判定：对第 i 根用 df.iloc[:i+1]，四项信号做并集。
        # 数据已被 set_asof_date 截断到回放截止日，窗口即从末根往前取 w 根。
        n = len(df)
        start = max(0, n - w)
        sp = st = er = sos = False
        for i in range(start, n):
            sub = df.iloc[:i + 1]
            sp = sp or bool(spring_signal(sub).get("detected", False))
            st = st or bool(st_signal(sub).get("detected", False))
            er = er or bool(effort_result(sub).get("accumulate", False))
            sos = sos or bool(sos_signal(sub).get("detected", False))
        score = sum([sp, st, er, sos])
        result[code] = {
            "spring": sp, "st": st, "effort": er, "sos": sos,
            "score": score, "passed": score >= 2,
            "window": w, "window_actual": n - start,
        }
    return result


# ============================================================
# 第三步：均线强弱评分
# ============================================================

def step3_ma_score(codes: List[str], min_bars: int = 20) -> Dict[str, Dict[str, Any]]:
    """
    第三步：8条斐波那契均线强弱评分（≥5分保留）。
    返回 {code: calc_ma_score 结果 + operable}
    """
    result = {}
    for code in codes:
        code = str(code).zfill(6)
        df = load_kline_cache(code, "day")
        if df is None or len(df) < min_bars:
            continue
        try:
            result[code] = calc_ma_score(df["close"])
        except Exception:
            continue
    return result


# ============================================================
# 三步法汇总：生成核心自选池
# ============================================================

def run_three_step(codes: List[str], name_map: Optional[Dict[str, str]] = None,
                   top_n: int = 3) -> Dict[str, Any]:
    """
    完整三步法执行：
      ① 缠论初筛 → 备选池
      ② 威科夫评分卡（≥2分通过）
      ③ 均线评分（≥5分保留）
    综合排序（威科夫分 + 均线分）→ 核心自选池（前top_n） + 备选池（其余通过者）
    返回结构化结果供报告使用。
    """
    name_map = name_map or {}

    # ① 缠论初筛
    chan_screen = step1_chan_screen(codes)
    # 为 step1 结果补全 name/market（name_map 优先，否则查行情缓存）
    from data.tdx_client import load_quote_cache
    for code, r in chan_screen.items():
        nm = name_map.get(code)
        if not nm:
            q = load_quote_cache(code)
            nm = q.get("name") if q else ""
            if nm:
                name_map[code] = nm
        r["name"] = nm or code
        r["market"] = market_name_of(code)
    candidate_codes = list(chan_screen.keys())
    if not candidate_codes:
        return {"step1": {}, "step2": {}, "step3": {}, "core_pool": [], "backup_pool": [],
                "notes": ["无标的通过缠论结构初筛"]}

    # ② 威科夫评分卡
    wyckoff_scores = step2_wyckoff_scorecard(candidate_codes)

    # ③ 均线评分
    ma_scores = step3_ma_score(candidate_codes)

    # 三步法前置闸开关（doc 档关闭威科夫/均线）；分数照常算、照常展示，只放开拦截
    ts_gates = _three_step_gates()

    # 综合：威科夫≥2分 + 均线≥5分 → 核心池
    # 且必须有结构买点与完整 R 字段（2026-12-19 修复，避免无买点标的进核心池）
    passed = []
    dropped_incomplete = 0
    for code in candidate_codes:
        chan = chan_screen.get(code, {})
        if not _complete_buy_plan(chan):
            dropped_incomplete += 1
            continue
        wy = wyckoff_scores.get(code, {"score": 0, "passed": False})
        ma = ma_scores.get(code, {"score": 0, "operable": False, "level": ""})
        wy_ok = bool(wy.get("passed")) or not ts_gates["wyckoff_gate"]
        ma_ok = bool(ma.get("operable")) or not ts_gates["ma_gate"]
        if wy_ok and ma_ok:
            passed.append({
                "code": code,
                "name": name_map.get(code, code),
                "market": market_name_of(code),
                "buy_type": chan.get("buy_type", ""),
                "chan_status": chan.get("chan_status", ""),
                "features": chan.get("features", ""),
                "wyckoff_score": wy.get("score", 0),
                "ma_score": ma.get("score", 0),
                "ma_level": ma.get("level", ""),
                "total_score": wy.get("score", 0) * 2 + ma.get("score", 0),  # 综合推荐度
                # R 倍数校验表所需字段（文档六，缺项不发布）
                "entry_price": chan.get("entry_price"), "atr": chan.get("atr"),
                "atr_pct": chan.get("atr_pct"), "stop_loss": chan.get("stop_loss"),
                "stop_cap": chan.get("stop_cap"),
                "target1": chan.get("target1"), "target2": chan.get("target2"),
                "r1": chan.get("r1"), "r2": chan.get("r2"),
                "target_source": chan.get("target_source"),
                "target_invalid_below": chan.get("target_invalid_below"),
                "target_ok": chan.get("target_ok"),
                "target_reason": chan.get("target_reason"),
                "wyckoff_detail": {
                    "spring": wy.get("spring"), "st": wy.get("st"),
                    "effort": wy.get("effort"), "sos": wy.get("sos"),
                },
            })

    # 综合排序（威科夫分优先，其次均线分）
    passed.sort(key=lambda x: (x["total_score"], x["wyckoff_score"]), reverse=True)
    core_pool = passed[:top_n]
    backup_pool = passed[top_n:] if len(passed) > top_n else []

    # 核心池不足时：宁缺毋滥，不降级塞入未达标标的（示例模式"宁错过不做过"）
    # 仅将"威科夫≥2分 或 均线≥5分"的半达标者放入补充自选池（第六节）
    half_passed = []
    if len(core_pool) < top_n:
        for code in candidate_codes:
            if code in [p["code"] for p in passed]:
                continue
            wy = wyckoff_scores.get(code, {"score": 0, "passed": False})
            ma = ma_scores.get(code, {"score": 0, "operable": False, "level": ""})
            chan = chan_screen.get(code, {})
            if not chan.get("buy_type"):   # 补充池也必须有结构买点
                continue
            wy_ok = bool(wy.get("passed")) or not ts_gates["wyckoff_gate"]
            ma_ok = bool(ma.get("operable")) or not ts_gates["ma_gate"]
            if wy_ok or ma_ok:
                half_passed.append({
                    "code": code, "name": name_map.get(code, code),
                    "market": market_name_of(code),
                    "buy_type": chan.get("buy_type", ""),
                    "chan_status": chan.get("chan_status", ""),
                    "features": chan.get("features", ""),
                    "wyckoff_score": wy.get("score", 0),
                    "ma_score": ma.get("score", 0),
                    "ma_level": ma.get("level", ""),
                    "total_score": wy.get("score", 0) * 2 + ma.get("score", 0),
                    "wyckoff_detail": {"spring": wy.get("spring"), "st": wy.get("st"),
                                       "effort": wy.get("effort"), "sos": wy.get("sos")},
                })
        half_passed.sort(key=lambda x: (x["total_score"], x["wyckoff_score"]), reverse=True)
        backup_pool = half_passed  # 半达标者全部进补充池

    return {
        "step1": chan_screen,
        "step2": wyckoff_scores,
        "step3": ma_scores,
        "core_pool": core_pool,
        "backup_pool": backup_pool,
        "three_step_gates": ts_gates,
        "notes": ([f"核心池准入过滤：{dropped_incomplete} 只无结构买点或 R 字段不全，未进核心池"]
                  if dropped_incomplete else []),
    }


# ============================================================
# 大盘双视角分析（缠论 + 威科夫）
# ============================================================

def analyze_index_dual(index_df: pd.DataFrame, index_week: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    """
    大盘环境双视角分析（示例模式第一节）：
      缠论视角：日线向上/向下笔、关键结构位置、突破点位
      威科夫视角：趋势阶段、量价节奏（放量上涨/回调缩量）
    返回: {chan_view, wyckoff_view, state, position_limit, strategy}
    """
    from core.indicators import ma, vol_ma
    from core.wyckoff import analyze_wyckoff
    from strategy.discipline_config import D

    out = {"chan_view": "", "wyckoff_view": "", "state": "震荡",
           "position_limit": D.position_cap("震荡"), "strategy": "仅做高确定性二买", "key_levels": {}}

    if index_df is None or len(index_df) < 30:
        out["chan_view"] = "指数数据不足"
        return out

    close = index_df["close"]
    cur = float(close.iloc[-1])

    # ---- 缠论视角 ----
    m = macd(close)
    bi_list = find_bi(index_df)
    last_bi = bi_list[-1] if bi_list else None
    if last_bi:
        bi_desc = (f"日线最近一笔为{'向上' if last_bi['type'] == 'up' else '向下'}笔"
                   f"（{last_bi['start_price']:.0f}→{last_bi['end_price']:.0f}，"
                   f"截至{last_bi['end_date']}）")
    else:
        bi_desc = "日线笔结构未确认"
    zs_list = find_zhongshu(bi_list)
    zs_last = zs_list[-1] if zs_list else None
    zs_desc = ""
    if zs_last:
        zd, zg = float(zs_last["zd"]), float(zs_last["zg"])
        # 「最近中枢」= 最近一个已确认中枢，不等于现价附近的中枢。必须标注区间
        # 日期与现价相对位置，否则会把数月前的高位中枢当成当前防线（2026-12-02）。
        if cur < zd:
            rel = "现价已跌破中枢下沿"
        elif cur > zg:
            rel = "现价已站上中枢上沿"
        else:
            rel = "现价位于中枢内"
        zs_desc = (f"；最近中枢[{zd:.0f}-{zg:.0f}]"
                   f"（{zs_last.get('start_date')}~{zs_last.get('end_date')}，{rel}）")
    div = {"bottom": macd_bottom_divergence(close, m), "top": macd_top_divergence(close, m)}
    div_desc = "；MACD底背驰" if div["bottom"] else ("；MACD顶背驰" if div["top"] else "；MACD无背离")
    out["chan_view"] = f"{bi_desc}{zs_desc}{div_desc}"
    # 关键位：报告把这些位当「有效跌破」防线，只应放**现价下方**的位。
    # 现价已跌破中枢下沿时上下沿都是上方压力位，纳入会误报「已跌破 4068 点」；
    # 现价在中枢内时只有下沿是有效跌破线，上沿是回抽压力位。
    if zs_last and cur > float(zs_last["zg"]):
        out["key_levels"]["中枢上沿"] = round(zs_last["zg"], 1)
        out["key_levels"]["中枢下沿"] = round(zs_last["zd"], 1)
    elif zs_last and cur > float(zs_last["zd"]):
        out["key_levels"]["中枢下沿"] = round(zs_last["zd"], 1)
    ma20 = float(ma(close, 20).iloc[-1]) if len(close) >= 20 else cur
    out["key_levels"]["20日线"] = round(ma20, 1)

    # ---- 威科夫视角 ----
    wy = analyze_wyckoff(index_df)
    vol = index_df["volume"]
    v5 = float(vol_ma(vol, 5).iloc[-1]) if len(vol) >= 5 else 1
    cur_vol = float(vol.iloc[-1])
    vr = cur_vol / v5 if v5 > 0 else 1
    chg = (cur / float(close.iloc[-2]) - 1) * 100 if len(close) >= 2 else 0
    if chg > 0 and vr >= 1.2:
        vol_desc = f"上涨放量（量比{vr:.2f}）"
    elif chg < 0 and vr <= 0.8:
        vol_desc = f"回调缩量（量比{vr:.2f}）"
    else:
        vol_desc = f"量能平稳（量比{vr:.2f}）"
    if wy.get("accumulation", {}).get("detected"):
        stage = "吸筹阶段"
    elif wy.get("distribution", {}).get("detected"):
        stage = "派发阶段"
    elif chg > 0:
        stage = "上升趋势阶段"
    else:
        stage = "震荡/回调阶段"
    out["wyckoff_view"] = f"大盘处于{stage}，{vol_desc}"

    # ---- 状态评定（v1.2：文字状态保留，仓位上限一律由 discipline_config.D 给出） ----
    # 严禁在此硬编码 80/60/50/30/20 —— 那是 v1.0 旧值，曾直接污染报告。
    from strategy.discipline_config import D
    ma5 = float(ma(close, 5).iloc[-1]) if len(close) >= 5 else cur
    ma60 = float(ma(close, 60).iloc[-1]) if len(close) >= 60 else cur
    if cur < D._cfg["breakdown_line"]:
        out["state"] = "破位"
        out["strategy"] = "上证跌破生命线，持仓减半，零新仓"
    elif cur > ma5 > ma20 and vr >= 1.0 and not div.get("top"):
        out["state"] = "强势"
        out["strategy"] = "回踩 + 突破均可（单票≤5%、单笔风险≤0.6%）"
    elif cur > ma20 and not div.get("top"):
        out["state"] = "震荡偏强"
        out["strategy"] = "只做回踩，不做突破追高"
    elif cur < ma60 and div.get("bottom"):
        # v1.2：未破生命线(3574.27)不得归零，按震荡20%；破位由最前面的分支处理
        out["state"] = "震荡"
        out["strategy"] = "指数偏弱但未破生命线，只做回踩、仓位≤20%"
    else:
        out["state"] = "震荡"
        out["strategy"] = "只做回踩，宁缺毋滥"
    out["position_limit"] = D.position_cap(out["state"])

    return out
