"""信号明细缓存 + 命令单事件流上限（2026-11-30）。

缓存依赖注入：不跑真实子进程、不读真实 vendored 缓存、不写仓库文件。
"""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _clear():
    from core.chan import chan_review_service as review
    review.clear_signals_cache()
    yield
    review.clear_signals_cache()


def test_get_signals_caches_by_date_codes_and_data_fingerprint(monkeypatch, tmp_path):
    from core.chan import chan_review_service as review
    from core.chan import chan_engine_runner

    calls = []

    def _run(codes, asof):
        calls.append((tuple(codes), asof))
        return {"rows": [{"code": codes[0], "date": asof}]}

    # get_signals 内部是局部 import，必须打到 runner 模块
    monkeypatch.setattr(chan_engine_runner, "run_signals", _run)
    monkeypatch.setattr(review, "coverage", lambda: {"mode": "restricted"})
    monkeypatch.setattr(review, "_signals_cache_dir", lambda: Path(tmp_path))
    monkeypatch.setattr(review, "_cache_data_signature", lambda: "sig-1")

    first = review.get_signals("20261128", codes=["000333"])
    second = review.get_signals("20261128", codes=["000333"])
    assert first["cached"] is False and len(calls) == 1
    assert second["cached"] is True and len(calls) == 1
    assert second["rows"][0]["code"] == "000333"

    # 不同标的 → 独立 key
    review.get_signals("20261128", codes=["600011"])
    assert len(calls) == 2

    # 数据指纹变化（刷新）→ 立即失效重算
    monkeypatch.setattr(review, "_cache_data_signature", lambda: "sig-2")
    third = review.get_signals("20261128", codes=["000333"])
    assert third["cached"] is False and len(calls) == 3


def test_signature_written_after_run_avoids_self_invalidation(monkeypatch, tmp_path):
    """计算过程自己写了周线/指数缓存时，落盘指纹取「计算结束后」的。

    否则下一次读必然签名不一致 → 每次打开页面都全量重算（2026-12-02 实测
    394 只 103 秒、历史日 200 秒以上，页面长期停在「对照计算中」）。
    """
    from core.chan import chan_review_service as review
    from core.chan import chan_engine_runner

    sig = {"v": "before"}
    calls = []

    def _run(codes, asof):
        calls.append(asof)
        sig["v"] = "after"          # 模拟 run_signals 内部写缓存
        return {"rows": [{"code": codes[0]}]}

    monkeypatch.setattr(chan_engine_runner, "run_signals", _run)
    monkeypatch.setattr(review, "coverage", lambda: {})
    monkeypatch.setattr(review, "_signals_cache_dir", lambda: Path(tmp_path))
    monkeypatch.setattr(review, "_cache_data_signature", lambda: sig["v"])

    first = review.get_signals("20261128", codes=["000333"])
    assert first["cached"] is False and len(calls) == 1
    second = review.get_signals("20261128", codes=["000333"])
    assert second["cached"] is True and len(calls) == 1


def test_get_signals_empty_pool_short_circuits(monkeypatch):
    from core.chan import chan_review_service as review

    called = {"n": 0}
    monkeypatch.setattr(review, "get_codes", lambda: [])
    monkeypatch.setattr(review, "run_signals", lambda codes, asof: called.update(n=1))

    out = review.get_signals("20261128")
    assert out["rows"] == [] and out["cached"] is False and called["n"] == 0


def test_nan_rows_sanitized_on_write_and_cache_hit(monkeypatch, tmp_path):
    """2026-12-02：chg_60_pct=NaN 让整个 /api/chan/signals 序列化 500。

    子进程输出、缓存落盘与缓存命中都必须把 NaN/Inf 净化为 null。
    """
    from core.chan import chan_review_service as review
    from core.chan import chan_engine_runner

    def _run(codes, asof):
        return {"rows": [{
            "code": codes[0], "close": float("inf"),
            "chg_60_pct": float("nan"),
            "ma20_bias_pct": float("-inf"),
            "entry_gates": {"week": {"ok": True, "score": float("nan")}},
        }]}

    monkeypatch.setattr(chan_engine_runner, "run_signals", _run)
    monkeypatch.setattr(review, "coverage", lambda: {})
    monkeypatch.setattr(review, "_signals_cache_dir", lambda: Path(tmp_path))
    monkeypatch.setattr(review, "_cache_data_signature", lambda: "sig-nan")

    first = review.get_signals("20261202", codes=["301660"])
    row = first["rows"][0]
    assert first["cached"] is False
    assert row["close"] is None and row["chg_60_pct"] is None
    assert row["ma20_bias_pct"] is None
    assert row["entry_gates"]["week"]["score"] is None

    # 落盘文件必须是合法 JSON：不能出现 NaN/Infinity 字面量
    files = list(Path(tmp_path).glob("v4_*.json"))
    assert files, "缓存 key 应升到 v4（旧 v3 的 NaN 缓存自然失效）"
    text = files[0].read_text(encoding="utf-8")
    assert "NaN" not in text and "Infinity" not in text

    # 缓存命中路径同样净化（内存缓存返回的 payload 也不能带 NaN）
    second = review.get_signals("20261202", codes=["301660"])
    assert second["cached"] is True
    assert second["rows"][0]["chg_60_pct"] is None
    assert second["rows"][0]["entry_gates"]["week"]["score"] is None


def test_signal_runner_chg_60_pct_requires_finite_positive_closes():
    """子进程侧 60 日涨幅保护：前 61 根收盘须全部有限且为正，否则留空。"""
    import math
    import numbers

    from core.chan import chan_engine_runner as runner

    src = runner._SIGNAL_RUNNER
    block = src[src.index("def _clean(value):"):src.index("from data.tdx_client import")]
    ns = {"math": math, "numbers": numbers}
    exec(block, ns)  # noqa: S102 — 直接校验随子进程下发的真实代码块
    chg = ns["_chg_60_pct"]
    clean = ns["_clean"]

    assert chg([10.0] * 60 + [12.0]) == 20.0
    assert chg([10.0] * 60) is None                 # 不足 61 根
    assert chg([float("nan")] + [10.0] * 60) is None
    assert chg([float("inf")] + [10.0] * 60) is None
    assert chg([0.0] + [10.0] * 60) is None         # 非正数
    assert clean({"a": float("nan"), "b": [float("inf"), 1]}) == {
        "a": None, "b": [None, 1]}


def test_sheet_events_is_bounded_async_heartbeat():
    from core.api import chan

    # async 生成器 + 固定 10 次心跳，不再 while True 阻塞线程池 worker
    assert inspect.iscoroutinefunction(chan.sheet_events)
    # 按模块文件文本定位（inspect.getsource 依赖运行时行号，整套跑时会被其他用例
    # 影响，单跑却正常；这里只校验实现形态，不依赖行号来源）
    src = Path(chan.__file__).read_text(encoding="utf-8")
    seg = src.split("async def sheet_events", 1)[1].split("\n@router", 1)[0]
    assert "for _ in range(10)" in seg
    assert "while True:" not in seg
