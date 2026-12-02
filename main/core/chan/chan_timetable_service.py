"""缠论说明书 1.02 时间表落地（2026-11-30）——盘前体检 / 每小时量能K线 / 盘后复盘。

对应说明书「明日操盘流程」四段：
  09:15-09:30  查大盘系统性风险、核心池隔夜消息、确认结构
  09:30-14:30  不操作、不盯盘，每小时查看一次量能/K线，等待 30 分钟入场信号
  14:30-14:50  唯一操作窗口（建单/执行时段闸由 chan_scheduler + 纪律闸负责）
  15:00-15:30  盘后复盘：记录操作、更新三步法选股、复盘持仓结构

本模块只做「时间门控 + 只读汇总 + 复盘归档」：
  - 不生成、不批准、不执行任何委托；14:30 建单仍在 chan_scheduler（默认关）。
  - 盘前/每小时量能只读本地缓存与分钟库，不主动抢 TQ 通道；盘后复盘才按配置
    增量刷新日线（平台 TDX 唯一通道，被闸拒绝则跳过并留原因）。
  - 结果落 ``data/chan/timetable/*.json``；进程重启后可回读当日结果。
  - 失败/跳过一律显式记录（errors/skipped），不静默、不伪造数据。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.config import load_config
from .chan_codes import norm_code

logger = logging.getLogger("core.chan.chan_timetable")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "premarket_at": "09:15",
    "premarket_end": "09:30",
    "hourly_watch": ["10:30", "11:30", "13:30", "14:30"],
    "hourly_grace_minutes": 10,
    "postmarket_at": "15:15",
    "postmarket_retry_at": "15:28",
    "postmarket_end": "15:30",
    "postmarket_refresh": True,
    "postmarket_rebuild": True,
}

state: Dict[str, Any] = {
    "day": None,
    "premarket": None,
    "hourly": [],              # [{boundary, at, rows, summary}]
    "postmarket": None,
    "postmarket_attempts": [],  # ["15:15", ...]
    "postmarket_running": False,
    "core_codes": [],
    "missed": [],
    "errors": [],
    "last_loop": None,
}

_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()


# ---------------------------------------------------------------- 配置 / 工具

def _chan_cfg() -> dict:
    try:
        return (load_config() or {}).get("chan") or {}
    except Exception:  # noqa: BLE001
        return {}


def _hm(raw: Any) -> Optional[int]:
    """'HH:MM' → 分钟数；兼容 YAML 把未加引号的 09:15 解析成 555。"""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if 0 <= raw < 24 * 60 else None
    text = str(raw or "").strip()
    hh, sep, mm = text.partition(":")
    if not sep:
        return None
    try:
        h, m = int(hh), int(mm or 0)
    except ValueError:
        return None
    if not (0 <= h < 24 and 0 <= m < 60):
        return None
    return h * 60 + m


def _slot_text(minutes: Optional[int]) -> str:
    if minutes is None:
        return ""
    h, m = divmod(int(minutes), 60)
    return f"{h:02d}:{m:02d}"


def settings() -> Dict[str, Any]:
    raw = _chan_cfg().get("timetable") or {}
    out = dict(DEFAULT_SETTINGS)
    out["enabled"] = bool(raw.get("enabled", DEFAULT_SETTINGS["enabled"]))
    for key in ("premarket_at", "premarket_end", "postmarket_at",
                "postmarket_retry_at", "postmarket_end"):
        value = _hm(raw.get(key, DEFAULT_SETTINGS[key]))
        if value is not None:
            out[key] = _slot_text(value)
    hourly = raw.get("hourly_watch")
    if isinstance(hourly, (list, tuple)) and hourly:
        parsed = [_hm(x) for x in hourly]
        parsed = sorted({x for x in parsed if x is not None})
        if parsed:
            out["hourly_watch"] = [_slot_text(x) for x in parsed]
    try:
        out["hourly_grace_minutes"] = max(
            1, int(raw.get("hourly_grace_minutes", DEFAULT_SETTINGS["hourly_grace_minutes"])))
    except (TypeError, ValueError):
        out["hourly_grace_minutes"] = DEFAULT_SETTINGS["hourly_grace_minutes"]
    for key in ("postmarket_refresh", "postmarket_rebuild"):
        out[key] = bool(raw.get(key, DEFAULT_SETTINGS[key]))
    return out


def _now() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


def _is_trading_day(day: date) -> bool:
    if day.weekday() >= 5:
        return False
    try:
        from core.engine.live.calendar import BUILTIN_CLOSURES
        return day not in BUILTIN_CLOSURES.get(day.year, frozenset())
    except Exception:  # noqa: BLE001
        return True


def _cache_dir() -> Path:
    from .adapter import vendor_path
    return Path(vendor_path()) / "state" / "data_cache"


def _out_dir() -> Path:
    try:
        from core.config import app_root
        return Path(app_root()) / "data" / "chan" / "timetable"
    except Exception:  # noqa: BLE001
        return Path("data") / "chan" / "timetable"


def _write_json(name: str, payload: Dict[str, Any]) -> None:
    try:
        path = _out_dir() / name
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("缠论时间表结果落盘失败 %s: %s", name, exc)


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, TypeError):
        return {}


def _append_run(name: str, payload: Dict[str, Any]) -> None:
    """给当日结果追加一条运行记录（2026-12-02）。

    此前 ``premarket_<day>.json`` / ``postmarket_<day>.json`` 每次覆盖，复盘
    只能看到最后一次，无法回答「跑了几次」。这里保留最近 20 次的
    ``at/ok/skipped/errors`` 摘要，旧字段逐字不变。
    """
    prev = _read_json(_out_dir() / name)
    runs = list(prev.get("runs") or [])
    runs.append({
        "at": payload.get("at"),
        "ok": payload.get("ok"),
        "data_ready": payload.get("data_ready"),
        "data_settled": payload.get("data_settled"),
        "skipped": payload.get("skipped"),
        "errors": list(payload.get("errors") or [])[:10],
    })
    payload["runs"] = runs[-20:]
    payload["n_runs"] = len(runs)
    payload["first_run_at"] = runs[0].get("at") if runs else None


def _load_rows(code: str, period: str = "day", market: str = "A") -> List[dict]:
    path = _cache_dir() / f"{market}_{norm_code(code)}_{period}.json"
    if not path.is_file():
        return []
    return _read_json(path).get("rows") or []


def _reset_day(day: str) -> None:
    if state.get("day") == day:
        return
    state.update({
        "day": day, "premarket": None, "hourly": [], "postmarket": None,
        "postmarket_attempts": [], "postmarket_running": False,
        "core_codes": [], "missed": [], "errors": [], "chain_task": None,
    })


def _hydrate(day: str) -> None:
    """进程重启后回读当日已落盘结果（只补空槽，不覆盖内存新结果）。"""
    _reset_day(day)
    base = _out_dir()
    if not state.get("premarket"):
        payload = _read_json(base / f"premarket_{day}.json")
        if payload:
            state["premarket"] = payload
            state["core_codes"] = [c.get("code") for c in payload.get("core_pool") or []
                                   if c.get("code")]
    if not state.get("hourly"):
        payload = _read_json(base / f"hourly_{day}.json")
        if payload.get("records"):
            state["hourly"] = payload["records"]
    if not state.get("postmarket"):
        payload = _read_json(base / f"postmarket_{day}.json")
        if payload:
            state["postmarket"] = payload


# ---------------------------------------------------------------- 盘前体检

def market_risk(asof: Optional[str] = None) -> Dict[str, Any]:
    """大盘系统性风险（只读上证日线缓存，PIT 截断到 asof）。"""
    from .adapter import D

    rows = _load_rows("000001", "day", market="INDEX")
    if len(rows) < 2:
        rows = _load_rows("000001", "day", market="A")
    if asof:
        rows = [r for r in rows if str(r.get("date", ""))[:10] <= str(asof)[:10]]
    if len(rows) < 2:
        return {"ok": False, "error": "上证日线缓存不足 2 根，请先同步最新K线"}
    closes = [float(r.get("close") or 0) for r in rows if float(r.get("close") or 0) > 0]
    if len(closes) < 2:
        return {"ok": False, "error": "上证日线收盘价无效"}
    close, prev = closes[-1], closes[-2]
    ma20 = round(sum(closes[-20:]) / len(closes[-20:]), 3) if len(closes) >= 20 else None
    chg = close / prev - 1
    frozen = getattr(D, "_cfg", {}) if D is not None else {}
    breakdown = float(frozen.get("breakdown_line") or 0)
    alert = float(frozen.get("alert_line") or 0)
    cap_state, cap = (D.position_cap_by_price(close, ma20, None, chg)
                      if D is not None else ("未提供", 0.0))
    flags: List[str] = []
    severe: List[str] = []
    if chg <= -0.03:
        flags.append("大盘单日跌幅≥3%：按 strict 纪律即刻降仓/全清")
        severe.append("单日跌幅≥3%")
    if breakdown and close < breakdown:
        flags.append(f"上证 {close:.2f} 跌破生命线 {breakdown:.2f}（破位：总仓上限 10%）")
        severe.append("跌破生命线")
    elif alert and close < alert:
        flags.append(f"上证 {close:.2f} 在警戒线 {alert:.2f} 下方（禁止满仓）")
    if ma20 is not None and close < ma20:
        flags.append(f"收盘 {close:.2f} 低于 20 日线 {ma20:.2f}")
    return {
        "ok": True, "asof": str(rows[-1].get("date", ""))[:10],
        "close": round(close, 3), "prev_close": round(prev, 3),
        "change_pct": round(chg * 100, 3), "ma20": ma20,
        "breakdown_line": breakdown or None, "alert_line": alert or None,
        "state": cap_state, "position_cap": round(float(cap), 4),
        "risk_flags": flags, "severe_flags": severe,
        "systemic_risk": bool(severe),
    }


def load_events(codes: List[str], asof: str) -> Dict[str, Any]:
    """核心池隔夜消息：vendored ``state/event_flags.json``，PIT 截断到 asof。"""
    from .adapter import vendor_path

    path = Path(vendor_path()) / "state" / "event_flags.json"
    data = _read_json(path)
    wanted = {norm_code(c) for c in codes}
    if not wanted:
        return {"ok": True, "source": str(path), "asof": str(asof)[:10],
                "count": 0, "events": [],
                "note": "核心池为空：无需筛查隔夜消息"}
    events: List[Dict[str, Any]] = []
    for code, items in data.items():
        if not (isinstance(code, str) and len(code) == 6 and code.isdigit()):
            continue
        if wanted and code not in wanted:
            continue
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            announce = str(item.get("announce_date") or "")[:10]
            if announce and announce > str(asof)[:10]:
                continue
            events.append({"code": code, **{k: item.get(k) for k in
                                            ("type", "announce_date", "source", "detail")}})
    return {
        "ok": True, "source": str(path), "asof": str(asof)[:10],
        "count": len(events), "events": events,
        "note": None if events else (
            "event_flags.json 无核心池事件记录：可能是确实无隔夜事件，"
            "也可能是事件表尚未导入（不伪造消息）"),
    }


def _signals(day: str) -> Dict[str, Any]:
    from .chan_review_service import get_signals
    return get_signals(day)


def split_core(rows: List[dict]) -> Tuple[List[dict], List[dict]]:
    """三步法闸同标准拆分：核心池（买入+威科夫≥2+均线≥5）/ 备选（买入未过闸）。"""
    core, backup = [], []
    for row in rows or []:
        if str(row.get("buy_action") or "") != "买入":
            continue
        try:
            wy = int(row.get("wyckoff_score") or 0)
            ma = int(row.get("ma_score") or 0)
        except (TypeError, ValueError):
            continue
        item = {
            "code": norm_code(row.get("code") or ""),
            "name": row.get("name"), "buy_signal": row.get("buy_signal"),
            "close": row.get("close"), "entry_price": row.get("entry_price"),
            "stop_loss": row.get("stop_loss"),
            "wyckoff_score": wy, "ma_score": ma,
        }
        (core if (wy >= 2 and ma >= 5) else backup).append(item)
    return core, backup


def premarket(now: Optional[datetime] = None, day: Optional[str] = None) -> Dict[str, Any]:
    """09:15-09:30 盘前体检：大盘系统性风险 + 核心池隔夜消息 + 结构确认。

    结构确认用「上一交易日复盘结论（三步法核心池）+ 最后一根已收盘 30 分钟根」，
    不采信盘前未定型数据；数据缺失显式标注，不出假结论。
    """
    now = now or _now()
    day = str(day or now.date().isoformat())[:10]
    _reset_day(day)
    errors: List[str] = []
    result: Dict[str, Any] = {
        "date": day, "at": now.isoformat(timespec="seconds"),
        "window": "09:15-09:30", "errors": errors,
    }

    try:
        result["market"] = market_risk(day)
    except Exception as exc:  # noqa: BLE001
        result["market"] = {"ok": False, "error": f"大盘风险计算失败：{exc}"}
        errors.append(result["market"]["error"])

    try:
        from .chan_review_service import coverage
        sig = _signals(day)
        rows = sig.get("rows") or []
        core, backup = split_core(rows)
        # 人工利空阻断（2026-12-01）：出池即剔除，名单内标的不进核心/备选池
        try:
            from .chan_blacklist_service import active_map
            blocked = active_map(day)
        except Exception:  # noqa: BLE001
            blocked = {}
        if blocked:
            def _keep(c):
                return norm_code(c.get("code") or "") not in blocked
            dropped = [norm_code(c.get("code") or "")
                       for c in (core + backup) if not _keep(c)]
            core = [c for c in core if _keep(c)]
            backup = [c for c in backup if _keep(c)]
            result["blacklist_excluded"] = sorted(set(dropped))
        result["signals"] = {"ok": True, "n_rows": len(rows),
                             "coverage": sig.get("coverage") or coverage(),
                             "asof": max((str(r.get("date")) for r in rows
                                          if r.get("date")), default=None)}
        result["core_pool"] = core
        # 命名去撞车（2026-12-01）：这里不是 _v1.2 的「补充自选池」，而是「买点成立但
        # 未过三步法闸」的**观察名单**（截断 10 只），不参与建单。对外以
        # overflow_watchlist 为准，backup_pool 仅作旧字段别名保留。
        result["overflow_watchlist"] = backup[:10]
        result["backup_pool"] = result["overflow_watchlist"]   # 兼容别名（勿新增引用）
        result["pool_meta"] = {
            "core_pool": {"label": "实盘出池", "rule": "威科夫≥2 且 均线≥5（逐票过闸，无上限）",
                          "trades": True},
            "overflow_watchlist": {
                "label": "未过闸观察名单（非 _v1.2 补充自选池）",
                "rule": "买点成立但未同时满足威科夫≥2 与 均线≥5；展示截断 10 只",
                "trades": False},
            "backup_pool": {"deprecated": True,
                            "replaced_by": "overflow_watchlist"},
        }
        state["core_codes"] = [c["code"] for c in core]
    except Exception as exc:  # noqa: BLE001
        result["signals"] = {"ok": False, "error": f"三步法信号计算失败：{exc}"}
        result["core_pool"], result["backup_pool"] = [], []
        errors.append(result["signals"]["error"])

    codes = [c["code"] for c in result.get("core_pool") or []]
    try:
        result["events"] = load_events(codes, day)
    except Exception as exc:  # noqa: BLE001
        result["events"] = {"ok": False, "error": f"隔夜消息读取失败：{exc}"}
        errors.append(result["events"]["error"])

    if codes:
        try:
            from .chan_engine_runner import run_intraday
            # 盘前只看「最后一根已收盘 30 分钟根」，与 14:30 建单口径无关：
            # 显式传 last_bar 并在结果里标注，避免出现第四套隐式口径。
            intra = run_intraday(codes=codes, include_forming=False,
                                 confirm_mode="last_bar")
            result["structure"] = {
                "ok": True, "confirm_mode": "last_bar",
                "confirm_mode_note": ("盘前结构确认只判最后一根已收盘 30 分钟根，"
                                      "不适用 14:30 建单的 any_bar 口径"),
                "rows": intra.get("rows") or []}
        except Exception as exc:  # noqa: BLE001
            result["structure"] = {"ok": False, "confirm_mode": "last_bar",
                                   "error": f"30 分钟结构确认失败：{exc}"}
            errors.append(result["structure"]["error"])
    else:
        result["structure"] = {
            "ok": True, "rows": [],
            "note": result.get("signals", {}).get("ok") and "核心池为空：无标的需确认结构"
            or "信号不可用，结构未确认",
        }

    result["ok"] = bool(result.get("market", {}).get("ok")
                        and result.get("signals", {}).get("ok"))
    state["premarket"] = result
    _append_run(f"premarket_{day}.json", result)
    _write_json(f"premarket_{day}.json", result)
    return result


# ---------------------------------------------------------------- 每小时量能/K线

def _today_min30(code: str, day: str) -> Tuple[List[dict], str]:
    """当日已收盘 30 分钟根：优先缓存，缺失则只读 MinuteStore 聚合（不写缓存）。"""
    rows = [r for r in _load_rows(code, "min30") if str(r.get("date"))[:10] == day]
    if rows:
        return rows, "cache"
    try:
        from core.config import load_config as _lc
        from core.services.minute_download import MinuteStore
        from .chan_data_service import _bucket_for_label

        sec = ((_lc() or {}).get("live") or {}).get("minute_download") or {}
        store = MinuteStore(sec.get("store_path") or None)
        bars = store.bars_between(norm_code(code), "1m", f"{day} 09:30", f"{day} 15:00")
    except Exception:  # noqa: BLE001
        return [], "none"
    agg: Dict[str, dict] = {}
    for b in bars:
        key = _bucket_for_label(str(b.get("bar_time") or ""))
        if not key:
            continue
        row = agg.setdefault(key, {
            "date": day, "second": key,
            "open": float(b.get("open") or 0), "high": float(b.get("high") or 0),
            "low": float(b.get("low") or 0), "close": float(b.get("close") or 0),
            "volume": 0.0,
        })
        row["high"] = max(row["high"], float(b.get("high") or 0))
        row["low"] = min(row["low"], float(b.get("low") or 0))
        row["close"] = float(b.get("close") or 0)
        row["volume"] += float(b.get("volume") or 0)
    return [agg[k] for k in sorted(agg)], ("minutes" if agg else "none")


def hourly(now: Optional[datetime] = None, boundary: Optional[str] = None) -> Dict[str, Any]:
    """09:30-14:30 每小时量能/K线查看：核心池逐票最后一根已收盘 30 分钟根。"""
    now = now or _now()
    day = now.date().isoformat()
    _reset_day(day)
    boundary = boundary or now.strftime("%H:%M")
    codes = list(state.get("core_codes") or [])
    if not codes:
        _hydrate(day)
        codes = list(state.get("core_codes") or [])
    if not codes:
        try:
            core, _backup = split_core((_signals(day) or {}).get("rows") or [])
            codes = [c["code"] for c in core]
            state["core_codes"] = codes
        except Exception as exc:  # noqa: BLE001
            state["errors"].append({"hourly": boundary, "error": str(exc)})
            codes = []

    rows: List[Dict[str, Any]] = []
    for code in codes:
        bars, src = _today_min30(code, day)
        if not bars:
            rows.append({"code": code, "status": "no_today_bar",
                         "detail": "当日 30 分钟根未落（缓存与分钟库均无），不判定"})
            continue
        last = bars[-1]
        prev_close = float(bars[-2].get("close") or 0) if len(bars) >= 2 else None
        close = float(last.get("close") or 0)
        recent = [float(b.get("volume") or 0) for b in bars[-6:-1]]
        base = (sum(recent) / len(recent)) if recent else 0.0
        vol = float(last.get("volume") or 0)
        ratio = round(vol / base, 3) if base > 0 else None
        direction = ("阳" if close > float(last.get("open") or 0) else
                     "阴" if close < float(last.get("open") or 0) else "平")
        rows.append({
            "code": code, "status": "ok", "bar": str(last.get("second") or "").zfill(6),
            "bar_date": str(last.get("date")), "close": round(close, 3),
            "prev_bar_close": round(prev_close, 3) if prev_close else None,
            "pct": round((close / prev_close - 1) * 100, 3) if prev_close else None,
            "volume": round(vol, 2), "vol_ratio": ratio,
            "volume_state": ("放量" if ratio and ratio >= 1.2 else
                             "缩量" if ratio and ratio <= 0.8 else
                             "正常" if ratio else "无基准"),
            "bar_direction": direction, "data_src": src,
        })
    summary = {
        "n_core": len(codes), "n_checked": sum(1 for r in rows if r["status"] == "ok"),
        "n_missing": sum(1 for r in rows if r["status"] != "ok"),
        "volume_up": sum(1 for r in rows if r.get("volume_state") == "放量"),
        "volume_down": sum(1 for r in rows if r.get("volume_state") == "缩量"),
        "note": "量能比 = 最后一根已收盘 30 分钟量 ÷ 前 5 根均量（未做时段标准化）",
    }
    out = {"date": day, "boundary": boundary, "at": now.isoformat(timespec="seconds"),
           "rows": rows, "summary": summary}
    if not codes:
        out["note"] = "核心池为空（三步法闸未通过任何标的），本次量能查看无需逐票判定"
    state["hourly"].append(out)
    _write_json(f"hourly_{day}.json", {"date": day, "records": state["hourly"]})
    return out


# ---------------------------------------------------------------- 盘后复盘

def _operations(db, day: str) -> Dict[str, Any]:
    from core.models import ChanOrderSheet

    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.trade_date == date.fromisoformat(day))
            .order_by(ChanOrderSheet.id).all())
    items = [{
        "id": r.id, "code": r.code, "name": r.name, "signal_name": r.signal_name,
        "signal_type": r.signal_type, "status": r.status,
        "filled_qty": int(r.filled_qty or 0),
        "filled_price": float(r.filled_price) if r.filled_price is not None else None,
        "note": r.note,
    } for r in rows]
    by_status: Dict[str, int] = {}
    for item in items:
        by_status[item["status"]] = by_status.get(item["status"], 0) + 1
    return {"count": len(items), "by_status": by_status, "items": items}


def _start_chain(day: str, now: datetime) -> Dict[str, Any]:
    """盘后启动候选链路（``chan.caliber_mode``）。

    - ``legacy``（默认）：只记 skipped，候选走缓存票池（现状逐字不变）；
    - ``market_first``：后台线程跑「全市场筛选 → 补日K → 补30分钟K → 三步法」，
      **不阻塞**复盘主流程（分批+断点续跑，进度落 ``data/chan/*_progress.json``，
      结果落 ``data/chan/market_first_<day>.json``；页面读同一份，不重复取数）。
    """
    from . import chan_caliber_service as caliber

    m = caliber.mode()
    if m != "market_first":
        return {"mode": m, "ok": True, "skipped": True,
                "reason": "chan.caliber_mode=legacy：候选走缓存票池 → 三步法（现状）"}
    prev = state.get("chain_task") or {}
    if prev.get("day") == day and prev.get("running"):
        return {"mode": m, "ok": True, "running": True,
                "started_at": prev.get("started_at"),
                "note": "同一交易日的全市场链路已在后台执行，本次不重复启动"}
    started_at = now.isoformat(timespec="seconds")
    state["chain_task"] = {"day": day, "running": True, "started_at": started_at}

    def _run() -> None:
        try:
            out = caliber.market_first(day)
            state["chain_task"] = {
                "day": day, "running": False, "started_at": started_at,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "ok": out.get("ok"), "error": out.get("error"),
                "candidates": len(out.get("candidates") or []),
                "pool": {k: out.get(k) for k in ("pool_size", "after_liquidity",
                                                 "after_risk", "available_codes")},
                "minute30_failed": int((out.get("minute30") or {}).get("failed_count") or 0),
            }
        except Exception as exc:  # noqa: BLE001
            state["chain_task"] = {
                "day": day, "running": False, "started_at": started_at,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "ok": False, "error": f"全市场链路异常：{exc}",
            }
            logger.warning("chan market_first 链路异常：%s", exc)

    threading.Thread(target=_run, name="chan-market-first", daemon=True).start()
    return {"mode": m, "ok": True, "task": "background", "started_at": started_at,
            "note": ("全市场链路已在后台启动（分批+断点续跑，不阻塞复盘）："
                     "全市场快照 → liquidity+risk → 补日K → 补30分钟K → 三步法；"
                     "结果落 data/chan/market_first_<day>.json")}


def postmarket(now: Optional[datetime] = None, day: Optional[str] = None,
               rebuild: Optional[bool] = None) -> Dict[str, Any]:
    """15:00-15:30 盘后复盘：记录操作 + 更新三步法选股 + 持仓结构复盘。

    先确保当日日线落定（可选刷新），未落定则标记 data_not_ready 并留给重试槽；
    复盘报告由 vendored ``main.py reconcile`` 子进程生成（与技能 CLI 同路径）。
    """
    from core.db import SessionLocal
    from . import chan_data_service as data_svc
    from . import chan_review_service as review

    now = now or _now()
    day = str(day or now.date().isoformat())[:10]
    cfg = settings()
    if rebuild is None:
        rebuild = cfg["postmarket_rebuild"]
    _reset_day(day)
    errors: List[str] = []
    result: Dict[str, Any] = {
        "date": day, "at": now.isoformat(timespec="seconds"),
        "window": "15:00-15:30", "errors": errors,
    }

    health_before = data_svc.health()
    result["data_before"] = health_before
    refresh_out = None
    if cfg["postmarket_refresh"]:
        try:
            refresh_out = data_svc.refresh(count=15)
        except Exception as exc:  # noqa: BLE001
            refresh_out = {"ok": False, "message": f"刷新异常：{exc}"}
        result["refresh"] = {
            "ok": refresh_out.get("ok"),
            "message": refresh_out.get("message"),
            "reason_code": refresh_out.get("reason_code"),
        }
        if not refresh_out.get("ok"):
            errors.append(f"日线刷新未完成：{refresh_out.get('message')}")
    health = data_svc.health()
    result["data_after"] = health
    target = str(health.get("target_date") or "")
    data_ready = bool(target and target >= day)
    # 当日行必须是「收盘落定」数据（settled=True，即 15:00 之后写入）：
    # 盘中刷新的当日行（如 11-30 saved_at=10:01、close 13.43 而非 13.55）
    # 末行日期照样等于当日，但量能与收盘价都是快照，拿去算评分会把止损距离
    # 和仓位带歪（2026-11-30 实证）。非当日复算（历史日）不设此限。
    settled_ok = True
    if day == now.date().isoformat() and not health.get("settled", True):
        settled_ok = False
        errors.append(
            f"当日日线未按收盘落定（{int(health.get('unsettled_files') or 0)} 个缓存文件 "
            f"saved_at 早于 15:00）：盘后复盘留待重试槽，不用盘中价算评分")
    result["data_settled"] = settled_ok
    data_ready = bool(data_ready and settled_ok)
    result["data_ready"] = data_ready
    if not data_ready:
        result["skipped"] = (f"当日日线未落定（缓存截至 {target or '空'}，"
                             f"应落定 {health.get('expected_date')}）：盘后复盘留待重试槽")
        result["ok"] = False
        state["postmarket"] = result
        _append_run(f"postmarket_{day}.json", result)
        _write_json(f"postmarket_{day}.json", result)
        return result

    # 候选票池盘后重建（2026-12-01）：chan.universe.enabled=false（默认）时只记
    # skipped，票池仍等于缓存文件集合；开启后按原包票池筛选口径重建，并在同一次
    # 盘后流程里让下面的 reconcile / 三步法直接吃到新池。
    try:
        from . import chan_universe_service as universe
        if universe.enabled() and universe.source() == "tq_full_market":
            ub = universe.rebuild(day)
            result["universe"] = {k: ub.get(k) for k in (
                "ok", "reason_code", "message", "requested", "pool_size",
                "after_liquidity", "after_risk", "added", "missing", "notes")}
            if not ub.get("ok"):
                errors.append(f"候选票池重建未完成：{ub.get('message')}")
        else:
            result["universe"] = {
                "ok": True, "skipped": True,
                "reason": ("chan.universe.enabled=false：票池保持冻结缓存"
                           if not universe.enabled() else
                           f"chan.universe.source={universe.source()}：未启用全市场重建")}
    except Exception as exc:  # noqa: BLE001
        result["universe"] = {"ok": False, "error": f"候选票池重建异常：{exc}"}
        errors.append(result["universe"]["error"])

    try:
        result["chain"] = _start_chain(day, now)
    except Exception as exc:  # noqa: BLE001
        result["chain"] = {"mode": "legacy", "ok": False,
                           "error": f"候选链路口径判定失败：{exc}"}
        errors.append(result["chain"]["error"])

    # 操作与持仓复盘先算（2026-12-02）：报告 10 节的「盘后复盘」要带真实
    # 时间戳/笔数/持仓数；这些在报告生成时必须已就绪，否则只能写「运行中」。
    db = SessionLocal()
    try:
        result["operations"] = _operations(db, day)
        try:
            from .chan_holdings_service import evaluate as holdings_evaluate
            result["holdings"] = holdings_evaluate(db, day)
        except Exception as exc:  # noqa: BLE001
            result["holdings"] = {"ok": False, "error": f"持仓复盘失败：{exc}"}
            errors.append(result["holdings"]["error"])
    finally:
        db.close()

    if rebuild:
        try:
            rb = review.rebuild_review(day, postmarket={
                "at": result["at"], "window": result["window"],
                "data_ready": data_ready, "data_settled": settled_ok,
                "operations": result.get("operations"),
                "holdings": result.get("holdings"),
                "ok_so_far": not errors,
                "report_pending": True,
            })
            result["rebuild"] = {k: rb.get(k) for k in ("date", "status", "error")}
            if rb.get("status") != "ok":
                errors.append(f"复盘报告重算失败：{rb.get('error')}")
        except Exception as exc:  # noqa: BLE001
            result["rebuild"] = {"status": "failed", "error": str(exc)}
            errors.append(f"复盘报告重算异常：{exc}")
    else:
        result["rebuild"] = {"status": "skipped", "reason": "配置关闭"}

    try:
        sig = _signals(day)
        core, backup = split_core(sig.get("rows") or [])
        result["three_step"] = {"ok": True, "core_pool": core, "backup_pool": backup[:10],
                                "asof": max((str(r.get("date")) for r in sig.get("rows") or []
                                             if r.get("date")), default=None)}
        state["core_codes"] = [c["code"] for c in core]
    except Exception as exc:  # noqa: BLE001
        result["three_step"] = {"ok": False, "error": f"三步法更新失败：{exc}"}
        errors.append(result["three_step"]["error"])

    result["ok"] = bool(not errors)
    state["postmarket"] = result
    _append_run(f"postmarket_{day}.json", result)
    _write_json(f"postmarket_{day}.json", result)
    return result


# ---------------------------------------------------------------- 调度线程

def _task_status(now: datetime, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """今日时间表逐项状态（供状态接口/UI；不触发任何任务）。"""
    cur = now.hour * 60 + now.minute
    pre_s, pre_e = _hm(cfg["premarket_at"]) or 0, _hm(cfg["premarket_end"]) or 0
    post_s, post_e = _hm(cfg["postmarket_at"]) or 0, _hm(cfg["postmarket_end"]) or 0
    retry = _hm(cfg["postmarket_retry_at"]) or post_s

    def _state(done: bool, start: int, end: int) -> str:
        if done:
            return "done"
        if cur > end:
            return "missed"
        if cur >= start:
            return "due"
        return "pending"

    tasks = [{
        "key": "premarket", "window": f"{cfg['premarket_at']}-{cfg['premarket_end']}",
        "task": "盘前体检：大盘系统性风险 / 核心池隔夜消息 / 结构确认",
        "status": _state(bool(state.get("premarket")), pre_s, pre_e),
        "result_ok": (state.get("premarket") or {}).get("ok"),
    }]
    for slot in cfg["hourly_watch"]:
        minutes = _hm(slot) or 0
        done = any(r.get("boundary") == slot for r in state.get("hourly") or [])
        tasks.append({
            "key": f"hourly:{slot}",
            "window": f"{slot}-{_slot_text(minutes + cfg['hourly_grace_minutes'])}",
            "task": "盘中量能/K线查看（等待 30 分钟入场信号）",
            "status": _state(done, minutes, minutes + cfg["hourly_grace_minutes"]),
            "result_ok": True if done else None,
        })
    tasks.append({
        "key": "postmarket", "window": f"{cfg['postmarket_at']}-{cfg['postmarket_end']}",
        "task": "盘后复盘：记录操作 / 更新三步法选股 / 持仓结构",
        "status": ("running" if state.get("postmarket_running") else
                   _state(bool((state.get("postmarket") or {}).get("ok")),
                          post_s, post_e)),
        "retry_at": _slot_text(retry),
        "result_ok": (state.get("postmarket") or {}).get("ok"),
    })
    return tasks


def _should_run_postmarket(now: datetime, cfg: Dict[str, Any]) -> bool:
    if state.get("postmarket_running"):
        return False
    current = now.hour * 60 + now.minute
    start, end = _hm(cfg["postmarket_at"]) or 0, _hm(cfg["postmarket_end"]) or 0
    retry = _hm(cfg["postmarket_retry_at"]) or start
    if not (start <= current <= end):
        return False
    done_ok = bool((state.get("postmarket") or {}).get("ok"))
    if done_ok:
        return False
    attempts = state.get("postmarket_attempts") or []
    if not attempts:
        return True
    # 首次失败后只在重试槽再试一次
    return len(attempts) == 1 and current >= retry


def _postmarket_worker(now: datetime) -> None:
    state["postmarket_running"] = True
    try:
        postmarket(now=now)
    except Exception:  # noqa: BLE001
        logger.exception("缠论盘后复盘异常")
        state["errors"].append({"task": "postmarket", "error": "盘后复盘异常，详见日志"})
    finally:
        state["postmarket_running"] = False


def _loop() -> None:
    last_pre_key = None
    while not _stop.is_set():
        try:
            cfg = settings()
            now = _now()
            _hydrate(now.date().isoformat())
            state["last_loop"] = now.isoformat(timespec="seconds")
            if cfg["enabled"] and _is_trading_day(now.date()):
                cur = now.hour * 60 + now.minute
                pre_s = _hm(cfg["premarket_at"]) or 0
                pre_e = _hm(cfg["premarket_end"]) or 0
                key = f"{now.date().isoformat()}|premarket"
                if (not state.get("premarket") and pre_s <= cur <= pre_e
                        and key != last_pre_key):
                    last_pre_key = key
                    try:
                        premarket(now)
                    except Exception:  # noqa: BLE001
                        logger.exception("缠论盘前体检异常")
                        state["errors"].append({"task": "premarket", "error": "盘前体检异常"})
                for slot in cfg["hourly_watch"]:
                    minutes = _hm(slot) or 0
                    if (minutes <= cur <= minutes + cfg["hourly_grace_minutes"]
                            and not any(r.get("boundary") == slot
                                        for r in state.get("hourly") or [])):
                        try:
                            hourly(now, slot)
                        except Exception:  # noqa: BLE001
                            logger.exception("缠论每小时量能查看异常 %s", slot)
                            state["errors"].append({"task": f"hourly:{slot}",
                                                    "error": "量能查看异常"})
                if _should_run_postmarket(now, cfg):
                    state["postmarket_attempts"].append(now.strftime("%H:%M"))
                    threading.Thread(target=_postmarket_worker, args=(now,),
                                     name="chan-postmarket", daemon=True).start()
                # 持仓对账（2026-12-01）：09:20 盘前 / 15:10-15:30 盘后各一次，
                # 与柜台真实持仓比对；只告警不改账（窗口内失败下一轮重试）。
                try:
                    from . import chan_reconcile_service as reconcile
                    slot = reconcile.maybe_run(now)
                    if slot:
                        state["reconcile_last"] = slot
                except Exception:  # noqa: BLE001
                    logger.exception("缠论持仓对账调度异常")
                    state["errors"].append({"task": "reconcile",
                                            "error": "持仓对账调度异常"})
        except Exception:  # noqa: BLE001
            logger.exception("缠论时间表调度循环异常")
        _stop.wait(20)


def ensure_started() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="chan-timetable", daemon=True)
        _thread.start()
        logger.info("缠论时间表调度已启动（盘前/每小时量能/盘后复盘）")


def shutdown() -> None:
    _stop.set()


def status() -> Dict[str, Any]:
    cfg = settings()
    now = _now()
    _hydrate(now.date().isoformat())
    pre = state.get("premarket") or {}
    post = state.get("postmarket") or {}
    return {
        "settings": cfg,
        "phase": _phase(now, cfg),
        "now": now.isoformat(timespec="seconds"),
        "running": bool(_thread is not None and _thread.is_alive()),
        "timetable": _task_status(now, cfg),
        "today": {
            "day": state.get("day"),
            "premarket": {
                "ok": pre.get("ok"), "at": pre.get("at"),
                "core_pool": pre.get("core_pool") or [],
                "backup_pool": pre.get("backup_pool") or [],
                "market": pre.get("market"), "events": pre.get("events"),
                "structure": pre.get("structure"), "errors": pre.get("errors") or [],
            } if pre else None,
            "hourly": state.get("hourly") or [],
            "postmarket": {
                "ok": post.get("ok"), "at": post.get("at"),
                "data_ready": post.get("data_ready"),
                "skipped": post.get("skipped"),
                "operations": post.get("operations"),
                "holdings": post.get("holdings"),
                "three_step": post.get("three_step"),
                "rebuild": post.get("rebuild"),
                "universe": post.get("universe"),
                "errors": post.get("errors") or [],
            } if post else None,
            "core_codes": state.get("core_codes") or [],
            "errors": state.get("errors")[-10:],
        },
    }


def _phase(now: datetime, cfg: Dict[str, Any]) -> str:
    if not _is_trading_day(now.date()):
        return "非交易日"
    cur = now.hour * 60 + now.minute
    pre_s, pre_e = _hm(cfg["premarket_at"]) or 0, _hm(cfg["premarket_end"]) or 0
    if cur < pre_s:
        return "盘前（未到体检窗口）"
    if cur <= pre_e:
        return "盘前体检窗口"
    if cur < 14 * 60 + 30:
        return "盘中观察（每小时量能/K线）"
    if cur <= 14 * 60 + 50:
        return "唯一操作窗口（14:30-14:50）"
    post_s, post_e = _hm(cfg["postmarket_at"]) or 0, _hm(cfg["postmarket_end"]) or 0
    if cur < post_s:
        return "收盘确认（等待日线落定）"
    if cur <= post_e:
        return "盘后复盘窗口"
    return "收盘后"
