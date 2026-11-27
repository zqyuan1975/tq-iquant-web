"""
暴雷事件导入工具 — 把 F10 业绩预警 / 公告查询结果落为 event_flags.json
================================================================
数据源（均为 tdx-connector 白名单工具，会话中调用后结果落盘为文件）：
  1) tdx_api_data  entry=TdxSharePCCW.tdxf9_ag_cwsj_yjyj  → 业绩预警
  2) wenda_notice_query  keywords=立案调查,行政处罚,退市风险,... → 公告
  也可直接 --code --type --date 手工追加一条。

用法：
  python tools/import_events.py --file <MCP结果文件> --code 600519 --source f10
  python tools/import_events.py --code 600519 --type 立案调查 --date 2026-09-15 --source notice
  python tools/import_events.py --list
"""
import os
import sys
import json
import argparse
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools.import_mcp import extract_json

STATE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state")
EVENT_PATH = os.path.join(STATE_DIR, "event_flags.json")


def _load() -> dict:
    if not os.path.exists(EVENT_PATH):
        return {}
    try:
        with open(EVENT_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _save(data: dict):
    with open(EVENT_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _norm_date(s) -> str:
    s = str(s).replace("/", "-")
    return s[:10] if len(s) >= 10 else datetime.now().strftime("%Y-%m-%d")


def append_event(code: str, ev_type: str, date: str, source: str, detail: str = ""):
    data = _load()
    code = str(code).zfill(6)
    lst = data.setdefault(code, [])
    # 去重：同类型同日期同来源不重复写
    key = (ev_type, _norm_date(date), source)
    if any((e.get("type"), e.get("announce_date"), e.get("source")) == key for e in lst if isinstance(e, dict)):
        return False
    lst.append({
        "type": ev_type,
        "announce_date": _norm_date(date),
        "source": source,
        "detail": detail[:200],
    })
    _save(data)
    return True


def import_file(path: str, code: str, source: str) -> int:
    """从 MCP 结果文件抽取事件。尽力解析常见字段，解析不出的条目跳过并提示。"""
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        raw = extract_json(text)
    except ValueError:
        print("⚠️ 未找到可解析JSON，请用 --code --type --date 手工录入")
        return 0
    tables = raw.get("tables") or []
    rows = []
    for t in tables:
        if isinstance(t, dict):
            rows.extend(t.get("rows") or [])
    if not rows and isinstance(raw.get("data"), list):
        rows = raw["data"]
    n = 0
    KEYWORDS = ["立案", "处罚", "退市风险", "预亏", "预减", "变脸", "非标",
                "无法表示意见", "诉讼", "资金占用", "违规担保", "造假", "警示函"]
    # 否定语境：公告正文常出现"本人不是被立案调查的人""不存在违规担保"等声明，
    # 这类文本命中关键词但不是暴雷事件。必须排除，否则独董声明会造成大量误报。
    NEGATION = ["不是", "不存在", "未有", "未发生", "无涉及", "未受到", "未被",
                "声明与承诺", "候选人声明", "提名人声明", "任职资格", "独立性质疑"]
    # 风险标题词：标题本身需带实质性事件特征才算命中
    RISK_TITLE = ["立案", "调查", "处罚", "警示函", "退市风险", "预亏", "预减",
                  "业绩变脸", "非标", "无法表示意见", "诉讼", "仲裁", "资金占用",
                  "违规担保", "造假", "监管函", "问询函", "关注函", "纪律处分"]
    # 融资/再融资类问询函属于正常审核流程，不是监管风险事件，排除
    BENIGN = ["审核问询函", "问询函回复", "募集说明书", "GDR", "全球存托凭证", "注册申请"]
    # 规范事件类型 → 必须与 config.yaml screening.risk_filter.暴雷判据.关键词 一致，
    # 否则 risk_filter 的 _event_hit_recent 用 config 关键词匹配时命不中。
    TYPE_MAP = [
        (["立案"], "立案调查"),
        (["处罚", "警示函", "纪律处分"], "行政处罚"),
        (["退市风险"], "退市风险警示"),
        (["预亏", "预减"], "业绩预亏"),
        (["变脸"], "业绩变脸"),
        (["非标"], "审计意见非标"),
        (["无法表示意见"], "无法表示意见"),
        (["诉讼", "仲裁"], "重大诉讼"),
        (["资金占用"], "资金占用"),
        (["违规担保"], "违规担保"),
        (["造假"], "财务造假"),
        (["问询函", "关注函", "监管函"], "监管问询"),
    ]
    header = None
    for r in rows:
        title = ""
        date_val = ""
        summary = ""
        if isinstance(r, list):
            # wenda_notice_query 二维数组：首行为表头 ["标题","时间",...]
            if not header:
                header = [str(x) for x in r]
                continue
            rec = dict(zip(header, r))
            title = str(rec.get("标题") or rec.get("title") or "")
            date_val = str(rec.get("时间") or rec.get("公告日期") or rec.get("日期") or "")
            summary = str(rec.get("摘要") or "")
        elif isinstance(r, dict):
            title = str(r.get("标题") or r.get("title") or r.get("name") or "")
            date_val = str(r.get("时间") or r.get("公告日期") or r.get("日期") or
                           r.get("reportDate") or r.get("date") or "")
            summary = " ".join(str(v) for v in r.values() if isinstance(v, str))
        else:
            continue
        if not title:
            continue
        if any(neg in title for neg in NEGATION):
            continue
        if any(x in title for x in BENIGN):
            continue  # 融资审核问询，非暴雷
        hit = next((k for k in RISK_TITLE if k in title), None)
        if not hit:
            continue
        if "声明" in title and any(neg in summary for neg in ["不是", "不存在", "未受到"]):
            continue
        # 映射到 config 规范事件类型
        ev_type = next((canonical for words, canonical in TYPE_MAP
                        if any(w in title for w in words)), None)
        if not ev_type:
            ev_type = hit
        date = date_val or datetime.now().strftime("%Y-%m-%d")
        detail = title + " | " + summary[:100]
        if append_event(code, ev_type, str(date), source, detail):
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser(description="导入暴雷事件到 event_flags.json")
    ap.add_argument("--file", help="MCP结果文件路径")
    ap.add_argument("--code", help="股票代码")
    ap.add_argument("--type", help="事件类型(手工模式)")
    ap.add_argument("--date", help="公告日期 YYYY-MM-DD(手工模式)")
    ap.add_argument("--source", default="notice", help="来源标记: f10/notice/manual")
    ap.add_argument("--detail", default="", help="补充描述")
    ap.add_argument("--list", action="store_true", help="列出当前事件表")
    args = ap.parse_args()

    if args.list:
        data = _load()
        real = {k: v for k, v in data.items() if not str(k).startswith("_")}
        print(json.dumps(real, ensure_ascii=False, indent=2))
        return

    if args.file and args.code:
        n = import_file(args.file, str(args.code).zfill(6), args.source)
        print(f"✅ {args.code}: 导入 {n} 条事件 → {EVENT_PATH}")
    elif args.code and args.type:
        ok = append_event(args.code, args.type, args.date or datetime.now().strftime("%Y-%m-%d"),
                          args.source, args.detail)
        print(f"{'✅ 已写入' if ok else '⏭️ 已存在'}: {args.code} {args.type}")
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
