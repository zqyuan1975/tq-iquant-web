"""缠论候选票池（每日盘后重建）—— 复原原包口径，默认关闭。

## 票池从哪来（原包实测结论）

两份原包（``chan-woolfolk-quantv1.2原包`` / ``chan-woolfolk-quant_v1.2``）里，
缠论候选票池 = **通达信选股器**（``tdx_screener`` 自然语言查询）落盘的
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

## 口径自述（页面/接口只讲缠论自己怎么筛）

筛选口径就是下面这套**自有**规则：总市值分档（主板 200 亿 / 创业板 100 亿 /
科创板 150 亿）、换手率区间、近 20 日真实日均成交额 × 大盘量能系数、妖股/暴雷
判据，**不设次新剔除**。页面与接口只披露这套口径本身，不再并列其他选股模块的
闸门做对照。

## 默认行为

``config.yaml: chan.universe.enabled`` 默认 ``false``：不开启时票池仍逐字等于 vendored
缓存目录里已有的 ``A_*_day.json`` 标的集合（冻结池），本模块除读取配置外不做任何事。
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .adapter import vendor_path
from .chan_codes import cache_key, norm_code

#: 原包 screener 快照在 vendored 缓存里的文件名（``screener_{tag}.json``）
SCREENER_TAG = "default"

#: 个股「更多信息」里的换手率字段（百分数，如 0.59 = 0.59%）
_HSL_KEYS = ("fHSL", "HSL", "TurnoverRate", "HSLRate", "turnover_rate")
#: 总市值字段（``Zsz`` 单位亿元；GP16 单位万元）
_MV_KEYS = ("Zsz", "ZSZ", "TotalMV", "total_mv")
#: 成交额字段（``CJJEPre1`` 单位万元，为上一交易日成交额）
_AMT_KEYS = ("CJJEPre1", "Amount", "amount")
#: ``get_more_info_batch`` 单次批量上限（实测 100 只 0.1s，200 只一批留余量）
_MORE_CHUNK = 200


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


def _max_live_codes() -> int:
    """实盘出池上限（``chan.pool.max_live_codes``，默认 3，0=不限）——仅披露用。"""
    try:
        from core.config import load_config
        pool = ((load_config() or {}).get("chan") or {}).get("pool") or {}
        return max(0, int(pool.get("max_live_codes", 3) or 0))
    except Exception:  # noqa: BLE001
        return 3


def _store_path() -> Path:
    try:
        from core.config import app_root
        base = Path(app_root())
    except Exception:  # noqa: BLE001
        base = Path(".")
    return base / "data" / "chan" / "universe.json"


def _cache_dir() -> Path:
    return Path(vendor_path()) / "state" / "data_cache"


#: 后缀名文件告警只发一次（进程级），避免每轮刷新刷屏
_SUFFIX_WARNED = False


def stem_code(stem: str) -> str:
    """从 ``A_<代码>_day`` 这类文件名 stem 取 6 位代码，容忍历史后缀名。

    历史写入路径曾落 ``A_000002.SZ_day.json``（带市场后缀），而 vendored
    ``load_kline_cache`` 只认 ``A_000002_day.json`` → 出现「池里有、永远读不到」
    （2026-12-01 实测 60 只被静默算成 excluded_no_bar）。这里统一归一化为 6 位并
    **只 warn 一次**，把命名不合规暴露出来而不是静默吞掉。
    """
    global _SUFFIX_WARNED
    parts = stem.split("_")
    raw = parts[1] if len(parts) >= 2 else ""
    if not raw:
        return ""
    if "." in raw:
        if not _SUFFIX_WARNED:
            _SUFFIX_WARNED = True
            logging.getLogger("core.chan.universe").warning(
                "chan 缓存文件名带市场后缀（Loader 只认 A_<6位>_day.json）：示例 %s；"
                "已按 6 位归一，建议改名以免该票读不到日K", stem)
        return norm_code(raw)
    return raw


def cache_codes() -> List[str]:
    """vendored 缓存里已有日线的标的（现状票池 = 这一集合）。

    文件名统一走 :func:`stem_code` 归一（带市场后缀的历史文件也能读出来并告警一次）。
    """
    codes = []
    try:
        for p in _cache_dir().glob("A_*_day.json"):
            code = stem_code(p.stem)
            if code:
                codes.append(code)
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
    return [norm_code(c) for c in (payload.get("codes") or [])]


def merged_codes(base_codes: Optional[List[str]] = None) -> List[str]:
    """缓存标的 ∪ 重建标的，按 ``max_codes`` 截断（0 = 不限）。

    只有 ``enabled=true`` 且 ``source=tq_full_market`` 才会并上重建结果；
    其余情况逐字返回现有缓存标的列表。
    """
    base = [norm_code(c) for c in (base_codes if base_codes is not None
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


def pool_status() -> Dict[str, Any]:
    """票池现状（接口披露：来源、规模与缠论自有筛选阈值）。"""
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
        "max_live_codes": _max_live_codes(),
        "last_build": {k: payload.get(k) for k in (
            "built_at", "day", "requested", "pool_size", "after_liquidity",
            "after_risk", "added", "notes")} if payload else None,
        "chan_thresholds": _thresholds(),
        "note": ("缠论票池按原包自有口径筛选：总市值分档（主板/创业板/科创板各自下限）、"
                 "换手率区间、近 20 日真实日均成交额 × 大盘量能系数、妖股/暴雷判据，"
                 "不设次新剔除。默认关闭重建时票池 = 已缓存 K 线标的，不设市值闸；"
                 "开启后仅全市场重建结果并入。"),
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


def _turnover_of(info: Dict[str, Any], day: str) -> Tuple[Optional[float], str]:
    """换手率（百分数）与来源：``fHSL>0`` 直接用；0/缺 → 金额口径回退；否则不可用。

    ``fHSL`` 是「今日」实时换手率：非交易时段或历史回放时全表为 0（2026-12-02
    08:27 实测 5547/5584），**不能当真实 0 参与筛选**，否则流动性闸等于失效
    （漏斗退化成 4→2）。回退口径仅在快照 ``HqDate`` 就是目标日时成立：
    ``CJJEPre1``（上一交易日成交额，万元）/ ``Ltsz``（流通市值，亿元）。
    """
    hsl = _pick(info, _HSL_KEYS)
    if hsl is not None and hsl > 0:
        return hsl, "fHSL"
    hq = str(info.get("HqDate") or "")
    amt_prev = _pick(info, ("CJJEPre1",))
    ltsz = _pick(info, ("Ltsz",))
    if hq == str(day).replace("-", "") and amt_prev and ltsz and amt_prev > 0:
        return round(amt_prev * 1e4 / (ltsz * 1e8) * 100, 4), "金额口径"
    return None, "不可用"


def _name_map() -> Dict[str, str]:
    path = Path(vendor_path()) / "state" / "name_map.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8")) or {}
        names = payload.get("names") or payload
        return {norm_code(k): str(v) for k, v in names.items() if v}
    except (OSError, ValueError):
        return {}


def _fetch_market(day: str) -> Tuple[List[str], List[Dict[str, Any]], Dict[str, Any]]:
    """TQ 全市场取数 → (代码, screener 行, 缺失统计)。

    行字段与原包 ``screener_{tag}.json`` 对齐：``sec_code`` / ``sec_name`` /
    ``最新总市值``（元）/ ``换手率``（百分数）/ ``成交额``（元）。

    **字段来源（2026-12-01 实测修正）**：``get_market_snapshot_batch`` 的默认
    字段里**没有换手率、没有总市值**（只有 Now/Volume/Amount），旧实现按 HSL/ZSZ
    解析会全表缺失 → 流动性闸把所有票都排除（这正是「这段链路从来没跑通」的原因）。
    实测可用来源是 ``get_more_info_batch``：

    - ``fHSL`` 换手率（百分数，0.59 = 0.59%）
    - ``Zsz`` 总市值（**亿元** → ×1e8 转元）
    - ``CJJEPre1`` 成交额（**万元**，上一交易日 → ×1e4 转元）
    - 总市值缺失时才回退 GP16（万元 → 元）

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

    more: Dict[str, Dict[str, Any]] = {}
    more_error: Optional[str] = None
    for i in range(0, len(symbols), _MORE_CHUNK):
        part = symbols[i:i + _MORE_CHUNK]
        try:
            got = tq.get_more_info_batch(part, []) or {}
        except Exception as exc:  # noqa: BLE001 — 单批失败不静默：计入 missing 与错误
            more_error = f"get_more_info_batch 失败：{exc}"
            continue
        more.update(got)

    names = _name_map()
    rows: List[Dict[str, Any]] = []
    missing = {"turnover_missing": 0, "turnover_fallback": 0,
               "turnover_unavailable": 0, "market_cap_missing": 0, "name_missing": 0}
    hq_dates: Dict[str, int] = {}
    need_gp: List[tuple] = []
    for code, symbol in zip(codes, symbols):
        info = more.get(symbol) or more.get(code) or {}
        row: Dict[str, Any] = {"sec_code": code}
        name = names.get(code) or ""
        if not name:
            missing["name_missing"] += 1
            continue  # 名称未知时 ST/退市闸无法判定 → fail-closed 排除
        row["sec_name"] = name
        hq = str(info.get("HqDate") or "")
        if hq:
            hq_dates[hq] = hq_dates.get(hq, 0) + 1
        hsl, hsl_src = _turnover_of(info, day)
        if hsl_src == "fHSL":
            row["换手率"] = hsl
        elif hsl_src == "金额口径":
            row["换手率"] = hsl
            row["换手率来源"] = "CJJEPre1/Ltsz（fHSL=0 回退，金额口径）"
            missing["turnover_missing"] += 1
            missing["turnover_fallback"] += 1
        else:
            row["换手率不可用"] = True
            missing["turnover_missing"] += 1
            missing["turnover_unavailable"] += 1
        amt = _pick(info, _AMT_KEYS)
        if amt is not None:
            row["成交额"] = amt * 1e4      # CJJEPre1 万元 → 元
        mv_cny = _pick(info, ("Zsz",))
        if mv_cny is not None and mv_cny > 0:
            row["最新总市值"] = mv_cny * 1e8   # 亿元 → 元
        else:
            need_gp.append((code, row))
        rows.append(row)

    if need_gp:
        gp: Dict[str, float] = {}
        try:
            from core.services.selection_gp import parse_gp16
            stamp = datetime.strptime(day, "%Y-%m-%d")
            df = tq.get_gpjy_value_by_date([s for c, s in zip(codes, symbols)
                                            if c in {x[0] for x in need_gp}],
                                           stamp.year, stamp.strftime("%m%d"),
                                           ["GP16"], priority="P2")
            gp = {_norm_code(k): float(v) for k, v in (parse_gp16(df) or {}).items()
                  if _norm_code(k)}
        except Exception:  # noqa: BLE001
            gp = {}
        for code, row in need_gp:
            value = gp.get(code)
            if value and value > 0:
                row["最新总市值"] = value * 1e4   # GP16 万元 → 元
            else:
                missing["market_cap_missing"] += 1
    if more_error:
        missing["more_info_error"] = more_error
    if hq_dates:
        # 快照对应的交易日（用于判断「历史回放拿今日快照」这类口径错配）
        missing["hq_date"] = max(hq_dates.items(), key=lambda kv: kv[1])[0]
    return codes, rows, missing


def market_snapshot(day: str
                    ) -> Tuple[List[str], List[Dict[str, Any]], Dict[str, Any]]:
    """全市场快照（TQ）→ (代码, screener 行, 缺失统计)；测试可整体替换本函数。"""
    return _fetch_market(day)


# ---------------- 全市场日K补齐（分批 + 断点续跑） ----------------

def _progress_path() -> Path:
    try:
        from core.config import app_root
        base = Path(app_root())
    except Exception:  # noqa: BLE001
        base = Path(".")
    return base / "data" / "chan" / "universe_progress.json"


def progress() -> Dict[str, Any]:
    """上一次全市场日K补齐的进度（无则空字典）。"""
    try:
        payload = json.loads(_progress_path().read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_progress(payload: Dict[str, Any]) -> None:
    path = _progress_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # 进度文件写失败不影响补齐本身，只是丢了断点


def cached_last_date(code: str) -> str:
    """该标的日线缓存末行日期（无缓存/坏文件返回空串）。"""
    path = _cache_dir() / f"A_{cache_key(code)}_day.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8")).get("rows") or []
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return str(rows[-1].get("date") or "")[:10] if rows else ""


def fill_daily(codes: List[str], day: Optional[str] = None, batch_size: int = 60,
               resume: bool = True,
               refresher: Optional[Callable[[List[str]], Dict[str, Any]]] = None
               ) -> Dict[str, Any]:
    """按 60 只/批补日K，支持中断续跑（进度落 ``data/chan/universe_progress.json``）。

    - 已有当日（或更晚）日线的标的直接跳过，不占用 TQ 通道；
    - 每批结束立即落盘进度（``day`` 相同才续跑；跨日自动从头开始）；
    - 逐批记录耗时/成功数，失败票逐只给原因（不静默）；
    - 整批取不到数（通道闸/超时/断连）→ 记 ``stopped_reason`` 并停止，不反复
      撞同一通道；下一轮从断点继续。

    返回 ``ok`` 表示「链路跑完/按时停止」，单票失败只看 ``failed``。
    """
    day = str(day or datetime.now().strftime("%Y-%m-%d"))[:10]
    norm: List[str] = []
    for c in codes or []:
        c6 = _norm_code(c)
        if c6 and c6 not in norm:
            norm.append(c6)
    started = time.perf_counter()
    started_iso = datetime.now().isoformat(timespec="seconds")

    prev = progress() if resume else {}
    same_day = str(prev.get("day") or "") == day
    norm_set = set(norm)
    # 只认「本次请求里的票」：进度文件可能混着别的批次（票池变了/上一轮另一批），
    # 直接并进来会让 done 数大于 requested、并把旧失败票一路带到今天。
    done_prev = ({str(c) for c in (prev.get("done") or [])} & norm_set
                 if same_day else set())
    failed: Dict[str, str] = {}
    if same_day:
        failed = {str(k): str(v) for k, v in (prev.get("failed") or {}).items()
                  if str(k) in norm_set and str(k) not in done_prev}

    fresh: List[str] = []
    todo: List[str] = []
    for c in norm:
        if c in done_prev:
            continue
        if cached_last_date(c) >= day:
            fresh.append(c)
            continue
        todo.append(c)

    if refresher is None:
        from . import chan_data_service as data_svc

        def refresher(batch: List[str]) -> Dict[str, Any]:  # type: ignore[misc]
            return data_svc.refresh(batch, full=True, minute=False)

    size = max(1, int(batch_size or 60))
    done = set(done_prev) | set(fresh)
    batches: List[Dict[str, Any]] = []
    stopped: Optional[str] = None
    for index, offset in enumerate(range(0, len(todo), size)):
        chunk = todo[offset:offset + size]
        t0 = time.perf_counter()
        results: List[Dict[str, Any]] = []
        err: Optional[str] = None
        try:
            out = refresher(chunk) or {}
            results = out.get("results") or []
            if not out.get("ok"):
                err = str(out.get("message") or out.get("reason_code") or "刷新未完成")
        except Exception as exc:  # noqa: BLE001
            err = f"取数异常：{exc}"
        ok_codes: List[str] = []
        seen = set()
        for row in results:
            c = _norm_code(row.get("code"))
            if not c:
                continue
            seen.add(c)
            if row.get("ok"):
                ok_codes.append(c)
                failed.pop(c, None)
            else:
                failed[c] = str(row.get("msg") or err or "未知原因")[:200]
        for c in chunk:
            if c not in seen:
                failed[c] = (err or "TQ 未返回")[:200]
        done.update(ok_codes)
        batches.append({"index": index, "size": len(chunk), "ok": len(ok_codes),
                        "elapsed_s": round(time.perf_counter() - t0, 3),
                        "error": err})
        _write_progress({
            "day": day, "total": len(norm), "done": sorted(done),
            "failed": failed, "batches": len(batches),
            "started_at": (prev.get("started_at") if same_day else started_iso),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "elapsed_s": round(time.perf_counter() - started, 3),
        })
        if err and not ok_codes:
            # 整批零成功 → 通道级问题（闸拒绝/超时/断连），停止而不是空转
            stopped = err
            break

    failed_list = [{"code": c, "reason": r} for c, r in sorted(failed.items())]
    return {
        "ok": stopped is None,
        "day": day,
        "requested": len(norm),
        "already_fresh": len(fresh),
        "fetched": len(todo),
        "done": len(done),
        "failed_count": len(failed_list),
        "failed": failed_list[:200],
        "batches": batches,
        "batch_size": size,
        "resume": bool(same_day and done_prev),
        "resumed_done": len(done_prev) if same_day else 0,
        "stopped_reason": stopped,
        "elapsed_s": round(time.perf_counter() - started, 3),
        "progress_file": str(_progress_path()),
    }


def clear_progress() -> None:
    """清空日K断点（测试/强制全量重拉用）。"""
    try:
        _progress_path().unlink()
    except OSError:
        pass


# ---------------- 入池标的同时段 30 分钟K补齐 ----------------

#: 30 分钟未就绪原因（backfill / fill_minute 按此分档返回，页面不得笼统说「失败」）
MIN30_REASONS: Dict[str, str] = {
    "no_day_bar": "无当日根",
    "day_bars_lt_8": "当日少于 8 根",
    "placeholder": "占位行（当日 8 根 OHLCV 全同）",
    "day_close_mismatch": "与日线收盘不符",
    "bars_lt_30": "历史根数不足 30",
    "tq_not_ready": "TQ 未就绪",
}


def _minute_progress_path(progress: str = "minute") -> Path:
    """30 分钟断点文件：主链（``minute``）与池内兜底（``pool``）分开，互不覆盖。"""
    try:
        from core.config import app_root
        base = Path(app_root())
    except Exception:  # noqa: BLE001
        base = Path(".")
    name = ("minute30_pool_progress.json" if str(progress) == "pool"
            else "minute30_progress.json")
    return base / "data" / "chan" / name


def _minute_rows(code: str) -> List[dict]:
    """读 min30 缓存行（容忍历史带市场后缀的文件名）。"""
    c6 = norm_code(code)
    path = _cache_dir() / f"A_{cache_key(code)}_min30.json"
    if not path.exists():
        # 历史后缀名文件（A_000002.SZ_min30.json）不该让该票被当成「无 30 分钟数据」
        legacy = sorted(_cache_dir().glob(f"A_{c6}.*_min30.json"))
        if legacy:
            path = legacy[0]
            stem_code(legacy[0].stem)  # 触发一次命名告警
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("rows") or []
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _day_bar_close(code: str, day: str) -> Tuple[Optional[float], bool]:
    """同日日线收盘价与「是否已落定」（未落定的盘中快照不参与收盘一致性比对）。"""
    c6 = norm_code(code)
    path = _cache_dir() / f"A_{cache_key(code)}_day.json"
    if not path.exists():
        legacy = sorted(_cache_dir().glob(f"A_{c6}.*_day.json"))
        if legacy:
            path = legacy[0]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, False
    rows = [r for r in (payload.get("rows") or [])
            if str(r.get("date") or "")[:10] == day]
    if not rows:
        return None, False
    try:
        close = float(rows[-1].get("close"))
    except (TypeError, ValueError):
        return None, False
    try:
        from .chan_data_service import _row_settled
        return close, bool(_row_settled(payload, day))
    except Exception:  # noqa: BLE001 — 落定判据取不到时按 saved_at 同口径推断
        saved = str(payload.get("saved_at") or "")
        flag = payload.get("settled")
        if isinstance(flag, bool):
            return close, flag
        return close, saved[:10] != day or saved[11:16] >= "15:00"


def _expect_full_day(day: str) -> bool:
    """该交易日是否应已有完整 8 根 30 分钟K。

    今天且未到 15:00 时只会有 7 根（14:30 判定正是此刻），不能按 8 根要求，
    否则 14:30 全池都会被误标 stale。
    """
    try:
        from core.engine.live.timing import now_shanghai
        now = now_shanghai()
    except Exception:  # noqa: BLE001
        now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    return day < today or now.strftime("%H:%M") >= "15:00"


def minute_state(code: str, day: Optional[str] = None) -> Dict[str, Any]:
    """单票 30 分钟缓存现状：根数 / 当日根数 / 14:30 根 / 占位与收盘一致性。

    ``ready`` 判据（与 vendored ``min30_entry_check`` 同口径 + 防呆）：

    - ≥30 根（MACD 预热与底分型最小窗口）；
    - 当日有根（末根覆盖到 ``day``）；交易日已收盘时当日应为完整 8 根；
    - 当日 8 根不是「(open,high,low,close,volume) 五元组全同」的占位行
      （真一字板 8 根 OHLC 相同但 volume 各不相同 → 不误杀）；
    - 当日末根 close 与同日**已落定**日线 close 偏离 ≤ 0.005。

    缺根/占位**不是**「无信号」——调用方必须据此标 stale/缺失，
    并且 ``reason`` 给出可分类的原因（见 :data:`MIN30_REASONS`）。
    """
    c6 = norm_code(code)
    d = str(day or datetime.now().strftime("%Y-%m-%d"))[:10]
    rows = _minute_rows(c6)
    day_rows = [r for r in rows if str(r.get("date") or "")[:10] == d]
    last = str(rows[-1].get("date") or "")[:10] if rows else ""
    has_1430 = any(str(r.get("date") or "")[:10] == d
                   and str(r.get("second") or "").zfill(6) == "143000"
                   for r in rows[-16:])

    try:
        from .chan_data_service import MIN30_PLACEHOLDER_TOL as _tol
        from .chan_data_service import is_placeholder_group
        tol = float(_tol)
        placeholder = bool(is_placeholder_group(day_rows))
    except Exception:  # noqa: BLE001 — 判据模块不可用时宁可漏判，不误杀
        tol, placeholder = 0.005, False

    last_close: Optional[float] = None
    if day_rows:
        try:
            last_close = float(day_rows[-1].get("close"))
        except (TypeError, ValueError):
            last_close = None
    day_close, day_settled = _day_bar_close(c6, d)
    close_diff: Optional[float] = None
    if last_close is not None and day_close is not None and day_settled:
        close_diff = round(abs(last_close - day_close), 6)
    mismatch = bool(close_diff is not None and close_diff > tol)

    bars = len(rows)
    if not day_rows:
        reason = "no_day_bar"
    elif bars < 30:
        reason = "bars_lt_30"
    elif placeholder:
        reason = "placeholder"
    elif len(day_rows) < 8 and _expect_full_day(d):
        reason = "day_bars_lt_8"
    elif mismatch:
        reason = "day_close_mismatch"
    else:
        reason = ""
    return {"code": c6, "bars": bars,
            "first": str(rows[0].get("date") or "")[:10] if rows else None,
            "last": last or None, "has_1430": has_1430,
            "day_bars": len(day_rows),
            "placeholder": placeholder,
            "day_close": day_close if day_settled else None,
            "close_diff": close_diff,
            "reason": reason,
            "reason_text": MIN30_REASONS.get(reason, ""),
            "ready": not reason}


def fill_minute(codes: List[str], day: Optional[str] = None, count: int = 120,
                batch_size: int = 60, resume: bool = True,
                refresher: Optional[Callable[[List[str]], Dict[str, Any]]] = None,
                progress: str = "minute"
                ) -> Dict[str, Any]:
    """为入池标的补 30 分钟K（默认 120 根 = 15 个交易日），分批 + 断点续跑。

    为什么 120 根：判定只需「判定日 + 当日重试窗口」的 14:30 收线根（同一天，
    最小 30 根≈4 个交易日，MACD 12/26/9 预热与量能影子前 5 根均量都在此之内），
    120 根留足预热并覆盖停牌复牌；这是 ``refresh`` 既有口径，不新增阈值。

    ``progress``：断点文件分档（``minute`` 主链 / ``pool`` 池内兜底 / 其余按主链），
    两处共用同一文件会互相覆盖断点，2026-12-02 起拆开。

    逐票在补完后复核（:func:`minute_state`）：无当日根 / 少于 8 根 / 占位行 /
    与日线收盘不符 / 根数不足 30 → 记 ``failed`` 并带 ``reason_key``，供页面与
    14:30 判定标 stale；**不把缺根当「无信号」静默吞掉**。

    整批取数失败（通道闸/超时/30 分钟整批失败）时降级为**逐票重取**（参照
    ``core/tq/data.py::_fetch_per_stock``），单点异常不再拖累整批。
    """
    day = str(day or datetime.now().strftime("%Y-%m-%d"))[:10]
    norm: List[str] = []
    for c in codes or []:
        c6 = _norm_code(c)
        if c6 and c6 not in norm:
            norm.append(c6)
    started = time.perf_counter()
    started_iso = datetime.now().isoformat(timespec="seconds")
    progress_path = _minute_progress_path(progress)
    prev: Dict[str, Any] = {}
    if resume:
        try:
            prev = json.loads(progress_path.read_text(encoding="utf-8"))
            if not isinstance(prev, dict):
                prev = {}
        except (OSError, ValueError):
            prev = {}
    same_day = str(prev.get("day") or "") == day
    done_prev = set(str(c) for c in (prev.get("done") or [])) if same_day else set()
    done_prev &= set(norm)
    # 进度文件说完成但缓存被删/回滚 → 必须重补，不能信进度文件
    done_prev = {c for c in done_prev if cached_last_date(c) >= day}

    fresh: List[str] = []
    todo: List[str] = []
    for c in norm:
        # 以缓存实际状态为准（不信进度文件）：已就绪的不重复取数，其余全部重试
        if minute_state(c, day).get("ready"):
            fresh.append(c)
            continue
        todo.append(c)

    if refresher is None:
        from . import chan_data_service as data_svc

        def refresher(batch: List[str]) -> Dict[str, Any]:  # type: ignore[misc]
            return data_svc.refresh(batch, count=max(30, int(count)), minute=True)

    size = max(1, int(batch_size or 60))
    done = set(done_prev) | set(fresh)
    failed: Dict[str, Dict[str, Any]] = {}
    batches: List[Dict[str, Any]] = []
    stopped: Optional[str] = None
    src_total: Dict[str, int] = {}
    offgrid_total = 0
    placeholder_total = 0
    min30_batch_failed = 0
    for index, offset in enumerate(range(0, len(todo), size)):
        chunk = todo[offset:offset + size]
        t0 = time.perf_counter()
        err: Optional[str] = None
        per_err: Dict[str, str] = {}
        degraded = 0
        out: Dict[str, Any] = {}
        try:
            out = refresher(chunk) or {}
            if not out.get("ok"):
                err = str(out.get("message") or out.get("reason_code")
                          or out.get("min30_error") or "刷新未完成")
            elif out.get("min30_ok") is False:
                # 日线成功、30 分钟整批失败：同样是本阶段的失败，必须降级逐票
                err = str(out.get("min30_error") or "30分钟K整批取数失败")
        except Exception as exc:  # noqa: BLE001
            err = f"取数异常：{exc}"
        if out.get("min30_ok") is False:
            min30_batch_failed += 1
        for k, v in (out.get("min30_src") or {}).items():
            src_total[str(k)] = src_total.get(str(k), 0) + int(v)
        offgrid_total += int(out.get("min30_offgrid_dropped") or 0)
        placeholder_total += int(out.get("min30_placeholder_dropped") or 0)
        if err:
            # 整批失败 → 逐票重取（单点异常/单票限流不拖累整批）
            degraded = len(chunk)
            for c in chunk:
                try:
                    one = refresher([c]) or {}
                except Exception as exc:  # noqa: BLE001
                    one = {"ok": False, "message": f"取数异常：{exc}"}
                if not one.get("ok") or one.get("min30_ok") is False:
                    per_err[c] = str(one.get("message") or one.get("min30_error")
                                     or one.get("reason_code") or err)
        ok_codes = []
        for c in chunk:
            st = minute_state(c, day)
            if st.get("ready"):
                ok_codes.append(c)
                failed.pop(c, None)
                continue
            reason_key = st.get("reason") or ""
            reason_text = _minute_reason_text(st, day) if reason_key else ""
            if c in per_err:
                reason_key, reason_text = "tq_not_ready", f"TQ 未就绪：{per_err[c]}"
            elif err and not reason_key:
                reason_key = "tq_not_ready"
            if not reason_text:
                reason_text = (f"TQ 未就绪：{err}"
                               if reason_key == "tq_not_ready" and err
                               else _minute_reason_text(st, day))
            failed[c] = {
                "code": c, "reason_key": reason_key or "no_day_bar",
                "reason": reason_text, "bars": st.get("bars"),
                "day_bars": st.get("day_bars"), "last": st.get("last"),
                "placeholder": bool(st.get("placeholder")),
                "close_diff": st.get("close_diff"),
            }
        done.update(ok_codes)
        batches.append({"index": index, "size": len(chunk), "ok": len(ok_codes),
                        "degraded": degraded,
                        "elapsed_s": round(time.perf_counter() - t0, 3), "error": err})
        try:
            progress_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = progress_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({
                "day": day, "total": len(norm), "done": sorted(done),
                "failed": failed, "batches": len(batches), "count": int(count),
                "started_at": (prev.get("started_at") if same_day else started_iso),
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, progress_path)
        except OSError:
            pass
        if err and not ok_codes:
            stopped = err
            break

    failed_list = [failed[c] for c in sorted(failed)]
    return {
        "ok": stopped is None,
        "day": day,
        "count": int(count),
        "requested": len(norm),
        "already_ready": len(fresh),
        "fetched": len(todo),
        "done": len(done),
        "failed_count": len(failed_list),
        "failed": failed_list[:200],
        "stale": [x["code"] for x in failed_list],
        "by_reason": _group_min30_failed(failed_list),
        "min30_src": src_total,
        "min30_batch_failed": min30_batch_failed,
        "min30_offgrid_dropped": offgrid_total,
        "min30_placeholder_dropped": placeholder_total,
        "batches": batches,
        "batch_size": size,
        "resume": bool(same_day and done_prev),
        "stopped_reason": stopped,
        "elapsed_s": round(time.perf_counter() - started, 3),
        "progress_file": str(progress_path),
    }


def _minute_reason_text(st: Dict[str, Any], day: str) -> str:
    """未就绪原因的完整文案（含根数/末根/偏离值，便于逐只排查）。"""
    key = str(st.get("reason") or "")
    last = st.get("last")
    if key == "no_day_bar":
        return (f"无当日根（最后根 {last or '无'}，{st.get('bars') or 0} 根）")
    if key == "day_bars_lt_8":
        return f"当日仅 {st.get('day_bars')} 根（<8）"
    if key == "placeholder":
        return f"占位行：当日 {st.get('day_bars')} 根 OHLCV 全同"
    if key == "day_close_mismatch":
        return (f"与日线收盘不符：30分钟末根 {st.get('last')} 收盘 vs 日线"
                f"（偏离 {st.get('close_diff')} > 0.005）")
    if key == "bars_lt_30":
        return f"历史根数 {st.get('bars') or 0} < 30（MACD 预热不足）"
    return f"未就绪（{MIN30_REASONS.get(key, key or '未知')}）"


def minute30_coverage(codes: List[str], day: Optional[str] = None,
                      failure_keys: Optional[Dict[str, str]] = None
                      ) -> Dict[str, Any]:
    """池口径 30 分钟覆盖（页面只渲染这一条，不再分「达标票 / 缓存池」两条）。

    ``failure_keys``：本轮取数失败的原因（code → reason_key，如 ``tq_not_ready``），
    优先于缓存结构判定——取数都没成功，不能算成「无当日根」。

    返回 ``{pool_total, ready, not_ready, by_reason: {reason: {count, codes}},
    by_reason_labels, text}``；``text`` 是整句文案，前端直接显示、不再拼算。
    """
    d = str(day or datetime.now().strftime("%Y-%m-%d"))[:10]
    fk = failure_keys or {}
    norm: List[str] = []
    for c in codes or []:
        c6 = _norm_code(c)
        if c6 and c6 not in norm:
            norm.append(c6)
    buckets: Dict[str, List[str]] = {}
    ready = 0
    for c in norm:
        st = minute_state(c, d)
        if st.get("ready"):
            ready += 1
            continue
        key = fk.get(c) or st.get("reason") or "no_day_bar"
        buckets.setdefault(str(key), []).append(c)
    by_reason = {k: {"count": len(v), "codes": sorted(v)}
                 for k, v in sorted(buckets.items())}
    not_ready = sum(item["count"] for item in by_reason.values())
    text = (f"当日 30 分钟覆盖：池 {len(norm)} 只全部就绪" if not_ready == 0 else
            f"当日 30 分钟覆盖：池 {len(norm)} 只中未就绪 {not_ready} 只")
    return {"pool_total": len(norm), "ready": ready, "not_ready": not_ready,
            "by_reason": by_reason,
            "by_reason_labels": {k: MIN30_REASONS.get(k, k) for k in by_reason},
            "text": text}


def _group_min30_failed(items: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """按原因分档聚合成「原因 → 代码列表」（完整名单，不截断）。"""
    out: Dict[str, List[str]] = {}
    for item in items:
        out.setdefault(str(item.get("reason_key") or "unknown"), []).append(
            str(item.get("code")))
    return {k: sorted(v) for k, v in sorted(out.items())}


def clear_minute_progress(progress: str = "") -> None:
    """清空 30 分钟断点（``progress`` 为空时主链与池内兜底一起清）。"""
    tags = ("minute", "pool") if not progress else (str(progress),)
    for tag in tags:
        try:
            _minute_progress_path(tag).unlink()
        except OSError:
            pass


def _latest_trading_day() -> str:
    """默认补数日 = 应已落定完整日线的最近交易日（与市场门控同口径）。"""
    try:
        from .chan_data_service import expected_latest_trading_day
        return expected_latest_trading_day().isoformat()
    except Exception:  # noqa: BLE001
        return datetime.now().strftime("%Y-%m-%d")


def backfill_minutes(day: Optional[str] = None, codes: Optional[List[str]] = None,
                     retries: int = 1, batch_size: int = 60,
                     refresher: Optional[Callable[[List[str]], Dict[str, Any]]] = None
                     ) -> Dict[str, Any]:
    """只补 30 分钟缓存（**不动日线**）：就绪复核 + 可配置重试 + 按原因分档返回。

    与 ``fill_minute`` 的区别：这是显式补数入口（幂等），只扫「未就绪」的票，
    多轮重试后把仍失败的票**按原因分档**返回完整名单：

    - ``no_day_bar`` 无当日根 / ``day_bars_lt_8`` 少于 8 根 /
      ``placeholder`` 占位行 / ``day_close_mismatch`` 与日线不符 /
      ``bars_lt_30`` 历史根数不足 / ``tq_not_ready`` TQ 未就绪。

    ``codes`` 为空时取票池（``chan_review_service.get_codes()``，与页面口径一致）。
    """
    day = str(day or _latest_trading_day())[:10]
    if codes:
        norm: List[str] = []
        for c in codes:
            c6 = _norm_code(c)
            if c6 and c6 not in norm:
                norm.append(c6)
    else:
        try:
            from .chan_review_service import get_codes as _pool_codes
            norm = [_norm_code(c) for c in (_pool_codes() or [])]
            norm = [c for c in dict.fromkeys(norm) if c]
        except Exception:  # noqa: BLE001 — 票池不可读时退回缓存标的
            norm = [_norm_code(c) for c in cache_codes()]
            norm = [c for c in dict.fromkeys(norm) if c]

    started = time.perf_counter()
    before = {c: minute_state(c, day) for c in norm}
    already_ready = sum(1 for st in before.values() if st.get("ready"))
    # 扩面（2026-12-04）：补 30 分钟之前先把本批标的的当日 1m 拉进平台分钟库。
    # 分钟库此前只覆盖实盘会话订阅的票（当日 496 只 vs 候选池 435 只，交集仅
    # 127 只），交集外的票在「TQ 30m 盘中只到上一交易日」时无路可合成当日根。
    # 下载器自带交易时段门控：非盘中返回空轮，不会偷跑联网。
    pulled: Dict[str, Any] = {"ok": False, "reason": "skipped", "requested": 0}
    if norm:
        try:
            from .chan_data_service import pull_minutes as _pull_minutes
            pulled = _pull_minutes(norm, day)
        except Exception as exc:  # noqa: BLE001 — 扩面失败不打断补数主链
            pulled = {"ok": False, "reason": f"扩面异常: {exc}",
                      "requested": len(norm)}
    attempts: List[Dict[str, Any]] = []
    failure_keys: Dict[str, str] = {}
    rounds = max(0, int(retries)) + 1
    for index in range(rounds):
        pending = [c for c in norm if not minute_state(c, day).get("ready")]
        if not pending:
            break
        res = fill_minute(pending, day, batch_size=batch_size,
                          refresher=refresher) or {}
        for item in res.get("failed") or []:
            failure_keys[str(item.get("code"))] = str(item.get("reason_key") or "")
        attempts.append({
            "attempt": index + 1,
            "batch_size": int(res.get("batch_size") or batch_size),
            "pending": len(pending),
            "ok": bool(res.get("ok")),
            "done": int(res.get("done") or 0),
            "failed_count": int(res.get("failed_count") or 0),
            "by_reason_count": {k: len(v) for k, v in
                                (res.get("by_reason") or {}).items()},
            "elapsed_s": float(res.get("elapsed_s") or 0.0),
            "stopped_reason": res.get("stopped_reason"),
        })
        if not res.get("ok"):
            break       # 通道级失败：不再空转，把断点与原因留给下一次

    failed: List[Dict[str, Any]] = []
    for c in norm:
        st = minute_state(c, day)
        if st.get("ready"):
            continue
        key = failure_keys.get(c) or st.get("reason") or "no_day_bar"
        text = ("TQ 未就绪" if key == "tq_not_ready"
                else _minute_reason_text(dict(st, reason=key), day))
        failed.append({
            "code": c, "reason_key": key, "reason": text,
            "bars": st.get("bars"), "day_bars": st.get("day_bars"),
            "last": st.get("last"), "placeholder": bool(st.get("placeholder")),
            "close_diff": st.get("close_diff"),
        })
    by_reason = _group_min30_failed(failed)
    return {
        "ok": not failed,
        "day": day,
        "requested": len(norm),
        "already_ready": already_ready,
        "done": len(norm) - len(failed),
        "failed_count": len(failed),
        "failed": failed,
        "by_reason": by_reason,
        "by_reason_count": {k: len(v) for k, v in by_reason.items()},
        "by_reason_text": {k: MIN30_REASONS.get(k, k) for k in by_reason},
        "attempts": attempts,
        "retries": max(0, int(retries)),
        "minute_pull": pulled,
        "elapsed_s": round(time.perf_counter() - started, 3),
    }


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
    timings: Dict[str, float] = {}
    stages: List[Dict[str, Any]] = []
    t0 = time.perf_counter()
    try:
        codes, rows, missing = fetch(day)
    except Exception as exc:  # noqa: BLE001 — 取数失败如实返回，不写半成品
        return {"ok": False, "reason_code": "fetch_error", "day": day,
                "message": f"全市场取数失败：{exc}"}
    timings["market_snapshot"] = round(time.perf_counter() - t0, 3)
    stages.append({"stage": "market_snapshot", "in": None, "out": len(codes),
                   "elapsed_s": timings["market_snapshot"], "missing": missing})
    if not rows:
        return {"ok": False, "reason_code": "empty_market", "day": day,
                "message": "全市场快照为空（TQ 不可用或当日无数据）", "missing": missing}

    runner = screen_runner
    if runner is None:
        from .chan_engine_runner import run_universe_screen as runner  # noqa: F811
    t0 = time.perf_counter()
    try:
        screened = runner(rows, f"chan.universe 盘后重建 {day}")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason_code": "screen_error", "day": day,
                "message": f"vendored 筛选失败：{exc}", "missing": missing}
    timings["screen"] = round(time.perf_counter() - t0, 3)
    stages.append({"stage": "liquidity+risk", "in": int(screened.get("pool_size") or len(rows)),
                   "out": int(screened.get("after_risk") or 0),
                   "dropped": max(0, int(screened.get("pool_size") or len(rows))
                                  - int(screened.get("after_risk") or 0)),
                   "after_liquidity": screened.get("after_liquidity"),
                   "elapsed_s": timings["screen"]})

    passed = [norm_code(c) for c in (screened.get("codes") or [])]
    cached = set(cache_codes())
    added = [c for c in passed if c not in cached]

    refresh_out: Optional[Dict[str, Any]] = None
    kline_failed: List[Dict[str, str]] = []
    if added and fetch_kline():
        t0 = time.perf_counter()
        refresher = kline_refresher
        if refresher is not None:
            try:
                out = refresher(added) or {}
                refresh_out = {"ok": out.get("ok"),
                               "message": out.get("message"),
                               "requested": len(added),
                               "updated": len(out.get("results") or [])}
            except Exception as exc:  # noqa: BLE001
                refresh_out = {"ok": False, "message": f"补K线失败：{exc}",
                               "requested": len(added)}
        else:
            # 默认走「60 只/批 + 断点续跑」，中断不丢进度、不阻塞盘后流程
            filled = fill_daily(added, day)
            refresh_out = {k: filled.get(k) for k in (
                "ok", "requested", "already_fresh", "fetched", "done",
                "failed_count", "failed", "batch_size", "resume",
                "stopped_reason", "elapsed_s")}
            kline_failed = list(filled.get("failed") or [])
        timings["kline"] = round(time.perf_counter() - t0, 3)
        stages.append({"stage": "kline", "in": len(added),
                       "out": int((refresh_out or {}).get("done") or 0),
                       "failed": len(kline_failed),
                       "elapsed_s": timings["kline"]})

    notes: List[str] = []
    if missing.get("turnover_missing"):
        notes.append("换手率缺失 %d 只（原口径无法验证换手率 → 按排除处理）"
                     % missing["turnover_missing"])
    if missing.get("market_cap_missing"):
        notes.append("总市值缺失 %d 只（GP16/快照均无值 → 无法过市值闸）"
                     % missing["market_cap_missing"])
    if missing.get("name_missing"):
        notes.append("名称缺失 %d 只（无法判定 ST/退市 → 按排除处理）"
                     % missing["name_missing"])
    if refresh_out and not refresh_out.get("ok"):
        notes.append("新增标的补日K失败：%s（分批+断点续跑，下一轮从断点继续）"
                     % (refresh_out.get("stopped_reason")
                        or refresh_out.get("message") or "未跑完"))
    if kline_failed:
        notes.append("补日K失败 %d 只（如 %s）：本次未进入缠论判定视野"
                     % (len(kline_failed),
                        "、".join(f"{x['code']}({x['reason'][:40]})" for x in kline_failed[:3])))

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
        "kline_failed": kline_failed[:200],
        "liquidity_tracks": screened.get("liquidity_tracks") or {},
        "market_liquidity": screened.get("market_liquidity") or {},
        "thresholds": _thresholds(),
        "stages": stages,
        "timings": timings,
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
           "pool_status", "rebuild", "market_snapshot",
           "fill_daily", "cached_last_date", "progress", "clear_progress",
           "fill_minute", "minute_state", "clear_minute_progress",
           "backfill_minutes", "minute30_coverage", "MIN30_REASONS", "SCREENER_TAG"]
