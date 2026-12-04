"""缠论 30 分钟确认口径（``chan.confirm_mode``）的唯一出口（2026-12-04）。

**一个开关、两处生效**：实盘 14:30 建单轮次与复盘/回测都只经本模块取口径，
因此「复盘选哪种口径，实盘就自动哪种」是继承关系而不是两套配置——没有各配一份
的可能（``test_chan_confirm_mode.py`` 有一致性自检）。

四种口径（判据都只用 ≤14:30 的已闭合 30 分钟根，15:00 根永不参与；成交窗口
统一 14:31–14:50）：

  * ``last_bar``（默认，现状）：只看 14:30 那一根，且金叉必须是**当根上穿**
    （``dif[-2]<=dea[-2] and dif[-1]>dea[-1]``）。全市场命中率约 1.8%；
  * ``any_bar``：10:00…14:30 逐根判，**任一根**当根上穿+底分型即算数，首个
    命中根留档；命中后不再复核（中间死叉也不撤销）；
  * ``state_bar``：只认 14:30 那一根，但金叉按**状态**判（``dif[-1]>dea[-1]``，
    即金叉后未死叉）。全市场命中率约 26.7%；
  * ``alive_bar``：盘中 10:00…14:30 出现过一次「当根上穿+底分型」，且 14:30
    收线时仍是金叉状态 + 底分型。对应「成立→消失→又成立，只要 14:30 还成立」。

``last_bar`` 是历史默认，切档不改变它的语义；非法/缺失一律回落它（fail-closed）。
热读纪律：本模块**不缓存**配置，每次判定都重新读 ``config.yaml``，切换不重启生效。
"""
from __future__ import annotations

from typing import Any, Dict

MODES = ("last_bar", "any_bar", "state_bar", "alive_bar")
DEFAULT_MODE = "last_bar"

LABELS: Dict[str, str] = {
    "last_bar": "只认 14:30 单根（严格）",
    "any_bar": "盘中任一根成立",
    "state_bar": "14:30 状态确认",
    "alive_bar": "盘中成立 + 14:30 仍在",
}

#: 页面用的业务化说明（不出现函数名）；键序即页面展示顺序
DESCRIPTIONS: Dict[str, str] = {
    "last_bar": "只看 14:30 那根 30 分钟收线，且 MACD 金叉必须出现在这一根上"
                "（当根上穿）。最严格，实测命中率约 1.8%。",
    "any_bar": "10:00 到 14:30 逐根判，任一根出现「金叉当根 + 底分型」即算数，"
               "之后不再复核（中间死叉也不撤销）。",
    "state_bar": "只看 14:30 那根，金叉按状态判：14:30 时 DIF 仍在 DEA 上方"
                 "（金叉后未死叉）且底分型为底即算。实测约 26.7%。",
    "alive_bar": "10:00 到 14:30 期间出现过一次「金叉当根 + 底分型」，"
                 "且 14:30 收线时仍是 DIF>DEA + 底分型即算。允许成立→消失→又成立。",
}

#: 口径影响面说明（页脚常驻）
SCOPE_NOTE = ("这是**全局开关**：复盘（含历史复核重算）与实盘 14:30 建单轮次读同"
              "一份配置、同一份判据。在复盘页切换＝同时切换实盘下一轮的口径；"
              "已有命令单按建单时口径执行，不受影响。只改「入场确认」，"
              "不改三步法前置闸、仓位、止损止盈与熔断。")


def _chan_cfg() -> Dict[str, Any]:
    try:
        from core.config import load_config
        return dict((load_config() or {}).get("chan") or {})
    except Exception:  # noqa: BLE001 配置读不到不得让判定崩
        return {}


def mode() -> str:
    """当前口径（热读）。非法/缺失一律回落 ``last_bar``（fail-closed）。"""
    raw = str(_chan_cfg().get("confirm_mode") or DEFAULT_MODE).strip()
    return raw if raw in MODES else DEFAULT_MODE


def mode_label(value: str = "") -> str:
    return LABELS.get(value or mode(), LABELS[DEFAULT_MODE])


def describe() -> Dict[str, Any]:
    cur = mode()
    return {
        "confirm_mode": cur,
        "confirm_mode_label": LABELS[cur],
        "modes": [{"key": k, "label": LABELS[k], "description": DESCRIPTIONS[k],
                   "current": k == cur} for k in MODES],
        "options": list(MODES),
        "scope_note": SCOPE_NOTE,
        "inherited_by_live": True,
    }


def _write_mode_config(value: str) -> bool:
    """定点改写 ``config.chan.confirm_mode`` 一行，保留其余内容与注释。"""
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
    new_line = "  confirm_mode: %s\n" % value
    for j in range(chan_at + 1, end):
        if lines[j].startswith("  confirm_mode:"):
            lines[j] = new_line
            break
    else:
        for j in range(chan_at + 1, end):
            if lines[j].startswith("  entry_profile:"):
                lines[j + 1:j + 1] = [
                    "  # 30分钟确认口径：last_bar（默认）| any_bar | state_bar | alive_bar\n",
                    new_line,
                ]
                break
        else:
            lines[chan_at + 1:chan_at + 1] = [
                "  # 30分钟确认口径：last_bar（默认）| any_bar | state_bar | alive_bar\n",
                new_line,
            ]
    try:
        path.write_text("".join(lines), encoding="utf-8")
    except OSError:
        return False
    return True


def set_mode(db, value: str, operator: str, reason: str = "") -> Dict[str, Any]:
    """切换口径：校验 → 定点写配置 → 写审计（含 from→to）。

    与 ``chan_entry_profile.set_profile`` 同一套安全边界：只影响**之后的判定**，
    已有命令单快照不改；写配置失败回退整份保存。
    """
    from . import chan_audit

    val = str(value or "").strip()
    if val not in MODES:
        raise ValueError("未知口径：%s（可选：%s）" % (value, " / ".join(MODES)))
    old = mode()
    changed = old != val
    if changed:
        if not _write_mode_config(val):
            from core.config import load_config, save_config
            cfg = load_config()
            chan = cfg.setdefault("chan", {})
            if not isinstance(chan, dict):
                chan = {}
                cfg["chan"] = chan
            chan["confirm_mode"] = val
            save_config(cfg)
        chan_audit.record(
            db, chan_audit.ACTION_CONFIRM_MODE, chan_audit.TARGET_CONFIG, 0,
            label=f"{LABELS.get(old, old)} → {LABELS.get(val, val)}",
            operator=operator, reason=reason,
            detail={"from": old, "to": val, "scope": "全局：复盘与实盘同源",
                    "affects": "仅入场确认；在途/已建单按建单时口径"},
        )
        db.commit()
    out = describe()
    out.update({"changed": changed, "from": old, "to": val})
    return out
