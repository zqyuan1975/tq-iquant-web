"""缠论实盘：交易引擎在线探测 + 账户持仓核对（借鉴平台 bridge-status 口径）。

平台侧（``core/services/live_service.py::bridge_status``）在会话运行中直接读引擎
内存的在线标志、最后心跳/失败时间与错误原因，未运行才查库——页面上刷不新发
探针，TDX/TQ 忙时也不会把页面拖到超时。缠论独立线**没有常驻引擎**（每次执行
现场构造 dispatcher），因此本模块自己维护一份进程内探测台账：

- :func:`probe`            对指定（引擎, 模式）发一次只读探活（heartbeat），
                           记 online / last_ok_at / last_fail_at / last_error /
                           offline_since / latency_ms；
- :func:`position_snapshot` 只读账户持仓快照（**读失败 ≠ 空仓**：失败返回
                           ``ok=False``，绝不用 0 行冒充空仓——与平台对账同一口径）；
- :func:`preflight`         下单前 fail-closed 校验：引擎离线 / 持仓未知 /
                           重复买入 / 无仓加仓 / 无仓卖出 / 超可卖数量；
- :func:`status`            只读内存台账（**绝不新发探针**），供 API 与前端展示。

刻意不做后台定时探活：tdx 探活要抢 TQ 的 P0 锁，定时扫会与主链实盘抢通道；
台账由「显式探测（页面按钮）」与「每次实盘执行前的校验」自然填充，页面在
状态上标注「上次探测 N 秒前」，过期即视为需要重新探测。

红线：全程只读（heartbeat + 持仓查询），不下单、不撤单、不改账；
tdx_tq 通道**绝不调用** ``close()``（会退订主链全部 TQ 行情订阅）。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from core.config import load_config

logger = logging.getLogger("core.chan.engine_probe")

#: 探测台账键：(引擎, 模式)。模式影响桥 URL（live=真实资金桥 / 其余=仿真桥）。
_STATE: Dict[Tuple[str, str], Dict[str, Any]] = {}
_POS: Dict[Tuple[str, str], Dict[str, Any]] = {}
#: 账户资产台账（只读）：总资产/可用/市值 + 读取时刻，供页面与失败原因展示。
_ASSET: Dict[Tuple[str, str], Dict[str, Any]] = {}
_LOCK = threading.Lock()

#: 桥探活失败分类 → 可读原因（与 HttpBridgeDispatcher.heartbeat 的 last_probe_error 同源）。
_BRIDGE_ERROR_TEXT = {
    "refused": "桥端口无监听（桥进程未启动）",
    "timeout": "桥端口可连但无响应（桥进程卡在阻塞查询）",
    "protocol": "有 HTTP 应答但不是桥协议（版本不符或桥内异常）",
    "unreachable": "桥网络不可达",
}

#: 引擎离线时给命令单的可读兜底文案（各通道自有 last_error 时优先用它）。
_OFFLINE_TEXT = {
    "tdx_tq": "通达信 TQ 交易未就绪（客户端未启动或资金账号未登录）",
    "ths_ui": "同花顺交易客户端不可用（窗口未找到或已退出登录）",
    "iquant": "QMT 桥未响应",
    "goldminer": "掘金桥未响应",
}


def _chan_cfg() -> dict:
    try:
        return (load_config() or {}).get("chan") or {}
    except Exception:  # noqa: BLE001
        return {}


def preflight_enabled() -> bool:
    """执行前校验总开关（config chan.preflight_enabled，默认开＝fail-closed）。"""
    return bool(_chan_cfg().get("preflight_enabled", True))


def position_check_enabled() -> bool:
    """账户持仓存在性核对开关（config chan.preflight_position_check，默认开）。"""
    return bool(_chan_cfg().get("preflight_position_check", True))


def _allow_shared() -> bool:
    """是否显式允许未锁定账户共用平台账户（config chan.account.allow_shared_platform）。"""
    try:
        from .chan_broker import allow_shared_platform
        return bool(allow_shared_platform())
    except Exception:  # noqa: BLE001
        return False


def default_engine() -> str:
    return str(_chan_cfg().get("default_engine") or "tdx_tq")


def default_mode() -> str:
    return str(_chan_cfg().get("execution_mode") or "live")


def _key(engine: str, mode: str) -> Tuple[str, str]:
    return (str(engine or ""), str(mode or "live"))


def _blank_state(engine: str, mode: str) -> Dict[str, Any]:
    return {
        "engine": engine, "mode": mode,
        "online": None,
        "checked_at": None,
        "last_ok_at": None,
        "last_fail_at": None,
        "last_error": None,
        "offline_since": None,
        "latency_ms": None,
    }


def _now() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


def _iso(dt: Optional[datetime]) -> Optional[str]:
    """上海墙钟 naive → 显式 +08:00（前端统一按 Asia/Shanghai 展示）。"""
    if dt is None:
        return None
    from datetime import timedelta, timezone
    return dt.replace(tzinfo=timezone(timedelta(hours=8))).isoformat()


def _age_seconds(dt: Optional[datetime], now: datetime) -> Optional[float]:
    if dt is None:
        return None
    return round(max((now - dt).total_seconds(), 0.0), 1)


def reset() -> None:
    """清空探测台账（仅测试使用）。"""
    with _LOCK:
        _STATE.clear()
        _POS.clear()
        _ASSET.clear()


# ---------------------------------------------------------------------------
# 台账读写
# ---------------------------------------------------------------------------

def record_probe(engine: str, mode: str, online: bool,
                 error: Optional[str] = None, latency_ms: Optional[float] = None,
                 at: Optional[datetime] = None) -> Dict[str, Any]:
    """写入一次探活结果（供执行前校验与显式探测共用，同一台账）。"""
    eng, md = _key(engine, mode)
    now = at or _now()
    with _LOCK:
        st = _STATE.setdefault((eng, md), _blank_state(eng, md))
        st["checked_at"] = now
        st["latency_ms"] = None if latency_ms is None else round(latency_ms, 1)
        if online:
            st["online"] = True
            st["last_ok_at"] = now
            st["last_error"] = None
            st["offline_since"] = None
        else:
            st["online"] = False
            st["last_fail_at"] = now
            st["last_error"] = str(error or "引擎无响应")
            if st["offline_since"] is None:
                st["offline_since"] = now
        return dict(st)


def _probe_error_text(engine: str, dispatcher) -> str:
    """探活失败原因：优先通道自述（桥分级 / TQ last_error），否则用通道兜底文案。"""
    probe_err = str(getattr(dispatcher, "last_probe_error", "") or "")
    if probe_err:
        return _BRIDGE_ERROR_TEXT.get(probe_err, "桥探活失败（%s）" % probe_err)
    detail = str(getattr(dispatcher, "last_error", "") or "").strip()
    if detail:
        return detail
    return _OFFLINE_TEXT.get(str(engine), "引擎无响应")


def _build_dispatcher(engine: str, mode: str):
    """按缠论引擎键构造临时 dispatcher（与执行链同一工厂＝同一账户绑定）。"""
    from .chan_broker import make_dispatcher
    from .chan_execution_service import ALLOWED_ENGINES

    if str(engine) not in ALLOWED_ENGINES:
        raise RuntimeError("不支持的引擎 %s（可选 %s）"
                           % (engine, sorted(ALLOWED_ENGINES)))
    return make_dispatcher(str(engine), mode=mode, session_id=0)


def _safe_close(engine: str, dispatcher) -> None:
    """临时 dispatcher 收尾。

    tdx_tq 绝不 close（``TdxTqDispatcher.close`` 会整表退订主链 TQ 行情订阅）；
    其余通道 close 只释放自身句柄/线程，探测后必须调用（THS file 模式否则会
    在 data/ths/0 挂一个消费 orders 的后台线程）。
    """
    if str(engine) == "tdx_tq" or dispatcher is None:
        return
    close = getattr(dispatcher, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:  # noqa: BLE001 — 收尾失败不影响探测结论
        logger.debug("probe dispatcher close failed (%s)", engine, exc_info=True)


# ---------------------------------------------------------------------------
# 探活
# ---------------------------------------------------------------------------

def probe(engine: str, mode: str = "live",
          dispatcher: Any = None) -> Dict[str, Any]:
    """只读探活一次并写台账，返回台账快照（含 online 与可读失败原因）。

    ``dispatcher`` 由调用方注入时（执行链已构造的实例）直接复用，不重复构造、
    不 close（生命周期归调用方）；未注入时临时构造并在安全通道上收尾。
    """
    eng, md = _key(engine, mode)
    owned = dispatcher is None
    started = time.monotonic()
    online = False
    error = None
    try:
        if owned:
            dispatcher = _build_dispatcher(eng, md)
        heartbeat = getattr(dispatcher, "heartbeat", None)
        if heartbeat is None:
            raise RuntimeError("通道不支持心跳探测")
        online = bool(heartbeat())
        if not online:
            error = _probe_error_text(eng, dispatcher)
    except Exception as exc:  # noqa: BLE001 — 探测失败一律记台账，绝不抛给页面/下单链
        online = False
        error = "引擎探测失败：%s" % exc
    finally:
        if owned:
            _safe_close(eng, dispatcher)
    latency = (time.monotonic() - started) * 1000.0
    st = record_probe(eng, md, online, error=error, latency_ms=latency)
    logger.info("chan engine probe %s/%s → %s%s", eng, md,
                "online" if online else "offline",
                "" if online else ("（%s）" % error))
    return _state_view(st)


def _state_view(st: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _now()
    return {
        "engine": st.get("engine"), "mode": st.get("mode"),
        "online": st.get("online"),
        "checked_at": _iso(st.get("checked_at")),
        "last_heartbeat_at": _iso(st.get("last_ok_at")),
        "last_failure_at": _iso(st.get("last_fail_at")),
        "last_error": st.get("last_error"),
        "offline_since": _iso(st.get("offline_since")),
        "latency_ms": st.get("latency_ms"),
        "age_seconds": _age_seconds(st.get("checked_at"), now),
    }


# ---------------------------------------------------------------------------
# 账户持仓快照
# ---------------------------------------------------------------------------

def _normalize_positions(rows: Any) -> List[Dict[str, Any]]:
    """通道持仓行 → [{code, volume, available, cost}]（只保留 6 位代码且数量 > 0）。"""
    out: List[Dict[str, Any]] = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        code = "".join(ch for ch in str(r.get("instrument") or "") if ch.isdigit())[:6]
        if len(code) != 6:
            continue
        try:
            volume = int(r.get("volume") or 0)
            available = int(r.get("available") if r.get("available") is not None
                            else volume)
            cost = float(r.get("cost") or 0)
        except (TypeError, ValueError):
            continue
        if volume <= 0:
            continue
        out.append({"code": code, "volume": volume,
                    "available": max(available, 0), "cost": round(cost, 3)})
    return out


def record_positions(engine: str, mode: str, ok: bool,
                     rows: Optional[List[Dict[str, Any]]] = None,
                     error: Optional[str] = None,
                     at: Optional[datetime] = None) -> Dict[str, Any]:
    eng, md = _key(engine, mode)
    now = at or _now()
    with _LOCK:
        prev = _POS.get((eng, md)) or {}
        if ok:
            entry = {"ok": True, "at": now, "last_ok_at": now,
                     "rows": list(rows or []), "error": None}
        else:
            # 读失败不覆盖上次成功的行与时间（页面标注「上次成功」），
            # 绝不用一次失败把账户持仓抹成 0（平台对账同一纪律）。
            entry = {"ok": False, "at": now,
                     "last_ok_at": prev.get("last_ok_at"),
                     "rows": prev.get("rows") if prev.get("ok") else [],
                     "error": str(error or "账户持仓读取失败")}
        _POS[(eng, md)] = entry
        return dict(entry)


def cached_positions(engine: str, mode: str = "live") -> Dict[str, Any]:
    """读**已缓存**的持仓快照（不连柜台、不探测），供监控页 15s 轮询使用。

    返回 ``{ok, rows, at, age_seconds, error}``；从未成功读过时 ``ok=False``，
    调用方据此返回 null 而不是 0（读不到 ≠ 空仓）。
    """
    eng, md = _key(engine, mode)
    with _LOCK:
        entry = dict(_POS.get((eng, md)) or {})
    if not entry or not entry.get("ok"):
        return {"ok": False, "rows": [], "at": _iso(entry.get("at")),
                "age_seconds": _age_seconds(entry.get("at"), _now()),
                "error": entry.get("error")}
    return {"ok": True, "rows": list(entry.get("rows") or []),
            "at": _iso(entry.get("at")),
            "age_seconds": _age_seconds(entry.get("at"), _now()),
            "error": None}


def position_snapshot(engine: str, mode: str = "live",
                      dispatcher: Any = None) -> Dict[str, Any]:
    """只读账户持仓并写快照台账。

    返回 ``{ok, rows, count, error, at, age_seconds}``；``ok=False`` 表示**状态
    未知**（桥离线 / TQ 查询失败 / 通道返回 None），与「真空仓（ok=True, count=0）」
    严格区分——下单前校验据此 fail-closed。
    """
    eng, md = _key(engine, mode)
    owned = dispatcher is None
    try:
        if owned:
            dispatcher = _build_dispatcher(eng, md)
        query = getattr(dispatcher, "query_positions", None)
        if query is None:
            raise RuntimeError("通道不支持持仓查询")
        rows = query()
        if rows is None:
            raise RuntimeError(str(getattr(dispatcher, "last_error", "") or "")
                               or "持仓查询无返回（读失败 ≠ 空仓）")
        parsed = _normalize_positions(rows)
        if not parsed and str(eng) in ("iquant", "goldminer"):
            # 桥的 /positions 失败时回 {"ok": false}（无 data），经 dispatcher 归一后
            # 与「真空仓」同为 []。空表再补一次 /ping：桥在两次调用间死掉/卡住必须
            # 判未知，绝不能当空仓放行（否则 OPEN 会重复买入）。
            hb = getattr(dispatcher, "heartbeat", None)
            if hb is not None and not bool(hb()):
                raise RuntimeError("空持仓回读后桥探活失败（%s）——本次读数不可信"
                                   % _probe_error_text(eng, dispatcher))
        st = record_positions(eng, md, True, rows=parsed)
    except Exception as exc:  # noqa: BLE001 — 读失败转 ok=False，绝不冒充空仓
        st = record_positions(eng, md, False, error=str(exc))
    finally:
        if owned:
            _safe_close(eng, dispatcher)
    return _positions_view(st)


def _positions_view(st: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _now()
    rows = list(st.get("rows") or [])
    return {
        "ok": bool(st.get("ok")),
        "at": _iso(st.get("at")),
        "last_ok_at": _iso(st.get("last_ok_at")),
        "age_seconds": _age_seconds(st.get("last_ok_at"), now),
        "count": len(rows) if st.get("last_ok_at") else None,
        "rows": rows,
        "error": st.get("error"),
    }


# ---------------------------------------------------------------------------
# 账户资产快照（只读）
# ---------------------------------------------------------------------------

_ASSET_FIELDS = ("total_asset", "available", "market_value", "balance", "frozen")


def _normalize_asset(dispatcher, engine: str) -> Dict[str, Any]:
    """通道资产 → {total_asset, available, market_value, balance, frozen}。

    与平台 ``account_preview_by_engine`` 同源：tdx/桥用 ``get_asset``，同花顺用
    ``get_account``（返回行列表）。读不到资产时抛异常——**绝不返回全 0 冒充**。
    """
    row: Any = None
    getter = getattr(dispatcher, "get_asset", None)
    if callable(getter):
        row = getter()
    else:
        get_acc = getattr(dispatcher, "get_account", None)
        if callable(get_acc):
            rows = get_acc()
            if rows is None:
                raise RuntimeError(str(getattr(dispatcher, "last_error", "") or "")
                                   or "账户资产查询无返回（读失败 ≠ 零资产）")
            row = rows[0] if isinstance(rows, list) and rows else {}
    if not isinstance(row, dict) or not row:
        raise RuntimeError(str(getattr(dispatcher, "last_error", "") or "")
                           or "通道未返回账户资产（客户端未登录/桥未运行）")

    def num(*keys):
        for k in keys:
            v = row.get(k)
            if v is None:
                continue
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return None

    out = {
        "total_asset": num("total_asset", "total_assets", "Asset", "Zzc"),
        "available": num("available", "cash", "Cash", "Kyzj", "EnableBalance"),
        "market_value": num("market_value", "MarketValue", "Cszsz", "Gpszsz"),
        "balance": num("balance", "Balance", "Zye"),
        "frozen": num("frozen", "frozen_cash", "TotalFreeze", "Djzj"),
    }
    if (out["market_value"] is None and out["total_asset"] is not None
            and out["available"] is not None):
        out["market_value"] = round(out["total_asset"] - out["available"], 2)
    if out["total_asset"] is None and out["available"] is None:
        raise RuntimeError("通道返回的账户资产缺少总资产/可用资金字段（字段：%s）"
                           % ", ".join(sorted(map(str, row.keys())))[:120])
    return out


def record_assets(engine: str, mode: str, ok: bool,
                  row: Optional[Dict[str, Any]] = None,
                  error: Optional[str] = None,
                  at: Optional[datetime] = None) -> Dict[str, Any]:
    """写入资产台账；读失败保留上次成功的数字与时间（页面标注「上次」）。"""
    eng, md = _key(engine, mode)
    now = at or _now()
    with _LOCK:
        prev = _ASSET.get((eng, md)) or {}
        if ok:
            entry = {"ok": True, "at": now, "last_ok_at": now, "error": None}
            for k in _ASSET_FIELDS:
                entry[k] = (row or {}).get(k)
        else:
            entry = {"ok": False, "at": now,
                     "last_ok_at": prev.get("last_ok_at"),
                     "error": str(error or "账户资产读取失败")}
            for k in _ASSET_FIELDS:
                entry[k] = prev.get(k)
        _ASSET[(eng, md)] = entry
        return dict(entry)


def cached_assets(engine: str, mode: str = "live") -> Dict[str, Any]:
    """读已缓存的资产快照（不连柜台），供状态视图使用。"""
    eng, md = _key(engine, mode)
    with _LOCK:
        entry = dict(_ASSET.get((eng, md)) or {})
    return _assets_view(entry)


def asset_snapshot(engine: str, mode: str = "live",
                   dispatcher: Any = None) -> Dict[str, Any]:
    """只读账户资产并写台账（与持仓快照同一纪律：读失败 ≠ 零资产）。"""
    eng, md = _key(engine, mode)
    owned = dispatcher is None
    try:
        if owned:
            dispatcher = _build_dispatcher(eng, md)
        st = record_assets(eng, md, True, row=_normalize_asset(dispatcher, eng))
    except Exception as exc:  # noqa: BLE001 — 读失败转 ok=False，绝不冒充零资产
        st = record_assets(eng, md, False, error=str(exc))
    finally:
        if owned:
            _safe_close(eng, dispatcher)
    return _assets_view(st)


def _assets_view(st: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _now()
    return {
        "ok": bool(st.get("ok")),
        "at": _iso(st.get("at")),
        "last_ok_at": _iso(st.get("last_ok_at")),
        "age_seconds": _age_seconds(st.get("last_ok_at"), now),
        "total_asset": st.get("total_asset"),
        "available": st.get("available"),
        "market_value": st.get("market_value"),
        "balance": st.get("balance"),
        "frozen": st.get("frozen"),
        "error": st.get("error"),
    }


# ---------------------------------------------------------------------------
# 下单前校验（fail-closed）
# ---------------------------------------------------------------------------

_BUY_TYPES = ("OPEN", "ADD")


def _find(rows: List[Dict[str, Any]], code6: str) -> Optional[Dict[str, Any]]:
    for r in rows or []:
        if r.get("code") == code6:
            return r
    return None


def _block(rule: str, error: str, detail: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": False, "rule": rule, "error": error, "detail": detail}


def _scope_suffix(account: Optional[Dict[str, Any]]) -> str:
    """账户归属后缀：只用三态判定，不再按 source/shared 旁路判断。

    same → 与平台同一账户；different → 账户已隔离；unknown → 无法判定是否共用。
    """
    state = ((account or {}).get("platform_scope") or {}).get("state")
    if state == "same":
        return "（与平台同一账户）"
    if state == "different":
        return "（账户已隔离）"
    return "（是否与平台共用无法判定）"


def account_gate(engine: str, mode: str = "live",
                 account: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """账户锁定闸（不建连、不查柜台）：解析失败/为空/未锁定 → 一律拒绝。

    2026-12-01 修复 fail-open：此前 ``binding`` 抛异常时被吞成 ``{}``，而
    ``if acct and not acct.get("locked")`` 对空 dict 直接跳过判定 → 账户解析
    失败反而放行，等于「系统猜一个账户下单」。现在按 fail-closed 口径：
      - 解析抛异常 → 拒绝（rule=account_unknown，原因含异常原文）；
      - 解析为空 dict → 拒绝（不能确认落在哪个账户）；
      - 未显式锁定且未允许共用 → 拒绝（沿用原规则 account_unlocked）。
    """
    acct = account
    if acct is None:
        try:
            from .chan_broker import binding
            acct = binding(engine, mode)
        except Exception as exc:  # noqa: BLE001
            return _block(
                "account_unknown",
                "缠论账户解析异常：%s——无法确认下单落在哪个账户，"
                "已拒绝下单。请检查账户设置后到页面「拉取账户」重新锁定"
                % exc, {"account": None})
    if not acct:
        return _block(
            "account_unknown",
            "缠论账户未配置：拿不到账户/通道标识就无法确认下单账户，"
            "已拒绝下单——请到页面「拉取账户」选中或手填后重试", {"account": {}})
    if not acct.get("locked") and not _allow_shared():
        return _block(
            "account_unlocked",
            "缠论账户未锁定：当前会落到平台那个账户 (%s)，按「账户由用户显式锁定、"
            "系统不猜」的规则已拒绝下单——请在页面「拉取账户」选中或手填后重试；"
            "确认要共用平台账户请显式开启「允许共用平台账户」"
            % ((acct or {}).get("label") or "未知"),
            {"account": acct})
    return {"ok": True, "rule": None, "error": None, "detail": {"account": acct}}


def preflight(engine: str, mode: str, code: str, signal_type: str, quantity: int,
              dispatcher: Any = None,
              account: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """下单前 fail-closed 校验：引擎在线 + 账户持仓事实。

    - 引擎离线 / 未知 → 拒绝（原因取通道自述，命令单可见）；
    - 持仓读取失败 → 拒绝（不拿「零持仓」当事实）；
    - OPEN 而账户已有该标的 → 拒绝（重复买入）；ADD 而账户无该标的 → 拒绝（无仓可加）；
    - REDUCE/CLOSE 可卖不足 → 拒绝（无仓卖出 / 超可卖数量 / T+1 锁定）。
    关闭 ``chan.preflight_position_check`` 时只做引擎探活，跳过持仓比对。

    ``account`` 是 ``chan_broker.binding`` 的账户绑定快照，仅用于在原因里写清
    「核对的是哪个账户」（用户必须能一眼看出不是平台那个账户）；不传则自行解析。
    """
    code6 = str(code or "")[:6]
    acct = account
    if acct is None:
        try:
            from .chan_broker import binding
            acct = binding(engine, mode)
        except Exception:  # noqa: BLE001
            acct = {}
    acct_text = "账户 %s%s" % (
        (acct or {}).get("label") or "未知",
        _scope_suffix(acct))
    detail: Dict[str, Any] = {"engine": None, "positions": None, "position": None,
                              "account": acct}

    # 账户锁定闸（2026-12-01）：账户必须由用户显式锁定，系统不猜。
    gate = account_gate(engine, mode, acct)
    if not gate.get("ok"):
        gate["detail"] = dict(gate.get("detail") or {},
                              engine=None, positions=None, position=None)
        return gate

    engine_state = probe(engine, mode, dispatcher=dispatcher)
    detail["engine"] = engine_state
    if engine_state.get("online") is not True:
        reason = engine_state.get("last_error") or _OFFLINE_TEXT.get(
            str(engine), "引擎无响应")
        return _block(
            "engine_offline",
            "引擎离线（%s）：%s——已拒绝下单，"
            "恢复通道后重新执行" % (acct_text, reason), detail)

    if not position_check_enabled():
        return {"ok": True, "rule": None, "error": None,
                "detail": dict(detail, position_check="disabled")}

    snap = position_snapshot(engine, mode, dispatcher=dispatcher)
    detail["positions"] = {k: v for k, v in snap.items() if k != "rows"}
    if not snap.get("ok"):
        return _block(
            "positions_unknown",
            "%s 持仓状态未知：%s——无法核对持仓/可卖数量，已拒绝下单"
            % (acct_text, snap.get("error") or "持仓读取失败"), detail)

    row = _find(snap.get("rows") or [], code6)
    detail["position"] = row
    is_buy = str(signal_type or "").upper() in _BUY_TYPES
    stype = str(signal_type or "").upper()
    qty = int(quantity or 0)

    if is_buy:
        if stype == "OPEN" and row and int(row.get("volume") or 0) > 0:
            return _block(
                "duplicate_buy",
                "%s 已有 %s 持仓 %d 股（可卖 %d 股），OPEN（建仓）会重复买入——"
                "请改用 ADD/加仓，或人工核对后调整信号"
                % (acct_text, code6, int(row["volume"]),
                   int(row.get("available") or 0)), detail)
        if stype == "ADD" and not row:
            return _block(
                "no_position_to_add",
                "%s 无 %s 持仓，ADD（加仓）无仓可加——请改用 OPEN 建仓，"
                "或人工核对账户实际持仓" % (acct_text, code6), detail)
        return {"ok": True, "rule": None, "error": None, "detail": detail}

    available = int((row or {}).get("available") or 0)
    volume = int((row or {}).get("volume") or 0)
    if available <= 0:
        return _block(
            "no_sellable_position",
            "%s 的 %s 可卖 0 股（持仓 %d 股，可能 T+1 锁定或已清仓）——拒绝卖出"
            % (acct_text, code6, volume), detail)
    if qty > available:
        return _block(
            "sell_exceeds_available",
            "卖出 %d 股超过 %s 可卖 %d 股（持仓 %d 股）——拒绝下单"
            % (qty, acct_text, available, volume), detail)
    return {"ok": True, "rule": None, "error": None, "detail": detail}


# ---------------------------------------------------------------------------
# 只读视图（API / 前端）
# ---------------------------------------------------------------------------

def _engines() -> List[str]:
    from .chan_execution_service import ALLOWED_ENGINES
    return list(ALLOWED_ENGINES)


def _bindings(mode: str) -> Dict[str, Dict[str, Any]]:
    """各引擎的账户绑定（下单/探测/守护同一解析；解析失败不阻断展示）。"""
    from .chan_broker import binding
    out: Dict[str, Dict[str, Any]] = {}
    for eng in _engines():
        try:
            out[eng] = binding(eng, mode)
        except Exception as exc:  # noqa: BLE001
            out[eng] = {
                "engine": eng, "label": "未知（%s）" % exc,
                "source": "unknown", "shared_with_platform": None,
                "platform_scope": {
                    "state": "unknown", "label": "无法判定是否共用",
                    "shared": None, "platform_field": None, "chan_field": None,
                    "platform_configured": None, "chan_configured": None,
                    "platform_value": "", "chan_value": "",
                    "basis": "账户解析失败：%s（无法确认与平台是否同一账户）" % exc,
                    "consequence": "判定依据不足：交易互斥只防同时下单，"
                                   "不隔离资金与持仓",
                },
                "locked": False,
                "key": None}
    return out


def status(mode: Optional[str] = None) -> Dict[str, Any]:
    """探测台账只读视图：**不新发探针、不查库**（页面刷新不会卡通道）。

    未探测过的引擎返回 ``online=None``（前端显示「未知」）。
    """
    md = str(mode or default_mode())
    now = _now()
    engines = _engines()
    binds = _bindings(md)
    with _LOCK:
        views = []
        for eng in engines:
            st = dict(_STATE.get((eng, md)) or _blank_state(eng, md))
            pos = dict(_POS.get((eng, md)) or {"ok": False, "at": None,
                                               "rows": [], "error": None})
            asset = dict(_ASSET.get((eng, md)) or {"ok": False, "at": None})
            view = _state_view(st, now)
            view["positions"] = _positions_view(pos, now)
            view["assets"] = _assets_view(asset, now)
            view["account"] = binds.get(eng)
            views.append(view)
    return {
        "mode": md,
        "default_engine": default_engine(),
        "engines": views,
        "preflight": {"enabled": preflight_enabled(),
                      "position_check": position_check_enabled()},
    }


def probe_with_positions(engine: str, mode: Optional[str] = None) -> Dict[str, Any]:
    """显式探测（页面按钮）：探活 + 一次账户资产/持仓快照，返回该引擎完整状态。

    三者复用同一个 dispatcher（一次建连，避免重复抢 TQ 锁）；构造失败时交给
    各步骤自行记录失败原因，页面仍能看到「离线 + 原因」而不是空白。
    """
    md = str(mode or default_mode())
    eng = str(engine or default_engine())
    dispatcher = None
    try:
        dispatcher = _build_dispatcher(eng, md)
    except Exception:  # noqa: BLE001 — 失败由 probe/资产/持仓各自记台账
        dispatcher = None
    try:
        engine_state = probe(eng, md, dispatcher=dispatcher)
        positions = position_snapshot(eng, md, dispatcher=dispatcher)
        assets = asset_snapshot(eng, md, dispatcher=dispatcher)
    finally:
        if dispatcher is not None:
            _safe_close(eng, dispatcher)
    return dict(engine_state, positions=positions, assets=assets, mode=md,
                account=_bindings(md).get(eng))
