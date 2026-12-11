"""后版口径对照 + 命令单妖股/暴雷闸（2026-12-01）。

后版（``chan-woolfolk-quant_v1.2``）的候选链路是：

    screener 选股池 → ``liquidity_filter``（市值分档 / 双轨换手率 / 动态量能 /
    近20日真实均额）→ ``filter_codes_by_risk``（妖股 + 暴雷，PIT）→ 三步法

平台主线是「缓存标的 → 买点 → 三步法闸（威科夫+均线）→ 利空名单」，与后版不是
同一套前置闸。本模块**不改变主线候选**，只补两件事：

1. :func:`compare` —— 同一交易日的两套口径并列视图：缓存池候选 / 后版口径候选，
   逐只给出差异与剔除原因（阈值不复制，全部由 vendored ``screening`` 读配置执行）。
2. :func:`risk_gate` —— 命令单 OPEN/ADD 前的妖股/暴雷硬闸（命中写审计）。

边界（页面与接口必须同步披露）：暴雷的**关键词判据未接入**（后版
``tools/import_events.py`` 平台未接，``event_flags.json`` 无导入入口），实际只有
K 线代理信号（``warn_only`` 不硬排除）；因此本闸真正硬拦的是妖股判据 + K 线代理命中。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .adapter import vendor_path
from .chan_codes import norm_code


def sh_today() -> str:
    """上海时区的「今日」``YYYY-MM-DD``（与 ``chan_review_service.sh_today`` 同口径）。

    本模块用它区分 replay / realtime、决定链路披露走 market_first 还是 legacy。
    主机时区非 +8 时 ``datetime.now()`` 会整体偏移一天，把历史日期判成当日并触发
    全市场重跑；只取日期字符串，不参与 aware/naive 算术。
    """
    try:
        from core.engine.live.timing import now_shanghai
        return now_shanghai().strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001 — 时钟不可用不能拖垮链路
        return datetime.now().strftime("%Y-%m-%d")


#: 候选链路口径：``legacy``（缓存池 → 三步法，默认，逐字等于现状）|
#: ``market_first``（当日全市场筛选 → liquidity+risk → 补日K → 三步法）
MODES = ("legacy", "market_first")

RETURN_NOTE = ("暴雷判据目前只有行情形态代理（仅提示，不硬排除）；"
               "妖股判据按当日行情逐日判定，不使用未来数据。")

_RISK_CACHE: Dict[str, Dict[str, Any]] = {}

#: 全市场链路同一时刻只跑一条（非阻塞；见 market_first）
_RUN_LOCK = threading.Lock()


def mode() -> str:
    """当前候选链路：``config.yaml: chan.caliber_mode``（默认 ``market_first``）。

    2026-12-01 主线定为 market_first；**读不到/非法值也按 market_first 处理**
    （fail-closed：宁可当日不出池，也不静默退回缓存池口径冒充当日全市场筛选）。
    ``legacy`` 只保留给历史回放（见 ``chan_review_service.candidates_of``）。
    """
    try:
        from core.config import load_config
        raw = str(((load_config() or {}).get("chan") or {}).get("caliber_mode")
                  or "market_first").strip()
    except Exception:  # noqa: BLE001 — 配置读不到按主线走，不退回 legacy
        return "market_first"
    return raw if raw in MODES else "market_first"


def last_success(day: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """最近一份**成功**的链路留档（``day`` 之前含当日，按日期倒序取第一个）。

    fail-closed 专用：当日重建失败时沿用它（调用方必须披露留档日期），
    绝不因此改走 legacy。
    """
    d = _norm(day)
    try:
        files = sorted(_runs_dir().glob("market_first_*.json"), reverse=True)
    except OSError:
        return None
    for path in files:
        tag = path.stem.replace("market_first_", "")
        if tag > d:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if payload.get("ok"):
            return payload
    return None


def _runs_dir() -> Path:
    try:
        from core.config import app_root
        base = Path(app_root())
    except Exception:  # noqa: BLE001
        base = Path(".")
    return base / "data" / "chan"


def _run_path(day: str) -> Path:
    return _runs_dir() / f"market_first_{day}.json"


def last_run(day: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """上一次 market_first 链路的结果（无则 None，不抛异常）。"""
    try:
        return json.loads(_run_path(_norm(day)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _persist(day: str, payload: Dict[str, Any]) -> None:
    path = _run_path(day)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:  # 落盘失败不影响本次出池，但要留痕
        payload.setdefault("notes", []).append(f"链路结果落盘失败：{exc}")


def _state(name: str) -> Path:
    return Path(vendor_path()) / "state" / name


# ---------------- 对照组可用性（快照是否为目标日） ----------------

def _snapshot_availability(rows: List[Dict[str, Any]], saved_day: str,
                           day: str) -> tuple:
    """选股池快照能否代表目标日：返回 ``(available, reason)``。

    空集 / 快照日期与目标日不一致都算「无数据」，不能算成「无差异」——
    历史回放只有最近一次快照，拿它对比会把「取不到」伪装成「差异为 0」。
    """
    if not rows:
        return False, ("选股池快照 screener_default.json 缺失或为空，"
                       "对照组链路无法执行")
    if saved_day and saved_day != day:
        return False, (f"选股池快照日期 {saved_day} ≠ 目标日 {day}"
                       "（历史日期取不到当时的快照，只有最近一次）")
    return True, None


# ---------------- 对照任务（异步 + 结果缓存） ----------------
# 冷算（首次）实测 100 秒以上，同步 HTTP 会把浏览器硬超时顶穿。改为：
# 提交任务立即返回 job_id → 前端轮询状态（排队/计算中/完成/失败）；
# 同一日期只允许一个任务（并发点击复用同一 job，不会重复跑全量信号）；
# 结果按「日期 + 数据指纹」落盘缓存，命中时提交即返回。

_STAGE_LABELS: Dict[str, str] = {
    "queued": "排队中",
    "signals": "计算全量信号（首次 1–3 分钟）",
    "candidates": "计算平台候选链路",
    "vendor": "跑对照流动性 / 风险闸",
    "summarize": "汇总差异",
    "done": "完成",
    "failed": "失败",
}

_CALIBER_JOBS: Dict[str, Dict[str, Any]] = {}
_CALIBER_JOBS_LOCK = threading.RLock()
_CALIBER_RESULTS: Dict[str, Dict[str, Any]] = {}
_CALIBER_RESULT_TTL = 1800          # 当日结果缓存 30 分钟（与信号缓存同口径）
_CALIBER_RESULT_TTL_HISTORY = 7 * 86400   # 历史日 PIT 结果 7 天（数据指纹变化即失效）
_CALIBER_JOB_KEEP = 2 * 3600        # 任务记录保留 2 小时


def _notify(progress: Optional[Callable[[str, str], None]], stage: str) -> None:
    if progress is None:
        return
    try:
        progress(stage, _STAGE_LABELS.get(stage, stage))
    except Exception:  # noqa: BLE001 — 进度回调失败不得影响计算
        pass


def _result_path(day: str) -> Path:
    return _runs_dir() / f"caliber_{day}.json"


def _result_signature() -> str:
    """数据指纹（与信号缓存同源）：缓存刷新后旧对照结果自动失效。"""
    try:
        from .chan_review_service import _cache_data_signature
        return _cache_data_signature()
    except Exception:  # noqa: BLE001
        return "0:0:0"


def _result_ttl(day: str) -> float:
    return (_CALIBER_RESULT_TTL
            if day == sh_today()
            else _CALIBER_RESULT_TTL_HISTORY)


def _read_result(day: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    sig = _result_signature()
    hit = _CALIBER_RESULTS.get(day)
    if (hit and hit.get("signature") == sig
            and now - float(hit.get("built_at") or 0) < _result_ttl(day)):
        return dict(hit.get("payload") or {})
    try:
        data = json.loads(_result_path(day).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    built = float(data.get("built_at") or 0)
    if data.get("signature") != sig or now - built >= _result_ttl(day):
        return None
    payload = data.get("payload") or {}
    _CALIBER_RESULTS[day] = {"built_at": built, "signature": sig, "payload": payload}
    return dict(payload)


def _write_result(day: str, payload: Dict[str, Any]) -> None:
    built = time.time()
    sig = _result_signature()
    _CALIBER_RESULTS[day] = {"built_at": built, "signature": sig, "payload": payload}
    try:
        path = _result_path(day)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"signature": sig, "built_at": built,
                                   "payload": payload}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # 落盘失败不影响本次结果；内存缓存仍然有效


def _job_snapshot(job: Dict[str, Any]) -> Dict[str, Any]:
    out = {key: job.get(key) for key in (
        "job_id", "day", "status", "stage", "stage_label", "cached", "error")}
    if job.get("status") in ("queued", "running"):
        base = float(job.get("queued_at") or time.time())
        out["elapsed_s"] = round(max(0.0, time.time() - base), 1)
    else:
        out["elapsed_s"] = round(float(job.get("elapsed_s") or 0), 1)
    if job.get("result") is not None:
        out["result"] = job["result"]
    return out


def submit_compare(day: Optional[str] = None, refresh: bool = False) -> Dict[str, Any]:
    """提交一次对照计算：同日期并发只跑一份，返回可轮询的任务快照。

    - 该日期已有排队/执行中的任务：直接复用（``reused=True``），不重复跑全量信号；
    - 否则命中「日期 + 数据指纹」结果缓存：立即返回完成态（``cached=True``）；
    - 都没有才真正起后台线程计算。
    """
    d = _norm(day)
    now = time.time()
    with _CALIBER_JOBS_LOCK:
        for key in [k for k, v in _CALIBER_JOBS.items()
                    if now - float(v.get("queued_at") or now) > _CALIBER_JOB_KEEP]:
            _CALIBER_JOBS.pop(key, None)
        job = _CALIBER_JOBS.get(d)
        if job and job.get("status") in ("queued", "running"):
            out = _job_snapshot(job)
            out["reused"] = True
            return out
        if not refresh:
            cached = _read_result(d)
            if cached is not None:
                job = {"job_id": d, "day": d, "status": "done", "stage": "done",
                       "stage_label": _STAGE_LABELS["done"], "queued_at": now,
                       "started_at": now, "finished_at": now, "elapsed_s": 0.0,
                       "cached": True, "error": None, "result": cached}
                _CALIBER_JOBS[d] = job
                out = _job_snapshot(job)
                out["reused"] = False
                return out
        job = {"job_id": d, "day": d, "status": "queued", "stage": "queued",
               "stage_label": _STAGE_LABELS["queued"], "queued_at": now,
               "started_at": None, "finished_at": None, "elapsed_s": 0.0,
               "cached": False, "error": None, "result": None}
        _CALIBER_JOBS[d] = job
    threading.Thread(target=_run_compare_job, args=(d,), daemon=True,
                     name=f"chan-caliber-{d}").start()
    out = _job_snapshot(job)
    out["reused"] = False
    return out


def _run_compare_job(day: str) -> None:
    with _CALIBER_JOBS_LOCK:
        job = _CALIBER_JOBS.get(day)
        if not job or job.get("status") != "queued":
            return  # 已被更新的任务替换
        job.update(status="running", started_at=time.time(),
                   stage="signals", stage_label=_STAGE_LABELS["signals"])

    def _progress(stage: str, label: Optional[str] = None) -> None:
        with _CALIBER_JOBS_LOCK:
            cur = _CALIBER_JOBS.get(day)
            if cur is job and cur.get("status") == "running":
                cur["stage"] = stage
                cur["stage_label"] = label or _STAGE_LABELS.get(stage, stage)

    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    try:
        result = compare(day, progress=_progress)
        error = result.get("error")
    except Exception as exc:  # noqa: BLE001 — 任务失败必须落到任务状态里
        error = f"对照计算失败：{exc}"
    finished = time.time()
    with _CALIBER_JOBS_LOCK:
        cur = _CALIBER_JOBS.get(day)
        if cur is job:
            job.update(status=("failed" if error else "done"),
                       stage=("failed" if error else "done"),
                       stage_label=_STAGE_LABELS["failed" if error else "done"],
                       finished_at=finished,
                       elapsed_s=round(finished - float(job.get("queued_at") or finished), 1),
                       error=error, result=result)
    if result is not None and not error:
        _write_result(day, result)


def job_status(job_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """任务快照（任务不存在/已过期返回 None，由接口给 404）。"""
    key = _norm(job_id) if job_id else ""
    with _CALIBER_JOBS_LOCK:
        job = _CALIBER_JOBS.get(key)
        return _job_snapshot(job) if job else None


def screener_rows() -> List[Dict[str, Any]]:
    """vendored 选股池快照（``screener_default.json``）的原始行。"""
    try:
        payload = json.loads((_state("data_cache") / "screener_default.json")
                             .read_text(encoding="utf-8"))
        rows = payload.get("rows") or []
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _screener_meta() -> Dict[str, Any]:
    try:
        payload = json.loads((_state("data_cache") / "screener_default.json")
                             .read_text(encoding="utf-8"))
        return {k: payload.get(k) for k in ("saved_at", "source", "query")}
    except (OSError, ValueError):
        return {}


def _name_map() -> Dict[str, str]:
    try:
        payload = json.loads(_state("name_map.json").read_text(encoding="utf-8")) or {}
        names = payload.get("names") or payload
        return {norm_code(k): str(v) for k, v in names.items() if v}
    except (OSError, ValueError):
        return {}


def _norm(day: Optional[str]) -> str:
    if not day:
        return sh_today()
    text = str(day).replace("-", "")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return str(day)[:10]


def risk_gate(code: str, day: Optional[str] = None,
              name: Optional[str] = None) -> Dict[str, Any]:
    """命令单 OPEN/ADD 前的妖股/暴雷硬闸（同一 code+day 进程内缓存）。

    命中返回 ``blocked=True`` 与逐条判据（判据文本来自 vendored ``risk_detail``，
    阈值来自 vendored ``config.yaml`` 的 ``risk_filter``，两者都不在本模块硬编码）。
    计算失败**不拦单**（与利空名单读取失败同口径：其它闸仍在），但返回 ``error``
    供审计/排查，避免静默。
    """
    d = _norm(day)
    c = norm_code(code)
    if os.environ.get("TQ_CHAN_RISK_GATE_DISABLED") == "1":
        # 测试/离线环境统一旁路（仓库既有 TQ_*_DISABLED 惯例），不改变实盘语义
        return {"code": c, "day": d, "ok": True, "blocked": False, "reasons": [],
                "thresholds": {}, "name": name, "error": None, "skipped": True}
    key = f"{c}|{d}"
    if key in _RISK_CACHE:
        return dict(_RISK_CACHE[key])
    out: Dict[str, Any] = {"code": c, "day": d, "ok": True, "blocked": False,
                           "reasons": [], "thresholds": {}, "name": name, "error": None}
    try:
        from .chan_engine_runner import run_risk_check
        names = _name_map()
        if name:
            names[c] = str(name)
        res = run_risk_check([c], d, names)
        detail = (res.get("risk_detail") or {}).get(c) or {}
        verdict = str(detail.get("判定") or "")
        if verdict.startswith("排除"):
            out["blocked"] = True
            out["reasons"] = [part for part in verdict.replace("排除:", "").split(";") if part]
        out["thresholds"] = res.get("thresholds") or {}
        out["detail"] = {k: detail.get(k) for k in ("name", "判定") if detail.get(k)}
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = f"妖股/暴雷闸计算失败（未拦截）：{exc}"
    _RISK_CACHE[key] = dict(out)
    return out


def _gate_reason(code: str, gate_failed: Dict[str, Dict[str, Any]]) -> str:
    g = gate_failed.get(code)
    if isinstance(g, dict):
        return (f"三步法闸未通过（威科夫 {g.get('wyckoff_score')}/4、"
                f"均线 {g.get('ma_score')}）")
    return "未进入三步法候选（买点/利空/缓存判据）"


def compare(day: Optional[str] = None,
            progress: Optional[Callable[[str, str], None]] = None) -> Dict[str, Any]:
    """同一交易日的两套口径并列：缓存池候选 vs 后版 liquidity+risk 筛后候选。

    输入两侧都是「当日买点成立」的同一批票，差异只来自前置闸：
    - 缓存池候选：平台主线（三步法闸 威科夫≥2 + 均线≥5 + 利空名单）
    - 后版口径候选：``liquidity_filter`` + ``filter_codes_by_risk``（不做三步法）

    ``progress(stage, label)`` 供异步任务上报当前阶段（同步调用可不传）。
    """
    d = _norm(day)
    from . import chan_review_service as review

    _notify(progress, "signals")
    payload: Dict[str, Any] = {
        "day": d,
        "cache_candidates": [], "vendor_candidates": [],
        "diff": {"cache_only": [], "vendor_only": [], "vendor_dropped": []},
        "counts": {}, "thresholds": {}, "market_liquidity": {},
        "screener": _screener_meta(),
        "no_snapshot": [], "error": None, "note": RETURN_NOTE,
        # 对照组可用性：空集/快照非目标日时是「没数据」，不是「没差异」
        "vendor_available": None, "vendor_unavailable_reason": None,
        "diff_available": False, "screener_saved_at": None,
        "asof_mode": "replay" if d < sh_today() else "realtime",
        # 链路披露（2026-12-01）：本次主线走哪条、池子来源与规模、全市场链路上次结果
        "caliber_mode": mode(),
        "chain": ("market_first" if mode() == "market_first"
                  and d == sh_today() else "legacy"),
        "pool_source": ("tq_full_market" if mode() == "market_first"
                        and d == sh_today() else "cache_files"),
        "market_first": chain_status(d)["market_first"],
    }
    try:
        # 顺序调整（2026-12-02）：先取一次信号明细，再把它喂给候选计算。
        # 两者原本各自跑一遍全量信号（394 只实测 103 秒 ×2），页面「对照计算中」
        # 因此要等 200 秒以上；复用同一份 rows 不改变任何判定口径。
        sig = review.get_signals(d)
        _sig_rows = sig.get("rows") or []
        _notify(progress, "candidates")
        cand = review.candidates_of(
            d, signal_runner=lambda codes, day: {"rows": _sig_rows})
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"候选计算失败：{exc}"
        return payload
    payload["cache_chain"] = {
        "chain": cand.get("chain"), "pool_source": cand.get("pool_source"),
        "pool_size": cand.get("pool_size"),
        "pool_stages": cand.get("pool_stages") or {},
        "candidates": len(cand.get("candidates") or []),
        "chain_note": cand.get("chain_note"),
    }
    # 链路以实际候选结果为准（fail-closed 时不会被 legacy 顶替）
    payload["chain"] = cand.get("chain") or payload["chain"]
    payload["pool_source"] = cand.get("pool_source") or payload["pool_source"]
    if cand.get("chain_note"):
        payload["chain_note"] = cand.get("chain_note")
    rows = sig.get("rows") or []
    names = _name_map()
    buy = []
    for r in rows:
        code = norm_code(r.get("code") or "")
        if str(r.get("buy_action") or "") == "买入" and code not in buy:
            buy.append(code)
            if r.get("name"):
                names.setdefault(code, str(r.get("name")))

    cache_cand = [norm_code(c.get("code")) for c in (cand.get("candidates") or [])]
    gate_failed = {norm_code(x.get("code") or ""): x
                   for x in (cand.get("gate_failed") or [])}
    payload["cache_candidates"] = [
        {"code": c, "name": names.get(c), "wyckoff_score":
            next((x.get("wyckoff_score") for x in (cand.get("candidates") or [])
                  if norm_code(x.get("code")) == c), None),
         "ma_score": next((x.get("ma_score") for x in (cand.get("candidates") or [])
                           if norm_code(x.get("code")) == c), None)}
        for c in cache_cand
    ]

    snap_rows = screener_rows()
    snap_meta = _screener_meta()
    saved_at = str(snap_meta.get("saved_at") or "")
    saved_day = saved_at[:10].replace("/", "-")
    payload["screener"] = snap_meta or payload["screener"]
    payload["screener_saved_at"] = saved_at or None
    vendor_available, unavailable_reason = _snapshot_availability(snap_rows, saved_day, d)
    payload["vendor_available"] = vendor_available
    payload["vendor_unavailable_reason"] = unavailable_reason
    if not vendor_available:
        # 取不到对照组数据 ≠ 没差异：不出任何 0 差异结论，也不用空集跑闸
        payload["counts"] = {
            "buy": len(buy), "cache_candidates": len(cache_cand),
            "vendor_candidates": None, "liquidity_kept": None,
            "diff_cache_only": None, "diff_vendor_only": None,
            "diff_vendor_dropped": None,
        }
        payload["note"] += (f" 对照组无数据（{unavailable_reason}），"
                            "本次不做差异对比：空集不等于无差异。")
        _notify(progress, "done")
        return payload

    snap = {norm_code(r.get("sec_code")): r for r in snap_rows
            if r.get("sec_code")}
    vendor_rows = [snap[c] for c in buy if c in snap]
    _notify(progress, "vendor")
    try:
        from .chan_engine_runner import run_caliber_screen
        v = run_caliber_screen(buy, vendor_rows, d, names)
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"对照口径计算失败：{exc}"
        return payload

    risk_detail = v.get("risk_detail") or {}
    liq_failed = v.get("liquidity_failed") or {}
    tracks = v.get("tracks") or {}
    risk_kept = [norm_code(c) for c in (v.get("risk_kept") or [])]
    payload["thresholds"] = v.get("thresholds") or {}
    payload["market_liquidity"] = v.get("market_liquidity") or {}
    payload["no_snapshot"] = v.get("no_snapshot") or []
    payload["vendor_candidates"] = [
        {"code": c, "name": names.get(c), "track": tracks.get(c)} for c in risk_kept
    ]

    # 差异票（方向一）：当日买点票里被后版前置闸挡掉的（含无快照/流动性/风险三级原因）
    blocked_vendor = set(norm_code(c) for c in (v.get("liquidity_kept") or [])) - set(risk_kept)
    blocked_vendor |= set(liq_failed)
    blocked_vendor |= set(norm_code(c) for c in payload["no_snapshot"])
    for c in buy:
        if c not in blocked_vendor:
            continue
        item = {"code": c, "name": names.get(c)}
        if c in liq_failed:
            item.update(stage="liquidity",
                        reason=(liq_failed.get(c) or {}).get("reason"),
                        amount_source=(liq_failed.get(c) or {}).get("amount_source"))
        elif c in risk_detail and str((risk_detail.get(c) or {}).get("判定") or "").startswith("排除"):
            item.update(stage="risk",
                        reason=str((risk_detail.get(c) or {}).get("判定")).replace("排除:", ""))
        else:
            item.update(stage="no_snapshot",
                        reason="无选股池快照行，后版流动性闸无法验证（未参与，不做推断）")
        payload["diff"]["vendor_dropped"].append(item)
    # 缓存池候选里被后版前置闸挡掉的（子集，便于定位「平台选了但后版不要」）
    for item in payload["diff"]["vendor_dropped"]:
        if item["code"] in cache_cand:
            payload["diff"]["cache_only"].append(item)

    for c in risk_kept:
        if c not in cache_cand:
            payload["diff"]["vendor_only"].append({
                "code": c, "name": names.get(c),
                "stage": "three_step", "reason": _gate_reason(c, gate_failed)})

    payload["counts"] = {
        "buy": len(buy),
        "cache_candidates": len(cache_cand),
        "vendor_candidates": len(risk_kept),
        "liquidity_kept": len([c for c in (v.get("liquidity_kept") or [])]),
        "diff_cache_only": len(payload["diff"]["cache_only"]),
        "diff_vendor_only": len(payload["diff"]["vendor_only"]),
        "diff_vendor_dropped": len(payload["diff"]["vendor_dropped"]),
    }
    payload["diff_available"] = True
    if payload["no_snapshot"]:
        payload["note"] += (f" 另有 {len(payload['no_snapshot'])} 只买点票无选股池快照，"
                            "未参与流动性闸（如实列出，不做推断）。")
    _notify(progress, "done")
    return payload


def market_first(day: Optional[str] = None, **kwargs: Any) -> Dict[str, Any]:
    """后版主线链路入口：同一时刻只允许一条链路在跑（并发调用返回上一次结果）。

    全市场取数与筛选是分钟级长任务；并发重入（复盘页刷新 + 盘后调度同时触发）
    会让两份 5000 只的取数互相抢 TQ 通道。这里用非阻塞锁：拿不到锁就返回
    ``running=True`` + 上一次已完成结果（或明确错误），绝不排队阻塞。
    """
    d = _norm(day)
    if not _RUN_LOCK.acquire(blocking=False):
        prev = last_run(d) or {}
        if prev:
            out = dict(prev)
            out["running"] = True
            out.setdefault("notes", []).append("已有全市场链路在执行：返回上一次已完成结果")
            return out
        return {"day": d, "chain": "market_first", "ok": False, "running": True,
                "error": "全市场链路正在执行中（无历史结果），请稍后重试"}
    try:
        return _market_first_impl(day, **kwargs)
    finally:
        _RUN_LOCK.release()


def daily_coverage_asof(code: str, day: str) -> Dict[str, Any]:
    """截至 ``day`` 的日线覆盖：可用根数 / 首根 / 末根（PIT，不读未来数据）。

    根数用于 60 根下限；末根用于**新鲜度**判定——末根早于目标日说明该票当日
    日K没补上（TQ 通道占用/停牌/补数中断），此时它的"买点"是用几天前的旧
    K 线算出来的，不能进判定（见 ``_market_first_impl`` 的 ``day_stale``）。
    """
    from . import chan_data_service as data

    rows = data._load_rows(norm_code(code), "A", period="day")  # noqa: SLF001
    dates = sorted(str(r.get("date"))[:10] for r in rows
                   if str(r.get("date") or "")[:10] <= day)
    return {"bars": len(dates),
            "first": dates[0] if dates else None,
            "last": dates[-1] if dates else None}


def daily_bars_asof(code: str, day: str) -> tuple[int, str | None]:
    """截至 ``day`` 的可用日线根数 + 首根日期（PIT，不读未来数据）。

    与 ``min30_entry_check`` 的 30 根下限同源：日线不足 60 根的次新/长期停牌票
    不进入买点与三步法判定，避免「缓存里有文件就算可用」造成的口径虚高。
    """
    cov = daily_coverage_asof(code, day)
    return cov["bars"], cov["first"]


def _market_first_impl(day: Optional[str] = None, *,
                       market_fetcher: Optional[Callable[[str], Any]] = None,
                       screen_runner: Optional[Callable[[List[Dict[str, Any]], str],
                                                        Dict[str, Any]]] = None,
                       kline_filler: Optional[Callable[..., Dict[str, Any]]] = None,
                       minute_filler: Optional[Callable[..., Dict[str, Any]]] = None,
                       signal_runner: Optional[Callable[[List[str], str], Dict[str, Any]]] = None,
                       gate: Optional[Callable[[str, str], Dict[str, Any]]] = None,
                       persist: bool = True) -> Dict[str, Any]:
    """后版主线链路：当日全市场筛选 → 日K → 30分钟K → 三步法 → 出池。

    阶段（每段都带耗时与筛掉数，失败逐只留原因，落
    ``data/chan/market_first_<day>.json``）：

    1. ``market_snapshot``：TQ 全市场快照（含总市值/换手率/成交额，缺失计数）
    2. ``liquidity+risk``：vendored ``liquidity_filter`` + ``risk_filter``（阈值不复制）
    3. ``kline``：达标票补日K（60 只/批、断点续跑，只补日线）
    4. ``minute30``：入池票补 30 分钟K（120 根/批、断点续跑；缺根记 stale）
    5. ``signals``：vendored 买点（PIT 截断到 day）
    6. ``three_step``：威科夫窗口 ≥2 + 均线 ≥5（与命令单同一闸）

    注意：全市场快照只有「当日」口径，历史日期调用本函数等于引入未来函数——
    历史回放由 ``chan_review_service.candidates_of`` 拦回 legacy 并说明原因。
    """
    from . import chan_review_service as review
    from . import chan_universe_service as universe

    d = _norm(day)
    t_all = time.perf_counter()
    notes: List[str] = []
    failures: List[Dict[str, Any]] = []
    from . import chan_entry_profile as entry_profile
    _ep_sw = entry_profile.switches()
    payload: Dict[str, Any] = {
        "day": d, "chain": "market_first", "built_at": None, "ok": False,
        "pool_source": "tq_full_market", "stages": [], "timings": {},
        "failures": [], "notes": notes, "pool_size": 0, "after_liquidity": 0,
        "after_risk": 0, "screened_codes": 0, "available_codes": 0,
        "daily_insufficient": [], "daily_stale": [],
        "buy_count": 0, "candidates": [], "gate_failed": [], "blocked": [],
        "kline": {}, "minute30": {}, "error": None,
        "entry_profile": entry_profile.profile(),
        "entry_profile_label": entry_profile.profile_label(),
        "entry_gates": _ep_sw,
    }

    def _stage(name: str, started: float, **fields: Any) -> None:
        item: Dict[str, Any] = {"stage": name,
                                "elapsed_s": round(time.perf_counter() - started, 3)}
        item.update(fields)
        payload["stages"].append(item)
        payload["timings"][name] = item["elapsed_s"]

    # 1) 全市场快照
    fetch = market_fetcher or universe.market_snapshot
    t0 = time.perf_counter()
    try:
        codes, rows, missing = fetch(d)
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"全市场快照失败：{exc}"
        _stage("market_snapshot", t0, error=str(exc)[:200])
        return payload
    _stage("market_snapshot", t0, **{"in": None, "out": len(codes), "missing": missing})
    if not rows:
        payload["error"] = "全市场快照为空（TQ 不可用或当日无数据）"
        return payload
    # 快照口径闸：换手率大面积不可用（非交易时段/历史回放）时拒绝出漏斗，
    # 不允许把缺值当 0 送去流动性筛选（2026-12-02 实测 5547/5584=0 → 4→2 的假漏斗）
    unavail = int(missing.get("turnover_unavailable") or 0)
    snap_day = str(missing.get("hq_date") or "")
    if snap_day and snap_day != d.replace("-", ""):
        # 快照不是目标日：TQ 只提供实时快照，历史日期不能用今日数据重建（防未来函数）。
        # 该日有合格留档 → 直接回放留档；没有 → fail-closed，不出漏斗。
        prev = last_run(d) or {}
        prev_missing = prev.get("snapshot_missing") or {}
        if prev.get("ok") and not int(prev_missing.get("turnover_unavailable") or 0):
            payload = dict(prev)
            payload["reused"] = True
            payload["chain_note"] = (
                f"{d} 历史回放：快照当前为 {snap_day}，按当日留档回放（未用今日快照倒推）")
            payload["notes"] = list(prev.get("notes") or []) + [payload["chain_note"]]
            return payload
        payload["error"] = (
            f"快照交易日 {snap_day} ≠ 目标日 {d}：TQ 只有实时快照，历史日期不可重建，"
            "且该日无合格链路留档 → 本次不出池")
        notes.append(payload["error"])
        _stage("snapshot_blocked", t0, **{"in": None, "out": 0, "error": payload["error"]})
        return payload
    payload["snapshot_missing"] = missing
    if unavail and unavail / max(1, len(rows)) > 0.3:
        payload["error"] = (
            f"快照换手率不可用 {unavail}/{len(rows)}（>30%）：fHSL 为 0 时不得当作真实值，"
            "本次不出池；请收盘后重跑或改用当日留档")
        notes.append(payload["error"])
        return payload
    if int(missing.get("turnover_fallback") or 0):
        notes.append(
            f"换手率回退 {missing['turnover_fallback']} 只（fHSL=0，改用上一交易日成交额/"
            "流通市值，金额口径）：口径差异已在此披露")
    if unavail:
        notes.append(f"换手率不可用 {unavail} 只已单独剔除（不按 0 参与筛选）")

    # 2) liquidity_filter + risk_filter：换手率不可用的票先剔除（fail-closed），
    #    不交给 vendored 流动性闸按 0 判定，避免「0.00% 不在区间」的伪原因。
    blocked_turnover = [r for r in rows if r.get("换手率不可用")]
    eligible = [r for r in rows if not r.get("换手率不可用")]
    if blocked_turnover:
        failures.extend(
            {"code": norm_code(r.get("sec_code")), "name": r.get("sec_name"),
             "stage": "liquidity", "reason": "换手率不可用（快照非交易时段/历史回放）"}
            for r in blocked_turnover)
    runner = screen_runner
    if runner is None:
        from .chan_engine_runner import run_universe_screen as runner  # noqa: F811
    t0 = time.perf_counter()
    try:
        screened = runner(eligible, f"chan.market_first 全市场筛选 {d}") or {}
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"vendored 筛股失败：{exc}"
        _stage("liquidity+risk", t0, error=str(exc)[:200])
        return payload
    pool = [norm_code(c) for c in (screened.get("codes") or [])]
    payload["pool_size"] = int(screened.get("pool_size") or len(eligible))
    payload["after_liquidity"] = int(screened.get("after_liquidity") or 0)
    payload["after_risk"] = int(screened.get("after_risk") or len(pool))
    _stage("liquidity+risk", t0,
           **{"in": payload["pool_size"], "out": len(pool),
              "dropped": max(0, payload["pool_size"] - len(pool)),
              "turnover_unavailable": len(blocked_turnover)})
    cap = universe.max_codes()
    if cap and len(pool) > cap:
        notes.append(f"票池上限 {cap} 只：达标 {len(pool)} 只按顺序截到 {cap} 只"
                     "（仅本次出池用，不写回票池文件）")
        pool = pool[:cap]
    payload["screened_codes"] = len(pool)
    payload["screened_pool"] = list(pool)
    if not pool:
        payload["ok"] = True
        notes.append("全市场筛选后达标票为 0：当日不出池（宁缺毋滥），不是故障")
        payload["built_at"] = datetime.now().isoformat(timespec="seconds")
        payload["elapsed_s"] = round(time.perf_counter() - t_all, 3)
        if persist:
            _persist(d, payload)
        return payload

    # 3) 日K补齐（只补日线）
    filler = kline_filler or universe.fill_daily
    t0 = time.perf_counter()
    try:
        k = filler(pool, d) or {}
    except Exception as exc:  # noqa: BLE001
        k = {"ok": False, "stopped_reason": f"补日K异常：{exc}"}
    payload["kline"] = {key: k.get(key) for key in (
        "ok", "requested", "already_fresh", "fetched", "done", "failed_count",
        "failed", "batch_size", "resume", "stopped_reason", "elapsed_s")}
    _stage("kline", t0, **{"in": len(pool), "out": int(k.get("done") or 0),
                           "failed": int(k.get("failed_count") or 0)})
    failures.extend(dict(x, stage="kline") for x in (k.get("failed") or []))
    if k.get("stopped_reason"):
        notes.append(f"日K补齐中断：{k.get('stopped_reason')}（进度已落盘，可续跑）")

    from .chan_scope import DAILY_MIN_BARS
    cached = set(universe.cache_codes())
    available: List[str] = []
    daily_short: List[Dict[str, Any]] = []
    daily_stale: List[Dict[str, Any]] = []
    for c in pool:
        if c not in cached:
            failures.append({"code": c, "stage": "kline",
                             "reason": "无日K缓存（补齐失败/未补），未进入缠论判定"})
            continue
        cov = daily_coverage_asof(c, d)
        bars, first, last = cov["bars"], cov["first"], cov["last"]
        if bars < DAILY_MIN_BARS:
            item = {"code": c, "stage": "kline", "reason_key": "day_bars_lt_60",
                    "reason": f"日线数据不足（{bars} 根 < {DAILY_MIN_BARS} 根，"
                              f"首根 {first or '—'}），不判买点",
                    "bars": bars, "first_bar": first}
            daily_short.append(item)
            failures.append(item)
            continue
        # 新鲜度：末根必须到目标日。末根更早 = 该票当日日K没补上（TQ 通道被占/
        # 补数中断/停牌），此时买点是用几天前的旧K线算的。只卡"有没有文件"和
        # "够不够 60 根"会让这类票静默进判定，出池就带着过期信号去建单。
        if (last or "") < d:
            item = {"code": c, "stage": "kline", "reason_key": "day_stale",
                    "reason": (f"日线未更新到目标日（末根 {last or '—'} < {d}），"
                              "不判买点（需先补当日日K）"),
                    "bars": bars, "first_bar": first, "last_bar": last,
                    "target": d}
            daily_stale.append(item)
            failures.append(item)
            continue
        available.append(c)
    payload["daily_insufficient"] = daily_short
    payload["daily_stale"] = daily_stale
    payload["available_codes"] = len(available)
    if not available:
        # 两类"没票可判"要分开说：缓存里有历史 K 线但末根不到目标日 ≠ 没有缓存
        if daily_stale and not daily_short:
            payload["error"] = (
                f"达标票日线均未更新到 {d}（{len(daily_stale)} 只）：本次无法出池"
                "（先补当日日K再重跑）")
        else:
            payload["error"] = "达标票均无日K缓存：本次无法出池（先补日K再重跑）"
        payload["failures"] = failures[:200]
        payload["ok"] = False
        payload["built_at"] = datetime.now().isoformat(timespec="seconds")
        payload["elapsed_s"] = round(time.perf_counter() - t_all, 3)
        if persist:
            _persist(d, payload)
        return payload

    # 4) 30 分钟K补齐（14:30 判定与量能影子的数据源）
    m_filler = minute_filler or universe.fill_minute
    t0 = time.perf_counter()
    try:
        mi = m_filler(available, d) or {}
    except Exception as exc:  # noqa: BLE001
        mi = {"ok": False, "stopped_reason": f"补30分钟K异常：{exc}",
              "failed": [], "failed_count": 0}
    payload["minute30"] = {key: mi.get(key) for key in (
        "ok", "count", "requested", "already_ready", "fetched", "done",
        "failed_count", "failed", "stale", "by_reason", "min30_src",
        "min30_batch_failed", "min30_offgrid_dropped", "min30_placeholder_dropped",
        "batch_size", "resume", "stopped_reason", "elapsed_s")}
    _stage("minute30", t0, **{"in": len(available), "out": int(mi.get("done") or 0),
                              "failed": int(mi.get("failed_count") or 0)})
    failures.extend(dict(x, stage="minute30") for x in (mi.get("failed") or []))
    if mi.get("stopped_reason"):
        notes.append(f"30分钟K补齐中断：{mi.get('stopped_reason')}（进度已落盘，可续跑）")
    if mi.get("min30_batch_failed"):
        notes.append(f"30分钟K整批取数失败 {int(mi['min30_batch_failed'])} 批"
                     "（已降级逐票重取；失败票见 minute30.failed 的原因分档）")
    # 候选的 30 分钟就绪标记（页面/建单用）；旧「缺根 N 只」note 已并入 coverage
    stale30 = set(str(c) for c in (mi.get("stale") or []))

    # 4b) 池内 30 分钟「只差一天」兜底（2026-12-01 实测教训）：上面只覆盖当日达标票，
    #     缓存池里其余票依赖 15:00 边界刷新；进程启动晚于收盘时这条链不会跑，票就会
    #     停在上一交易日。这里扫全池，只补「日K已有、30 分钟未覆盖到 d」的票，并做
    #     一次重试（TQ 对个别 symbol 当日 30 分钟落库滞后，复取即可）。
    sweep: Dict[str, Any] = {"checked": 0, "stale": 0, "filled": 0,
                             "failed_count": 0, "retried": False,
                             "still_stale_count": 0, "still_stale": []}
    try:
        from . import chan_review_service as _rv
        from .chan_codes import norm_code as _nc
        pool_codes = [_nc(c) for c in (_rv.get_codes() or [])]
    except Exception:  # noqa: BLE001 — 票池读不到则跳过兜底，不影响主链
        pool_codes = []
    if minute_filler is None:
        t_sweep = time.perf_counter()
        has_day = set(universe.cache_codes())
        stale_pool = [c for c in pool_codes
                      if c in has_day and not universe.minute_state(c, d).get("ready")]
        sweep["checked"] = len(pool_codes)
        sweep["stale"] = len(stale_pool)
        if stale_pool:
            try:
                sres = m_filler(stale_pool, d, progress="pool") or {}
            except Exception as exc:  # noqa: BLE001
                sres = {"done": 0, "failed_count": 0, "failed": [],
                        "stopped_reason": f"兜底补30分钟K异常：{exc}"}
            sweep["filled"] = int(sres.get("done") or 0)
            sweep["failed_count"] = int(sres.get("failed_count") or 0)
            sweep["by_reason"] = sres.get("by_reason") or {}
            failures.extend(dict(x, stage="minute30_pool")
                            for x in (sres.get("failed") or []))
            still = [c for c in stale_pool
                     if not universe.minute_state(c, d).get("ready")]
            if still:
                sweep["retried"] = True
                try:
                    rres = m_filler(still, d, progress="pool") or {}
                except Exception:  # noqa: BLE001
                    rres = {}
                sweep["retry_done"] = int(rres.get("done") or 0)
                still = [c for c in still
                         if not universe.minute_state(c, d).get("ready")]
            sweep["still_stale_count"] = len(still)
            sweep["still_stale"] = still[:20]
            _stage("minute30_pool", t_sweep, **{
                "in": len(stale_pool), "out": sweep["filled"],
                "failed": sweep["failed_count"], "retried": sweep["retried"],
                "still_stale": len(still)})
            # 旧的「池内 30 分钟兜底补齐 N 只」「池内仍有 N 只」两条 note 由下面
            # 统一的 coverage 取代（2026-12-02），不再生成。
    payload["minute30_sweep"] = sweep

    # 4c) 统一覆盖口径（池口径一条）：旧的「30分钟K缺根 N 只（达标票 212 只口径）」
    #     与「池内仍有 N 只（缓存池 411 只口径）」分母/时点不同，读者会当成两类问题。
    #     这里合并成 coverage，前端只渲染、不拼算。
    failure_keys = {str(x.get("code")): str(x.get("reason_key"))
                    for x in failures
                    if str(x.get("stage") or "").startswith("minute30")
                    and x.get("reason_key")}
    coverage = universe.minute30_coverage(pool_codes, d, failure_keys)
    payload["minute30"]["coverage"] = coverage

    # 5) 买点（PIT 截断到 day）
    sig_runner = signal_runner or (lambda cs, dd: review.get_signals(dd, cs))
    t0 = time.perf_counter()
    try:
        sig = sig_runner(available, d) or {}
    except Exception as exc:  # noqa: BLE001
        payload["error"] = f"买点计算失败：{exc}"
        _stage("signals", t0, **{"in": len(available), "out": 0,
                                 "error": str(exc)[:200]})
        payload["failures"] = failures[:200]
        payload["built_at"] = datetime.now().isoformat(timespec="seconds")
        payload["elapsed_s"] = round(time.perf_counter() - t_all, 3)
        if persist:
            _persist(d, payload)
        return payload
    sig_rows = sig.get("rows") or []
    buy_rows = [r for r in sig_rows if str(r.get("buy_action") or "") == "买入"]
    buy = [norm_code(r.get("code") or "") for r in buy_rows]
    # 市场宽度（文档五）：>60% 强势；30–60% 只做回踩；未知按保守档（禁突破）
    breadth = {}
    try:
        breadth = review.breadth_from_rows(sig_rows)
    except Exception as exc:  # noqa: BLE001 宽度算不出不得默认强势
        breadth = {"known": False, "state": "未知(保守=震荡)",
                   "allow_breakout": False, "allow_pullback": True,
                   "detail": f"宽度判据计算失败：{exc}（按保守档处理）"}
    payload["breadth"] = breadth
    payload["buy_count"] = len(buy)
    payload["buy_codes"] = list(buy)
    _stage("signals", t0, **{"in": len(available), "out": len(buy),
                             "dropped": max(0, len(available) - len(buy))})
    if sig.get("error"):
        notes.append(f"买点计算异常：{sig.get('error')}")

    # 6) 三步法闸（利空名单 + 威科夫窗口 + 均线）
    try:
        from core.chan.chan_blacklist_service import active_map
        blocked = active_map(d)
    except Exception:  # noqa: BLE001
        blocked = {}
    payload["blocked"] = sorted(blocked)
    gate_fn = gate or review.three_step_gate
    if gate is None:
        try:
            review.wyckoff_window_scores(buy, d)
        except Exception:  # noqa: BLE001
            pass
    name_of = {norm_code(r.get("code") or ""): r.get("name") for r in buy_rows}
    t0 = time.perf_counter()
    for c in buy:
        if c in blocked:
            payload["gate_failed"].append({
                "code": c, "name": name_of.get(c), "stage": "blacklist",
                "reason": "人工利空名单阻断（出池即剔除）"})
            continue
        try:
            g = gate_fn(c, d) or {}
        except Exception as exc:  # noqa: BLE001
            g = {"ok": False, "error": f"三步法闸计算失败：{exc}"}
        if not g.get("ok"):
            payload["gate_failed"].append({
                "code": c, "name": name_of.get(c), "stage": "three_step",
                "wyckoff_score": g.get("wyckoff_score"),
                "ma_score": g.get("ma_score"), "reason": g.get("error")})
            continue
        rec = next((r for r in buy_rows
                    if norm_code(r.get("code") or "") == c), {})
        is_breakout = "类二买" in str(rec.get("buy_signal") or "")
        if _ep_sw["market_breadth"] and (
                (is_breakout and not breadth.get("allow_breakout"))
                or (not is_breakout and not breadth.get("allow_pullback"))):
            payload["gate_failed"].append({
                "code": c, "name": name_of.get(c), "stage": "breadth",
                "reason": breadth.get("detail")})
            continue
        payload["candidates"].append({
            "code": c, "name": rec.get("name") or name_of.get(c),
            "buy_signal": rec.get("buy_signal"),
            "entry_price": rec.get("entry_price"),
            "stop_loss": rec.get("stop_loss"),
            "close": rec.get("close"),
            # 买点结构低点（信号 runner 同源输出）：建单快照 → 持仓端结构破位止损
            "buy_low": rec.get("buy_low"),
            "buy_low_source": rec.get("buy_low_source"),
            "wyckoff_score": g.get("wyckoff_score"),
            "wyckoff_window": g.get("wyckoff_window"),
            "wyckoff_window_dates": g.get("wyckoff_window_dates"),
            "wyckoff_detail": g.get("wyckoff_detail"),
            "ma_score": g.get("ma_score"),
            "minute30_ready": c not in stale30,
            "minute30_last": (minute_state_of(c, d) or {}).get("last"),
        })
    _stage("three_step", t0, **{"in": len(buy), "out": len(payload["candidates"]),
                                "dropped": max(0, len(buy) - len(payload["candidates"]))})

    payload["failures"] = failures[:200]
    payload["ok"] = True
    payload["built_at"] = datetime.now().isoformat(timespec="seconds")
    payload["elapsed_s"] = round(time.perf_counter() - t_all, 3)
    payload["notes"] = notes + [RETURN_NOTE]
    if persist:
        _persist(d, payload)
    return payload


def minute_state_of(code: str, day: str) -> Dict[str, Any]:
    """30 分钟缓存现状（薄封装，便于页面/候选记录复用同一判据）。"""
    try:
        from .chan_universe_service import minute_state
        return minute_state(code, day)
    except Exception:  # noqa: BLE001
        return {}


def chain_status(day: Optional[str] = None) -> Dict[str, Any]:
    """链路现状（页面/接口披露：本次走哪条链路、池子来源与规模）。"""
    d = _norm(day)
    payload = last_run(d) or {}
    return {
        "caliber_mode": mode(),
        "day": d,
        "legacy": {"chain": "legacy", "pool_source": "cache_files",
                   "note": ("缓存票池（冻结池，非当日全市场筛选）：仅历史回放/应急；"
                            "结果会标明链路来源，不得当作当日结果")},
        "market_first": {
            "chain": "market_first", "pool_source": "tq_full_market",
            "built_at": payload.get("built_at"),
            "ok": payload.get("ok"),
            "pool_size": payload.get("pool_size"),
            "after_liquidity": payload.get("after_liquidity"),
            "after_risk": payload.get("after_risk"),
            "available_codes": payload.get("available_codes"),
            "buy_count": payload.get("buy_count"),
            "candidates": len(payload.get("candidates") or []),
            "passed": [c.get("code") for c in (payload.get("candidates") or [])],
            "minute30": (payload.get("minute30") or {}).get("failed_count"),
            # 统一覆盖口径（池 411 口径一条，前端直接渲染，不拼算）
            "minute30_coverage": (payload.get("minute30") or {}).get("coverage"),
            "timings": payload.get("timings") or {},
            "stages": payload.get("stages") or [],
            "notes": payload.get("notes") or [],
            "error": payload.get("error"),
        },
        "note": ("默认主线＝当日全市场筛选（流动性 + 风险）→ 补日K → 补30分钟K → 三步法；"
                 "缓存票池仅历史回放/应急，结果会标明链路来源。当日链路失败时不回落缓存池："
                 "沿用上一份成功留档并标日期，无留档则不出池。"),
    }


__all__ = ["compare", "risk_gate", "screener_rows", "RETURN_NOTE",
           "mode", "market_first", "last_run", "last_success", "chain_status",
           "minute_state_of", "MODES", "submit_compare", "job_status"]
