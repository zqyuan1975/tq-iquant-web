"""缠论候选票池（每日盘后重建）—— 复原原包口径，默认关闭。

## 票池从哪来（原包实测结论）

两份原包（``chan-woolfolk-quantv1.2原包`` / ``chan-woolfolk-quant_v1.2``）里，
缠论候选票池 = **通达信条件选股**（``tdx_screener`` 自然语言查询）落盘的
``state/data_cache/screener_{tag}.json``，再经 ``strategy/screening.py`` 的
``liquidity_filter`` + ``risk_filter`` 得到的 ``filtered_codes``：

- 市值口径：**总市值**（不是流通市值），主板 200 亿 / 创业板 100 亿 / 科创板 150 亿；
- 换手率 2%–15%（后版补「低换手蓝筹轨」0.5%–2%，需 500 亿市值 + 3 亿绝对额）；
- 近 20 日真实日均成交额 30 亿 × 大盘量能系数 k（clamp 12–50 亿）；
- 剔 ST / 退市预警；**原包没有次新剔除规则**；
- 妖股 / 暴雷判据是仓库版增量，同样只出口在 vendored ``config.yaml`` 的 screening 段。

原包只有「每日复盘第 2 步：人工在会话里调 ``tdx_screener`` 建候选池」这一成文流程，
**没有自动重建实现**（``tools/refresh_screener.py`` 是一次性硬编码快照）。所以本模块
用平台 TQ 全市场快照替代 MCP 调用，筛选口径原样复用 vendored ``screening``（配置唯一
出口，阈值默认值即原包值），不在这里重新实现任何阈值。

## 与「条件选股」的口径差异（页面/接口必须明示）

平台条件选股（``core/selection``）的硬闸门是 **流通市值 20 亿** + 次新 365 天 + ST/退市，
与本票池完全独立：15 亿流通市值的票被条件选股挡住、却可能进缠论票池并建单，这是设计
如此，不是数据错误。

## 默认行为

``config.yaml: chan.universe.enabled`` 默认 ``false``：不开启时票池仍逐字等于 vendored
缓存目录里已有的 ``A_*_day.json`` 标的集合（冻结池），本模块除读取配置外不做任何事。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .adapter import vendor_path

#: 原包 screener 快照在 vendored 缓存里的文件名（``screener_{tag}.json``）
SCREENER_TAG = "default"

#: 快照里换手率的候选字段名（通达信同源字段，按顺序取第一个存在的）
_HSL_KEYS = ("HSL", "TurnoverRate", "HSLRate", "turnover_rate")
#: 总市值候选字段名（元）
_MV_KEYS = ("ZSZ", "TotalMV", "total_mv")
#: 成交额候选字段名（元）
_AMT_KEYS = ("Amount", "amount")


def _cfg() -> Dict[str, Any]:
    """读 ``config.yaml: chan.universe``（缺失返回空字典 → 全部走默认值）。"""
    try:
        from core.config import load_config
        raw = ((load_config() or {}).get("chan") or {}).get("universe") or {}
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001 — 配置读不到按「关闭」处理
        return {}


def enabled() -> bool:
    return bool(_cfg().get("enabled", False))


def source() -> str:
    """票池来源：``cache_files``（默认，冻结缓存）| ``tq_full_market``（盘后重建）。"""
    return str(_cfg().get("source") or "cache_files")


def max_codes() -> int:
    """票池上限（0 = 不限）。"""
    try:
        return max(0, int(_cfg().get("max_codes") or 0))
    except (TypeError, ValueError):
        return 0


def fetch_kline() -> bool:
    """重建后是否为新增标的补 K 线（补了才真正进入缠论判定视野）。"""
    return bool(_cfg().get("fetch_kline", True))


def _store_path() -> Path:
    try:
        from core.config import app_root
        base = Path(app_root())
    except Exception:  # noqa: BLE001
        base = Path(".")
    return base / "data" / "chan" / "universe.json"


def _cache_dir() -> Path:
    return Path(vendor_path()) / "state" / "data_cache"


def cache_codes() -> List[str]:
    """vendored 缓存里已有日线的标的（现状票池 = 这一集合）。"""
    codes = []
    try:
        for p in _cache_dir().glob("A_*_day.json"):
            parts = p.stem.split("_")
            if len(parts) >= 2:
                codes.append(parts[1])
    except OSError:
        return []
    return sorted(set(codes))


def last_build() -> Optional[Dict[str, Any]]:
    """上一次重建结果（无重建/文件损坏返回 None，不抛异常）。"""
    try:
        return json.loads(_store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def active_codes() -> List[str]:
    """重建票池里选出的标的；未开启重建时为空（保持冻结池行为）。"""
    if not enabled() or source() != "tq_full_market":
        return []
    payload = last_build() or {}
    return [str(c).zfill(6) for c in (payload.get("codes") or [])]


def merged_codes(base_codes: Optional[List[str]] = None) -> List[str]:
    """缓存标的 ∪ 重建标的，按 ``max_codes`` 截断（0 = 不限）。

    只有 ``enabled=true`` 且 ``source=tq_full_market`` 才会并上重建结果；
    其余情况逐字返回现有缓存标的列表。
    """
    base = [str(c).zfill(6) for c in (base_codes if base_codes is not None
                                      else cache_codes())]
    extra = active_codes()
    if not extra:
        return base
    seen, out = set(), []
    for c in base + extra:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    cap = max_codes()
    return out[:cap] if cap else out


def _thresholds() -> Dict[str, Any]:
    """当前生效的筛选阈值（读 vendored config.yaml screening 段，只做披露用）。"""
    path = Path(vendor_path()) / "config.yaml"
    try:
        import yaml
        sc = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("screening") or {}
    except Exception:  # noqa: BLE001
        return {}
    liq = sc.get("liquidity") or {}
    rf = sc.get("risk_filter") or {}
    out = {
        "市值口径": "总市值",
        "市值下限_主板亿": round(float(liq.get("市值下限_主板", 200e8)) / 1e8, 1),
        "市值下限_创业板亿": round(float(liq.get("市值下限_创业板", 100e8)) / 1e8, 1),
        "市值下限_科创板亿": round(float(liq.get("市值下限_科创板", 150e8)) / 1e8, 1),
        "换手率区间": [float(liq.get("换手率下限", 0.02)), float(liq.get("换手率上限", 0.15))],
        "日均成交额亿": round(float(liq.get("日均成交额", 30e8)) / 1e8, 1),
        "剔除ST": bool(rf.get("排除ST", True)),
        "剔除退市": bool(rf.get("排除退市预警", True)),
        "剔除次新": False,
        "低换手蓝筹轨": bool((liq.get("低换手蓝筹轨") or {}).get("enabled", False)),
        "动态量能": bool((liq.get("动态量能") or {}).get("enabled", False)),
        "妖股判据": bool(rf.get("排除妖股", True)),
        "暴雷判据": bool(rf.get("排除近3月暴雷", True)),
    }
    return out


def _selection_thresholds() -> Dict[str, Any]:
    """条件选股（另一套闸门）的对照阈值，仅用于页面/接口披露差异。"""
    try:
        from core.selection import engine as _engine
        min_float_mv = float(getattr(_engine, "MIN_FLOAT_MV", 20.0))
    except Exception:  # noqa: BLE001
        min_float_mv = 20.0
    return {"市值口径": "流通市值", "流通市值下限亿": min_float_mv,
            "剔除ST": True, "剔除退市": True, "剔除次新": True, "次新天数": 365}


def pool_status() -> Dict[str, Any]:
    """票池现状（接口披露：来源、规模、阈值、与条件选股的口径差异）。"""
    cache = cache_codes()
    selected = active_codes()
    merged = merged_codes(cache)
    payload = last_build() or {}
    return {
        "enabled": enabled(),
        "source": source(),
        "max_codes": max_codes(),
        "fetch_kline": fetch_kline(),
        "cache_codes": len(cache),
        "selected_codes": len(selected),
        "effective_codes": len(merged),
        "last_build": {k: payload.get(k) for k in (
            "built_at", "day", "requested", "pool_size", "after_liquidity",
            "after_risk", "added", "notes")} if payload else None,
        "chan_thresholds": _thresholds(),
        "selection_thresholds": _selection_thresholds(),
        "note": ("缠论票池 ≠ 条件选股池：缠论按原包条件选股口径（总市值分档、换手率、"
                 "近20日均额、妖股/暴雷），不设次新剔除；平台条件选股按流通市值 20 亿 + "
                 "次新 365 天。两边独立，同一只票一边过一边不过属正常。"),
    }


# ---------------- 全市场取数（默认实现，测试可注入） ----------------

def _norm_code(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    code = "".join(ch for ch in text if ch.isdigit())
    return code[:6] if len(code) >= 6 else ""


def _pick(row: Dict[str, Any], keys: Tuple[str, ...]) -> Optional[float]:
    for k in keys:
        if k in row and row[k] not in (None, "", "-"):
            try:
                return float(row[k])
            except (TypeError, ValueError):
                continue
    return None


def _name_map() -> Dict[str, str]:
    path = Path(vendor_path()) / "state" / "name_map.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) or {}
        names = payload.get("names") or payload
        return {str(k).zfill(6): str(v) for k, v in names.items() if v}
    except (OSError, ValueError):
        return {}


def _fetch_market(day: str) -> Tuple[List[str], List[Dict[str, Any]], Dict[str, Any]]:
    """TQ 全市场快照 → (代码, screener 行, 缺失统计)。

    行字段与原包 ``screener_{tag}.json`` 对齐：``sec_code`` / ``sec_name`` /
    ``now_price`` / ``最新总市值``（元）/ ``换手率``（百分数）/ ``成交额``（元）。
    换手率缺失**不伪造**：留空并计入 ``turnover_missing``，由筛选侧按原口径排除。
    """
    from core.tq.data import TQData

    tq = TQData()
    raw_codes = tq.get_all_stocks(market="5") or []
    symbols = []          # TQ 调用用原始符号（600519.SH），行内用 6 位代码
    codes = []
    for c in raw_codes:
        code = _norm_code(c)
        if code and code not in codes:
            codes.append(code)
            symbols.append(str(c).strip().upper())
    if not codes:
        return [], [], {"universe_missing": 1}

    snaps: Dict[str, Dict[str, Any]] = {}
    try:
        # field_list 留空 = 取 SDK 默认全字段；换手率/市值按字段名候选解析
        snaps = tq.get_market_snapshot_batch(symbols, []) or {}
    except Exception:  # noqa: BLE001 — 快照失败不静默：走 GP16 + 日K 降级
        snaps = {}

    gp: Dict[str, float] = {}
    try:
        from core.services.selection_gp import parse_gp16
        stamp = datetime.strptime(day, "%Y-%m-%d")
        df = tq.get_gpjy_value_by_date(symbols, stamp.year, stamp.strftime("%m%d"),
                                       ["GP16"], priority="P2")
        gp = {_norm_code(k): float(v) for k, v in (parse_gp16(df) or {}).items()
              if _norm_code(k)}
    except Exception:  # noqa: BLE001
        gp = {}

    names = _name_map()
    rows: List[Dict[str, Any]] = []
    missing = {"turnover_missing": 0, "market_cap_missing": 0, "name_missing": 0}
    for code, symbol in zip(codes, symbols):
        snap = (snaps.get(symbol) or snaps.get(code)
                or snaps.get(f"{code}.SH") or snaps.get(f"{code}.SZ")
                or snaps.get(f"{code}.BJ") or {})
        row: Dict[str, Any] = {"sec_code": code}
        name = names.get(code) or str(snap.get("Name") or snap.get("name") or "")
        if not name:
            missing["name_missing"] += 1
            continue  # 名称未知时 ST/退市闸无法判定 → fail-closed 排除
        row["sec_name"] = name
        price = _pick(snap, ("Now", "now_price", "Close"))
        if price is not None:
            row["now_price"] = price
        mv = _pick(snap, _MV_KEYS)
        if mv is None and gp.get(code):
            mv = gp[code] * 1e4  # GP16 单位万元 → 元
        if mv is None or mv <= 0:
            missing["market_cap_missing"] += 1
        else:
            row["最新总市值"] = mv
        hsl = _pick(snap, _HSL_KEYS)
        if hsl is None:
            missing["turnover_missing"] += 1
        else:
            row["换手率"] = hsl
        amt = _pick(snap, _AMT_KEYS)
        if amt is not None:
            row["成交额"] = amt
        rows.append(row)
    return codes, rows, missing


# ---------------- 重建 ----------------

def rebuild(day: Optional[str] = None,
            market_fetcher: Optional[Callable[[str], Tuple[List[str], List[Dict[str, Any]],
                                                           Dict[str, Any]]]] = None,
            screen_runner: Optional[Callable[[List[Dict[str, Any]], str], Dict[str, Any]]] = None,
            kline_refresher: Optional[Callable[[List[str]], Dict[str, Any]]] = None
            ) -> Dict[str, Any]:
    """按原包口径重建候选票池（默认关闭；关闭时直接返回 disabled，不做任何取数）。

    流程：TQ 全市场快照 → 写 vendored ``screener_default.json`` →
    vendored ``liquidity_filter`` + ``risk_filter`` → 达标票补日K →
    落 ``data/chan/universe.json``（来源/规模/阈值/缺失统计全部如实披露）。
    """
    if not enabled():
        return {"ok": False, "reason_code": "disabled",
                "message": "chan.universe.enabled=false：票池保持冻结缓存，未执行重建"}
    day = day or datetime.now().strftime("%Y-%m-%d")
    fetch = market_fetcher or _fetch_market
    try:
        codes, rows, missing = fetch(day)
    except Exception as exc:  # noqa: BLE001 — 取数失败如实返回，不写半成品
        return {"ok": False, "reason_code": "fetch_error", "day": day,
                "message": f"全市场取数失败：{exc}"}
    if not rows:
        return {"ok": False, "reason_code": "empty_market", "day": day,
                "message": "全市场快照为空（TQ 不可用或当日无数据）", "missing": missing}

    runner = screen_runner
    if runner is None:
        from .chan_engine_runner import run_universe_screen as runner  # noqa: F811
    try:
        screened = runner(rows, f"chan.universe 盘后重建 {day}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason_code": "screen_error", "day": day,
                "message": f"vendored 筛选失败：{exc}", "missing": missing}

    passed = [str(c).zfill(6) for c in (screened.get("codes") or [])]
    cached = set(cache_codes())
    added = [c for c in passed if c not in cached]

    refresh_out: Optional[Dict[str, Any]] = None
    if added and fetch_kline():
        refresher = kline_refresher
        if refresher is None:
            from .chan_data_service import refresh as refresher  # noqa: F811
        try:
            out = refresher(added) or {}
            refresh_out = {"ok": out.get("ok"),
                           "message": out.get("message"),
                           "requested": len(added),
                           "updated": len(out.get("results") or [])}
        except Exception as exc:  # noqa: BLE001
            refresh_out = {"ok": False, "message": f"补K线失败：{exc}",
                           "requested": len(added)}

    notes: List[str] = []
    if missing.get("turnover_missing"):
        notes.append("换手率缺失 %d 只（原口径无法验证换手率 → 按排除处理）"
                     % missing["turnover_missing"])
    if missing.get("market_cap_missing"):
        notes.append("总市值缺失 %d 只（GP16/快照均无值 → 无法过市值闸）"
                     % missing["market_cap_missing"])
    if missing.get("name_missing"):
        notes.append("名称缺失 %d 只（无法判定 ST/退市 → fail-closed 排除）"
                     % missing["name_missing"])
    if refresh_out and not refresh_out.get("ok"):
        notes.append("新增标的补日K失败：%s（下一轮重建再补）" % refresh_out.get("message"))

    payload = {
        "built_at": datetime.now().isoformat(timespec="seconds"),
        "day": day,
        "enabled": True,
        "source": source(),
        "requested": len(codes),
        "pool_size": screened.get("pool_size"),
        "after_liquidity": screened.get("after_liquidity"),
        "after_risk": screened.get("after_risk"),
        "codes": passed,
        "added": added,
        "missing": missing,
        "kline_refresh": refresh_out,
        "liquidity_tracks": screened.get("liquidity_tracks") or {},
        "market_liquidity": screened.get("market_liquidity") or {},
        "thresholds": _thresholds(),
        "notes": notes,
    }
    path = _store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return {"ok": False, "reason_code": "store_error", "day": day,
                "message": f"票池结果落盘失败：{exc}", **{k: payload[k] for k in
                                                       ("requested", "codes", "added")}}
    return {"ok": True, **payload}


__all__ = ["enabled", "source", "max_codes", "fetch_kline",
           "cache_codes", "active_codes", "merged_codes", "last_build",
           "pool_status", "rebuild", "SCREENER_TAG"]
