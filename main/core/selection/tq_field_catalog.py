# -*- coding: utf-8 -*-
"""TQ 全量财务字段目录与来源能力声明。

背景：条件选股内置宽库只取 ``REQUIRED_FN``（21 个 FN）+ ``GP16``，字段字典
又只登记打分相关列；但 TQ 1.3.1 手册实际提供 **463 FN / 47 GO / 52 GP**
共 562 个基本面字段。取数通道（``TQData`` 的 P2 分片 + 闸 + 超时）本可透传
任意字段列表，缺的是「全量字段目录 + 按需取数入口」。

本模块只做目录、校验与覆盖统计，**不改动选股打分字段集与已冻结快照口径**：
* ``assert_fields`` 是按需取数的白名单闸门：字段必须在 TQ 手册目录中存在，
  且前缀与来源一致，防止未登记/非法列名打进 TQ SDK；
* ``builtin_used`` 披露当前内置宽库实际使用的字段，供「数据体检」展示能力差距；
* 目录数据随仓库保存在 ``tq_field_catalog.json``，运行时不依赖外部手册路径；
  手册更新后可用 ``parse_manual`` 重新生成。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

CATALOG_PATH = Path(__file__).with_name("tq_field_catalog.json")
MANUAL_DEFAULT = Path(r"D:\project\通达信TQ量化平台完整使用手册.html")

#: TQ 财务类 API 能力与平台内置宽库的接入现状。
SOURCES: Dict[str, Dict[str, Any]] = {
    "fn": {
        "api": "get_financial_data",
        "field_family": "fn",
        "label": "专业财务序列（FN）",
        "pit_safe": True,
        "params": ["codes", "fields", "start_time", "report_type"],
        "note": "按报告期返回全序列，含 tag_time/announce_time；PIT 需按 announce_time<=as_of 截断",
        "catalog_key": "fn",
    },
    "fn_by_date": {
        "api": "get_financial_data_by_date",
        "field_family": "fn",
        "label": "指定日期专业财务（FN）",
        "pit_safe": True,
        "params": ["codes", "fields", "year", "mmdd"],
        "note": "year/mmdd 均为 0 取最新；需先在客户端下载专业财务数据包",
        "catalog_key": "fn",
    },
    "go": {
        "api": "get_gp_one_data",
        "field_family": "go",
        "label": "个股一致预期/预告（GO）",
        "pit_safe": False,
        "params": ["codes", "fields"],
        "note": "只有当前值，无历史序列；不得进入历史快照",
        "catalog_key": "go",
    },
    "gp": {
        "api": "get_gpjy_value",
        "field_family": "gp",
        "label": "股票逐日指标区间（GP）",
        "pit_safe": True,
        "params": ["codes", "fields", "start_time", "end_time"],
        "note": "需先在客户端下载股票数据包；GP16 总市值(万元)、GP20 质押、GP21 股息率",
        "catalog_key": "gp",
    },
    "gp_by_date": {
        "api": "get_gpjy_value_by_date",
        "field_family": "gp",
        "label": "指定日期股票逐日指标（GP）",
        "pit_safe": True,
        "params": ["codes", "fields", "year", "mmdd"],
        "note": "一次只取一天；year=0,mmdd=0 取最新，mmdd=n 表示倒数第 n+1 个数据",
        "catalog_key": "gp",
    },
}

_FAMILY_PATTERN = {
    "fn": re.compile(r"^FN(\d{1,4})$", re.I),
    "go": re.compile(r"^GO(\d{1,3})$", re.I),
    "gp": re.compile(r"^GP(\d{1,2})$", re.I),
}

_CATALOG_CACHE: Optional[Dict[str, Any]] = None


class FieldCatalogError(ValueError):
    """字段目录或取数来源不合法。"""


def load_catalog(path: Optional[Path] = None) -> Dict[str, Any]:
    """读取随仓库发布的字段目录；可注入路径供测试。"""
    global _CATALOG_CACHE
    if path is not None:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    if _CATALOG_CACHE is None:
        _CATALOG_CACHE = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    return _CATALOG_CACHE


def field_codes(family: str, catalog: Optional[Dict[str, Any]] = None) -> set:
    """某字段族（fn/go/gp）的全部合法字段代码。"""
    data = catalog or load_catalog()
    try:
        return {r["code"] for r in data["fields"][family]}
    except KeyError:
        raise FieldCatalogError("未知字段族：%s" % family) from None


def _normalize_one(family: str, raw: str) -> str:
    text = str(raw or "").strip().upper()
    match = _FAMILY_PATTERN[family].fullmatch(text)
    if not match:
        raise FieldCatalogError("字段 %r 不属于 %s 家族" % (raw, family.upper()))
    num = int(match.group(1))
    return ("GP%02d" % num) if family == "gp" else ("%s%d" % (family.upper(), num))


def assert_fields(source: str, fields: Iterable[str]) -> List[str]:
    """校验并规范化按需取数的字段列表；非法字段一律拒绝，不静默丢弃。"""
    if source not in SOURCES:
        raise FieldCatalogError("未知取数来源：%s" % source)
    family = SOURCES[source]["field_family"]
    known = field_codes(family)
    out: List[str] = []
    for raw in fields or []:
        code = _normalize_one(family, raw)
        if code not in known:
            raise FieldCatalogError("字段 %s 不在 TQ 手册目录（%s）" % (code, family))
        if code not in out:
            out.append(code)
    if not out:
        raise FieldCatalogError("字段列表不能为空")
    return out


def builtin_used() -> Dict[str, List[str]]:
    """当前平台内置宽库/选股链路实际使用的 TQ 字段（用于披露覆盖差距）。"""
    from core.selection import field_dict
    from core.selection.warehouse import REQUIRED_FN

    fn = {c.upper() for c in REQUIRED_FN if re.fullmatch(r"FN\d+", str(c), re.I)}
    for spec in field_dict.FIELD_REGISTRY.values():
        if spec.source == field_dict.SOURCE_FN:
            m = re.fullmatch(r"(FN\d+)", str(spec.column), re.I)
            if m:
                fn.add(m.group(1).upper())
    return {
        "fn": sorted(fn),
        "go": [],   # 内置宽库构建不拉 GO；GO 仅依赖外部宽库导入的 go_blob
        "gp": ["GP16", "GP20", "GP21"],
    }


def summary() -> Dict[str, Any]:
    """目录与能力覆盖总览：前端「数据体检」直接消费。"""
    catalog = load_catalog()
    used = builtin_used()
    counts = {k: len(v) for k, v in catalog["fields"].items()}
    covered = {k: len(set(used.get(k, [])) & field_codes(k, catalog))
               for k in counts}
    return {
        "version": catalog.get("version"),
        "source_manual": catalog.get("source_manual"),
        "counts": counts,
        "total": sum(counts.values()),
        "builtin_used": used,
        "builtin_covered": covered,
        "sources": SOURCES,
    }


def search(keyword: str, family: Optional[str] = None,
           limit: int = 100) -> List[Dict[str, str]]:
    """按字段编号或中文说明搜索目录；用于前端字段选择器。"""
    catalog = load_catalog()
    text = str(keyword or "").strip().lower()
    families = [family] if family else ["fn", "go", "gp"]
    out: List[Dict[str, str]] = []
    for fam in families:
        for row in catalog["fields"].get(fam, []):
            if text and text not in row["code"].lower() and text not in row["name"].lower():
                continue
            out.append({"family": fam, "code": row["code"],
                        "name": row["name"], "type": row["type"]})
            if len(out) >= limit:
                return out
    return out


def parse_manual(html_path: Optional[Path] = None) -> Dict[str, Any]:
    """从 TQ 手册 HTML 重新解析字段目录（维护入口，不参与运行期）。"""
    import html as _html

    manual = Path(html_path or MANUAL_DEFAULT)
    raw = manual.read_text(encoding="utf-8", errors="ignore")
    raw = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", raw, flags=re.I)
    lines = [re.sub(r"\s+", " ", _html.unescape(l)).strip()
             for l in re.sub(r"<[^>]+>", "\n", raw).splitlines()]
    lines = [l for l in lines if l]

    # 手册字段输出表连续区块（起止行号经 2026-11-25 版手册核对）。
    blocks = {"fn": (4074, 5476, 1), "go": (6221, 6366, 1),
              "gp": (5622, 5775, 2)}
    fields: Dict[str, List[Dict[str, str]]] = {}
    for family, (start, end, width) in blocks.items():
        pat = re.compile(r"^%s(\d{1,4})$" % family.upper(), re.I)
        found: Dict[str, Dict[str, str]] = {}
        i = start - 1
        while i < end + 2 and i + 2 < len(lines):
            m = pat.fullmatch(lines[i])
            if not m:
                i += 1
                continue
            typ, name = lines[i + 1], lines[i + 2]
            if re.fullmatch(r"(double|int|string|float|bool|str)", typ, re.I):
                num = int(m.group(1))
                code = ("%s%0*d" % (family.upper(), width, num)) if width > 1 \
                    else ("%s%d" % (family.upper(), num))
                found[code] = {"code": code, "type": typ.lower(), "name": name}
                i += 3
            else:
                i += 1
        fields[family] = [found[k] for k in sorted(
            found, key=lambda c: int(re.sub(r"\D", "", c)))]
    return {
        "version": "tq-1.3.1-manual",
        "source_manual": manual.name,
        "fields": fields,
    }
