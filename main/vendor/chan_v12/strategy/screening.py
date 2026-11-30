"""
选股策略（文档三）— 量化过滤，每日≤5只
========================================
流程：
  ① 流动性过滤（tdx_screener 自然语言，已实测可用）
  ② 风险过滤（ST/妖股/涨幅异常）
  ③ 周线趋势过滤（缠论：5周均线向上 + MACD 0轴 + 无顶分型）
  ④ 威科夫吸筹末期（缩量震荡 + Spring信号）
  ⑤ 排序取前5 → 写入 state/watchlist.json

输入：screener 结果 DataFrame（来自 tdx_client.load_screener_cache）+ 各股票周线K线缓存
"""
import os
import json
from datetime import datetime, timedelta
from typing import Dict, List, Any, Optional

import pandas as pd

from core.chan import week_trend
from core.wyckoff import accumulation_phase, spring_signal
from data.tdx_client import (
    load_kline_cache, load_screener_cache, load_quote_cache, market_name_of,
    ensure_week_from_day,
)

STATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
_CONFIG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")


def _asof_str() -> Optional[str]:
    """返回当前回放截止日(YYYY-MM-DD)，未设置返回 None。"""
    try:
        from data.tdx_client import get_asof_date
        return get_asof_date()
    except Exception:
        return None


def _state_path(name: str) -> str:
    os.makedirs(STATE_DIR, exist_ok=True)
    return os.path.join(STATE_DIR, name)


def _screening_cfg() -> Dict[str, Any]:
    """读取 config.yaml 的 screening 段（纪律口径唯一来源；缺失返回空字典走缺省值）。"""
    try:
        import yaml
        with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("screening") or {}
    except Exception:
        return {}


def market_liquidity_factor(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    市场量能系数 k = clamp(MA_short(指数成交额) / MA_long(指数成交额), lo, hi)。
    口径：指数 amount（元），与个股成交额同源，均为真实成交额而非快照估值。
    回放安全：load_kline_cache 会按 asof 截断，因此 k 只用到截止日及之前的数据。
    返回 {k, ma_short, ma_long, dynamic_amt_min, note}。
    """
    sc = cfg or _screening_cfg()
    liq = sc.get("liquidity") or {}
    dyn = liq.get("动态量能") or {}
    out = {"k": 1.0, "ma_short": None, "ma_long": None, "dynamic_amt_min": None,
           "note": "动态量能未启用或数据不足，用基准阈值"}

    if not dyn.get("enabled", False):
        return out
    code = str(dyn.get("指数代码", "000001")).zfill(6)
    short_n = int(dyn.get("短窗", 20))
    long_n = int(dyn.get("长窗", 250))
    lo = float(dyn.get("系数下限", 0.6))
    hi = float(dyn.get("系数上限", 1.5))
    base = float(liq.get("日均成交额", 30e8))
    hard_lo = float(dyn.get("阈值硬下限", 12e8))
    hard_hi = float(dyn.get("阈值硬上限", 50e8))

    df = load_kline_cache(code, "day", market="INDEX")
    if df is None or df.empty or "amount" not in df.columns or len(df) < short_n:
        return out
    s = pd.to_numeric(df["amount"], errors="coerce").dropna()
    if len(s) < short_n:
        return out
    ma_s = float(s.tail(short_n).mean())
    ma_l = float(s.tail(min(long_n, len(s))).mean())
    if ma_l <= 0:
        return out
    k = max(lo, min(hi, ma_s / ma_l))
    thr = max(hard_lo, min(hard_hi, base * k))
    out.update({
        "k": round(k, 4),
        "ma_short": ma_s,
        "ma_long": ma_l,
        "dynamic_amt_min": thr,
        "note": f"上证{short_n}日均额{ma_s/1e8:.0f}亿 / {long_n}日均额{ma_l/1e8:.0f}亿 = k{k:.3f} → 动态门槛{thr/1e8:.1f}亿",
    })
    return out


def _stock_20d_avg_amount(code: str, window: int = 20) -> Optional[float]:
    """个股真实近N日日均成交额（元），取自日K amount；数据不足返回 None。"""
    dfd = load_kline_cache(str(code).zfill(6), "day")
    if dfd is None or dfd.empty or "amount" not in dfd.columns:
        return None
    s = pd.to_numeric(dfd["amount"], errors="coerce").dropna()
    if len(s) < 5:
        return None
    return float(s.tail(window).mean())


def _load_event_flags() -> Dict[str, List[Dict[str, Any]]]:
    """
    加载暴雷事件表 state/event_flags.json。
    结构: {code: [{announce_date:'YYYY-MM-DD', type:'立案调查', source:'...'}]}
    回放时按 announce_date 过滤（只保留 <= 截止日），防未来函数。
    """
    path = os.path.join(STATE_DIR, "event_flags.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _event_hit_recent(code: str, keywords: List[str], lookback_months: int = 3) -> List[Dict[str, Any]]:
    """判断个股近期是否命中暴雷关键词（事件驱动，PIT安全）。"""
    flags = _load_event_flags().get(str(code).zfill(6)) or []
    if not flags:
        return []
    asof = _asof_str()
    ref = datetime.strptime(asof, "%Y-%m-%d").date() if asof else datetime.now().date()
    cutoff = ref - timedelta(days=int(lookback_months * 30))
    hits = []
    for ev in flags:
        try:
            d = datetime.strptime(str(ev.get("announce_date", ""))[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        if d > ref or d < cutoff:
            continue
        text = f"{ev.get('type','')} {ev.get('detail','')}"
        if any(kw in text for kw in keywords):
            hits.append(ev)
    return hits


def _kline_risk_proxy(code: str, proxy: Dict[str, Any]) -> List[str]:
    """无事件数据时的K线代理风险信号（标注用，不硬排除）。"""
    dfd = load_kline_cache(str(code).zfill(6), "day")
    if dfd is None or len(dfd) < 25:
        return []
    dfd = dfd.copy()
    # 不用 pct_change 字段（百分数/小数混用会误判），一律由 close 自算小数涨跌幅
    close = pd.to_numeric(dfd.get("close"), errors="coerce")
    dfd["pct"] = close.pct_change()
    dfd["amt"] = pd.to_numeric(dfd.get("amount"), errors="coerce")
    drop_lim = float(proxy.get("单日跌幅阈值", -0.095))
    vol_ratio = float(proxy.get("跌幅日量比阈值", 1.5))
    dt_lim = int(proxy.get("近5日跌停次数阈值", 2))
    recent = dfd.tail(60)
    signals = []
    med_amt = recent["amt"].median() if recent["amt"].notna().any() else 0
    crisis_days = 0
    dt_days = 0
    for _, r in recent.iterrows():
        pct = r["pct"] if pd.notna(r["pct"]) else 0.0
        amt = r["amt"] if pd.notna(r["amt"]) else 0
        if pct <= drop_lim:
            crisis_days += 1
            if med_amt > 0 and amt / med_amt >= vol_ratio:
                signals.append("放量暴跌")
            if pct <= -0.098:
                dt_days += 1
    if crisis_days >= 2:
        signals.append(f"近60日{crisis_days}次暴跌")
    if dt_days >= dt_lim:
        signals.append(f"近60日{dt_days}次跌停")
    return list(dict.fromkeys(signals))


def demon_hunter_flags(code: str, cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """
    妖股自建判据（纯K线，PIT安全）。命中任一条件即返回对应标记。
    条件来自 config.yaml screening.risk_filter.妖股判据。

    数据从缓存读取（按当前 `set_asof_date` 截断）；**批量/逐日回放请直接调
    :func:`demon_flags_of_frame`**，把已截断到当日的行情传进来，避免每个
    code-day 重复读一次 JSON、也避免误用未截断的全量缓存（未来函数）。
    """
    dfd = load_kline_cache(str(code).zfill(6), "day")
    return demon_flags_of_frame(code, dfd, cfg)


def demon_flags_of_frame(code: str, dfd: pd.DataFrame,
                         cfg: Optional[Dict[str, Any]] = None) -> List[str]:
    """妖股判据的纯函数形态：`dfd` 必须是**已截断到判定日**的行情。

    与 :func:`demon_hunter_flags` 同一套阈值（config.yaml screening.risk_filter.妖股判据），
    只是把「取数」与「判定」拆开——回测逐日复现时按已截断的 prefix 调用即可保持 PIT。
    """
    sc = cfg or _screening_cfg()
    rf = sc.get("risk_filter") or {}
    p = rf.get("妖股判据") or {}
    if not p:
        return []
    if dfd is None or len(dfd) < 60:
        return []
    close = pd.to_numeric(dfd["close"], errors="coerce").dropna()
    high = pd.to_numeric(dfd["high"], errors="coerce").dropna()
    low = pd.to_numeric(dfd["low"], errors="coerce").dropna()
    if len(close) < 60:
        return []
    flags: List[str] = []

    # ① 60日涨幅
    chg60 = float(close.iloc[-1] / close.iloc[-61] - 1) if len(close) >= 61 else \
            float(close.iloc[-1] / close.iloc[0] - 1)
    if chg60 >= float(p.get("60日涨幅阈值", 1.0)):
        flags.append(f"60日涨幅{chg60*100:.0f}%")

    # ② 近20日涨停次数
    limit_up = float(p.get("双创涨停幅度", 0.198)) if market_name_of(code) in ("创业板", "科创板") \
        else float(p.get("主板涨停幅度", 0.098))
    close_all = pd.to_numeric(dfd["close"], errors="coerce")
    pcts = close_all.pct_change().tail(20).dropna().tolist()  # 一律小数口径，避免单位误判
    lu_cnt = sum(1 for x in pcts if x >= limit_up * 0.97)
    if lu_cnt >= int(p.get("近20日涨停次数阈值", 3)):
        flags.append(f"20日{lu_cnt}次涨停")

    # ③ 20日振幅
    h20, l20 = float(high.tail(20).max()), float(low.tail(20).min())
    amp = (h20 - l20) / l20 if l20 > 0 else 0
    if amp >= float(p.get("20日振幅阈值", 0.8)):
        flags.append(f"20日振幅{amp*100:.0f}%")

    # ④ MA20 乖离
    ma20 = float(close.tail(20).mean())
    bias = float(close.iloc[-1]) / ma20 - 1 if ma20 > 0 else 0
    if bias >= float(p.get("MA20乖离阈值", 0.30)):
        flags.append(f"MA20乖离{bias*100:.0f}%")
    return flags


# ============================================================
# 1. 流动性 + 风险过滤（依据文档三）
# ============================================================

def liquidity_filter(df: pd.DataFrame, diag: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
    """
    流动性过滤（文档三 + 2026-11-24 动态量能 + 2026-11-25 双轨修订）：
      市值分档下限（主板200亿/创业板100亿/科创板150亿）
      近20交易日真实日均成交额（口径为日K amount 真实均值，非快照估值）
      【双轨】换手率 ≥2% 的高换手票 → 走动态成交额门槛（随大盘量能 k 缩放）
              换手率 0.5%-2% 的低换手蓝筹 → 走绝对成交额3亿 + 市值500亿门槛
      目的：修复银行/电力等低换手多头蓝筹被 2% 换手率下限一刀切排除的偏差。
            低换手轨用「高市值+绝对额」兜底，不放水进死水股。
    """
    if df.empty:
        return df
    out = df.copy()
    sc = _screening_cfg()
    liq = sc.get("liquidity") or {}
    mv_main = float(liq.get("市值下限_主板", 200e8))
    mv_gem = float(liq.get("市值下限_创业板", 100e8))
    mv_star = float(liq.get("市值下限_科创板", 150e8))
    hsl_lo = float(liq.get("换手率下限", 0.02)) * 100   # 配置是小数，screener 返回百分数
    hsl_hi = float(liq.get("换手率上限", 0.15)) * 100
    blue = liq.get("低换手蓝筹轨") or {}
    blue_on = bool(blue.get("enabled", False))
    blue_lo = float(blue.get("换手率下限", 0.005)) * 100
    blue_hi = float(blue.get("换手率上限", 0.02)) * 100
    blue_amt = float(blue.get("日均成交额下限", 3e8))
    blue_mv = float(blue.get("市值下限", 500e8))

    mf = market_liquidity_factor(sc)
    amt_min = mf["dynamic_amt_min"] or float(liq.get("日均成交额", 30e8))
    if diag is not None:
        diag["market_liquidity"] = mf

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return float("nan")

    mkt_col = next((c for c in out.columns if "总市值" in str(c)), None)
    amt_col = next((c for c in out.columns if "成交额" in str(c)), None)
    vol_col = next((c for c in out.columns if "成交量" in str(c)), None)
    hsl_col = next((c for c in out.columns if "换手率" in str(c)), None)

    # 市值分档（主板200/创业板100/科创板150亿）——两轨共同的第一道门槛
    if mkt_col:
        out["_mv"] = out[mkt_col].apply(_num)
        def _mv_limit(code):
            b = market_name_of(code)
            return mv_gem if b == "创业板" else mv_star if b == "科创板" else mv_main
        out["_mv_limit"] = out["sec_code"].apply(_mv_limit)
        out = out[out["_mv"] >= out["_mv_limit"]]

    # 真实近20日日均成交额（优先日K amount），失败才降级到快照估算
    amt_src = []
    amounts = []
    for _, r in out.iterrows():
        code = str(r.get("sec_code", "")).zfill(6)
        real = _stock_20d_avg_amount(code)
        if real is not None:
            amounts.append(real)
            amt_src.append("K线20日均")
        elif amt_col:
            amounts.append(_num(r[amt_col]))
            amt_src.append("快照成交额")
        elif vol_col and "now_price" in out.columns:
            amounts.append(_num(r[vol_col]) * 100 * _num(r["now_price"]))
            amt_src.append("快照量×价(降级)")
        else:
            amounts.append(float("nan"))
            amt_src.append("无数据")
    out["_amount"] = amounts
    out["_amt_src"] = amt_src
    out["_amt_min"] = amt_min

    # 换手率分轨判定
    if hsl_col:
        out["_hsl"] = out[hsl_col].apply(_num)
    else:
        out["_hsl"] = float("nan")

    def _track_ok(r):
        """返回 (是否通过, 轨道名)。高换手走动态额，低换手蓝筹走绝对额+高市值。"""
        hsl = r["_hsl"]
        amt = r["_amount"]
        mv = r.get("_mv", float("nan"))
        # 高换手轨：常规门槛（动态额 + 换手率区间）
        if pd.notna(hsl) and hsl >= hsl_lo and hsl <= hsl_hi:
            return (amt >= amt_min), "高换手"
        # 低换手蓝筹轨：0.5%-2% + 绝对额 + 500亿市值
        if blue_on and pd.notna(hsl) and hsl >= blue_lo and hsl < blue_hi:
            if pd.notna(mv) and mv >= blue_mv and amt >= blue_amt:
                return True, "低换手蓝筹"
            return False, "低换手蓝筹(额/市值不足)"
        # 换手率超限（>15% 或 <0.5% 或无数据）：排除
        return False, "换手率超限"

    checks = out.apply(_track_ok, axis=1)
    out["_track"] = [x[1] for x in checks]
    out = out[[x[0] for x in checks]]

    if diag is not None:
        diag["liquidity_tracks"] = {
            "高换手": int((out["_track"] == "高换手").sum()) if "_track" in out else 0,
            "低换手蓝筹": int((out["_track"] == "低换手蓝筹").sum()) if "_track" in out else 0,
            "动态门槛亿": round(amt_min / 1e8, 1),
            "蓝筹轨额下限亿": round(blue_amt / 1e8, 1),
            "蓝筹轨市值下限亿": round(blue_mv / 1e8, 0),
        }

    return out.reset_index(drop=True)


def risk_filter(df: pd.DataFrame, diag: Optional[Dict[str, Any]] = None) -> pd.DataFrame:
    """
    风险过滤（2026-11-24 完整实现，原为死配置）：
      排除 ST / *ST / 退市预警
      妖股判据（config 妖股判据，命中N条即排除，纯K线PIT安全）
      暴雷判据（event_flags.json 事件驱动，PIT按公告日期截断；
                无事件表时降级 warn_only，仅标K线代理信号不硬排除）
    每只票的诊断写入 diag["risk_detail"]，供报告展示原因。
    """
    if df.empty:
        return df
    out = df.copy()
    sc = _screening_cfg()
    rf = sc.get("risk_filter") or {}
    name_col = "sec_name" if "sec_name" in out.columns else "name"
    detail: Dict[str, Dict[str, Any]] = {} if diag is not None else {}

    keep_idx = []
    for idx, r in out.iterrows():
        code = str(r.get("sec_code", "")).zfill(6)
        name = str(r.get(name_col, ""))
        reasons: List[str] = []
        warnings: List[str] = []
        d: Dict[str, Any] = {"name": name, "妖股": [], "暴雷": [], "判定": "通过"}

        # ① ST / 退市
        if rf.get("排除ST", True) or rf.get("排除退市预警", True):
            if "ST" in name.upper() or "退" in name:
                reasons.append("ST/退市")

        # ② 妖股（60日涨幅判据单独受 排除60日涨幅100% 控制）
        hunter = demon_hunter_flags(code, sc)
        if rf.get("排除妖股", True) and hunter:
            need = int((rf.get("妖股判据") or {}).get("命中几条即排除", 1))
            non_chg = [h for h in hunter if not h.startswith("60日涨幅")]
            chg_hit = [h for h in hunter if h.startswith("60日涨幅")]
            hit = non_chg + (chg_hit if rf.get("排除60日涨幅100%", True) else [])
            if len(hit) >= need:
                reasons.append("妖股:" + "/".join(hit))
            d["妖股"] = hunter

        # ③ 暴雷
        if rf.get("排除近3月暴雷", True):
            br = rf.get("暴雷判据") or {}
            hits = _event_hit_recent(code, br.get("关键词") or [], int(br.get("回看月数", 3)))
            if hits:
                reasons.append("暴雷:" + "/".join(str(h.get("type", "事件")) for h in hits[:2]))
                d["暴雷"] = [str(h.get("type", "")) for h in hits]
            else:
                # 无事件命中时，检查是否有事件表；无表则用K线代理信号警告
                has_table = bool(_load_event_flags().get(code))
                if not has_table and (br.get("无事件数据时") or "warn_only") == "warn_only":
                    proxy = _kline_risk_proxy(code, br.get("K线代理") or {})
                    if proxy:
                        warnings.append("K线疑似:" + "/".join(proxy))
                        d["暴雷"] = proxy

        if reasons:
            d["判定"] = "排除:" + ";".join(reasons)
        elif warnings:
            d["判定"] = "警告:" + ";".join(warnings)
        detail[code] = d
        if not reasons:
            keep_idx.append(idx)

    out = out.loc[keep_idx]
    if diag is not None:
        diag["risk_detail"] = detail
    return out.reset_index(drop=True)


# ============================================================
# 2. 周线趋势 + 威科夫吸筹过滤
# ============================================================

def week_trend_filter(codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """
    对候选池逐一读取周线K线缓存，判断周线趋势。
    返回: {code: week_trend_result}，仅保留 trend_up=True 的。
    """
    passed = {}
    for code in codes:
        dfw = load_kline_cache(code, "week")
        if dfw is None or len(dfw) < 15:
            dfw = ensure_week_from_day(code)
        if dfw is None or len(dfw) < 15:
            continue
        wt = week_trend(dfw)
        if wt.get("trend_up"):
            passed[code] = wt
    return passed


def wyckoff_accumulate_filter(codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """
    威科夫吸筹末期过滤：日线K线缓存判断缩量震荡 + Spring。
    """
    passed = {}
    for code in codes:
        dfd = load_kline_cache(code, "day")
        if dfd is None or len(dfd) < 40:
            continue
        acc = accumulation_phase(dfd, lookback=20)
        spring = spring_signal(dfd)
        if acc.get("detected") or spring.get("detected"):
            passed[code] = {"accumulation": acc, "spring": spring}
    return passed


def ma_score_filter(codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """
    V1.0手册附加：8条斐波那契均线评分（选股排序参考）。
    对候选股计算 calc_ma_score，写入 {code: ma_score_result}。
    不改变选股结果，仅作为 watchlist 附加评分字段。
    """
    from core.indicators import calc_ma_score

    result = {}
    for code in codes:
        dfd = load_kline_cache(code, "day")
        if dfd is None or len(dfd) < 20:
            continue
        try:
            result[code] = calc_ma_score(dfd["close"])
        except Exception:
            continue
    return result


# ============================================================
# 3. 主选股流程
# ============================================================

def run_screening(tag: str = "default", max_watchlist: int = 5) -> Dict[str, Any]:
    """
    执行完整选股流程。
    数据依赖：state/data_cache/screener_{tag}.json（选股池）+ 各股周/日K线缓存。
    """
    result = {
        "date": None, "pool_size": 0, "after_liquidity": 0,
        "after_week_trend": 0, "after_wyckoff": 0,
        "watchlist": [], "notes": [], "filter_diag": {},
        "filtered_codes": [],   # 流动性/风险过滤后的达标票（三步法/补数的真正候选源）
        "filtered_names": {},   # code -> name，供下游名称映射
    }
    diag: Dict[str, Any] = {}
    result["filter_diag"] = diag

    # PIT 隔离：screener 选股池是"当日快照"（NLP 引擎只认最新交易日），
    # 含未来函数，不可用于历史回放。回放时禁用选股池，三步法回退到有历史K线的缓存标的。
    try:
        from data.tdx_client import get_asof_date
        asof = get_asof_date()
    except Exception:
        asof = None
    if asof:
        result["notes"].append(
            f"历史回放({asof})：选股池为当日快照含未来函数，已禁用；候选回退到历史K线缓存标的")
        result["date"] = asof
        return result

    df = load_screener_cache(tag)
    if df.empty:
        result["notes"].append("未找到选股池缓存，请先通过通达信执行条件选股并保存缓存")
        return result

    result["pool_size"] = len(df)

    # ① 流动性 + 风险过滤（2026-11-24：真实成交额+动态门槛+妖股/暴雷判据）
    df1 = liquidity_filter(df, diag)
    df1 = risk_filter(df1, diag)
    result["after_liquidity"] = len(df1)
    mf = diag.get("market_liquidity") or {}
    if mf.get("dynamic_amt_min"):
        result["notes"].append(f"流动性门槛(动态): {mf.get('note')}")

    if df1.empty:
        result["notes"].append("流动性/风险过滤后无标的")
        return result

    codes = [str(c).zfill(6) for c in df1["sec_code"].tolist()]
    # 暴露给下游：三步法候选源 = 全市场筛出的达标票，而非本地日K缓存标的
    result["filtered_codes"] = codes
    result["filtered_names"] = {
        str(r["sec_code"]).zfill(6): str(r["sec_name"])
        for _, r in df1.iterrows()
    }

    # ② 周线趋势过滤
    week_passed = week_trend_filter(codes)
    result["after_week_trend"] = len(week_passed)
    if not week_passed:
        result["notes"].append("无标的通过周线趋势过滤")
        return result

    # ③ 威科夫吸筹末期
    wy_passed = wyckoff_accumulate_filter(list(week_passed.keys()))
    result["after_wyckoff"] = len(wy_passed)
    if not wy_passed:
        result["notes"].append("无标的通过威科夫吸筹过滤，可放宽为仅Spring信号")
        # 降级1：只要Spring信号
        for code in week_passed.keys():
            dfd = load_kline_cache(code, "day")
            if dfd is not None and len(dfd) >= 30:
                sp = spring_signal(dfd)
                if sp.get("detected"):
                    wy_passed[code] = {"accumulation": {}, "spring": sp}
        result["after_wyckoff"] = len(wy_passed)

    # 降级2：仍无标的时，列出"周线向上+结构买点"备选观察（标注次选原因）
    backup_pool = []
    if not wy_passed:
        from strategy.buy_points import analyze_buy_signals
        for code in week_passed.keys():
            dfd = load_kline_cache(code, "day")
            if dfd is None or len(dfd) < 60:
                continue
            buy = analyze_buy_signals(dfd, None, None)
            if buy.get("any_detected"):
                rec = buy.get("recommendation", {})
                backup_pool.append({
                    "code": code, "type": rec.get("type", "结构买点"),
                    "note": "非吸筹末期，但出现结构买点，仅作备选观察",
                })
        result["backup_pool"] = backup_pool

    # ④ 构建观察清单（≤5只），附分析摘要
    name_map = {str(r["sec_code"]).zfill(6): r["sec_name"] for _, r in df1.iterrows()}
    quote_map = {}
    for code in list(wy_passed.keys())[:10]:
        q = load_quote_cache(code)
        if q:
            quote_map[code] = q

    # V1.0手册附加：8均线评分（仅附加信息，不改变选股）
    ma_scores = ma_score_filter(list(wy_passed.keys()))

    watchlist = []
    for i, (code, info) in enumerate(wy_passed.items()):
        if i >= max_watchlist:
            break
        dfw = load_kline_cache(code, "week")
        dfd = load_kline_cache(code, "day")
        ma_score = ma_scores.get(code, {})
        item = {
            "code": code,
            "name": name_map.get(code, code),
            "market": market_name_of(code),
            "price": round(float(dfd["close"].iloc[-1]), 2) if dfd is not None and len(dfd) else None,
            "week_trend": info.get("week_trend", {}).get("detail", "") if "week_trend" in info else
                          (week_passed.get(code, {}).get("detail", "")),
            "accumulation": info.get("accumulation", {}).get("detail", ""),
            "spring": info.get("spring", {}).get("detail", ""),
            "ma_score": ma_score.get("score"),
            "ma_score_level": ma_score.get("level", ""),
            "ma_score_detail": ma_score.get("details", ""),
        }
        watchlist.append(item)

    result["watchlist"] = watchlist
    result["date"] = _today_str()
    result["ma_scores"] = ma_scores
    _save_watchlist(watchlist)
    return result


def filter_codes_by_risk(codes: List[str], name_map: Optional[Dict[str, str]] = None
                         ) -> tuple:
    """统一风险过滤入口：核心池/备选池/三步法与盘后选股共用同一妖股+暴雷判据。

    背景（2026-11-24）：此前 main.py 把全部日K缓存标的直接喂给三步法，
    导致第六节备选池出现已被妖股判据排除的 603893/300413——口径不一致。
    本入口复用 risk_filter（含 PIT 截断），杜绝任何下游板块绕开风险过滤。

    返回 (通过的代码列表, diag)。diag["risk_detail"] 含逐只判定原因。
    """
    seen, ordered = set(), []
    for c in codes or []:
        code = str(c).zfill(6)
        if code and code != "000000" and code not in seen:
            seen.add(code)
            ordered.append(code)
    if not ordered:
        return [], {"risk_detail": {}}
    df = pd.DataFrame({
        "sec_code": ordered,
        "sec_name": [(name_map or {}).get(c, c) for c in ordered],
    })
    diag: Dict[str, Any] = {}
    kept = risk_filter(df, diag)
    return [str(c).zfill(6) for c in kept["sec_code"].tolist()], diag


def _today_str() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d")


def _save_watchlist(watchlist: List[Dict]):
    path = _state_path("watchlist.json")
    payload = {"saved_at": _today_str(), "watchlist": watchlist}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def load_watchlist() -> List[Dict]:
    path = _state_path("watchlist.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("watchlist", [])
    except (json.JSONDecodeError, KeyError):
        return []
