# -*- coding: utf-8 -*-
"""指数增强可选「指数类别 → 核心 ETF」目录（平台指数池 ∩ 可交易 ETF）。

数据来源：2026-12-28 对平台 29 个指数池逐一用 TQ 1d 行情（2025 全年，后复权）
核验：指数基准序列是否有效、对应场内 ETF 是否有连续行情、日收益相关系数与
年化跟踪误差。仅收录「指数行情可用 + ETF 实测 corr ≥0.98 且 TE ≤4.6%」的类别；
其余指数池列在 ``UNSUPPORTED_CATEGORIES`` 并给出原因，避免用户选了跑不出结果
或跟踪失真的组合。

口径提醒：
- ``benchmark_index`` 为**价格指数**（TQ 本地 vipdoc 不含 H*.CSI 全收益序列），
  因此 ``total_return_index`` 默认为 None；ETF 核心走后复权含分红再投，
  相对价格指数的主动收益天然含约 2%~3%/年的股息差，页面与指标均显式披露。
- ``etfs`` 按跟踪误差升序，首项为默认核心 ETF；所有 ETF 仍支持用户手填覆盖。
"""
from __future__ import annotations

import re
from typing import Optional

# 每项：index_code / name / benchmark_index / etfs[(code, name, corr_2025, te_2025)]
INDEX_CATEGORIES: tuple[dict, ...] = (
    {
        "index_code": "000905", "name": "中证500", "benchmark_index": "000905.SH",
        "etfs": (
            {"code": "510500.SH", "name": "南方中证500ETF", "corr": 0.9969, "te": 0.0159},
            {"code": "512500.SH", "name": "华夏中证500ETF", "corr": 0.9945, "te": 0.0207},
            {"code": "159922.SZ", "name": "嘉实中证500ETF", "corr": 0.9943, "te": 0.0214},
        ),
        "default_etf": "512500.SH",  # 沿用研究定稿口径（0024 §2.6）
        "note": "研究定稿基准；512500 为四档预设历史口径，510500 跟踪误差更低。",
    },
    {
        "index_code": "000300", "name": "沪深300", "benchmark_index": "000300.SH",
        "etfs": (
            {"code": "510300.SH", "name": "华泰柏瑞沪深300ETF", "corr": 0.9919, "te": 0.0193},
            {"code": "159919.SZ", "name": "嘉实沪深300ETF", "corr": 0.9917, "te": 0.0194},
            {"code": "510310.SH", "name": "易方达沪深300ETF", "corr": 0.9911, "te": 0.0205},
        ),
        "default_etf": "510300.SH",
        "note": "大盘宽基，流动性最优。",
    },
    {
        "index_code": "000852", "name": "中证1000", "benchmark_index": "000852.SH",
        "etfs": (
            {"code": "512100.SH", "name": "南方中证1000ETF", "corr": 0.9931, "te": 0.0277},
            {"code": "560010.SH", "name": "广发中证1000ETF", "corr": 0.9900, "te": 0.0320},
            {"code": "159845.SZ", "name": "华夏中证1000ETF", "corr": 0.9891, "te": 0.0330},
        ),
        "default_etf": "512100.SH",
        "note": "小盘宽基；#8 中证1000绝对收益组合可对应此类别。",
    },
    {
        "index_code": "000510", "name": "中证A500", "benchmark_index": "000510.SH",
        "etfs": (
            {"code": "159338.SZ", "name": "中证A500ETF", "corr": 0.9891, "te": 0.0247},
            {"code": "563220.SH", "name": "中证A500ETF（沪）", "corr": 0.9888, "te": 0.0249},
            {"code": "512050.SH", "name": "中证A500ETF（华夏）", "corr": 0.9891, "te": 0.0258},
        ),
        "default_etf": "159338.SZ",
        "note": "行业均衡宽基，PIT 成分起点较晚（2024-10-31）。",
    },
    {
        "index_code": "000906", "name": "中证800", "benchmark_index": "000906.SH",
        "etfs": (
            {"code": "515800.SH", "name": "汇添富中证800ETF", "corr": 0.9855, "te": 0.0287},
        ),
        "default_etf": "515800.SH",
        "note": "沪深300 + 中证500 合并宽基。",
    },
    {
        "index_code": "000016", "name": "上证50", "benchmark_index": "000016.SH",
        "etfs": (
            {"code": "510050.SH", "name": "华夏上证50ETF", "corr": 0.9913, "te": 0.0169},
            {"code": "510100.SH", "name": "易方达上证50ETF", "corr": 0.9856, "te": 0.0219},
        ),
        "default_etf": "510050.SH",
        "note": "超大盘蓝筹，卫星选股空间较窄。",
    },
    {
        "index_code": "000688", "name": "科创50", "benchmark_index": "000688.SH",
        "etfs": (
            {"code": "588000.SH", "name": "华夏科创50ETF", "corr": 0.9967, "te": 0.0243},
            {"code": "588080.SH", "name": "易方达科创50ETF", "corr": 0.9949, "te": 0.0301},
        ),
        "default_etf": "588000.SH",
        "note": "科创板宽基，需确认卫星组合池覆盖科创板标的。",
    },
    {
        "index_code": "000698", "name": "科创100", "benchmark_index": "000698.SH",
        "etfs": (
            {"code": "588220.SH", "name": "科创100ETF", "corr": 0.9958, "te": 0.0272},
        ),
        "default_etf": "588220.SH",
        "note": "科创中小盘，成分 PIT 覆盖起点较晚。",
    },
    {
        "index_code": "399006", "name": "创业板指", "benchmark_index": "399006.SZ",
        "etfs": (
            {"code": "159915.SZ", "name": "易方达创业板ETF", "corr": 0.9982, "te": 0.0174},
            {"code": "159948.SZ", "name": "南方创业板ETF", "corr": 0.9963, "te": 0.0261},
        ),
        "default_etf": "159915.SZ",
        "note": "创业板大盘成长，跟踪度极高。",
    },
    {
        "index_code": "399673", "name": "创业板50", "benchmark_index": "399673.SZ",
        "etfs": (
            {"code": "159949.SZ", "name": "华安创业板50ETF", "corr": 0.9960, "te": 0.0283},
        ),
        "default_etf": "159949.SZ",
        "note": "创业板头部 50 只。",
    },
    {
        "index_code": "399303", "name": "国证2000", "benchmark_index": "399303.SZ",
        "etfs": (
            {"code": "159628.SZ", "name": "国证2000ETF", "corr": 0.9818, "te": 0.0457},
        ),
        "default_etf": "159628.SZ",
        "note": "微盘宽基，ETF 跟踪误差约 4.6%，高于其它类别，注意 TE 预算。",
    },
    {
        "index_code": "000010", "name": "上证180", "benchmark_index": "000010.SH",
        "etfs": (
            {"code": "510180.SH", "name": "华安上证180ETF", "corr": 0.9887, "te": 0.0213},
        ),
        "default_etf": "510180.SH",
        "note": "上证大盘宽基。",
    },
)

#: 平台已有指数池但当前数据条件下不推荐直接做 ETF 核心指增的原因
UNSUPPORTED_CATEGORIES: tuple[dict, ...] = (
    {"index_code": "000009", "name": "上证380", "reason": "候选 ETF 510380 与指数实测 corr 0.835 / TE 9.55%，跟踪失真"},
    {"index_code": "000903", "name": "中证A100", "reason": "候选 ETF 515650 与指数实测 corr 0.672 / TE 12.17%，跟踪失真"},
    {"index_code": "000922", "name": "中证红利", "reason": "TQ 本地日线无 000922.SH 指数序列，基准行情缺失"},
    {"index_code": "000926", "name": "中证央企", "reason": "TQ 本地日线无指数序列"},
    {"index_code": "000824", "name": "中证国企红利", "reason": "TQ 本地日线无指数序列"},
    {"index_code": "000925", "name": "基本面50", "reason": "TQ 本地日线无指数序列"},
    {"index_code": "930955", "name": "红利低波100", "reason": "TQ 本地日线无 930955.SH 指数序列"},
    {"index_code": "H30269", "name": "红利低波", "reason": "TQ 本地日线无 H30269.CSI 指数序列"},
    {"index_code": "399370", "name": "国证成长", "reason": "未核验到跟踪度达标的场内 ETF"},
    {"index_code": "399371", "name": "国证价值", "reason": "未核验到跟踪度达标的场内 ETF"},
    {"index_code": "399372", "name": "大盘成长", "reason": "未核验到跟踪度达标的场内 ETF"},
    {"index_code": "399373", "name": "大盘价值", "reason": "未核验到跟踪度达标的场内 ETF"},
    {"index_code": "399374", "name": "中盘成长", "reason": "未核验到跟踪度达标的场内 ETF"},
    {"index_code": "399375", "name": "中盘价值", "reason": "未核验到跟踪度达标的场内 ETF"},
    {"index_code": "399376", "name": "小盘成长", "reason": "未核验到跟踪度达标的场内 ETF"},
    {"index_code": "399377", "name": "小盘价值", "reason": "未核验到跟踪度达标的场内 ETF"},
)

_CODE6 = re.compile(r"^(?P<h>H)?(?P<digits>\d{5,6})(?:\.(?:SH|SZ|BJ|CSI))?$",
                    re.IGNORECASE)


def catalog() -> list[dict]:
    """返回可配置的指数类别清单（拷贝，避免调用方修改全局常量）。"""
    return [dict(c, etfs=[dict(e) for e in c["etfs"]]) for c in INDEX_CATEGORIES]


def unsupported_categories() -> list[dict]:
    return [dict(c) for c in UNSUPPORTED_CATEGORIES]


def extract_index_code(code: Optional[str]) -> Optional[str]:
    """从 ``000905`` / ``000905.SH`` / ``H00905.CSI`` 提取规范 6 位指数码。

    全收益码 ``H00905.CSI`` = 5 位数字 + H 前缀，补前导 0 归一成 ``000905``。
    """
    m = _CODE6.match(str(code or "").strip().upper())
    if not m:
        return None
    digits = m.group("digits")
    if m.group("h") and len(digits) == 5:
        digits = "0" + digits
    return digits if len(digits) == 6 else None


def get_category(index_code: Optional[str]) -> Optional[dict]:
    code = extract_index_code(index_code)
    if not code:
        return None
    for c in INDEX_CATEGORIES:
        if c["index_code"] == code:
            return c
    return None


def resolve_category_defaults(index_code: Optional[str]) -> dict:
    """按指数类别给出 (benchmark_index, default_etf, total_return_index)。

    中证500 保留历史默认 ``H00905.CSI``（旧配置/单测口径不变；运行时若无有效
    行情会自动回退价格指数并留痕）；其它类别默认 None（本地 vipdoc 无 H*.CSI
    全收益序列，不猜测其它指数的全收益代码）。
    """
    cat = get_category(index_code)
    if cat is None:
        return {"benchmark_index": "000905.SH", "etf_code": "512500.SH",
                "total_return_index": "H00905.CSI", "index_code": "000905",
                "found": False}
    return {
        "benchmark_index": cat["benchmark_index"],
        "etf_code": cat["default_etf"],
        "total_return_index": ("H00905.CSI" if cat["index_code"] == "000905" else None),
        "index_code": cat["index_code"],
        "name": cat["name"],
        "found": True,
    }


def category_of_benchmark(benchmark_index: Optional[str],
                          etf_code: Optional[str] = None) -> Optional[dict]:
    """由配置反查指数类别；未收录类别时按 ETF 反向猜测。"""
    cat = get_category(benchmark_index)
    if cat is not None:
        return cat
    etf = str(etf_code or "").strip().upper()
    for c in INDEX_CATEGORIES:
        if any(e["code"].upper() == etf for e in c["etfs"]):
            return c
    return None
