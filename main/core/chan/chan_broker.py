"""缠论专用交易通道与账户绑定（下单 / 探测 / 守护共用同一工厂）。

前提（2026-12-01 用户口径）：缠论实盘与投资平台**共用同一套交易引擎**，
但**可以是不同的资金账户**，且风控规则完全不同（缠论只认说明书 1.02 的纪律）。

因此本模块承担三件事：

1. :func:`binding` —— 解析某引擎在缠论侧**真正生效的账户/通道身份**：
   ``chan.account.*`` 有配置就用缠论的，没有则回退平台同名通道配置，并用
   :func:`platform_scope` 给出「与平台是否同一账户」的三态判定
   （``same`` / ``different`` / ``unknown``，前端必须显示，避免把平台账户的
   持仓当缠论的）。``shared_with_platform`` 仅由该三态推导，不再独立判断。
2. :func:`make_dispatcher` —— 缠论唯一建连入口。执行（execute）、探测
   （probe）、生命周期守护（worker）**都必须走这里**，否则会出现「读 A 账户的
   持仓、往 B 账户下单」的串账户风险。
3. :func:`account_key` —— 账户指纹（不含明文账号），下单时写入命令单
   ``snapshot.account_key``，守护据此判断「提交后账户是否被换掉」，从而停下
   自动回填/追价，杜绝跨账户串单。

注意：账户不同**不构成并发理由**。交易互斥（``core/services/trade_mutex.py``）
按「引擎/鼠键占用」分档判定，与账户无关——同一台终端/同一个桥不能两个入口
同时下单。

config.chan.account（全部可缺省，缺省=回退平台配置）::

    account:
      tdx: ''                  # 通达信资金账号
      account_type: ''         # 账户类型，缺省回退 tq_trade.account_type
      ths_window_title: ''     # 同花顺窗口标题（不同窗口=不同登录账号）
      iquant_live_url: ''      # 缠论专用 QMT 真实资金桥
      iquant_simulation_url: ''
      goldminer_url: ''        # 缠论专用掘金桥（掘金账户由桥内终端登录决定）
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from core.config import load_config

logger = logging.getLogger("core.chan.broker")

#: 缠论引擎键 → 平台 dispatcher 通道名（``live_service.make_dispatcher`` 的键）。
ENGINES: Dict[str, str] = {
    "iquant": "iquant",
    "goldminer": "goldminer",
    "tdx_tq": "tdx",
    "ths_ui": "ths",
}


def _chan_cfg() -> dict:
    try:
        return (load_config() or {}).get("chan") or {}
    except Exception:  # noqa: BLE001
        return {}


def _account_cfg() -> dict:
    acc = _chan_cfg().get("account")
    return acc if isinstance(acc, dict) else {}


def default_engine() -> str:
    return str(_chan_cfg().get("default_engine") or "tdx_tq")


def default_mode() -> str:
    return str(_chan_cfg().get("execution_mode") or "live")


def _mask(value: str) -> str:
    """账号脱敏：只留后 4 位。"""
    v = str(value or "").strip()
    if not v:
        return ""
    if len(v) <= 4:
        return v
    return "*" * (len(v) - 4) + v[-4:]


def _iq_mode(mode: str) -> str:
    """QMT 双桥模式位：仅 ``live`` 走真实资金桥，未知一律仿真（同平台口径）。"""
    return "live" if str(mode or "").lower() == "live" else "simulation"


def _identity(value: str) -> str:
    """账户标识归一（仅去空白/末尾斜杠，不做任何猜测或模糊匹配）。"""
    return str(value or "").strip().rstrip("/")


def platform_scope(platform_field: str, chan_field: str,
                   platform_value: str, chan_value: str,
                   mask: bool = False) -> Dict[str, Any]:
    """「缠论账户是否与平台同一账户」的三态判定（只判定，不改下单/互斥）。

    口径（2026-12-01 用户要求）：
      - 平台侧字段与 ``chan.account`` 侧字段**都非空**时比字符串：
        相同 → ``same``；不同 → ``different``；
      - 任一方为空 → ``unknown``——TQ 不提供账号枚举，读不出客户端当前登录
        账号，只能按「可能共用」保守处理。

    返回的 ``basis`` 写明依据（哪个字段为空 / 两个值是否相等），``consequence``
    写明后果（交易互斥只防同时下单、不隔离资金与持仓），供 API/页面/校验共用
    同一份口径。值按 ``mask`` 脱敏（通达信资金账号必须脱敏；桥地址/窗口标题
    不是资金账号，可原样展示）。
    """
    p_raw = str(platform_value or "").strip()
    c_raw = str(chan_value or "").strip()
    p, c = _identity(p_raw), _identity(c_raw)
    show = _mask if mask else (lambda v: v)

    if p and c:
        state = "same" if p == c else "different"
    else:
        state = "unknown"

    if state == "same":
        label = "与平台同一账户"
        basis = ("%s 与 %s 相同（%s）：两套系统读写同一个账户"
                 % (platform_field, chan_field, show(p)))
        consequence = ("交易互斥只防两套系统同时下单，不隔离资金与持仓；"
                       "本页持仓/可用属于同一账户，平台侧任何委托都会改变缠论看到的持仓")
    elif state == "different":
        label = "已与平台隔离"
        basis = ("%s 为 %s、%s 为 %s：两个标识不同，账户已隔离"
                 % (platform_field, show(p), chan_field, show(c)))
        consequence = "两套系统读写不同账户，资金与持仓互不影响"
    else:
        missing = []
        if not p:
            missing.append("%s 为空" % platform_field)
        if not c:
            missing.append("%s 为空" % chan_field)
        label = "无法判定是否共用"
        basis = ("%s；TQ 不提供账号枚举，读不出客户端当前登录账号，"
                 "无法确认两侧是否同一账户 → 按可能共用处理"
                 % "、".join(missing or ["两侧账户标识均无法读取"]))
        consequence = ("判定依据不足：交易互斥只防同时下单，不隔离资金与持仓；"
                       "请把两侧账户都显式填成资金账号后再判定")

    return {
        "state": state,
        "label": label,
        # 兼容字段的直接来源：same→True / different→False / unknown→None
        "shared": {"same": True, "different": False, "unknown": None}[state],
        "platform_field": platform_field,
        "chan_field": chan_field,
        "platform_configured": bool(p),
        "chan_configured": bool(c),
        "platform_value": show(p),
        "chan_value": show(c),
        "basis": basis,
        "consequence": consequence,
    }


def binding(engine_key: str, mode: str = "live") -> Dict[str, Any]:
    """解析该引擎在缠论侧生效的账户/通道身份（含是否与平台共用）。

    返回 ``{engine, channel, account, account_type, label, source,
    shared_with_platform, platform_scope, key}``；``source=chan`` 表示命中了
    缠论专属配置，``platform`` 表示回退平台配置。``shared_with_platform``
    **只由** ``platform_scope.state`` 推导（same=True / different=False /
    unknown=None），不允许另行判断。未知引擎抛 ``RuntimeError``（绝不静默回退
    到别的通道）。
    """
    from core.services import live_service

    eng = str(engine_key or "")
    name = ENGINES.get(eng)
    if not name:
        raise RuntimeError("未知交易引擎：%s（可用：%s）" % (eng, "/".join(ENGINES)))
    acc = _account_cfg()

    if name == "tdx":
        plat = live_service.tq_trade_config()
        plat_account = str(plat.get("account") or "")
        own = str(acc.get("tdx") or "").strip()
        account = own or plat_account
        scope = platform_scope("平台账户", "缠论账户",
                               plat_account, own, mask=True)
        return {
            "engine": eng, "channel": name, "account": account,
            "account_type": str(acc.get("account_type") or plat.get("account_type")
                                or "stock"),
            "label": _mask(account) or "TQ 默认资金账号",
            "source": "chan" if own else "platform",
            "shared_with_platform": scope["shared"],
            "platform_scope": scope,
            "locked": bool(own),
            "key": "tdx:%s" % (account or "<tq-default>"),
        }

    if name == "ths":
        plat = live_service.ths_ui_config()
        plat_title = str(plat.get("window_title") or "")
        own = str(acc.get("ths_window_title") or "").strip()
        title = own or plat_title
        scope = platform_scope("平台交易窗口", "缠论窗口",
                               plat_title, own)
        return {
            "engine": eng, "channel": name, "account": title, "account_type": "",
            "label": title, "source": "chan" if own else "platform",
            "shared_with_platform": scope["shared"],
            "platform_scope": scope,
            "locked": bool(own),
            "key": "ths:%s" % title,
        }

    if name == "iquant":
        plat = live_service.iquant_config()
        mode_key = _iq_mode(mode)
        plat_url = str(plat.get(mode_key) or "")
        own = str(acc.get("iquant_%s_url" % mode_key) or "").strip()
        url = own or plat_url
        scope = platform_scope("iquant_bridge.%s.base_url" % mode_key,
                               "chan.account.iquant_%s_url" % mode_key,
                               plat_url, own)
        return {
            "engine": eng, "channel": name, "account": url, "account_type": "",
            "url": url,
            "label": "QMT %s" % url, "source": "chan" if own else "platform",
            "shared_with_platform": scope["shared"],
            "platform_scope": scope,
            "locked": bool(own),
            "key": "iquant:%s" % url,
        }

    plat = live_service.goldminer_config()
    plat_url = str(plat["base_url"] or "")
    own_url = str(acc.get("goldminer_url") or "").strip()
    url = own_url or plat_url
    # 掘金账户由桥进程内的终端登录决定，Core 侧无法按请求切换；缠论要独立账户
    # 只能起一个**绑定该账户的专属桥**（goldminer_url）。account_id 仅作展示。
    account_id = str(plat.get("account_id") or "")
    scope = platform_scope("goldminer.base_url",
                           "chan.account.goldminer_url", plat_url, own_url)
    return {
        "engine": eng, "channel": name, "account": account_id, "account_type": "",
        "url": url,
        "label": "掘金 %s / %s" % (url, _mask(account_id) or "默认账户"),
        "source": "chan" if own_url else "platform",
        "shared_with_platform": scope["shared"],
        "platform_scope": scope,
        "locked": bool(own_url),
        "key": "goldminer:%s" % url,
    }


def account_key(engine_key: str, mode: str = "live") -> Optional[str]:
    """账户指纹（写入命令单 snapshot，守护据此发现账户被切换）。"""
    try:
        return str(binding(engine_key, mode).get("key") or "")
    except Exception:  # noqa: BLE001
        return None


def allow_shared_platform() -> bool:
    """是否显式允许「未锁定账户 → 共用平台账户」下单（config，默认 False）。"""
    return bool(_account_cfg().get("allow_shared_platform", False))


def popup_cfg() -> Dict[str, Any]:
    """缠论通达信「弹窗填单 + 队列完整后一次『全部发送』」开关（config.chan.tdx_popup）。

    - ``enabled``（默认 True）：下单走「推送委托行 → 队列稳定后点一次底栏『全部发送』」；
      False 时退回平台口径（``tq_trade.auto_confirm_dialog`` 决定是否自动点）。
    - ``auto_send``（默认 **True**，2026-12-30 与平台 ``batch_auto`` 对齐）：
      是否由程序在队列完整后点一次底栏『全部发送』二次确认；沿用推送前清窗、
      连续两帧稳定与 fail-closed，识别不到按钮/未清空绝不逐行坐标点击。
      设为 False 时退回「只填单、人点发送」（``pending_send``）。
    - ``confirm_timeout``：自动点发送/人工确认的等待时限（秒，默认 30.0）。
    """
    raw = _chan_cfg().get("tdx_popup")
    raw = raw if isinstance(raw, dict) else {}
    try:
        timeout = float(raw.get("confirm_timeout") or 30.0)
    except (TypeError, ValueError):
        timeout = 30.0
    return {
        "enabled": bool(raw.get("enabled", True)),
        "auto_send": bool(raw.get("auto_send", True)),
        "confirm_timeout": max(3.0, timeout),
    }


def _tdx_dispatch_kwargs(cfg: Dict[str, Any], pcfg: Dict[str, Any],
                         live: bool, account_type: Any = None) -> Dict[str, Any]:
    """TDX 建连参数单一来源（校验 / 执行共用），与平台 make_dispatcher 同口径。

    2026-12-30：显式透传 ``push_mode``（默认 ``batch_auto``）与批合并窗口，
    避免缠论侧落到构造器默认的 ``serial`` 逐行档、绕过推送前清窗与一次
    『全部发送』二次确认。

    ``TdxTqDispatcher._batch_enabled()`` 要求 ``auto_confirm_dialog`` 且
    ``not manual_send``：因此 ``auto_send=True`` 时 ``manual_send=False``
    才能真启用批量链路；``auto_send=False`` 才开 ``manual_send=True``
    走「只填单、人点发送」三态与 ``pending_send``。
    """
    popup = live and bool(pcfg["enabled"])
    auto_send = bool(pcfg["auto_send"])
    return {
        "account_type": account_type if account_type is not None else cfg["account_type"],
        "price_mode": cfg["price_mode"],
        "client_path": cfg["client_path"],
        "auto_confirm_dialog": (auto_send if popup
                                else bool(cfg["auto_confirm_dialog"])),
        "confirm_timeout": pcfg["confirm_timeout"],
        "manual_send": popup and not auto_send,
        "push_mode": cfg.get("tdx_push_mode", "batch_auto"),
        "batch_quiet": cfg.get("tdx_batch_quiet_seconds", 1.5),
        "batch_max_wait": cfg.get("tdx_batch_max_wait_seconds", 30.0),
        "batch_auto_flush": True,
    }


def lock_key(engine_key: str, mode: str = "live") -> str:
    """该引擎「锁定账户」在 config.chan.account 里对应的键名。"""
    name = ENGINES.get(str(engine_key or ""))
    if name == "tdx":
        return "tdx"
    if name == "ths":
        return "ths_window_title"
    if name == "iquant":
        return "iquant_%s_url" % _iq_mode(mode)
    if name == "goldminer":
        return "goldminer_url"
    raise RuntimeError("未知交易引擎：%s（可用：%s）" % (engine_key, "/".join(ENGINES)))


# ---------------------------------------------------------------------------
# 拉取账户（从柜台/桥枚举候选）
# ---------------------------------------------------------------------------

def _http_ping(url: str, timeout: float = 2.0) -> Dict[str, Any]:
    """轻量 GET /ping（只读、短超时；失败不抛，返回可读原因）。"""
    try:
        import httpx

        r = httpx.get(str(url).rstrip("/") + "/ping", timeout=timeout,
                      trust_env=False)
        if r.status_code != 200:
            return {"reachable": False, "error": "HTTP %s" % r.status_code}
        return dict(r.json() or {}, reachable=True, error=None)
    except Exception as exc:  # noqa: BLE001
        return {"reachable": False, "error": str(exc)[:200]}


def _bridge_candidates(eng: str, name: str, mode: str) -> Dict[str, Any]:
    """桥档账户清单：桥启动时绑定唯一账户（QMT/掘金都无法按请求切账户），
    因此「候选账户」＝每条已知桥自报的 account。"""
    from core.services import live_service

    seen: Dict[str, Dict[str, Any]] = {}
    urls: List[str] = []
    if name == "iquant":
        q = live_service.iquant_config()
        urls = [q["simulation"], q["live"]]
    else:
        urls = [live_service.goldminer_config()["base_url"]]
    acc = _account_cfg()
    for key in ("iquant_live_url", "iquant_simulation_url", "goldminer_url"):
        v = str(acc.get(key) or "").strip()
        if v:
            urls.insert(0, v)

    current = binding(eng, mode)
    for url in urls:
        if not url or url in seen:
            continue
        ping = _http_ping(url)
        account = str(ping.get("account") or "")
        seen[url] = {
            "engine": eng, "channel": name,
            "account": account or (url if not ping.get("reachable") else "未知"),
            "label": "%s（%s%s）" % (
                _mask(account) or "账户未知", url,
                "" if ping.get("reachable") else "，不可达"),
            "url": url,
            "account_type": str(ping.get("account_type") or ""),
            "reachable": bool(ping.get("reachable")),
            "error": ping.get("error"),
            "selected": url == current.get("url"),
        }
    return {
        "engine": eng, "channel": name,
        "candidates": list(seen.values()),
        "current": current,
        "note": "QMT/掘金桥在启动时绑定唯一账户，Core 无法按请求切换；"
                "要换账户需启动绑定该账户的桥，再在这里选中它（写入 "
                "chan.account.%s）。" % lock_key(eng, mode),
    }


def _tdx_candidates(eng: str, mode: str) -> Dict[str, Any]:
    """通达信：TQ 无法枚举账号，只能校验「已知账号字符串」是否被柜台接受。"""
    from core.services import live_service

    plat = str(live_service.tq_trade_config().get("account") or "")
    acc = _account_cfg()
    known: List[str] = []
    for v in (str(acc.get("tdx") or "").strip(), plat):
        if v not in known:
            known.append(v)
    out: List[Dict[str, Any]] = []
    current = binding(eng, mode)
    for account in known:
        entry = {
            "engine": eng, "channel": "tdx", "account": account,
            "label": _mask(account) or "TQ 默认资金账号（未指名）",
            "account_type": current.get("account_type"),
            "reachable": None, "error": None, "selected": account == current.get("account"),
        }
        try:
            d = make_dispatcher(eng, mode, session_id=0)
            ok = bool(getattr(d, "heartbeat", lambda: False)())
            entry["reachable"] = ok
            if not ok:
                entry["error"] = str(getattr(d, "last_error", "") or "柜台未就绪")
        except Exception as exc:  # noqa: BLE001
            entry["reachable"] = False
            entry["error"] = str(exc)[:200]
        out.append(entry)
    return {
        "engine": eng, "channel": "tdx", "candidates": out, "current": current,
        "note": "通达信 TQ 不提供账号枚举（stock_account 必须显式传账号），"
                "这里只校验已知账号能否连上；新账号请手填后点「校验并锁定」。"
                "留空＝未锁定，实盘执行会被拦下。",
    }


def _ths_candidates(eng: str, mode: str) -> Dict[str, Any]:
    """同花顺：枚举桌面上的交易客户端窗口，窗口＝一个已登录账号。"""
    from core.services import live_service

    plat = str(live_service.ths_ui_config().get("window_title") or "")
    titles: List[str] = []
    err = None
    try:
        from pywinauto import Desktop  # type: ignore

        for w in Desktop(backend="win32").windows():
            try:
                t = str(w.window_text() or "").strip()
            except Exception:  # noqa: BLE001
                continue
            if t and t not in titles and ("交易" in t or "股票" in t):
                titles.append(t)
    except Exception as exc:  # noqa: BLE001
        err = str(exc)[:200]
    if plat and plat not in titles:
        titles.append(plat)
    current = binding(eng, mode)
    return {
        "engine": eng, "channel": "ths",
        "candidates": [{
            "engine": eng, "channel": "ths", "account": t, "label": t,
            "account_type": "", "reachable": None, "error": None,
            "selected": t == current.get("account"),
        } for t in titles],
        "current": current,
        "note": ("未能枚举窗口（%s）；可按配置标题手填。" % err) if err else
                "同花顺每个交易窗口对应一个已登录账号，选中即写入 "
                "chan.account.ths_window_title。",
    }


def list_accounts(engine_key: str, mode: str = "live") -> Dict[str, Any]:
    """拉取该引擎的候选账户（只读；不写配置、不下单）。"""
    eng = str(engine_key or "")
    name = ENGINES.get(eng)
    if not name:
        raise RuntimeError("未知交易引擎：%s（可用：%s）" % (eng, "/".join(ENGINES)))
    if name in ("iquant", "goldminer"):
        return _bridge_candidates(eng, name, mode)
    if name == "tdx":
        return _tdx_candidates(eng, mode)
    return _ths_candidates(eng, mode)


# ---------------------------------------------------------------------------
# 锁定账户（写入 config.chan.account）
# ---------------------------------------------------------------------------

def _yaml_scalar(value: str) -> str:
    v = str(value or "")
    return "'%s'" % v.replace("'", "''")


def _write_account_config(key: str, value: str) -> bool:
    """只改 config.chan.account.<key> 一行，保留文件其余内容与注释。

    ``core.config.save_config`` 会整份重新 dump（丢注释），这里必须走定点改写：
    用户只为锁定一个账户，不该把 config.yaml 的注释全抹掉。
    返回 True 表示定点写入成功，False 表示结构异常需回退整份保存。
    """
    from core.config import get_config_path

    path = get_config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    lines = text.splitlines(keepends=True)
    new_line = "    %s: %s\n" % (key, _yaml_scalar(value))

    chan_at = None
    for i, line in enumerate(lines):
        if line.rstrip() == "chan:":
            chan_at = i
            break
    if chan_at is None:
        return False
    # chan 块结束位置（下一个顶层键）
    end = len(lines)
    for j in range(chan_at + 1, len(lines)):
        s = lines[j]
        if s.strip() and not s.startswith((" ", "\t")):
            end = j
            break
    acc_at = None
    for j in range(chan_at + 1, end):
        if lines[j].rstrip() == "  account:":
            acc_at = j
            break
    if acc_at is None:
        # 无 account 块：在 chan: 之后插入
        lines[chan_at + 1:chan_at + 1] = ["  account:\n", new_line]
    else:
        replaced = False
        for j in range(acc_at + 1, end):
            s = lines[j]
            if not s.strip():
                continue
            indent = len(s) - len(s.lstrip(" "))
            if indent <= 2:      # account 块结束
                break
            if s.lstrip().startswith(key + ":"):
                lines[j] = new_line
                replaced = True
                break
        if not replaced:
            lines.insert(acc_at + 1, new_line)
    # 原子写（临时文件 + os.replace）：写一半崩溃不会把 config.yaml 截成空文件
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    import os

    os.replace(tmp, path)
    return True


def verify_account(engine_key: str, account: str, mode: str = "live") -> Dict[str, Any]:
    """校验一个**尚未写盘**的账户能否真正连上（只读，不写配置）。

    用户口径「手填后校验，校验通过才写盘」：绑定接口先调这里，不通过就不落盘，
    避免把打不通的账号写进 config 后每次执行才报错。
    """
    from core.services import live_service

    eng = str(engine_key or "")
    name = ENGINES.get(eng)
    if not name:
        raise RuntimeError("未知交易引擎：%s（可用：%s）" % (eng, "/".join(ENGINES)))
    value = str(account or "").strip()
    if not value:
        return {"ok": False, "engine": eng, "channel": name, "account": value,
                "error": "账号/窗口/桥地址不能为空"}
    if name in ("iquant", "goldminer"):
        ping = _http_ping(value)
        ok = bool(ping.get("reachable"))
        return {
            "ok": ok, "engine": eng, "channel": name, "account": value,
            "account_type": str(ping.get("account_type") or ""),
            "account_name": str(ping.get("account") or ""),
            "error": None if ok else "桥不可达：%s" % (ping.get("error") or "无响应"),
        }

    d = None
    try:
        if name == "tdx":
            cls = live_service.TdxTqDispatcher
            if cls is None:
                return {"ok": False, "engine": eng, "channel": name,
                        "account": value, "error": "通达信 TQ 交易通道不可用"}
            cfg = live_service.tq_trade_config()
            pcfg = popup_cfg()
            live = str(mode or "").lower() == "live"
            d = cls(account=value, **_tdx_dispatch_kwargs(cfg, pcfg, live))
        else:
            cls = live_service.ThsUiDispatcher
            if cls is None:
                return {"ok": False, "engine": eng, "channel": name,
                        "account": value, "error": "同花顺 UI 自动化依赖未安装"}
            cfg = live_service.ths_ui_config()
            d = cls(window_title=value, client_exe_path=cfg["client_exe_path"],
                    captcha_ocr=cfg["captcha_ocr"], execute_mode=cfg["execute_mode"],
                    execute_interval_seconds=cfg["execute_interval_seconds"],
                    work_dir=cfg["work_dir"], session_id=0,
                    price_mode=cfg["price_mode"])
        ok = bool(getattr(d, "heartbeat", lambda: False)())
        err = None if ok else str(getattr(d, "last_error", "") or "账号未通过柜台校验")
    except Exception as exc:  # noqa: BLE001 — 校验失败照实回，不抛给页面
        ok, err = False, str(exc)[:300]
    finally:
        # tdx 绝不 close（会退订主链行情订阅）；ths 校验实例没跑过执行器，close 安全
        if name != "tdx" and d is not None:
            try:
                d.close()
            except Exception:  # noqa: BLE001
                pass
    return {"ok": ok, "engine": eng, "channel": name, "account": value,
            "account_type": "", "error": err}


def bind_account(engine_key: str, account: str, mode: str = "live") -> Dict[str, Any]:
    """校验通过才写盘：把用户选中的账户写进 config.chan.account 并标注缠论专属。

    校验失败抛 ``ValueError``（API 转 422），**绝不落盘**——不把打不通的账号写进
    配置，避免「配好了但每次执行才报错」。
    """
    ver = verify_account(engine_key, account, mode)
    if not ver.get("ok"):
        raise ValueError("账户校验未通过，未写入配置：%s"
                         % (ver.get("error") or "未知原因"))
    key = lock_key(engine_key, mode)
    value = str(account or "").strip()
    if not _write_account_config(key, value):
        # 结构异常（文件缺失/无 chan 段）→ 回退整份保存（会丢注释，但保证生效）
        from core.config import load_config, save_config

        cfg = load_config()
        chan = cfg.setdefault("chan", {})
        if not isinstance(chan, dict):
            chan = {}
            cfg["chan"] = chan
        acc = chan.get("account")
        if not isinstance(acc, dict):
            acc = {}
            chan["account"] = acc
        acc[key] = value
        save_config(cfg)
    out = binding(engine_key, mode)
    out["verified"] = True
    out["verified_account_name"] = ver.get("account_name") or ""
    return out


def make_dispatcher(engine_key: str, mode: str = "live", session_id: int = 0):
    """缠论唯一建连入口：按解析出的账户身份构造 dispatcher。

    命中缠论专属配置时按平台同构参数自行构造；未配置（与平台共用）时直接委托
    平台工厂，保证参数不漂移。
    """
    from core.services import live_service

    b = binding(engine_key, mode)
    name = b["channel"]

    if name == "tdx":
        dis = live_service.TdxTqDispatcher
        if dis is None:
            raise RuntimeError("通达信 TQ 交易通道不可用")
        cfg = live_service.tq_trade_config()
        pcfg = popup_cfg()
        live = str(mode or "").lower() == "live"
        # 弹窗填单只作用于实盘（live）：simulation 或关闭开关时保持平台原口径
        # （auto_confirm_dialog 仍取 tq_trade 配置），绝不无声改平台行为。
        # 注意：**即使账户与平台共用**（未配置 chan.account.tdx）也必须在这里
        # 构造，不能直接委托平台工厂——平台工厂不读 chan.tdx_popup.auto_send，
        # 会把缠论侧的「人工点发送」开关绕过。参数仍全部取自同一份 tq_trade 配置，
        # 并显式透传 batch_auto 与合并窗口，与平台主链不产生漂移。
        dis = dis(account=b["account"],
                  **_tdx_dispatch_kwargs(cfg, pcfg, live, b["account_type"]))
        # 与平台工厂同口径：确认器观测（tdx_confirm/meta.txt）记录会话号。
        try:
            dis.session_id = session_id
        except Exception:  # noqa: BLE001
            pass
        return dis

    if b["source"] == "platform":
        return live_service.make_dispatcher(name, mode=mode, session_id=session_id)

    if name == "ths":
        dis = live_service.ThsUiDispatcher
        if dis is None:
            raise RuntimeError("未安装同花顺 UI 自动化依赖（pywinauto/pyperclip）")
        cfg = live_service.ths_ui_config()
        return dis(
            window_title=b["account"], client_exe_path=cfg["client_exe_path"],
            captcha_ocr=cfg["captcha_ocr"], execute_mode=cfg["execute_mode"],
            execute_interval_seconds=cfg["execute_interval_seconds"],
            work_dir=cfg["work_dir"], session_id=session_id,
            price_mode=cfg["price_mode"],
        )

    dis = live_service.HttpBridgeDispatcher
    if dis is None:
        raise RuntimeError("HttpBridgeDispatcher not available")
    if name == "goldminer":
        cfg = live_service.goldminer_config()
        return dis(
            base_url=b["url"],
            timeout=cfg["request_timeout_seconds"],
            slow_threshold=cfg["slow_response_seconds"],
            slow_warn_interval=cfg["slow_warn_interval_seconds"],
            channel="goldminer_bridge",
        )
    cfg = live_service.iquant_config()
    return dis(
        base_url=b["url"],
        timeout=cfg["request_timeout_seconds"],
        slow_threshold=cfg["slow_response_seconds"],
        slow_warn_interval=cfg["slow_warn_interval_seconds"],
        channel="iquant_bridge",
    )
