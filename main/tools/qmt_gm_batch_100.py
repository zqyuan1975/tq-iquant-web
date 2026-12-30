# -*- coding: utf-8 -*-
"""QMT / 掘金 / 通达信 批量报单测试工具：中证500 100 只 × 约 1 万元/只。

数据源（已按 0026 方案口径生成并落盘，与引擎无关，三引擎共用同一份名单保证可比）：
    .tmp_probe/orders100/pool100.json
    .tmp_probe/orders100/qmt_orders_100.json
    .tmp_probe/orders100/goldminer_orders_100.json
    .tmp_probe/orders100/tdx_orders_100.json
    .tmp_probe/orders100/orders_100.csv

用法（引擎逐个拉起来后执行）：
    python tools/qmt_gm_batch_100.py --engine qmt --check
    python tools/qmt_gm_batch_100.py --engine qmt --dry-run
    python tools/qmt_gm_batch_100.py --engine qmt --submit [--interval 1.1]
    python tools/qmt_gm_batch_100.py --engine goldminer --batch --price-mode zt [--timeout 1200]
    python tools/qmt_gm_batch_100.py --engine tdx --batch --price-mode zt --offset 0 --limit 50
    python tools/qmt_gm_batch_100.py --engine tdx --batch --price-mode zt --offset 50 --limit 50
    python tools/qmt_gm_batch_100.py --engine tdx --budget 9300 --dry-run --price-mode zt

说明：
- `--batch` 走批量快速通道 POST /api/live/sessions/{sid}/manual/batch-orders：
  连续推送全部显式价订单、跳过单槽 1000ms 节流与逐笔 /orders 回查，
  尾段一次 /orders 全表对账认领（要求会话 running 且 execution_mode=manual）。
  `--timeout` 默认 1200s，须大于整批预计耗时；超时仅客户端断开，后端继续推完，
  切勿据此重跑同一批。
- 逐笔 `--submit` 发 POST /api/live/sessions/{sid}/manual/orders
  （人工单有 1s 节流，100 笔约需 100s+，来自 tq_trade.manual_action_min_interval_ms 默认 1000）。
- 笔数 > 策略槽位上限（strategies.max_positions）时第 N+1 笔会被「槽位已满」拦截，
  脚本会原样记录并继续，最后汇总。上线前请确认目标策略名额 ≥ 100 或分策略提交。
- --price-mode ref（默认）：用 pool100.json 里的参考价（2026-12-29 收盘）；
  --price-mode zt：用涨停价（更容易成交，用于成交链路验证）。
- --budget N（默认 0=沿用名单原数量）：按参考价把每笔名义预算压到 N 元、向下取整手，
  只改 quantity、不改标的与价格，用于在账户可用资金不足以覆盖 zt_today 名义总额时
  保证两批都过资金闸门（闸门仍逐笔生效，不绕过）。
- --wait-before N：提交前强制等待 N 秒，两批之间留出交易引擎队列渲染/柜台回报时间。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

MAIN = Path(__file__).resolve().parents[1]
ROOT = MAIN.parent
OUT_DIR = ROOT / ".tmp_probe" / "orders100"
BASE = "http://127.0.0.1:8001/api"

ENGINES = {
    "qmt": {"session_id": 1, "bridge": "http://127.0.0.1:8790/ping", "engine": "iquant"},
    "goldminer": {"session_id": 2, "bridge": "http://127.0.0.1:7801/ping", "engine": "goldminer"},
    # 通达信走键鼠 UI「交易信号」窗，无 HTTP 桥；batch_auto 由 TdxTqDispatcher 驱动。
    "tdx": {"session_id": 3, "bridge": None, "engine": "tdx"},
}


def http_json(method: str, url: str, payload=None, timeout: float = 30.0):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"raw": raw[:500]}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:500]}
    except Exception as exc:  # noqa: BLE001 — 连接被拒/超时
        return 0, {"error": "%s: %s" % (type(exc).__name__, exc)}


def load_orders(engine: str, budget: float = 0) -> dict:
    path = OUT_DIR / ("%s_orders_100.json" % engine)
    if not path.exists():
        raise SystemExit("缺少订单文件：%s" % path)
    doc = json.loads(path.read_text(encoding="utf-8"))
    if budget and budget > 0:
        # 按参考价压缩单只预算，向下取整手；不改变标的、seq、价格口径。
        for o in doc["orders"]:
            q = int(float(budget) // float(o["price"]) // 100 * 100)
            if q <= 0:
                raise SystemExit("--budget %s 对 %s 不足一手" % (budget, o["stock_code"]))
            o["quantity"] = q
            o["amount"] = float(o["price"]) * q
    return doc


def cmd_check(engine: str, budget: float = 0) -> int:
    cfg = ENGINES[engine]
    sid = cfg["session_id"]
    print("== %s (session #%s) 状态核查 ==" % (engine, sid))
    code, body = http_json("GET", "%s/live/sessions/%s" % (BASE, sid))
    print("session http=%s code=%s" % (code, body.get("code")))
    data = body.get("data") or {}
    for k in ("id", "name", "status", "engine", "execution_mode", "signal_file_path",
              "live_capital", "engine_running", "bridge_online"):
        print("  %-18s = %s" % (k, data.get(k)))
    snap = data.get("account_snapshot") or {}
    print("  account_snapshot  = captured_at=%s total_asset=%s available_cash=%s mv=%s" % (
        snap.get("captured_at"), snap.get("total_asset"), snap.get("available_cash"),
        snap.get("market_value")))
    if not cfg.get("bridge"):
        print("  bridge ping       = N/A（通达信为键鼠 UI 通道，push_mode=batch_auto）")
    else:
        code, ping = http_json("GET", cfg["bridge"])
        if code == 0:
            print("  bridge ping       = 不可达 (%s)" % ping.get("error"))
        else:
            text = json.dumps(ping, ensure_ascii=False)
            print("  bridge ping       = http=%s %s" % (code, text[:240]))
    try:
        orders = load_orders(engine, budget)["orders"]
        zt_total = sum(_price_of(o, "zt") * o["quantity"] for o in orders)
        print("  订单文件           = %d 笔，参考价合计 %.0f 元，zt 名义合计 %.0f 元"
              "（前50=%.0f，后50=%.0f；预算=%s）" % (
                  len(orders), sum(o["amount"] for o in orders), zt_total,
                  sum(_price_of(o, "zt") * o["quantity"] for o in orders[:50]),
                  sum(_price_of(o, "zt") * o["quantity"] for o in orders[50:]),
                  budget or "名单原值"))
        if snap.get("available_cash") is not None:
            cap = float(snap["available_cash"]) * 0.98
            print("  资金闸门参考       = 可用 %.0f × 0.98 ≈ %.0f 元，zt 名义%s（差 %.0f）" % (
                float(snap["available_cash"]), cap,
                "够用" if zt_total <= cap else "不足",
                max(0.0, zt_total - cap)))
    except SystemExit as exc:
        print("  订单文件           = %s" % exc)
    return 0


def _price_of(o: dict, price_mode: str) -> float:
    """zt 模式用当日交易所涨停价（zt_today 优先，缺省回退 zt）；ref 模式用参考价。"""
    if price_mode == "zt":
        return float(o.get("zt_today") or o["zt"])
    return float(o["price"])


def _in_order_window(now: datetime) -> bool:
    """人工补单仅在交易日 09:30–11:30 / 13:00–15:00 放行（左闭右开，见 calendar）。"""
    t = (now.hour, now.minute)
    return (9, 30) <= t < (11, 30) or (13, 0) <= t < (15, 0)


def cmd_dry_run(engine: str, price_mode: str, budget: float = 0) -> int:
    doc = load_orders(engine, budget)
    orders = doc["orders"]
    total = sum(_price_of(o, price_mode) * o["quantity"] for o in orders)
    ref_total = sum(o["amount"] for o in orders)
    print("== %s 订单预演（不下单，价格模式=%s，预算=%s）==" % (
        engine, price_mode, budget or "名单原值"))
    print("  笔数=%d 总股数=%d 名义金额=%.2f（参考价口径 %.2f）" % (
        len(orders), sum(o["quantity"] for o in orders), total, ref_total))
    print("  两批拆分           = 前50 %.2f / 后50 %.2f" % (
        sum(_price_of(o, price_mode) * o["quantity"] for o in orders[:50]),
        sum(_price_of(o, price_mode) * o["quantity"] for o in orders[50:])))
    for o in orders[:5]:
        px = _price_of(o, price_mode)
        print("  #%03d %s %s price=%.2f qty=%d amount=%.0f (ref=%.2f)" % (
            o["seq"], o["stock_code"], o["name"], px, o["quantity"],
            px * o["quantity"], o["price"]))
    print("  ...")
    last = orders[-1]
    px = _price_of(last, price_mode)
    print("  #%03d %s %s price=%.2f qty=%d amount=%.0f (ref=%.2f)" % (
        last["seq"], last["stock_code"], last["name"], px, last["quantity"],
        px * last["quantity"], last["price"]))
    return 0


def cmd_submit(engine: str, interval: float, price_mode: str, strategy_id: int,
               limit: int, note: str, force: bool = False,
               batch: bool = False, timeout: float = 1200.0,
               offset: int = 0, budget: float = 0,
               wait_before: float = 0) -> int:
    cfg = ENGINES[engine]
    sid = cfg["session_id"]
    if wait_before > 0:
        print("批间等待 %.0f 秒（预留交易引擎窗口渲染/柜台回报/账户快照刷新）..."
              % wait_before, flush=True)
        time.sleep(wait_before)
    doc = load_orders(engine, budget)
    offset = max(0, int(offset))
    tail = doc["orders"][offset:]
    orders = tail[:limit] if limit > 0 else tail
    now = datetime.now()
    if not force and not _in_order_window(now):
        print("ERROR: %s 非交易时段（仅 09:30–11:30 / 13:00–15:00 放行），"
              "现在提交会被非交易时段闸门全部拦截；等待开盘或加 --force"
              % now.strftime("%H:%M:%S"))
        return 2

    code, body = http_json("GET", "%s/live/sessions/%s" % (BASE, sid))
    s = body.get("data") or {}
    if s.get("status") != "running":
        print("ERROR: session #%s 状态=%s，需先启动会话" % (sid, s.get("status")))
        return 2
    if str(s.get("execution_mode") or "").lower() != "manual":
        print("ERROR: session #%s execution_mode=%s，人工补单要求 manual（先 PUT 改会话配置再启动）"
              % (sid, s.get("execution_mode")))
        return 2

    if price_mode == "zt":
        bad = [o["stock_code"] for o in orders
               if not (_price_of(o, "zt") > o["price"])]
        if bad:
            print("ERROR: zt 模式存在非有效涨停价（<=参考价）的标的，需重拉当日涨跌停：%s"
                  % bad[:10])
            return 2
        if not any(o.get("zt_today") for o in orders):
            print("WARN: 名单缺少 zt_today（当日交易所涨停价），将使用旧 zt 字段——"
                  "请先跑 fetch_limits_today.py 并写入 zt_today")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = OUT_DIR / ("submit_%s_%s_o%d_%d%s.json" % (
        engine, stamp, offset, len(orders), "_batch" if batch else ""))
    items = [{
        "portfolio_strategy_id": doc.get("portfolio_strategy_id", 1),
        "strategy_id": strategy_id,
        "stock_code": o["stock_code"],
        "trade_type": "BUY",
        "quantity": o["quantity"],
        "price": _price_of(o, price_mode),
        "note": "%s #%03d %s" % (note, o["seq"], o["name"]),
    } for o in orders]
    t0 = time.time()
    if batch:
        # 批量快速通道：单次请求连续推送全部订单 + 尾段一次对账认领
        st, resp = http_json(
            "POST", "%s/live/sessions/%s/manual/batch-orders" % (BASE, sid),
            {"confirm": "BATCH", "items": items, "note": note},
            timeout=max(60.0, float(timeout)))
        rdata = resp.get("data") or {}
        if st == 200 and resp.get("code") == 0:
            accepted = int(rdata.get("submitted") or 0)
            blocked = int(rdata.get("blocked") or 0)
            failed = 0
            claimed = int(rdata.get("claimed") or 0)
            results = rdata.get("items") or []
            print("BATCH %s: 受理=%d 被拦=%d 尾段认领=%d 用时=%.1fs" % (
                engine, accepted, blocked, claimed, time.time() - t0))
            for it in results[:5]:
                print("  #%s %s -> %s" % (
                    it.get("index"), it.get("stock_code"),
                    it.get("live_order_id") if it.get("ok") else it.get("error")))
            print("  ...")
        else:
            accepted = blocked = claimed = 0
            failed = len(items)
            results = [{"http": st, "resp": resp}]
            print("BATCH FAIL %s: http=%s code=%s msg=%s" % (
                engine, st, resp.get("code"), resp.get("message")))
        elapsed = time.time() - t0
        summary = {"engine": engine, "session_id": sid, "at": stamp,
                   "batch": True, "count": len(items), "accepted": accepted,
                   "blocked": blocked, "failed": failed, "claimed": claimed,
                   "elapsed_sec": round(elapsed, 1), "price_mode": price_mode,
                   "strategy_id": strategy_id, "results": results}
        out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                            encoding="utf-8")
        print("DONE %s: accepted=%d blocked=%d failed=%d claimed=%d elapsed=%.1fs -> %s"
              % (engine, accepted, blocked, failed, claimed, elapsed, out_path))
        return 0 if failed == 0 else 1

    results = []
    accepted = blocked = failed = 0
    for i, o in enumerate(orders, 1):
        payload = items[i - 1]
        price = payload["price"]
        st, resp = http_json("POST", "%s/live/sessions/%s/manual/orders" % (BASE, sid),
                             payload, timeout=60)
        rdata = resp.get("data") or {}
        status = rdata.get("status") if isinstance(rdata, dict) else None
        row = {"seq": o["seq"], "stock_code": o["stock_code"], "quantity": o["quantity"],
               "price": price, "http": st, "resp": resp}
        results.append(row)
        if st == 200 and resp.get("code") == 0 and status == "accepted":
            accepted += 1
            tag = "accepted id=%s" % rdata.get("live_order_id")
        elif st == 200 and resp.get("code") == 0:
            blocked += 1
            tag = "blocked %s" % (resp.get("message") or "")
        else:
            failed += 1
            tag = "FAIL http=%s code=%s msg=%s" % (st, resp.get("code"), resp.get("message"))
        if i <= 3 or i % 10 == 0 or i == len(orders) or "FAIL" in tag or "blocked" in tag:
            print("  [%3d/%d] %s qty=%d px=%s -> %s" % (
                i, len(orders), o["stock_code"], o["quantity"], price, tag))
        if i < len(orders):
            time.sleep(interval)
    elapsed = time.time() - t0
    summary = {"engine": engine, "session_id": sid, "at": stamp, "count": len(orders),
               "accepted": accepted, "blocked": blocked, "failed": failed,
               "elapsed_sec": round(elapsed, 1), "price_mode": price_mode,
               "strategy_id": strategy_id, "results": results}
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print("DONE %s: accepted=%d blocked=%d failed=%d elapsed=%.1fs -> %s" % (
        engine, accepted, blocked, failed, elapsed, out_path))
    return 0 if failed == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--engine", choices=("qmt", "goldminer", "tdx"), required=True)
    ap.add_argument("--check", action="store_true", help="只读核查会话/桥/账户状态")
    ap.add_argument("--dry-run", action="store_true", help="打印订单计划，不下单")
    ap.add_argument("--submit", action="store_true", help="逐笔调用人工补单接口")
    ap.add_argument("--batch", action="store_true",
                    help="批量快速通道：单次请求推送全部 + 尾段一次对账认领（不再逐笔 429）")
    ap.add_argument("--interval", type=float, default=1.1,
                    help="相邻两笔间隔秒数（仅逐笔 --submit 使用；--batch 忽略）")
    ap.add_argument("--price-mode", choices=("ref", "zt"), default="ref",
                    help="ref=参考价(昨收)，zt=涨停价")
    ap.add_argument("--strategy-id", type=int, default=1)
    ap.add_argument("--offset", type=int, default=0, help="从名单第 offset 笔开始（配合 --limit 分批）")
    ap.add_argument("--limit", type=int, default=0, help="只发 N 笔（0=从 offset 到末尾）")
    ap.add_argument("--budget", type=float, default=0,
                    help="单只参考价名义预算（元，向下取整手；0=沿用名单原数量）。"
                         "用于压缩 zt_today 名义总额以适配账户可用资金，如 9300")
    ap.add_argument("--wait-before", type=float, default=0,
                    help="提交前强制等待 N 秒（用于两批之间留出引擎响应时间，如 60）")
    ap.add_argument("--note", default="100只1万元报单测试")
    ap.add_argument("--force", action="store_true",
                    help="忽略非交易时段闸门（默认拒绝，避免全网 blocked）")
    ap.add_argument("--timeout", type=float, default=1200.0,
                    help="--batch 单次请求等待后端整批返回的超时秒数（默认 1200，"
                         "须大于 笔数×每笔耗时，否则客户端先断开拿不到统计；"
                         "后端同步线程不会因客户端断开而停发，切勿超时后重跑同批）")
    args = ap.parse_args()

    if args.check:
        return cmd_check(args.engine, budget=args.budget)
    if args.dry_run:
        return cmd_dry_run(args.engine, args.price_mode, budget=args.budget)
    if args.submit or args.batch:
        return cmd_submit(args.engine, args.interval, args.price_mode,
                          args.strategy_id, args.limit, args.note, args.force,
                          batch=args.batch, timeout=args.timeout,
                          offset=args.offset, budget=args.budget,
                          wait_before=args.wait_before)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
