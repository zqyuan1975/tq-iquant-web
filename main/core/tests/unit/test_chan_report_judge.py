"""复盘报告 09/10 节结构化判定测试（2026-12-02）。

覆盖：空仓日、非交易日、文件缺失、只有 e2e 测试单、时区换算、复盘覆盖缺口、
report_builder 缺上下文时的降级文案。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from core.chan import chan_judge_archive as archive
from core.chan import chan_report_judge_service as judge
from core.models import ChanOrderSheet


# ---------------------------------------------------------------- 工具

_DEFAULT_CREATED = object()


def _sheet(db, *, trade_date="2026-12-02", code="000333", signal_name="CHAN_B2",
           signal_type="OPEN", status="filled", created_at=_DEFAULT_CREATED,
           approved_at=None, snapshot=None, risk_checks=None,
           filled_qty=500, filled_price=10.0):
    if created_at is _DEFAULT_CREATED:
        created_at = datetime(2026, 12, 2, 6, 35, 0)  # UTC 06:35 → 上海 14:35
    row = ChanOrderSheet(
        trade_date=date.fromisoformat(trade_date),
        code=code, name="测试标的", signal_name=signal_name, signal_type=signal_type,
        status=status,
        created_at=created_at,
        approved_at=approved_at,
        filled_qty=filled_qty, filled_price=filled_price,
        snapshot=json.dumps(snapshot or {}, ensure_ascii=False),
        risk_checks=json.dumps(risk_checks or {}, ensure_ascii=False),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _rules(ctx):
    return {r["idx"]: r for r in ctx["rules"]}


def _sessions(ctx):
    return {s["key"]: s for s in ctx["sessions"]}


@pytest.fixture
def timeline(tmp_path):
    """一个「流程都跑过」的时间表目录（盘前/盘中/盘后 + 8 边界留档）。"""
    (tmp_path / "premarket_2026-12-02.json").write_text(json.dumps({
        "date": "2026-12-02", "at": "2026-12-02T09:15:11", "window": "09:15-09:30",
        "ok": True, "market": {"ok": True, "systemic_risk": False},
        "core_pool": [], "errors": [], "n_runs": 1,
        "runs": [{"at": "2026-12-02T09:15:11", "ok": True}],
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "hourly_2026-12-02.json").write_text(json.dumps({
        "date": "2026-12-02",
        "records": [{"boundary": b, "at": f"2026-12-02T{b}:05", "summary": {}}
                    for b in ("10:30", "11:30", "13:30", "14:30")],
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "postmarket_2026-12-02.json").write_text(json.dumps({
        "date": "2026-12-02", "at": "2026-12-02T15:15:17", "window": "15:00-15:30",
        "ok": True, "data_ready": True, "data_settled": True,
        "operations": {"count": 0, "by_status": {}},
        "holdings": {"rows": []}, "errors": [], "n_runs": 1,
    }, ensure_ascii=False), encoding="utf-8")
    return tmp_path


def _patch_world(monkeypatch, calendar, reports, tt_dir, *, positions=None,
                 boundaries=None, marks=None, weights=None):
    monkeypatch.setattr(judge, "_calendar", lambda: list(calendar))
    monkeypatch.setattr(judge, "_reports", lambda: set(reports))
    monkeypatch.setattr(judge, "_timetable_dir", lambda: Path(tt_dir))
    monkeypatch.setattr(judge, "_positions", lambda db, day: list(positions or []))
    monkeypatch.setattr(judge, "_position_weights", lambda db, day: (
        weights if weights is not None else
        {"known": True, "items": [], "reason": None}))
    monkeypatch.setattr(archive, "boundaries_of",
                        lambda day: list(boundaries if boundaries is not None else []))
    monkeypatch.setattr(archive, "boundary_marks", lambda day: dict(marks or {}))


# ---------------------------------------------------------------- 铁律

def test_empty_position_trading_day(db_session, timeline, monkeypatch):
    """空仓且有完整流程记录：交易类铁律应为「不适用」，不是「通过」。"""
    _patch_world(monkeypatch, ["2026-12-01", "2026-12-02"],
                 {"2026-12-01", "2026-12-02"}, timeline,
                 boundaries=list(judge.SCHEDULER_BOUNDARIES),
                 marks={b: {"empty_pool": True} for b in judge.SCHEDULER_BOUNDARIES})
    ctx = judge.build_context(db_session, "2026-12-02")

    rules = _rules(ctx)
    assert ctx["ok"] is True and ctx["trading_day"] is True
    assert rules[1]["status"] == judge.NA
    assert rules[2]["status"] == judge.NA
    assert rules[3]["status"] == judge.NA
    assert rules[4]["status"] == judge.NA
    assert rules[6]["status"] == judge.NA
    assert rules[7]["status"] == judge.NA
    assert rules[8]["status"] == judge.NA
    # 复盘覆盖完整（当日报告本次生成中，不计缺失）
    assert rules[5]["status"] == judge.PASS

    sessions = _sessions(ctx)
    assert sessions["premarket"]["status"] == judge.PASS
    assert sessions["boundaries"]["status"] == judge.PASS
    assert sessions["boundaries"]["metrics"]["n_recorded"] == 8
    assert sessions["boundaries"]["metrics"]["hourly_done"] == [
        "10:30", "11:30", "13:30", "14:30"]
    assert sessions["buy_window"]["status"] == judge.NA
    assert sessions["postmarket"]["status"] == judge.PASS


def test_non_trading_day_all_not_applicable(db_session, tmp_path, monkeypatch):
    """周六：所有铁律/时段都不适用，绝不显示通过。"""
    _patch_world(monkeypatch, ["2026-12-03", "2026-12-04"],
                 {"2026-12-03", "2026-12-04"}, tmp_path)
    ctx = judge.build_context(db_session, "2026-12-05")

    assert ctx["trading_day"] is False
    assert {r["status"] for r in ctx["rules"]} == {judge.NA}
    assert {s["status"] for s in ctx["sessions"]} == {judge.NA}


def test_missing_files_are_violate_or_unknown_not_pass(db_session, tmp_path, monkeypatch):
    """交易日但盘前/盘后/边界文件全缺：流程时段判违反，交易类因无数据不判通过。"""
    _patch_world(monkeypatch, ["2026-12-01", "2026-12-02"],
                 {"2026-12-01", "2026-12-02"}, tmp_path)
    ctx = judge.build_context(db_session, "2026-12-02")

    sessions = _sessions(ctx)
    assert sessions["premarket"]["status"] == judge.VIOLATE
    assert sessions["boundaries"]["status"] == judge.VIOLATE
    assert sessions["postmarket"]["status"] == judge.VIOLATE
    assert sessions["buy_window"]["status"] == judge.NA
    assert _rules(ctx)[2]["status"] == judge.NA
    assert _rules(ctx)[1]["status"] == judge.NA
    assert _rules(ctx)[5]["status"] == judge.PASS


def test_only_e2e_test_sheet_is_not_a_buy(db_session, timeline, monkeypatch):
    """只有一张 approved 的 e2e 测试单：不计入「已执行买入」，窗口判不适用。"""
    _sheet(db_session, status="approved", created_at=datetime(2026, 12, 2, 14, 34, 35),
           approved_at=datetime(2026, 12, 2, 22, 34, 35),
           snapshot={"test_bypass": {"enabled": True, "reason": "e2e"}})
    _patch_world(monkeypatch, ["2026-12-01", "2026-12-02"],
                 {"2026-12-01", "2026-12-02"}, timeline,
                 boundaries=list(judge.SCHEDULER_BOUNDARIES))
    ctx = judge.build_context(db_session, "2026-12-02")

    assert _rules(ctx)[2]["status"] == judge.NA
    win = _sessions(ctx)["buy_window"]
    assert win["status"] == judge.NA
    assert win["metrics"]["n_created"] == 1
    assert win["metrics"]["n_executed"] == 0
    assert win["metrics"]["n_filled"] == 0


def test_timezone_created_at_utc_and_approved_at_local(db_session, timeline, monkeypatch):
    """created_at 是 UTC（+8 后 14:35 在窗口内）；approved_at 是本地 naive。"""
    row_in = _sheet(db_session, code="000001", created_at=datetime(2026, 12, 2, 6, 35))
    row_out = _sheet(db_session, code="000002", created_at=datetime(2026, 12, 2, 3, 0))
    _patch_world(monkeypatch, ["2026-12-01", "2026-12-02"],
                 {"2026-12-01", "2026-12-02"}, timeline,
                 boundaries=list(judge.SCHEDULER_BOUNDARIES))

    dt, source = judge._sheet_time(row_in)
    assert judge._hhmm(dt) == "14:35" and "UTC→+8" in source
    dt2, source2 = judge._sheet_time(row_out)
    assert judge._hhmm(dt2) == "11:00" and "UTC→+8" in source2

    ctx = judge.build_context(db_session, "2026-12-02")
    rule2 = _rules(ctx)[2]
    assert rule2["status"] == judge.VIOLATE
    assert any("11:00" in str(e.get("value")) for e in rule2["evidence"])

    # approved_at 本地口径原样（不再 +8）；created_at 缺失时才回退到它
    row_local = _sheet(db_session, code="000003", created_at=None,
                       approved_at=datetime(2026, 12, 2, 14, 40), status="submitted")
    db_session.expunge(row_local)
    row_local.created_at = None
    dt3, src3 = judge._sheet_time(row_local)
    assert judge._hhmm(dt3) == "14:40" and "approved_at" in src3


def test_review_coverage_gap_reports_missing_dates(db_session, tmp_path, monkeypatch):
    """复盘覆盖缺口：缺失日期必须进证据，状态为违反。"""
    calendar = []
    d = date(2026, 11, 2)
    while len(calendar) < 23:
        if d.weekday() < 5:
            calendar.append(d.isoformat())
        d = date.fromordinal(d.toordinal() + 1)
    day = calendar[-1]
    reports = set(calendar[:-3])  # 最后 3 个交易日（不含当日）缺报告
    _patch_world(monkeypatch, calendar, reports, tmp_path)

    ctx = judge.build_context(db_session, day)
    rule5 = _rules(ctx)[5]
    assert rule5["status"] == judge.VIOLATE
    assert any("缺复盘" in str(e.get("value")) for e in rule5["evidence"])
    assert "缺" in rule5["summary"]


# ---------------------------------------------------------------- 前置缺口

def test_judge_archive_records_empty_pool_boundary(tmp_path, monkeypatch):
    """空池日也写边界标记：能区分「没跑」与「跑了但空池」。"""
    monkeypatch.setattr(archive, "_dir", lambda: tmp_path)
    n = archive.append("2026-12-02", "10:00", [])
    assert n == 0
    assert archive.boundaries_of("2026-12-02") == ["10:00"]
    assert archive.boundary_marks("2026-12-02")["10:00"]["empty_pool"] is True


def test_timetable_run_history_appended(tmp_path, monkeypatch):
    """盘前/盘后结果追加 runs[]，才能回答「跑了几次」。"""
    from core.chan import chan_timetable_service as tt
    monkeypatch.setattr(tt, "_out_dir", lambda: tmp_path)
    first = {"at": "2026-12-02T09:15:11", "ok": True, "errors": []}
    tt._append_run("premarket_2026-12-02.json", first)
    tt._write_json("premarket_2026-12-02.json", first)
    second = {"at": "2026-12-02T09:16:02", "ok": False, "errors": ["x"]}
    tt._append_run("premarket_2026-12-02.json", second)
    tt._write_json("premarket_2026-12-02.json", second)
    payload = json.loads((tmp_path / "premarket_2026-12-02.json").read_text(
        encoding="utf-8"))
    assert payload["n_runs"] == 2
    assert len(payload["runs"]) == 2
    assert payload["first_run_at"] == "2026-12-02T09:15:11"


# ---------------------------------------------------------------- 报告渲染

def _load_report_builder():
    from core.chan.adapter import vendor_path
    root = Path(vendor_path())
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    path = root / "reports" / "report_builder.py"
    spec = importlib.util.spec_from_file_location("vendor_report_builder_t", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_md(mod, tmp_path, ctx_path):
    mod.REPORT_DIR = str(tmp_path / "reports")
    (tmp_path / "reports").mkdir(parents=True, exist_ok=True)
    return mod.build_report(
        market={"close": 3300.0, "change_pct": 0.1, "state": "震荡"},
        watchlist=[], holdings=[],
        risk_check={"position": {"ok": True, "label": "仓位合规", "violations": []}},
        meta={"asof": "2026-12-02", "three_step": {}, "discipline_review": {}},
    )


def test_report_builder_without_context_shows_unknown(tmp_path, monkeypatch):
    """缺上下文：09/10 必须显示「无法判定（缺少平台判定上下文）」，不是待检。"""
    mod = _load_report_builder()
    monkeypatch.setenv("CHAN_REPORT_CONTEXT", str(tmp_path / "missing.json"))
    path = _build_md(mod, tmp_path, None)
    text = Path(path).read_text(encoding="utf-8")
    assert "无法判定（缺少平台判定上下文）" in text
    assert "当日操盘流程执行核对（报告日 2026-12-02）" in text
    assert "⏳ 无法判定" in text
    assert "待检" not in text


def test_three_step_verdict_matches_real_pool_membership(tmp_path, monkeypatch):
    """三步法结论列必须与真实入池一致：双达标但缺 R 字段不得标「入池」。

    2026-12-19 修复：旧版仅按 (wy_pass and ma_ok) 就标「✅ 双达标·入池」，
    但 core_pool 已由 _complete_buy_plan 过滤，导致报告自相矛盾（表格说入池、
    最终章节说空仓）。这里锁定：只有真实进 core/backup 池的标的才标入池。
    """
    mod = _load_report_builder()
    three_step = {
        "step1": {
            "000001": {"name": "双达标缺R", "market": "主板", "buy_type": ""},
            "000002": {"name": "核心池标的", "market": "主板", "buy_type": "一买"},
            "000003": {"name": "补充池标的", "market": "主板", "buy_type": "类二买"},
            "000004": {"name": "双达标但无买点", "market": "主板", "buy_type": ""},
        },
        "step2": {
            "000001": {"passed": True, "score": 2, "spring": True, "st": True,
                       "effort": False, "sos": False},
            "000002": {"passed": True, "score": 3, "spring": True, "st": True,
                       "effort": True, "sos": False},
            "000003": {"passed": True, "score": 2, "spring": False, "st": True,
                       "effort": True, "sos": False},
            "000004": {"passed": True, "score": 2, "spring": True, "st": False,
                       "effort": True, "sos": False},
        },
        "step3": {
            "000001": {"score": 6, "max_score": 8, "operable": True, "level": "偏强"},
            "000002": {"score": 7, "max_score": 8, "operable": True, "level": "偏强"},
            "000003": {"score": 5, "max_score": 8, "operable": True, "level": "可操作"},
            "000004": {"score": 8, "max_score": 8, "operable": True, "level": "强势"},
        },
        "core_pool": [{"code": "000002", "name": "核心池标的", "buy_type": "一买",
                       "wyckoff_score": 3, "ma_score": 7, "total_score": 13,
                       "entry_price": 10.0, "atr": 0.2, "atr_pct": 0.02,
                       "stop_loss": 9.7, "target1": 10.6, "target2": 11.0,
                       "r1": 3.0, "r2": 5.0, "features": "底分型+底背驰"}],
        "backup_pool": [{"code": "000003", "name": "补充池标的", "buy_type": "类二买",
                         "wyckoff_score": 2, "ma_score": 5, "total_score": 9}],
    }
    mod.REPORT_DIR = str(tmp_path / "reports")
    (tmp_path / "reports").mkdir(parents=True, exist_ok=True)
    path = mod.build_report(
        market={"close": 3300.0, "change_pct": 0.1, "state": "震荡"},
        watchlist=[], holdings=[],
        risk_check={"position": {"ok": True, "label": "仓位合规", "violations": []}},
        meta={"asof": "2026-12-19", "three_step": three_step,
              "discipline_review": {}},
    )
    text = Path(path).read_text(encoding="utf-8")

    # 只取第三步表格段（第一/二步也有 | 000xxx 行，会覆盖字典）
    step3_block = text.split("### 第三步")[1].split("## 三、最终核心自选池")[0]
    rows = {ln.split("|")[1].strip(): ln for ln in step3_block.splitlines()
            if ln.startswith("| 000")}
    assert set(rows) == {"000001", "000002", "000003", "000004"}
    # 真实入池的标的：标注入池渠道（核心池=可交易候选；补充池=仅观察）
    assert "✅ 入核心池" in rows["000002"]
    assert "◑ 入补充池（观察）" in rows["000003"]
    # 双达标但无买点/缺 R 字段：不得标「入池」
    assert "双达标·未入池" in rows["000001"]
    assert "双达标·未入池" in rows["000004"]
    # 三步法结论列整体不再出现误导性的旧文案
    assert "✅ 双达标·入池" not in text


def test_empty_pool_wording_explains_double_pass_filter(tmp_path, monkeypatch):
    """核心池空且存在双达标标的时：文案须解释「缺买点/R字段」而非笼统说无标的。"""
    mod = _load_report_builder()
    three_step = {
        "step1": {"000001": {"name": "双达标缺R", "market": "主板", "buy_type": ""}},
        "step2": {"000001": {"passed": True, "score": 2, "spring": True, "st": True,
                             "effort": False, "sos": False}},
        "step3": {"000001": {"score": 6, "max_score": 8, "operable": True, "level": "偏强"}},
        "core_pool": [], "backup_pool": [],
    }
    mod.REPORT_DIR = str(tmp_path / "reports")
    (tmp_path / "reports").mkdir(parents=True, exist_ok=True)
    path = mod.build_report(
        market={"close": 3300.0, "change_pct": 0.1, "state": "震荡"},
        watchlist=[], holdings=[],
        risk_check={"position": {"ok": True, "label": "仓位合规", "violations": []}},
        meta={"asof": "2026-12-19", "three_step": three_step,
              "discipline_review": {}},
    )
    text = Path(path).read_text(encoding="utf-8")
    assert "有 1 只标的威科夫与均线双达标" in text
    assert "结构买点 + 完整 R 字段" in text
    assert "双达标≠可交易" in text


def test_report_builder_renders_status_and_evidence(tmp_path, monkeypatch):
    """有上下文：渲染状态/细项/证据表（首列代码保留 6 位便于前端联动）。"""
    mod = _load_report_builder()
    ctx = {
        "ok": True, "day": "2026-12-02",
        "rules": [{
            "idx": 2, "rule": "买入只在14:30-14:50，其余时间不操作",
            "status": "violate", "label": "违反", "summary": "1 笔已执行买入在窗口外",
            "subchecks": [{"key": "2a", "label": "已执行买入时段", "status": "violate",
                           "detail": "11:00 在窗口外", "evidence": []}],
            "evidence": [{"code": "000001", "at": "2026-12-02 11:00", "sheet_id": 9,
                          "value": "11:00 在 14:30-14:50 之外", "source": "created_at"}],
        }],
        "sessions": [{
            "key": "buy_window", "window": "14:30-14:50", "title": "唯一操作窗口",
            "status": "violate", "label": "违反", "at": "2026-12-02 11:00",
            "summary": "1 笔已执行买入在窗口外",
            "metrics": {"n_created": 1, "n_executed": 1, "n_filled": 1},
            "evidence": [{"code": "000001", "at": "2026-12-02 11:00", "sheet_id": 9,
                          "value": "窗口内=False", "source": "created_at"}],
            "unknown_reason": None,
        }],
        "data_gaps": ["成交时间缺失"],
    }
    ctx_path = tmp_path / "report_context_20261202.json"
    ctx_path.write_text(json.dumps(ctx, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("CHAN_REPORT_CONTEXT", str(ctx_path))

    path = _build_md(mod, tmp_path, ctx_path)
    text = Path(path).read_text(encoding="utf-8")
    assert "❌ 违反" in text
    assert "| 000001 | 2026-12-02 11:00 | #9 |" in text
    assert "口径缺口（不判通过）" in text
    assert "当日操盘流程执行核对（报告日 2026-12-02）" in text
