"""缠论入场口径档位（``strict`` / ``loose`` / ``doc``）的唯一出口（2026-12-02）。

三档不是「不同算法」，而是同一套判据里**哪些闸参与拦截**：
  - ``strict``（默认）：文档口径全闸生效，现状不变；
  - ``loose``：关闭六道入场闸（周线↑ / 成交额 / 结构目标位+R / 市场宽度 /
    成长股禁买线 / 同板块≤2），复现 11 月上线版「任一买点成立即买入」的出票行为；
  - ``doc``（文档口径，2026-12-19）：六道入场闸与两个减半开关沿用 ``strict`` 全开，
    **仅关闭三步法前置闸里的威科夫≥2 与均线≥5**——对应投资纪律 v1.0 文档
    （全文无「威科夫 / 评分 / 三步法」），用于对比「按文档选股」的出票差异。

**strict / loose 都不放宽三步法前置闸**（妖股 / 威科夫≥2 / 均线≥5）；``doc`` 档
是唯一关闭威科夫与均线闸的档位，妖股闸与 ATR 不可用 fail-closed 仍照旧生效。
所有档位的 ATR 止损夹取、四档仓位、单笔风险、组合级约束、三类熔断均不放宽。

与 ``chan.caliber_mode``（market_first / legacy，候选链路口径）互不相干。

热读纪律：本模块**不缓存**配置，每次判定都重新读 ``config.yaml``；切档不重启生效。
五处判定（复盘出池 / 14:30 决策 / 建单 / 回测 / 推演）必须只经本模块取开关，
禁止各自读配置——``test_chan_entry_profile.py`` 有一致性自检。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

MODES = ("strict", "loose", "doc")
DEFAULT_PROFILE = "strict"

#: 六道可关闭的入场闸（挡「买入」信号）
ENTRY_GATE_KEYS = ("weekly_trend", "amount_min", "structure_target_r",
                   "market_breadth", "growth_line", "same_sector")

#: 两个持仓期独立开关（减半类动作，不涉及止损/止盈本身）
HOLD_SWITCH_KEYS = ("time_stop", "fake_breakdown_reduce")

#: 两个三步法前置闸（威科夫≥2 / 均线≥5）。仅 doc 档关闭；strict/loose 恒开。
#: 妖股闸不属于档位开关，任何档位都生效。
THREE_STEP_KEYS = ("wyckoff_gate", "ma_gate")

#: 页面对照表用的业务化名称（不出现函数名/配置键）
GATE_LABELS: Dict[str, str] = {
    "weekly_trend": "周线↑（周线趋势转多）",
    "amount_min": "当日成交额 > 0.8 亿",
    "structure_target_r": "结构目标位 + 第一目标 R 门槛",
    "market_breadth": "市场宽度（强势 / 震荡 / 弱势）",
    "growth_line": "成长股禁买线（创业板指生命线）",
    "same_sector": "同板块 ≤ 2 只",
    "time_stop": "时间止损（到期未走强减半）",
    "fake_breakdown_reduce": "假突破减半",
    "wyckoff_gate": "威科夫评分≥2（三步法前置闸）",
    "ma_gate": "均线评分可操作≥5（三步法前置闸）",
}

#: 三档的默认开关：
#:   strict 全开；loose 关闭六道入场闸与两个减半开关；
#:   doc（文档口径）六道闸+减半沿用 strict 全开，仅关威科夫/均线两闸。
_DEFAULTS: Dict[str, Dict[str, bool]] = {
    "strict": {**{k: True for k in ENTRY_GATE_KEYS},
               **{k: True for k in HOLD_SWITCH_KEYS},
               **{k: True for k in THREE_STEP_KEYS}},
    "loose": {**{k: False for k in ENTRY_GATE_KEYS},
              **{k: False for k in HOLD_SWITCH_KEYS},
              **{k: True for k in THREE_STEP_KEYS}},
    "doc": {**{k: True for k in ENTRY_GATE_KEYS},
            **{k: True for k in HOLD_SWITCH_KEYS},
            **{k: False for k in THREE_STEP_KEYS}},
}

#: 独立开关在配置里的键名（``chan.holdings.<key>``）；缺省/None = 跟随档位默认
_HOLD_CONFIG_KEY = {
    "time_stop": "time_stop_enabled",
    "fake_breakdown_reduce": "fake_breakdown_reduce_enabled",
}

PROFILE_LABELS = {"strict": "严格口径", "loose": "宽松口径", "doc": "文档口径"}
HOLDING_NOTE = ("宽松档只关闭「入场筛选」与两个「减半提醒」；文档档（doc）则六道入场闸"
                "与两个减半提醒全部保留，仅关闭威科夫≥2 与均线≥5 两道三步法前置闸，"
                "用于复现投资纪律 v1.0 文档的选股口径。三档的 ATR 止损夹取、四档仓位、"
                "单笔风险 0.6%、组合级约束、连亏/周止损/月回撤熔断、妖股闸与 ATR 不可用 "
                "fail-closed 全部照旧生效。")


def _chan_cfg() -> Dict[str, Any]:
    """热读 ``chan`` 段；读不到返回空（由各取值函数按 fail-closed 兜底）。"""
    try:
        from core.config import load_config
        return dict((load_config() or {}).get("chan") or {})
    except Exception:  # noqa: BLE001 配置读不到不得让判定崩
        return {}


def profile() -> str:
    """当前档位（热读）。非法/缺失一律按 ``strict``（fail-closed）。"""
    raw = str(_chan_cfg().get("entry_profile") or DEFAULT_PROFILE).strip().lower()
    return raw if raw in MODES else DEFAULT_PROFILE


def profile_label(value: Optional[str] = None) -> str:
    return PROFILE_LABELS.get(value or profile(), PROFILE_LABELS[DEFAULT_PROFILE])


def _explicit_hold(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, bool]:
    """配置里**显式**写了的持仓开关（None / 缺键 = 未覆盖）。"""
    holder = (cfg if cfg is not None else _chan_cfg()).get("holdings") or {}
    out: Dict[str, bool] = {}
    if not isinstance(holder, dict):
        return out
    for key, cfg_key in _HOLD_CONFIG_KEY.items():
        if cfg_key in holder and holder[cfg_key] is not None:
            out[key] = bool(holder[cfg_key])
    return out


def switches(profile_value: Optional[str] = None) -> Dict[str, bool]:
    """本次判定真正生效的开关（档位默认 ⊕ 显式覆盖），每次调用都热读。"""
    p = profile_value if profile_value in MODES else profile()
    cfg = _chan_cfg()
    out = dict(_DEFAULTS[p])
    out.update(_explicit_hold(cfg))
    return out


def engine_gates(profile_value: Optional[str] = None) -> Dict[str, bool]:
    """转成 vendored 买点引擎认识的三个键（其余闸在服务层/回测层判定）。"""
    sw = switches(profile_value)
    return {"week": sw["weekly_trend"], "amount": sw["amount_min"],
            "targets": sw["structure_target_r"]}


def cache_tag(profile_value: Optional[str] = None) -> str:
    """缓存键标签：切档/改开关后不得命中旧结论。

    位串含六道入场闸 + 两个减半开关 + 两个三步法闸：doc 档关闭威科夫/均线时
    必须命中新结论，不能复用 strict 档缓存。
    """
    p = profile_value if profile_value in MODES else profile()
    sw = switches(p)
    bits = "".join("1" if sw[k] else "0"
                   for k in ENTRY_GATE_KEYS + HOLD_SWITCH_KEYS + THREE_STEP_KEYS)
    return f"{p}:{bits}"


def snapshot() -> Dict[str, Any]:
    """写入命令单 / 回测记录 / 复盘行的口径留痕。"""
    p = profile()
    sw = switches(p)
    cfg = _chan_cfg()
    return {
        "entry_profile": p,
        "entry_profile_label": PROFILE_LABELS[p],
        "entry_gates": {k: sw[k] for k in ENTRY_GATE_KEYS},
        "hold_switches": {k: sw[k] for k in HOLD_SWITCH_KEYS},
        "three_step_gates": {k: sw[k] for k in THREE_STEP_KEYS},
        "hold_defaults_follow_profile": _explicit_hold(cfg) == {},
        "cache_tag": cache_tag(p),
    }


def describe() -> Dict[str, Any]:
    """页面/接口展示用（含三档对照与当前生效值）。"""
    p = profile()
    sw = switches(p)
    cfg = _chan_cfg()
    explicit = _explicit_hold(cfg)
    return {
        "entry_profile": p,
        "entry_profile_label": PROFILE_LABELS[p],
        "modes": [{"key": k, "label": PROFILE_LABELS[k],
                   "defaults": dict(_DEFAULTS[k])} for k in MODES],
        "switches": sw,
        "gates": [{"key": k, "label": GATE_LABELS[k], "enabled": sw[k]}
                  for k in ENTRY_GATE_KEYS],
        "hold": [{"key": k, "label": GATE_LABELS[k], "enabled": sw[k],
                  "explicit": k in explicit} for k in HOLD_SWITCH_KEYS],
        "three_step": [{"key": k, "label": GATE_LABELS[k], "enabled": sw[k]}
                       for k in THREE_STEP_KEYS],
        "cache_tag": cache_tag(p),
        "note": HOLDING_NOTE,
    }


def _write_profile_config(value: str) -> bool:
    """定点改写 ``config.chan.entry_profile`` 一行，保留其余内容与注释。

    返回 False 表示结构异常（文件缺失 / 无 ``chan:`` 段），调用方回退整份保存。
    """
    from core.config import get_config_path

    path = get_config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    lines = text.splitlines(keepends=True)
    chan_at = None
    for i, line in enumerate(lines):
        if line.rstrip() == "chan:":
            chan_at = i
            break
    if chan_at is None:
        return False
    end = len(lines)
    for j in range(chan_at + 1, len(lines)):
        s = lines[j]
        if s.strip() and not s.startswith((" ", "\t")):
            end = j
            break
    new_line = "  entry_profile: %s\n" % value
    for j in range(chan_at + 1, end):
        if lines[j].startswith("  entry_profile:"):
            lines[j] = new_line
            break
    else:
        lines[chan_at + 1:chan_at + 1] = [
            "  # 入场口径档位：strict（默认，全闸）| loose（关闭六道入场闸与减半）"
            "| doc（文档口径：仅关威科夫/均线闸）\n",
            new_line,
        ]
    try:
        path.write_text("".join(lines), encoding="utf-8")
    except OSError:
        return False
    return True


def set_profile(db, value: str, operator: str, reason: str = "") -> Dict[str, Any]:
    """切换档位：校验 → 定点写配置 → 写审计（含 from→to）。

    只影响**新信号**；已存在的命令单快照不改，继续按建单时口径执行。
    """
    from . import chan_audit

    val = str(value or "").strip().lower()
    if val not in MODES:
        raise ValueError("未知档位：%s（可选：%s）" % (value, " / ".join(MODES)))
    old = profile()
    changed = old != val
    if changed:
        if not _write_profile_config(val):
            from core.config import load_config, save_config
            cfg = load_config()
            chan = cfg.setdefault("chan", {})
            if not isinstance(chan, dict):
                chan = {}
                cfg["chan"] = chan
            chan["entry_profile"] = val
            save_config(cfg)
        chan_audit.record(
            db, chan_audit.ACTION_ENTRY_PROFILE, chan_audit.TARGET_CONFIG, 0,
            label=f"{PROFILE_LABELS.get(old, old)} → {PROFILE_LABELS.get(val, val)}",
            operator=operator, reason=reason,
            detail={"from": old, "to": val, "scope": "仅新信号；在途单按建单时口径",
                    "switches": switches(val)},
        )
        db.commit()
    out = describe()
    out["changed"] = changed
    out["from"] = old
    out["to"] = val
    out["in_flight"] = in_flight(db)
    return out


def in_flight(db) -> Dict[str, Any]:
    """在途单口径统计：draft / approved 中沿用旧档位的命令单。

    快照没有 ``entry_profile`` 的历史单按 ``strict`` 计（当时只有严格口径）。
    """
    cur = profile()
    try:
        from core.models import ChanOrderSheet
        rows = (db.query(ChanOrderSheet)
                .filter(ChanOrderSheet.status.in_(("draft", "approved")))
                .order_by(ChanOrderSheet.trade_date.desc(), ChanOrderSheet.id.desc())
                .all())
    except Exception as exc:  # noqa: BLE001 读不到不等于没有，如实标注
        return {"known": False, "count": 0, "items": [], "current": cur,
                "reason": f"在途单口径统计失败：{exc}"}
    items: List[Dict[str, Any]] = []
    for row in rows:
        try:
            snap = json.loads(row.snapshot or "{}")
        except (TypeError, ValueError):
            snap = {}
        p = str(snap.get("entry_profile") or DEFAULT_PROFILE)
        if p == cur:
            continue
        items.append({
            "sheet_id": row.id, "code": row.code, "name": row.name,
            "trade_date": str(row.trade_date), "status": row.status,
            "signal_type": row.signal_type,
            "entry_profile": p, "entry_profile_label": PROFILE_LABELS.get(p, p),
        })
    return {
        "known": True, "count": len(items), "items": items[:50],
        "current": cur,
        "note": (f"{len(items)} 张在途单仍按建单时口径（旧档位）执行，"
                 "本次切换只对新信号生效" if items else "当前没有沿用旧口径的在途单"),
    }
