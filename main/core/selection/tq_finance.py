# -*- coding: utf-8 -*-
"""TQ 全量财务数据按需取数服务。

与内置宽库（固定 21 FN + GP16）严格隔离：本服务只做「按来源 + 任意手册字段
批量取数 + 覆盖率诊断」，**不写宽库、不改打分字段集、不进入任何选股权重**，
因此既能取得 TQ 手册全部 463 FN / 47 GO / 52 GP 字段，也不破坏已冻结快照
与历史回测的可比性。

所有取数都复用 ``TQData`` 的 P2 优先级闸、分片、总时限与连接自愈；任一取数
失败显式返回 ``error``，不返回空表冒充成功。
"""
from __future__ import annotations

import time
from typing import Any, Dict, Iterable, List, Optional

import pandas as pd

from core.selection import tq_field_catalog

MAX_CODES = 500
MAX_PREVIEW_ROWS = 3000


class TQFinanceError(ValueError):
    """取数请求不合法（来源/字段/日期/代码）。"""


def _codes(codes: Iterable[str], limit: int = MAX_CODES) -> List[str]:
    out: List[str] = []
    for raw in codes or []:
        text = str(raw or "").strip().upper()
        if text and text not in out:
            out.append(text)
    if not out:
        raise TQFinanceError("股票代码列表不能为空")
    return out[:limit]


def _int_arg(name: str, value: Any, minimum: int = 0) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise TQFinanceError("%s 必须是整数" % name) from None
    if num < minimum:
        raise TQFinanceError("%s 不能小于 %d" % (name, minimum))
    return num


def fetch(
    source: str,
    codes: Iterable[str],
    fields: Iterable[str],
    *,
    start_time: str = "",
    end_time: str = "",
    report_type: str = "tag_time",
    year: int = 0,
    mmdd: int = 0,
    priority: str = "P2",
    tq: Any = None,
    max_preview_rows: int = MAX_PREVIEW_ROWS,
) -> Dict[str, Any]:
    """按来源取任意 TQ 财务字段，返回覆盖率/缺失代码/预览行与错误诊断。"""
    from core.tq.data import TQData

    if source not in tq_field_catalog.SOURCES:
        raise TQFinanceError("未知取数来源：%s" % source)
    field_list = tq_field_catalog.assert_fields(source, fields)
    if report_type not in ("tag_time", "announce_time"):
        raise TQFinanceError("report_type 只能是 tag_time 或 announce_time")
    all_codes = _codes(codes)
    truncated_codes = len(set(str(c or "").strip().upper() for c in codes or [])) > len(all_codes)
    yr = _int_arg("year", year)
    md = _int_arg("mmdd", mmdd)

    client = tq or TQData()
    started = time.monotonic()
    try:
        if source == "fn":
            frame = client.get_financial_data(
                all_codes, field_list, start_time=start_time,
                report_type=report_type, priority=priority)
        elif source == "fn_by_date":
            frame = client.get_financial_data_by_date(
                all_codes, field_list, year=yr, mmdd=md, priority=priority)
        elif source == "go":
            frame = client.get_gp_one_data(all_codes, field_list, priority=priority)
        elif source == "gp":
            frame = client.get_gpjy_value(
                all_codes, field_list, start_time=start_time,
                end_time=end_time, priority=priority)
        elif source == "gp_by_date":
            frame = client.get_gpjy_value_by_date(
                all_codes, yr, "%02d%02d" % (md // 100, md % 100) if md else "0000",
                field_list, priority=priority)
        else:  # pragma: no cover - 上面已校验
            raise TQFinanceError("未知取数来源：%s" % source)
    except Exception as exc:  # noqa: BLE001 — 失败可见，不伪造空结果
        return {
            "ok": False, "source": source,
            "api": tq_field_catalog.SOURCES[source]["api"],
            "fields": field_list, "requested": len(all_codes),
            "error": "%s: %s" % (type(exc).__name__, str(exc)[:400]),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return {
            "ok": True, "source": source,
            "api": tq_field_catalog.SOURCES[source]["api"],
            "fields": field_list, "requested": len(all_codes),
            "covered": 0, "coverage": 0.0, "missing_codes": all_codes,
            "row_count": 0, "columns": [], "rows": [],
            "truncated_codes": truncated_codes,
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }

    df = frame.copy()
    code_col = next((c for c in ("Code", "code", "CODE") if c in df.columns), None)
    if code_col is None:
        return {
            "ok": False, "source": source,
            "api": tq_field_catalog.SOURCES[source]["api"],
            "fields": field_list, "requested": len(all_codes),
            "error": "TQ 返回表缺少 Code 列（列：%s）" % ",".join(map(str, df.columns[:10])),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    df[code_col] = df[code_col].astype(str).str.strip().str.upper()
    present = set(df[code_col].dropna().unique())
    covered_codes = [c for c in all_codes if c in present]
    missing_codes = [c for c in all_codes if c not in present]
    cols = [str(c) for c in df.columns if c != code_col]
    preview = df.head(max_preview_rows)

    def _cell(v: Any) -> Any:
        if v is None or pd.isna(v):
            return None
        if isinstance(v, str):
            text = v.strip()
            if not text:
                return None
            try:
                num = float(text)
                return num if num == num and abs(num) != float("inf") else text
            except ValueError:
                return text
        return v

    return {
        "ok": True, "source": source,
        "api": tq_field_catalog.SOURCES[source]["api"],
        "fields": field_list, "requested": len(all_codes),
        "covered": len(covered_codes),
        "coverage": round(len(covered_codes) / len(all_codes), 4),
        "missing_codes": missing_codes[:50],
        "missing_count": len(missing_codes),
        "row_count": int(len(df)),
        "preview_truncated": len(df) > max_preview_rows,
        "columns": cols,
        "rows": [{str(k): _cell(v) for k, v in row.items()}
                 for row in preview.to_dict("records")],
        "truncated_codes": truncated_codes,
        "elapsed_seconds": round(time.monotonic() - started, 3),
    }
