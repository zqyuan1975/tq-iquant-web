"""指数成分股 Provider（TQ 源）。

数据来自通达信个股 get_relation 的「指数」块：一次全市场扫描把所有目标块
归类完（26 个池共用一轮遍历，~150s），而不是每个池扫一遍。TQ 扫描需独占
get_tdx_lock，只允许手动/盘后触发；API 层负责把长任务语义告知前端。

国证官网 CnindexProvider 可参考另一分支；本实现只接 TQ，库表与服务层不依赖
具体 provider，后续加官网源时接口不变。
"""
from datetime import date
from typing import Dict, List, Optional

# (指数代码, 池名, TQ get_relation 的「指数」块名, 前端分组) —— 2026-12-10/14 真机逐一验证存在
# category=broad 为宽基/主题/策略指数，guozheng 为国证风格指数（399370~399377）；
# 两者都在同一轮全市场扫描内归类，不增加耗时。
# 2026-12-14 新增 7 个有免费 TQ「指数」块的池（含 H30269 红利低波）；
# 930955/000824/000925 无对应块，仍由 snapshot_pool_refresh 走本地权重增量。
# member_count（2026-12-25）：**完整截面**应有几只，取自指数编制口径 / 2026-12
# 真机落库实测（国证风格指数的成分数按实际：成长/价值 332、大盘 66、中盘 100、
# 小盘 166）。截断守卫据此判定「本次截面是否可信」，数值只是参照下限，不做业务裁剪。
INDEX_POOLS = [
    {"index_code": "000300", "name": "沪深300成分股", "block_name": "沪深300", "category": "broad", "member_count": 300},
    {"index_code": "000016", "name": "上证50成分股", "block_name": "上证50", "category": "broad", "member_count": 50},
    {"index_code": "000688", "name": "科创50成分股", "block_name": "科创50", "category": "broad", "member_count": 50},
    {"index_code": "000698", "name": "科创100成分股", "block_name": "科创100", "category": "broad", "member_count": 100},
    {"index_code": "000905", "name": "中证500成分股", "block_name": "中证500", "category": "broad", "member_count": 500},
    {"index_code": "000906", "name": "中证800成分股", "block_name": "中证800", "category": "broad", "member_count": 800},
    {"index_code": "000852", "name": "中证1000成分股", "block_name": "中证1000", "category": "broad", "member_count": 1000},
    {"index_code": "000510", "name": "中证A500成分股", "block_name": "中证A500", "category": "broad", "member_count": 500},
    {"index_code": "000922", "name": "中证红利成分股", "block_name": "中证红利", "category": "broad", "member_count": 100},
    {"index_code": "000926", "name": "中证央企成分股", "block_name": "中证央企", "category": "broad", "member_count": 450},
    {"index_code": "399673", "name": "创业板50成分股", "block_name": "创业板50", "category": "broad", "member_count": 50},
    # 2026-12-14：免费 TQ 指数块实测命中（样本命中率见当日核查记录）
    {"index_code": "000010", "name": "上证180成分股", "block_name": "上证180", "category": "broad", "member_count": 180},
    {"index_code": "000009", "name": "上证380成分股", "block_name": "上证380", "category": "broad", "member_count": 380},
    {"index_code": "000903", "name": "中证A100成分股", "block_name": "中证A100", "category": "broad", "member_count": 100},
    {"index_code": "399001", "name": "深证成指成分股", "block_name": "深证成指", "category": "broad", "member_count": 500},
    {"index_code": "399006", "name": "创业板指成分股", "block_name": "创业板指", "category": "broad", "member_count": 100},
    {"index_code": "399303", "name": "国证2000成分股", "block_name": "国证2000", "category": "broad", "member_count": 2000},
    {"index_code": "H30269", "name": "红利低波成分股", "block_name": "红利低波", "category": "broad", "member_count": 50},
    {"index_code": "399370", "name": "国证成长成分股", "block_name": "国证成长", "category": "guozheng", "member_count": 332},
    {"index_code": "399371", "name": "国证价值成分股", "block_name": "国证价值", "category": "guozheng", "member_count": 332},
    {"index_code": "399372", "name": "大盘成长成分股", "block_name": "大盘成长", "category": "guozheng", "member_count": 66},
    {"index_code": "399373", "name": "大盘价值成分股", "block_name": "大盘价值", "category": "guozheng", "member_count": 66},
    {"index_code": "399374", "name": "中盘成长成分股", "block_name": "中盘成长", "category": "guozheng", "member_count": 100},
    {"index_code": "399375", "name": "中盘价值成分股", "block_name": "中盘价值", "category": "guozheng", "member_count": 100},
    {"index_code": "399376", "name": "小盘成长成分股", "block_name": "小盘成长", "category": "guozheng", "member_count": 166},
    {"index_code": "399377", "name": "小盘价值成分股", "block_name": "小盘价值", "category": "guozheng", "member_count": 166},
]

GUOZHENG_CODES = {p["index_code"] for p in INDEX_POOLS if p["category"] == "guozheng"}


class ProviderError(Exception):
    """指数成分抓取失败（TQ 不可达 / 块缺失 / 成分数异常）。"""


def fetch_tq_index_constituents(
    index_codes: Optional[List[str]] = None,
) -> Dict[str, List[dict]]:
    """一次全市场扫描 → {指数代码: [{"stock_code","stock_name","sample_date"}]}。

    ``index_codes`` 为 None 时扫描全部 INDEX_POOLS；否则只收指定代码。
    任何目标池为空 → ProviderError（绝不静默落空池，避免把有效成分清空）。
    """
    from core.tq.utils import get_tq, get_tdx_lock

    selected = [p for p in INDEX_POOLS
                if index_codes is None or p["index_code"] in index_codes]
    if not selected:
        raise ProviderError("没有可同步的指数池")
    block_to_code = {p["block_name"]: p["index_code"] for p in selected}
    result: Dict[str, List[dict]] = {p["index_code"]: [] for p in selected}
    today = date.today().isoformat()

    # 长任务持锁：等最多 30s 拿锁，避免与正在跑的回测/实盘硬冲突；拿到后独占到扫描结束。
    with get_tdx_lock(timeout=30):
        tq = get_tq()
        stocks = tq.get_stock_list(market="5") or []
        if not stocks:
            raise ProviderError("TQ 全市场股票列表为空（通达信未启动或数据未下载）")
        scanned = 0
        for code in stocks:
            try:
                rel = tq.get_relation(code) or []
            except Exception as exc:
                # 部分扫描不是完整事实：若接受它并全量替换成分，失败票会被
                # 误当成“已调出”而从所有指数池删除。任一单票失败即整批中止，
                # 由 service 保证旧成分原样保留。
                raise ProviderError(
                    f"TQ 个股 {code} 所属指数读取失败：{exc}；"
                    "为避免部分扫描覆盖有效成分，本次同步已中止") from exc
            scanned += 1
            hit = set()
            for b in rel:
                if not isinstance(b, dict) or b.get("BlockType") != "指数":
                    continue
                idx = block_to_code.get(b.get("BlockName"))
                if idx:
                    hit.add(idx)
            for idx in hit:
                result[idx].append({
                    "stock_code": code, "stock_name": "", "sample_date": today,
                })
    if scanned == 0:
        raise ProviderError("TQ 扫描未取到任何个股所属指数（get_relation 全失败）")
    empty = [p["name"] for p in selected if not result[p["index_code"]]]
    if empty:
        raise ProviderError(f"TQ 未命中成分：{'、'.join(empty)}（通达信指数块缺失）")
    return result
