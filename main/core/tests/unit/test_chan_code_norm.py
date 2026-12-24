"""代码归一化（chan_codes.norm_code）回归：带后缀与不带后缀必须等价。

背景：TQ/风控返回 ``000156.SZ`` 这类带后缀代码，旧实现 ``str(code).zfill(6)``
保留后缀 → 缓存文件名 ``A_000156.SZ_day.json`` 不存在 → 该票被静默算作「未过闸」。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core.chan import chan_codes
from core.chan.chan_codes import cache_key, is_total_return_index, norm_code


@pytest.mark.parametrize("raw,expect", [
    ("000156.SZ", "000156"),
    ("000156.sz", "000156"),
    ("600000.SH", "600000"),
    ("600000.SS", "600000"),
    ("830799.BJ", "830799"),
    ("430047.BSE", "430047"),
    ("SZ000001", "000001"),
    ("sz.000001", "000001"),
    (" 300750 ", "300750"),
    ("1", "000001"),
    (1, "000001"),
    ("", ""),
    (None, ""),
])
def test_norm_code_formats(raw, expect):
    assert norm_code(raw) == expect


@pytest.mark.parametrize("raw,expect", [
    ("H00905.CSI", "H000905"),   # 全收益指数：独立命名空间，不与 000905 共键
    ("h00905.csi", "H000905"),
    ("H00905", "H000905"),
    ("000905.SH", "000905"),     # 同号价格指数仍在自己的键上
    ("000905", "000905"),
    ("000156.SZ", "000156"),
    ("SZ000001", "000001"),
    ("399006", "399006"),
    ("", ""),
    (None, ""),
])
def test_cache_key_keeps_total_return_namespace(raw, expect):
    """缓存键：全收益（H 前缀）与价格指数不得归到同一个键。"""
    assert cache_key(raw) == expect


@pytest.mark.parametrize("raw,expect", [
    ("H00905.CSI", True), ("h00905.csi", True), ("H000905", True),
    ("000905.SH", False), ("SZ000001", False), ("", False), (None, False),
])
def test_is_total_return_index(raw, expect):
    assert is_total_return_index(raw) is expect


def test_cache_read_equivalent_for_suffixed_code(tmp_path, monkeypatch):
    """缓存读取：写 A_000156_day.json 后，带后缀与不带后缀读到同一份数据。"""
    import json as _json

    from core.chan import chan_universe_service as us

    (tmp_path / "A_000156_day.json").write_text(
        _json.dumps({"rows": [{"date": "2026-11-16"}, {"date": "2026-11-17"}]}),
        encoding="utf-8")
    monkeypatch.setattr(us, "_cache_dir", lambda: tmp_path)
    assert us.cached_last_date("000156.SZ") == "2026-11-17"
    assert us.cached_last_date("000156") == "2026-11-17"
    assert us.cached_last_date("000156.sh") == "2026-11-17"   # 后缀大小写无关


def test_gate_lookup_equivalent_for_suffixed_code(monkeypatch):
    """闸门查找：带后缀与不带后缀命中同一缓存、同一结果，且只算一次。"""
    from core.chan import chan_review_service as rv

    calls = []

    def _fake(codes, trade_date, window=5):
        calls.append(list(codes))
        return {c: {"latest": {"score": 3, "spring": True, "st": False,
                              "effort": False, "sos": True}}
                for c in codes}

    monkeypatch.setattr(rv, "wyckoff_window_scores", _fake)
    monkeypatch.setattr(rv, "_WY_WINDOW_CACHE", {}, raising=False)
    rv._GATE_CACHE.clear()
    a = rv.three_step_gate("000001.SZ", "2026-11-16")
    b = rv.three_step_gate("000001", "2026-11-16")
    assert a.get("wyckoff_score") == b.get("wyckoff_score")
    assert next(iter(calls[0])) == "000001"      # 子进程只看到归一后的代码


def test_candidates_normalize_suffixed_codes(monkeypatch):
    """信号返回带后缀时，出池/闸门/展示都用 6 位纯数字。"""
    from core.chan import chan_review_service as rv

    monkeypatch.setattr(rv, "get_codes", lambda: ["000156.SZ", "600000.SH"])
    monkeypatch.setattr(rv, "run_signals", lambda codes, day: {"rows": [
        {"code": "000156.SZ", "name": "带后缀A", "buy_action": "买入", "buy_signal": "B2"},
        {"code": "600000.SH", "name": "带后缀B", "buy_action": "买入", "buy_signal": "B3"},
    ]})
    monkeypatch.setattr(rv, "wyckoff_window_scores", lambda codes, day: {})
    monkeypatch.setattr(rv, "three_step_gate",
                        lambda code, day: {"ok": code == "000156",
                                           "wyckoff_score": 3, "ma_score": 6})
    rv._CAND_CACHE.clear()
    out = rv.candidates_of("2026-11-16")
    assert [c["code"] for c in out["candidates"]] == ["000156"]
    assert [g["code"] for g in out["gate_failed"]] == ["600000"]


def test_no_bare_zfill_in_business_code():
    """禁止业务代码再写裸 zfill(6)（时间戳/秒数除外），必须走 norm_code。"""
    core = Path(chan_codes.__file__).resolve().parents[1]
    violations = []
    for path in core.rglob("*.py"):
        if "tests" in path.parts or path.name == "chan_codes.py":
            continue
        src = path.read_text(encoding="utf-8-sig")
        for node in ast.walk(ast.parse(src)):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "zfill" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == 6):
                continue
            seg = ast.get_source_segment(src, node) or ""
            if any(k in seg for k in ("second", "bar", "_lb_key", "secs", "strftime")):
                continue
            violations.append(f"{path.name}:{node.lineno} {seg}")
    assert not violations, "存在裸 zfill(6)（应改用 chan_codes.norm_code）：" + "；".join(violations)
