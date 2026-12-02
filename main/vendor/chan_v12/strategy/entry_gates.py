"""入场纪律补口（v1.2 文档缺口）——回测与实盘共用同一份判据
================================================================
本模块只做「文档写了、引擎没做」的缺口判定，阈值一律读
:mod:`strategy.discipline_config.D`（``D.entry`` / ``D._cfg``），不在此另写数字。

覆盖（《投资纪律.md》条目）：
  1. 周线↑ 作为入场必要条件（六·校验1）
  2. 个股当日成交额 >0.8 亿（六·校验1；池筛 30亿×k 不动，语义不同）
  3. 同板块 ≤2 只（4.4 / 六·校验4）；取不到板块归属单独计数，不误拦也不静默放行
  4. 目标位取结构位 + 第一/第二目标 R 门槛（二 / 三）
  5. 市场宽度判据（五）：强势 >60%、震荡 30–60%、弱势 <30%，未知按保守档
  6. 创业板禁买线 growth_line（五）：创业板指 < 2494.22 时成长股零仓位
"""
from typing import Any, Dict, List, Mapping, Optional

import pandas as pd

from strategy.discipline_config import D


# ============================================================
# 1. 周线↑ 入场必要条件（文档六·校验1）
# ============================================================

def week_trend_gate(df_week: Optional[pd.DataFrame]) -> Dict[str, Any]:
    """周线↑：5 周均线向上 + MACD 黄白线 0 轴上方（core.chan.week_trend 同口径）。

    数据不足无法校验 → **拒绝入场并明示原因**（必要条件不允许「默认通过」）。
    """
    if df_week is None or len(df_week) < 10:
        return {"ok": False, "known": False,
                "detail": "周线数据不足（<10 周），入场必要条件「周线↑」无法校验"}
    from core.chan import week_trend
    wt = week_trend(df_week) or {}
    ok = bool(wt.get("trend_up"))
    detail = ("周线↑（5周均线向上 + MACD 0轴上）" if ok else
              f"周线未转多：{wt.get('detail') or '5周均线未向上或MACD在0轴下'}")
    return {
        "ok": ok, "known": True, "detail": detail,
        "trend": {k: wt.get(k) for k in
                  ("week_ma5_up", "macd_above_zero", "has_top_fractal",
                   "down_3_weeks", "above_week_ma5")},
    }


# ============================================================
# 2. 个股成交额 >0.8 亿（文档六·校验1）
# ============================================================

def amount_gate(df: Optional[pd.DataFrame],
                min_amount: Optional[float] = None,
                idx: int = -1) -> Dict[str, Any]:
    """当日成交额（元）> D.entry.amount_min（默认 0.8 亿）。

    与池筛 ``30亿×k`` 语义不同：池筛是**流动性入围**，这里是**入场校验**，
    两者同时成立才买（不擅自下调池筛阈值）。
    """
    thr = float(min_amount if min_amount is not None
                else D.entry.get("amount_min", 0.8e8))
    if df is None or len(df) == 0:
        return {"ok": False, "known": False, "threshold": thr, "amount": None,
                "detail": "无日线数据，成交额门槛无法校验"}
    if "amount" not in df.columns:
        return {"ok": False, "known": False, "threshold": thr, "amount": None,
                "detail": "日线缺 amount 列，成交额门槛无法校验"}
    try:
        amt = float(pd.to_numeric(df["amount"], errors="coerce").iloc[int(idx)])
    except (IndexError, TypeError, ValueError):
        return {"ok": False, "known": False, "threshold": thr, "amount": None,
                "detail": "成交额取数失败"}
    if amt != amt:  # NaN
        return {"ok": False, "known": False, "threshold": thr, "amount": None,
                "detail": "当日成交额为 NaN"}
    ok = amt > thr
    return {"ok": ok, "known": True, "amount": round(amt, 2), "threshold": thr,
            "detail": f"当日成交额 {amt / 1e8:.2f} 亿"
                      f"{'>' if ok else '≤'} 门槛 {thr / 1e8:.1f} 亿"}


# ============================================================
# 3. 同板块 ≤2（文档 4.4 / 六·校验4）
# ============================================================

#: 板块归属缓存（可选补数）：{"000001": "银行", ...}。当前环境无该数据源，
#: 缺失时一律记 unknown，既不算同板块误拦，也不静默当作「通过」。
def _code6(code: Any) -> str:
    s = str(code or "").strip().upper()
    return (s.split(".", 1)[0] if "." in s else s).zfill(6)


def _sector_set(sector_map: Optional[Mapping[str, Any]],
                code: str) -> Optional[set]:
    """从平台行业映射取个股板块集合；未映射返回 None。

    多板块规则：一只票可归属多个行业时，**全部保留**，任一行业相同即视为同板块。
    映射来源见平台 ``core.chan.chan_sector_service``（投资看板
    ``board_stock_snapshots`` 按 ``as_of`` 的 PIT 映射），本模块不自行维护映射文件。
    """
    if sector_map is None:
        return None
    c6 = _code6(code)
    v = sector_map.get(c6)
    if v is None:
        v = sector_map.get(str(code))
    if v is None:
        return None
    if isinstance(v, (list, tuple, set)):
        out = {str(x).strip() for x in v if str(x).strip()}
        return out or None
    s = str(v).strip()
    return {s} if s else None


def sector_gate(code: str, held: List[str],
                sector_map: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """同板块 ≤D.entry.same_sector_max（默认 2），映射由调用方按 PIT 传入。

    ``held`` 为当前持仓代码列表；``sector_map`` = {股票代码: 行业代码或行业列表}。
    映射整体缺失或个股未映射 → ``known=False`` 且 ``ok=True``（不误拦），
    由调用方累计 ``sector_unknown`` 并在报告留痕；持仓中未映射的票单独
    ``held_unknown`` 计数（不当作同板块，也不静默放行）。
    """
    cap = int(D.entry.get("same_sector_max", 2))
    if sector_map is None:
        return {"ok": True, "known": False, "sector": None, "held_same": 0,
                "held_unknown": len(held or []), "cap": cap,
                "detail": "未提供平台行业映射（board_stock_snapshots PIT），"
                          "同板块约束不参与，单独计数"}
    sec = _sector_set(sector_map, code)
    if not sec:
        return {"ok": True, "known": False, "sector": None, "held_same": 0,
                "held_unknown": len(held or []), "cap": cap,
                "detail": f"{code} 在投资看板行业映射中缺失（PIT），"
                          "不计入同板块约束，单独计数"}
    same, held_unknown = [], 0
    for c in held or []:
        hs = _sector_set(sector_map, c)
        if hs is None:
            held_unknown += 1
            continue
        if hs & sec:
            same.append(c)
    ok = len(same) < cap
    return {"ok": ok, "known": True, "sector": "/".join(sorted(sec)),
            "held_same": len(same), "held_unknown": held_unknown,
            "multi_sector": len(sec) > 1, "cap": cap,
            "detail": (f"板块「{'/'.join(sorted(sec))}」已持 {len(same)} 只"
                       f"{'≥' if not ok else '<'} 上限 {cap}"
                       + (f"；持仓中 {held_unknown} 只板块未映射未计入"
                          if held_unknown else ""))}


# ============================================================
# 4. 结构目标位 + R 门槛（文档二 / 三）
# ============================================================

def structure_levels(df: pd.DataFrame,
                     zhongshu_zg: Optional[float] = None) -> Dict[str, float]:
    """结构位集合：20 日高 / 前高（60 日高）/ 中枢上沿 / 250 日高（只取真实值）。"""
    out: Dict[str, float] = {}
    if df is None or len(df) == 0 or "high" not in df.columns:
        return out
    high = pd.to_numeric(df["high"], errors="coerce")
    if len(high) >= 20:
        out["20日高"] = float(high.tail(20).max())
    if len(high) >= 60:
        out["前高"] = float(high.tail(60).max())
    if zhongshu_zg is not None and float(zhongshu_zg) > 0:
        out["中枢上沿"] = float(zhongshu_zg)
    if len(high) >= 250:
        out["250日高"] = float(high.tail(250).max())
    return {k: round(v, 4) for k, v in out.items() if v == v and v > 0}


def structure_targets(df: pd.DataFrame, entry: float, stop: float,
                      atr_pct: Optional[float] = None,
                      zhongshu_zg: Optional[float] = None) -> Dict[str, Any]:
    """目标位取结构位（禁止 +R 整数），并校验 R 门槛。

    候选结构位：250日高 / 大级别前高 / 中枢上沿 / 20日高（只保留高于入场价）。
    排序规则（2026-12-02 用户拍板）：
      * 在满足 ≥门槛（①/② 1.5R、③ 2.0R）的候选中取**最近**的一个作第一目标，
        避免一口气跳到很远的位；
      * 若全部候选都不足门槛 → 取**最远**的一个作第一目标并判不建仓，
        reason 写「结构目标不足 1.5R」并记录实际倍数；
      * 第二目标 = 比第一目标更高的下一个有效结构位；不到 2.5R 只标记
        ``t2_ok=False``（不做第二批减仓），不阻断建仓。
    """
    entry = float(entry or 0)
    stop = float(stop or 0)
    R = entry - stop
    thr1 = D.r1_min(atr_pct if atr_pct is not None else 0.03)
    out: Dict[str, Any] = {
        "ok": False, "valid": False, "R": round(R, 4), "r1_min": thr1, "r2_min": 2.5,
        "target1": None, "target2": None, "r1": None, "r2": None,
        "r1_nearest": None, "r1_farthest": None,
        "target_source": "", "levels": {}, "candidates": [], "reason": "",
    }
    if entry <= 0 or R <= 0:
        out["reason"] = "入场价/止损价无效，无法计算 R 与结构目标"
        return out
    levels = structure_levels(df, zhongshu_zg)
    out["levels"] = levels
    above = sorted({v for v in levels.values() if v > entry})
    if not above:
        out["reason"] = "入场价上方无结构位（250日高/前高/中枢上沿/20日高），目标不可取"
        return out
    cands = [(round(v, 4), round((v - entry) / R, 3)) for v in above]
    out["candidates"] = cands
    out["r1_nearest"] = cands[0][1]
    out["r1_farthest"] = cands[-1][1]
    meeting = [(lv, r) for lv, r in cands if r >= thr1]
    if meeting:
        t1, r1 = meeting[0]                      # 满足门槛的最近结构位
    else:
        t1, r1 = cands[-1]                       # 全不达标 → 最远位，用于暴露实际倍数
    idx = next(i for i, (lv, _r) in enumerate(cands) if lv == t1)
    t2 = cands[idx + 1][0] if idx + 1 < len(cands) else None
    out.update(target1=t1, target2=t2, r1=r1,
               r2=round((t2 - entry) / R, 3) if t2 is not None else None,
               target_source="结构位:" + "/".join(
                   k for k, v in levels.items() if abs(v - t1) < 1e-9),
               valid=True)
    if not meeting:
        out["reason"] = (f"结构目标不足 1.5R：候选结构位均 < {thr1:.1f}R，"
                         f"最远结构位 {t1:.2f} 实际 {r1:.2f}R"
                         f"（目标位取结构位，禁止 +R 整数）")
        return out
    # 建仓门槛只看第一目标；第二目标不足 2.5R 只影响第二批减仓，不阻断建仓。
    out["t2_ok"] = bool(t2 is not None and out["r2"] >= 2.5)
    out["ok"] = True
    if not out["t2_ok"]:
        out["reason"] = ("第一目标达标；无 ≥2.5R 的更高结构位，"
                         "第二目标留空（不减第二批，余仓按移动止盈）")
    return out


def target_still_valid(close: float, zhongshu_zg: Optional[float]) -> Dict[str, Any]:
    """目标失效判定：跌破中枢上沿 → 目标作废、按止损处理（文档二）。

    持仓侧执行入口见 :func:`strategy.holdings.check_target_invalid`（同一判据），
    本函数供回测/报告等无持仓 item 的场景复用。
    """
    if zhongshu_zg is None or float(zhongshu_zg) <= 0:
        return {"valid": True, "known": False, "detail": "未记录中枢上沿，目标失效判据不可用"}
    ok = float(close) >= float(zhongshu_zg)
    return {"valid": ok, "known": True, "zg": float(zhongshu_zg),
            "detail": (f"收盘{float(close):.2f}{'≥' if ok else '<'}中枢上沿"
                       f"{float(zhongshu_zg):.2f}，目标{'有效' if ok else '作废（按止损处理）'}")}


# ============================================================
# 5. 市场宽度（文档五）
# ============================================================

def breadth_series(dfs: Dict[str, pd.DataFrame]) -> Dict[str, Dict[str, int]]:
    """逐日宽度：MA20 上方个股数 / 有效样本数（PIT：只用当日及以前）。"""
    per_day: Dict[str, Dict[str, int]] = {}
    for _code, df in (dfs or {}).items():
        if df is None or len(df) < 21 or "close" not in df.columns:
            continue
        close = pd.to_numeric(df["close"], errors="coerce")
        ma20 = close.rolling(20).mean()
        above = (close > ma20)
        dates = df["date"].astype(str).str[:10]
        for d, a, m in zip(dates, above.tolist(), ma20.notna().tolist()):
            if not m:
                continue
            rec = per_day.setdefault(d, {"above": 0, "total": 0})
            rec["total"] += 1
            if bool(a):
                rec["above"] += 1
    return per_day


def breadth_gate(above: int, total: int) -> Dict[str, Any]:
    """宽度判据：>60% 强势；30–60% 震荡；<30% 弱势；样本不足 → 未知（保守=震荡）。"""
    e = D.entry
    strong = float(e.get("breadth_strong", 0.60))
    rng_min = float(e.get("breadth_range_min", 0.30))
    need = int(e.get("breadth_min_sample", 30))
    if not total or int(total) < need:
        return {"known": False, "state": "未知(保守=震荡)", "value": None,
                "above": int(above or 0), "total": int(total or 0),
                "allow_breakout": False, "allow_pullback": True,
                "detail": (f"市场宽度样本不足（{int(total or 0)}<{need} 只），"
                           "无法计算 MA20 上方占比：按保守档处理（不得默认强势；"
                           "允许回踩、禁止突破追高），并在报告显式标注")}
    val = float(above) / float(total)
    if val > strong:
        return {"known": True, "state": "强势", "value": round(val, 4),
                "above": int(above), "total": int(total),
                "allow_breakout": True, "allow_pullback": True,
                "detail": f"宽度 {val*100:.1f}% > {strong*100:.0f}%：强势，回踩+突破均可"}
    if val >= rng_min:
        return {"known": True, "state": "震荡", "value": round(val, 4),
                "above": int(above), "total": int(total),
                "allow_breakout": False, "allow_pullback": True,
                "detail": f"宽度 {val*100:.1f}%（{rng_min*100:.0f}%–{strong*100:.0f}%）："
                          "只做回踩，不做突破追高"}
    return {"known": True, "state": "弱势", "value": round(val, 4),
            "above": int(above), "total": int(total),
            "allow_breakout": False, "allow_pullback": False,
            "detail": f"宽度 {val*100:.1f}% < {rng_min*100:.0f}%：回踩单前置不满足，"
                      "不开新仓"}


def breadth_of(dfs: Dict[str, pd.DataFrame], day: str,
               series: Optional[Dict[str, Dict[str, int]]] = None) -> Dict[str, Any]:
    """某日宽度门（series 可复用避免逐日重算）。"""
    s = series if series is not None else breadth_series(dfs)
    rec = (s or {}).get(str(day)[:10]) or {"above": 0, "total": 0}
    out = breadth_gate(rec.get("above", 0), rec.get("total", 0))
    out["day"] = str(day)[:10]
    return out


# ============================================================
# 6. 创业板禁买线 growth_line（文档五）
# ============================================================

def is_growth(code: str) -> bool:
    return str(code).zfill(6)[:3] in ("300", "301", "688", "689")


def growth_gate(code: str, index_close: Optional[float]) -> Dict[str, Any]:
    """创业板标的一律不买，除非创业板指站上生命线 growth_line（2494.22）。

    创业板指缓存缺失 → ``known=False`` 且 **不拦**（不伪造指数），但调用方必须
    计入 ``growth_unknown`` 并在报告显式标注缺什么数据、如何补（补 399006 日线缓存）。
    """
    line = float(D._cfg.get("growth_line") or 0)
    if not is_growth(code):
        return {"ok": True, "known": True, "applicable": False, "line": line,
                "detail": "非创业板/科创板标的，growth_line 不适用"}
    if index_close is None:
        return {"ok": True, "known": False, "applicable": True, "line": line,
                "detail": (f"创业板指（399006）日线缓存缺失：成长股禁买线 {line:.2f} "
                           "无法校验 → 显式标注「未知」，未伪造指数；"
                           "补 399006 日线缓存后自动生效")}
    ok = float(index_close) >= line
    return {"ok": ok, "known": True, "applicable": True, "line": line,
            "index_close": float(index_close),
            "detail": (f"创业板指 {float(index_close):.2f}"
                       f"{'≥' if ok else '<'} 生命线 {line:.2f}："
                       f"{'允许成长股买入' if ok else '成长股零仓位，禁买'}")}
