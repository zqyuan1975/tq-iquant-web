"""复盘报告旁路重算（2026-12-02）。

原始 ``reports/report_*.md`` 一律不改写；重算结果放在
``reports/_recalc/report_YYYYMMDD.md``，并在同目录写一份
``report_YYYYMMDD.meta.json`` 记录原始生成时间、重算时间、引擎版本与
修前/修后摘要。本模块只读这些旁路文件，供复盘接口展示一行提示。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional


def _norm(day: str) -> Optional[str]:
    n = str(day or "").replace("-", "").strip()
    return n if len(n) == 8 and n.isdigit() else None


def _dir() -> Path:
    from core.chan.adapter import vendor_path

    return Path(vendor_path()) / "reports" / "_recalc"


def _dir_safe() -> Optional[Path]:
    try:
        return _dir()
    except Exception:  # noqa: BLE001 — vendored 缺失时按无重算处理
        return None


def info(day: str) -> Optional[Dict[str, Any]]:
    n = _norm(day)
    if n is None:
        return None
    base = _dir_safe()
    if base is None:
        return None
    md = base / f"report_{n}.md"
    meta_path = base / f"report_{n}.meta.json"
    if not md.is_file():
        return None
    meta: Dict[str, Any] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — 元数据损坏不影响报告本体
            meta = {}
    return {
        "available": True,
        "date": n,
        "path": str(md),
        "url": f"/api/chan/review/recalc?date={n}",
        "original_generated_at": meta.get("original_generated_at"),
        "recalc_at": meta.get("recalc_at"),
        "engine": meta.get("engine") or {},
        "original_summary": meta.get("original_summary"),
        "recalc_summary": meta.get("recalc_summary"),
        # 修前片段：接口层据此判断归档是否仍是旧口径（见 prepend_hint）
        "original_bi": meta.get("original_bi"),
        "original_zhongshu": meta.get("original_zhongshu"),
        "anomalies": meta.get("anomalies") or [],
    }


def read(day: str) -> Optional[str]:
    n = _norm(day)
    if n is None:
        return None
    base = _dir_safe()
    if base is None:
        return None
    path = base / f"report_{n}.md"
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def prepend_hint(markdown: str, day: str) -> str:
    """在**接口返回的 markdown** 前加一行提示，不改归档文件。

    归档已被重算覆盖时（修前摘要已不在正文里）不再提示：否则页面会把已修正
    的报告继续标成「本页仍为原归档内容」，并把修前的旧笔/中枢数字重新贴回顶部
    （2026-12-02 就地重算归档后）。
    """
    meta = info(day)
    if not meta or not markdown:
        return markdown
    # 用修前的笔/中枢片段判断归档是否仍是旧口径（报告正文写的是「最近中枢」，
    # 比 original_summary 的「；中枢」多两个字，不能直接整串匹配）
    stale_marks = [str(meta.get(k) or "").strip()
                   for k in ("original_bi", "original_zhongshu")]
    stale_marks = [m for m in stale_marks if m]
    if stale_marks and not any(m in markdown for m in stale_marks):
        return markdown
    lines = [
        "> ♻️ **中枢口径已修正**（建笔方向校验）：本页仍为原归档内容，"
        f"重算对照见 [{meta['date']} 重算版]({meta['url']})。",
    ]
    if meta.get("original_summary") and meta.get("recalc_summary"):
        lines.append(f"> 原：{meta['original_summary']} → 重算：{meta['recalc_summary']}")
    if meta.get("anomalies"):
        lines.append(f"> ⚠️ 重算差异提示：{'；'.join(meta['anomalies'])}")
    return "\n".join(lines) + "\n\n" + markdown
