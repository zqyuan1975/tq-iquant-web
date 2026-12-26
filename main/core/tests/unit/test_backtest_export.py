"""K6 导出（CSV / PDF）单测。

CSV 是纯函数：直接喂详情 payload 校验表头/内容/BOM。
PDF 依赖外部浏览器，单测只覆盖控制流：找不到浏览器 → 明确异常；
浏览器产出 %PDF 文件 → 原样返回。
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from core.services import backtest_export as be


def _detail() -> dict:
    return {
        "record": {
            "id": 7, "name": "导出用例",
            "start_date": "2026-07-29", "end_date": "2026-07-31",
        },
        "trades": [
            {
                "bar_time": "2026-07-30 10:00:00", "strategy_name": "s1",
                "signal_name": "open_sig", "stock_code": "000001.SZ",
                "trade_type": "BUY", "price": 10.0, "quantity": 1000,
                "amount": 10000.0, "commission": 5.0,
                "stamp_duty": 0.0, "transfer_fee": 0.0,
            },
            {
                "bar_time": "2026-07-31 14:00:00", "strategy_name": "s1",
                "signal_name": "close_sig", "stock_code": "000001.SZ",
                "trade_type": "SELL", "price": 11.0, "quantity": 1000,
                "amount": 11000.0, "commission": 5.0,
                "stamp_duty": 5.5, "transfer_fee": 0.1,
            },
        ],
        "snapshots": [
            {"snap_date": "2026-07-30", "total_value": 100000.0, "cash": 90000.0,
             "market_value": 10000.0, "daily_return": 0.0,
             "cumulative_return": 0.0, "benchmark_value": 1.0,
             "gate_state": "neutral", "gate_strength": 0.5},
        ],
        "evaluations": {
            "total_return": 0.01, "annual_return": 0.12, "max_drawdown": -0.05,
            "total_trades": 2,
        },
        "cost_capacity": {
            "explicit": {"total_cost": 10.6, "cost_drag_ratio": 0.02,
                         "initial_capital": 100000.0, "total_withdraw": 0.0},
            "slippage": {"comparable_to_configured": True,
                         "realized_slippage_bps": 12.0},
        },
    }


def test_build_csv_trades():
    text = be.build_csv(_detail(), "trades")
    assert text.startswith("\ufeff")           # Excel 友好 BOM
    lines = text.lstrip("\ufeff").splitlines()
    assert lines[0].split(",")[:5] == ["时间", "策略", "信号", "代码", "方向"]
    # 金额类列统一带单位（价格/数量不是金额，不加）
    assert lines[0].split(",")[7:11] == ["金额(元)", "佣金(元)", "印花税(元)", "过户费(元)"]
    assert "000001.SZ" in lines[1]
    assert "买入" in lines[1]
    assert "卖出" in lines[2]
    sell = lines[2].split(",")
    assert sell[4] == "卖出"
    assert sell[8:11] == ["5.0", "5.5", "0.1"]  # 佣金 / 印花税 / 过户费


def test_build_csv_snapshots_and_metrics():
    snap = be.build_csv(_detail(), "snapshots").lstrip("\ufeff").splitlines()
    assert snap[0].split(",")[:4] == ["日期", "总资产(元)", "现金(元)", "持仓市值(元)"]
    assert "基准值(元)" in snap[0]
    assert snap[1].startswith("2026-07-30")

    metrics = be.build_csv(_detail(), "metrics").lstrip("\ufeff").splitlines()
    assert metrics[0] == "指标,数值"
    joined = "\n".join(metrics)
    # P1-6：导出统一百分数并带 (%) 后缀（内部口径仍是小数）。
    assert "总收益(%)" in joined and "1.0" in joined
    assert "成本拖累占比(%)" in joined and "2.0" in joined
    assert "交易成本/日均总资产(%)" in joined
    assert "初始本金(元)" in joined and "100000.0" in joined
    assert "累计出金(回加净收益)(元)" in joined
    assert "实现滑点(成交额加权)(bps)" in joined
    assert "交易成本合计" in joined and "10.6" in joined


def test_build_csv_metrics_appends_strategy_contributions():
    """指标汇总 CSV 末尾追加策略级收益贡献（主口径），既有组合级行逐字不变。"""
    base = _detail()
    baseline = be.build_csv(base, "metrics").lstrip("\ufeff").splitlines()
    detail = _detail()
    detail["strategy_contributions"] = [
        {
            "strategy_id": 1, "strategy_name": "动量,增强",
            "contribution_rate": 0.0801, "contribution_amount": 80100.0,
            "initial_allocation": 500000.0, "ending_ledger_value": 580100.0,
            "min_ledger_cash": -12345.67, "overdrawn": True,
        },
        {
            "strategy_id": 2, "strategy_name": "空仓策略",
            "contribution_rate": 0.0, "contribution_amount": 0.0,
            "initial_allocation": 500000.0, "ending_ledger_value": 500000.0,
            "min_ledger_cash": 500000.0, "overdrawn": False,
        },
    ]
    detail["strategy_contribution_summary"] = {
        "contribution_sum_rate": 0.0801, "has_overdrawn": True,
    }
    lines = be.build_csv(detail, "metrics").lstrip("\ufeff").splitlines()
    # 既有组合级行顺序与数值逐字不变，贡献行只追加在末尾
    assert lines[:len(baseline)] == baseline
    assert lines[0] == "指标,数值"
    kv = dict(line.split(",", 1) for line in lines)
    p1 = "策略 #1 动量 增强"
    assert kv[f"{p1} · 贡献收益率(%)"] == "8.01"
    assert kv[f"{p1} · 贡献金额(元)"] == "80100.0"
    assert kv[f"{p1} · 期初分账资金(元)"] == "500000.0"
    assert kv[f"{p1} · 期末分账净值(元)"] == "580100.0"
    assert kv[f"{p1} · 分账现金最低值(元)"] == "-12345.67"
    assert kv[f"{p1} · 分账现金透支"] == "是"
    assert kv["策略 #2 空仓策略 · 分账现金透支"] == "否"
    assert kv["收益贡献归因 · 贡献收益率合计(%)"] == "8.01"
    assert kv["收益贡献归因 · 存在跨策略融资透支"] == "是"
    assert all(len(line.split(",")) == 2 for line in lines)  # 策略名中的逗号已清洗


def test_build_csv_metrics_contribution_fallback_from_evaluations():
    """无 strategy_contributions 时，从 strategy_evaluations 注入字段回显，不报错。"""
    detail = _detail()
    detail["strategy_evaluations"] = [{
        "strategy_id": 9, "strategy_name": "回退策略", "total_return": 0.25,
        "contribution_rate": 0.125, "contribution_amount": 12500.0,
        "overdrawn": False, "min_ledger_cash": 1000.0,
    }]
    kv = dict(line.split(",", 1)
              for line in be.build_csv(detail, "metrics").lstrip("\ufeff").splitlines())
    assert kv["策略 #9 回退策略 · 贡献收益率(%)"] == "12.5"
    assert kv["策略 #9 回退策略 · 贡献金额(元)"] == "12500.0"
    assert kv["策略 #9 回退策略 · 期初分账资金(元)"] == ""
    assert kv["策略 #9 回退策略 · 分账现金透支"] == "否"


def test_build_csv_rejects_unknown_kind():
    with pytest.raises(ValueError):
        be.build_csv(_detail(), "pdf")


def test_find_pdf_browser_prefers_env(tmp_path, monkeypatch):
    fake = tmp_path / "browser.exe"
    fake.write_bytes(b"stub")
    monkeypatch.setenv("TQ_PDF_BROWSER", str(fake))
    assert be.find_pdf_browser() == str(fake)


def test_html_to_pdf_unavailable(monkeypatch):
    monkeypatch.delenv("TQ_PDF_BROWSER", raising=False)
    monkeypatch.setattr(be, "find_pdf_browser", lambda: None)
    with pytest.raises(be.PdfExportUnavailable):
        be.html_to_pdf("<html></html>")


def test_html_to_pdf_success_control_flow(tmp_path, monkeypatch):
    """浏览器写入 %PDF 文件 → 原样返回字节；不依赖真实浏览器。"""
    monkeypatch.setattr(be, "find_pdf_browser", lambda: "C:/fake/msedge.exe")

    def fake_run(cmd, **kwargs):
        target = next(c for c in cmd if c.startswith("--print-to-pdf="))
        Path(target.split("=", 1)[1]).write_bytes(b"%PDF-1.4 fake")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(be.subprocess, "run", fake_run)
    assert be.html_to_pdf("<html></html>").startswith(b"%PDF")


def test_html_to_pdf_gives_up_without_output(monkeypatch):
    monkeypatch.setattr(be, "find_pdf_browser", lambda: "C:/fake/msedge.exe")
    monkeypatch.setattr(
        be.subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=0))
    with pytest.raises(be.PdfExportUnavailable):
        be.html_to_pdf("<html></html>")
