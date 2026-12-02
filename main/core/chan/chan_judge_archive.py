"""30 分钟判定记录落盘（复盘「盘中信号复核」优先读取，缺失再重算）。

只存**判定结论**（底分型/金叉/量能影子/stale/文案），不存行情；按交易日一个
JSON，以 ``boundary|code`` 为键合并（同键覆盖重写）。写失败只记 warning：
这是留档，不是交易链路，绝不允许影响实盘判定与建单。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List

from .adapter import vendor_path
from .chan_codes import norm_code

logger = logging.getLogger(__name__)

#: 落盘字段（与 run_intraday 的行字段同名，复盘可直接复用）
#: ``first_hit_bar``：any_bar 口径下「首个成立 bar」（last_bar 口径为空）——事后核对
#: 这笔为什么入场时看它，不必重跑判据。
_FIELDS = ("status", "entry_ok", "bar_entry_ok", "bar_detail",
           "macd_golden_cross", "bottom_fractal",
           "stale", "volume_shadow", "detail", "bars", "last_bar",
           "confirm_mode", "first_hit_bar", "hit_bars", "checked_bars")


def _dir() -> Path:
    return Path(vendor_path()) / "state" / "intraday_judge"


def day_path(day: str) -> Path:
    return _dir() / f"{str(day).replace('-', '')[:8]}.json"


def append(day: str, boundary: str, rows: Iterable[Dict[str, Any]]) -> int:
    """把某边界的逐票判定并入当日记录文件，返回写入条数（失败返回 0）。

    空池日也写 ``boundaries[boundary]`` 标记（2026-12-02）：此前无候选票时
    直接返回 0 且不落盘，复盘无法区分「调度器没跑」与「跑了但核心池为空」。
    """
    try:
        p = day_path(day)
        data: Dict[str, Any] = {"date": str(day)[:10], "judgments": {}}
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8")) or data
        store = data.setdefault("judgments", {})
        n = 0
        for r in rows or []:
            code = norm_code(r.get("code") or "")
            if not code:
                continue
            rec = {"boundary": boundary, "name": r.get("name"),
                   "saved_at": datetime.now().isoformat()}
            rec.update({k: r.get(k) for k in _FIELDS})
            store[f"{boundary}|{code}"] = rec
            n += 1
        # 边界标记：无论有无候选票都记录本轮确实跑过（empty_pool 区分空池）
        marks = data.setdefault("boundaries", {})
        marks[boundary] = {"saved_at": datetime.now().isoformat(),
                           "n_rows": n, "empty_pool": n == 0}
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
        return n
    except Exception as exc:  # noqa: BLE001 — 留档失败不得影响交易链路
        logger.warning("30分钟判定记录落盘失败(%s %s)：%s", day, boundary, exc)
        return 0


def load_boundary(day: str, boundary: str) -> Dict[str, Dict[str, Any]]:
    """读某日**某个 30 分钟边界**的判定记录 → {code: 记录}；无文件/坏文件返回空。"""
    try:
        p = day_path(day)
        if not p.is_file():
            return {}
        data = json.loads(p.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for key, rec in (data.get("judgments") or {}).items():
        try:
            b, code = str(key).split("|", 1)
        except ValueError:
            continue
        if b == boundary and isinstance(rec, dict):
            out[code] = dict(rec)
    return out


def load_day(day: str) -> Dict[str, Dict[str, Any]]:
    """读某日「14:30 边界」判定记录 → {code: 记录}（交易决策那一根）。"""
    return load_boundary(day, "14:30")


def boundaries_of(day: str) -> List[str]:
    """该日已落盘的边界列表（复盘用于标注「记录」覆盖到哪些时点）。

    包含 ``boundaries`` 标记：空池日没有逐票记录，但调度器确实跑过该边界。
    """
    try:
        p = day_path(day)
        if not p.is_file():
            return []
        data = json.loads(p.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return []
    found = set()
    for key in (data.get("judgments") or {}):
        found.add(str(key).split("|", 1)[0])
    for key in (data.get("boundaries") or {}):
        found.add(str(key))
    return sorted(found)


def boundary_marks(day: str) -> Dict[str, Dict[str, Any]]:
    """该日各边界的标记（含空池标记）；无文件/坏文件返回空。"""
    try:
        p = day_path(day)
        if not p.is_file():
            return {}
        data = json.loads(p.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}
    return {str(k): dict(v) for k, v in (data.get("boundaries") or {}).items()
            if isinstance(v, dict)}
