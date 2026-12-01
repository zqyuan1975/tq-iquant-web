# -*- coding: utf-8 -*-
"""条件选股字段字典（A0-3）。

定位：只登记「TQ 实测可得 + 语义已在方案中写清」的字段，机制留扩展位。
D3（首发字段集宽窄）尚未定稿，所以本文件只做三件事：
1. 声明字段的来源、单位、缺失语义与 PIT 可用性；
2. 拒绝未登记字段（宁可启动失败，也不让来源不明的列混进打分）；
3. 给出字段集指纹，供快照判定「两次结果是否可比」。

三条硬约束：
- TQ 对财务缺失统一**填 0**，因此每个数值字段必须显式声明 ``zero_is_missing``；
- ``pit_safe=False`` 的字段**只能用于当期**，不得进入历史快照（回看会泄漏未来）；
- 单位在字典里固定，打分链路不做单位猜测（万元/亿元混用是历史踩过的坑）。

来源（source）取值：
``fn`` 财报序列 / ``go`` 一致预期 / ``gp`` 历史逐日指标 /
``kline`` 日线 / ``dividend`` 分红送配 / ``more_info`` 行情附加 / ``list`` 名单与分类。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Dict, Iterable, List, Tuple

import pandas as pd

#: 字段集版本。D3 定稿并冻结首发字段集时改为正式版本号；
#: 在此之前所有快照都带 draft 标记，不承诺跨版本可比。
FIELD_SET_VERSION = "draft-2026-11-24"

GROWTH = "growth"
QUALITY = "quality"
VALUE = "value"
DIVIDEND = "dividend"
ALL_POOLS: Tuple[str, ...] = (GROWTH, QUALITY, VALUE, DIVIDEND)

SOURCE_FN = "fn"
SOURCE_GO = "go"
SOURCE_GP = "gp"
SOURCE_KLINE = "kline"
SOURCE_DIVIDEND = "dividend"
SOURCE_MORE_INFO = "more_info"
SOURCE_LIST = "list"


class UnregisteredField(KeyError):
    """字段未登记：调用方必须在 ``field_dict`` 里先声明，否则拒绝使用。"""


@dataclass(frozen=True)
class FieldSpec:
    key: str            # 平台内部字段名（英文）
    source: str         # 来源，见模块 docstring
    column: str         # TQ 原始列名，复合字段写主列，其余见 note
    unit: str           # 单位（中文，直接用于前端展示）
    zero_is_missing: bool   # TQ 填 0 是否应视为缺失
    pit_safe: bool           # 是否可用于历史快照（False = 只有当前值）
    pools: Tuple[str, ...] = ALL_POOLS
    note: str = ""


def _spec(key, source, column, unit, zero_is_missing, pit_safe,
          pools=ALL_POOLS, note=""):
    return FieldSpec(key, source, column, unit, zero_is_missing, pit_safe,
                     pools, note)


#: 首发字段集。逐条对应外部方案的字段字典（TQ 实测可得列），
#: 复合字段只登记主列，派生公式写在 ``note``。
_SPECS: Tuple[FieldSpec, ...] = (
    # --- L0：名单 / 分类 / 时点 ---
    _spec("code", SOURCE_LIST, "get_stock_list(market=5)", "-", False, True,
          note="母池代码；market=23/24/25/28 可收窄到指数成分（无历史）"),
    _spec("name", SOURCE_LIST, "list_type=1", "-", False, True, note="证券名称"),
    _spec("sector_l2", SOURCE_LIST, "get_stock_list(market=17)", "类", False, True,
          note="128 个二级行业；金融股 market=49 单列"),
    _spec("hq_date", SOURCE_MORE_INFO, "HqDate", "日期", False, False,
          note="行情时点；停牌时落后于当日，可作停牌间接判据"),
    _spec("announce_time", SOURCE_FN, "FN314", "YYYYMMDD", False, True,
          note="财报公告日。手册（FN314）标「YYMMDD」，实测落库 announce_time 为 "
               "8 位 YYYYMMDD（如 20261030），代码按 8 位解析；PIT 只取 <= 决策日的期次"),

    # --- L0：估值与规模 ---
    _spec("pe_ttm", SOURCE_MORE_INFO, "StaticPE_TTM", "倍", False, False,
          note="硬门槛：<=0 或 >500 剔除；只有当前值"),
    _spec("pb_mrq", SOURCE_MORE_INFO, "PB_MRQ", "倍", False, False,
          note="硬门槛：<=0 剔除；只有当前值"),
    _spec("zsz", SOURCE_MORE_INFO, "Zsz", "亿元", False, False,
          note="CFP/SP 分母；只有当前值"),
    _spec("total_mv_wan", SOURCE_GP, "GP16", "万元", True, True,
          note="当日总市值，按 year+mmdd 分片取；D2 选定口径"),

    # --- L1：派生估值 ---
    _spec("ep", SOURCE_MORE_INFO, "StaticPE_TTM", "1/倍", True, False,
          note="1/PE_TTM；PE<=0 已在硬门槛剔除"),
    _spec("bp", SOURCE_MORE_INFO, "PB_MRQ", "1/倍", True, False, pools=(VALUE,),
          note="1/PB_MRQ"),
    _spec("cfp", SOURCE_FN, "FN107-FN114", "1/倍", True, True, pools=(VALUE, DIVIDEND),
          note="自由现金流/总市值 = (FN107 经营现金流−FN114 资本开支)/(Zsz(亿元)*1e8)；"
               "缺 FN114 时用 FN107 代理并标注；量纲勿混用"),
    _spec("sp", SOURCE_FN, "FN319", "1/倍", True, True, pools=(VALUE,),
          note="FN319=营业总收入TTM(万元) / (Zsz(亿元)*1e4)；TTM 口径，非单年"),

    # --- L1：红利 ---
    _spec("dp_annual", SOURCE_DIVIDEND, "Bonus", "%", False, True, pools=(DIVIDEND,),
          note="本年度 Bonus 合计（元/股）/ 导入日收盘；一年多次须先年度聚合"),
    _spec("div_streak", SOURCE_DIVIDEND, "Bonus", "年", False, True, pools=(DIVIDEND,),
          note="按年度聚合 Bonus>0 后向前连续计数；<3 淘汰"),
    _spec("dp3", SOURCE_DIVIDEND, "Bonus", "%", False, True, pools=(DIVIDEND,),
          note="近 3 年平均股息率；不足 3 年淘汰"),
    _spec("payout", SOURCE_FN, "FN337", "%", True, True, pools=(DIVIDEND,),
          note="只取年报（tag_time 以 1231 结尾）的非零值；季报为 0 属未披露，"
               "不得当真实分红率（否则误杀正常分红股）"),
    _spec("dps_growth", SOURCE_DIVIDEND, "Bonus", "%/年", False, True, pools=(DIVIDEND,),
          note="逐年 DPS 回归斜率/首年 DPS；≥3 年"),
    _spec("fcf_cover", SOURCE_FN, "FN107", "倍", True, True, pools=(QUALITY, DIVIDEND),
          note="(FN107-FN114)/FN125；FN125=分配股利、利润或偿付利息支付的现金（含利息，"
               "非净利，手册口径），作现金分红代理"),
    _spec("div_gt_raise", SOURCE_GO, "GO42", "布尔", False, False, pools=(DIVIDEND,),
          note="GO42>GO43；不否决但标注；GO 无历史"),

    # --- L1：质量 ---
    _spec("roic_adj", SOURCE_FN, "FN329", "%", True, True,
          note="FN329 为累计口径，先按报告期年化（Q1×4/H1×2/9M×4/3/年报×1）再取"
               "mean(近12季)-std(近12季)；金融股 FN329 常为 0，用 FN197 代理并标注"),
    _spec("roe_adj", SOURCE_FN, "FN197", "%", True, True, pools=(QUALITY,),
          note="FN197 为累计口径，年化后 mean(近12季)-std(近12季)"),
    _spec("roe_yoy", SOURCE_FN, "FN197", "pp", True, True, pools=(GROWTH, QUALITY),
          note="FN197[t]-FN197[t-4]；不足 5 期置空"),
    _spec("gm", SOURCE_FN, "FN202", "%", True, True, pools=(QUALITY,),
          note="FN202 水平 + 近 8 季趋势；金融股缺则分组"),
    _spec("earn_qual", SOURCE_FN, "FN228", "倍", True, True, pools=(QUALITY,),
          note="mean(FN228,(FN107-FN86)/FN40)；eq2 分支的 FN86/FN40 尚未取数，恒空"),
    _spec("solvency", SOURCE_FN, "FN170/FN210/FN327", "%", True, True, pools=(QUALITY,),
          note="FN170=经营活动现金流净额/负债合计(%)按报告期**年化**后，与 "
               "-FN210(资产负债率)、-FN327(有息负债率) 取均值；FN170 分子是累计"
               "现金流，不年化会把 Q1 系统性低估成偿债恶化"),
    _spec("govern", SOURCE_FN, "FN336", "布尔", False, True, pools=(QUALITY,),
          note="审计意见：0=未审计（季报恒 0，不可当最优）、1=无保留、2=带强调段、"
               "3=保留、4=无法表示、5=否定；只取最近年报（1231）点后取负"),

    # --- L1：成长（前瞻轨） ---
    _spec("g_fwd_2y", SOURCE_GO, "GO8", "%", True, False, pools=(GROWTH,),
          note="(GO10/GO8)^(1/2)-1；GO 无历史，历史快照整轨停用"),
    _spec("g_rev_2y", SOURCE_GO, "GO11", "%", True, False, pools=(GROWTH,),
          note="(GO13/GO11)^(1/2)-1"),
    _spec("peg_fwd", SOURCE_GO, "StaticPE_TTM/GO8", "倍", True, False, pools=(GROWTH,),
          note="PE_TTM / g_fwd_2y(%)，即 StaticPE_TTM 除以 (GO10/GO8)^(1/2)-1；"
               "GO23 未接入，勿按 GO23 理解"),
    _spec("target_upside", SOURCE_GO, "GO3", "%", True, False, pools=(),
          note="GO3/收盘价-1；覆盖低，仅展示不入模"),

    # --- L1：成长（历史轨） ---
    _spec("g_hist_3y", SOURCE_FN, "FN96", "%", True, True, pools=(GROWTH,),
          note="(FN96[2025]/FN96[2022])^(1/3)-1；点不足置空不外推"),
    _spec("g_hist_4y", SOURCE_FN, "FN96", "%", True, True, pools=(GROWTH,),
          note="同上，跨度 4 年；已计算并留存，不在权重集（D3 窄字段集）"),
    _spec("g_hist_5y", SOURCE_FN, "FN96", "%", True, True, pools=(GROWTH,),
          note="同上，跨度 5 年；已计算并留存，不在权重集（D3 窄字段集）"),
    _spec("np_yoy", SOURCE_FN, "FN232", "%", True, True, pools=(GROWTH,),
          note="FN232[t]/FN232[t-4]-1；基期<=0 置空"),
    _spec("rev_yoy", SOURCE_FN, "FN230", "%", True, True, pools=(GROWTH,),
          note="FN230[t]/FN230[t-4]-1；基期<=0 置空"),
    _spec("accel", SOURCE_FN, "FN184", "pp/季", True, True, pools=(GROWTH,),
          note="近 8 季 FN184 同比线性斜率；不足置空"),
    _spec("roic_trend", SOURCE_FN, "FN329", "pp/季", True, True, pools=(GROWTH, DIVIDEND),
          note="FN329 近 12 季斜率；金融股用 ROE 代理"),
    _spec("deliver", SOURCE_FN, "FN184-FN285", "pp", True, True, pools=(GROWTH,),
          note="FN184(净利润累计同比%) − FN285(业绩预告归母增速下限%)；"
               "实际覆盖极低（全市场约 15 只），缺失走行业分位中性 0.5"),
    _spec("peg_hist", SOURCE_MORE_INFO, "StaticPE_TTM", "倍", True, False, pools=(GROWTH,),
          note="PE_TTM / g_hist_3y(%)（不是 FN184 单期同比）；增速<=0 置空"),

    # --- L1：风险（K 线 / GP 时序） ---
    _spec("volatility", SOURCE_KLINE, "Close", "%", False, True, pools=(QUALITY, DIVIDEND),
          note="std(日收益)*sqrt(250)；<60 日剔除"),
    _spec("volatility_rev", SOURCE_KLINE, "Close", "反向%", False, True,
          pools=(QUALITY, DIVIDEND, "industry:utility"),
          note="低波因子：-volatility，越大越稳（公用事业池用）"),
    _spec("max_drawdown", SOURCE_KLINE, "Close", "%", False, True, pools=(DIVIDEND,),
          note="min(Close/cummax(Close)-1)；<60 日剔除"),
    _spec("dp_5y_pct", SOURCE_GP, "GP21", "0-1", False, True, pools=(DIVIDEND,),
          note="当日股息率在自身 GP21 历史中的分位（窗口=仓库已有期数，首批自 "
               "2024-04，不足 5 年；<4 期留空）。已计算并留存，不在权重集内"),

    # --- 辅助：股本与原始财务（供 PIT 与面值计算） ---
    _spec("total_shares", SOURCE_FN, "FN238", "股", True, True,
          note="总股本；与 GP16/收盘价互相校验"),
    _spec("float_shares", SOURCE_FN, "FN239", "股", True, True,
          note="流通股本"),
    _spec("net_profit", SOURCE_FN, "FN96", "元", True, True,
          note="归母净利润（年报点用于 CAGR）"),
    _spec("ocf", SOURCE_FN, "FN107", "元", True, True,
          note="经营活动现金流净额"),
    _spec("capex", SOURCE_FN, "FN114", "元", True, True,
          note="资本开支；FCF = FN107 - FN114"),
    _spec("audit_opinion", SOURCE_FN, "FN336", "枚举", False, True,
          note="审计意见；>=3 视为非标"),
    _spec("pledge_ratio", SOURCE_GP, "GP20", "%", True, True,
          note="质押比例（治理项辅助）"),

    # --- L1：红利稳定性 / 成长 PEG / 规模（打分链路实际调用） ---
    _spec("payout_stab", SOURCE_FN, "FN337", "pp", True, True, pools=(DIVIDEND,),
          note="-pstdev(近 8 期 FN337)；越稳越高，缺失置空"),
    _spec("neg_peg_fwd", SOURCE_GO, "StaticPE_TTM/GO8", "1/倍", True, False, pools=(GROWTH,),
          note="0<peg_fwd<100 时取 -peg_fwd；未覆盖或增速<=0 置空"),
    _spec("neg_peg_hist", SOURCE_MORE_INFO, "StaticPE_TTM/FN184", "1/倍", True, False,
          pools=(GROWTH,), note="0<peg_hist<100 时取 -peg_hist；增速<=0 置空"),
    _spec("size", SOURCE_MORE_INFO, "Ltsz", "亿元", True, False,
          pools=(VALUE, DIVIDEND),
          note="当期用流通市值 Ltsz；历史回放无流通市值序列，用 GP16 总市值代理并披露"),
)

FIELD_REGISTRY: Dict[str, FieldSpec] = {s.key: s for s in _SPECS}

#: D3 拍板（2026-11-24）：首发只开放「外部方案 v4 已实现 + 导入仓可取」的窄字段集。
#: 不在本集合里的登记字段可以展示与留存，但**不允许**进入权重，避免用未验证列打分。
SCORABLE_FIELDS = frozenset({
    "ep", "bp", "cfp", "sp",
    "dp_annual", "dp3", "div_streak", "payout", "payout_stab",
    "dps_growth", "fcf_cover",
    "roic_adj", "roe_adj", "roe_yoy", "gm", "earn_qual", "solvency", "govern",
    "g_fwd_2y", "g_rev_2y", "peg_fwd", "neg_peg_fwd",
    "g_hist_3y", "np_yoy", "rev_yoy", "accel", "deliver",
    "peg_hist", "neg_peg_hist", "roic_trend",
    "volatility", "volatility_rev", "max_drawdown", "size",
})


def assert_scorable(keys: Iterable[str]) -> None:
    """权重字段必须落在首发可打分子集内。"""
    unknown = sorted(set(keys) - SCORABLE_FIELDS)
    if unknown:
        raise UnregisteredField(
            "字段 %s 尚未接入打分（D3 窄集合）；可展示但不可用于权重"
            % ", ".join(unknown))


def get_field(key: str) -> FieldSpec:
    """取字段定义；未登记直接抛 ``UnregisteredField``。"""
    try:
        return FIELD_REGISTRY[key]
    except KeyError:
        raise UnregisteredField(
            "字段 %r 未在 field_dict 登记；新增字段必须先声明来源/单位/缺失语义"
            % (key,)) from None


def require_fields(keys: Iterable[str], source: str = "",
                   pool: str = "") -> List[FieldSpec]:
    """批量校验：字段必须已登记，且来源/适用池匹配（留空表示不校验）。"""
    out: List[FieldSpec] = []
    for key in keys:
        spec = get_field(key)
        if source and spec.source != source:
            raise ValueError(
                "字段 %r 来源为 %s，与请求来源 %s 不符" % (key, spec.source, source))
        if pool and spec.pools and pool not in spec.pools:
            raise ValueError(
                "字段 %r 不适用于 %s 池（适用：%s）"
                % (key, pool, ",".join(spec.pools)))
        out.append(spec)
    return out


def validate_columns(columns: Iterable[str], source: str) -> None:
    """校验一批 TQ 原始列名都能映射到已登记字段；未登记即拒绝。"""
    known = {s.column for s in _SPECS if s.source == source}
    unknown = sorted({c for c in columns if c not in known})
    if unknown:
        raise UnregisteredField(
            "来源 %s 存在未登记列：%s" % (source, ", ".join(unknown)))


def missing_mask(df: pd.DataFrame, keys: Iterable[str]) -> pd.DataFrame:
    """返回与 ``df[keys]`` 同形的布尔表（True = 缺失）。

    缺失判定：NaN / None 一律缺失；``zero_is_missing`` 的字段额外把 0 视为缺失
    （TQ 对财务缺失统一填 0，若不屏蔽会拿到“真实为零”的假信号）。
    """
    cols = list(keys)
    mask = df[cols].isna()
    for key in cols:
        spec = get_field(key)
        if spec.zero_is_missing:
            mask[key] = mask[key] | (df[key] == 0)
    return mask


def field_set_fingerprint(keys: Iterable[str],
                          version: str = FIELD_SET_VERSION) -> str:
    """字段集指纹：同版本同字段集 → 同一指纹，用于判定两次快照是否可比。"""
    normalized = ",".join(sorted(set(keys)))
    raw = "%s|%s" % (version, normalized)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
