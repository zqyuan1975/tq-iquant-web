"""分层取数第 1 步（只观测）：档位判定、观测统计与档位口径。

覆盖：
1. ``tier_for_periods`` 全周期矩阵（未知/空 → t0）；
2. ``stricter`` 最严规则、``build_tier_map`` 多组合覆盖与持仓强制 t0；
3. provider 返回 ``{codes, tiers}`` 契约；
4. 观测统计不改变请求数（``tiering_enabled=false``）；
5. 自适应档位用**全量代码数**（``len(self._codes)``），不是本轮派发子集。
"""
from __future__ import annotations

import threading
from datetime import datetime
from types import SimpleNamespace

from core.services.minute_download.downloader import (
    DownloadConfig, MinuteDownloadService,
)
from core.services.minute_download.hosts import HostPool
from core.services.minute_download.store import MinuteStore
from core.services.minute_download.tiers import (
    TIER_T0, TIER_T1, TIER_T2, build_tier_map, stricter, tier_for_periods,
    tier_plan,
)

NOW = datetime(2026, 11, 20, 10, 10)


def _service(tmp_path, request_fn, codes=("600000",), now=NOW, **cfg):
    config = DownloadConfig(max_req_per_second=0, **cfg)
    return MinuteDownloadService(
        store=MinuteStore(tmp_path / "minute.sqlite3"),
        config=config,
        host_pool=HostPool([("127.0.0.1", 7709)]),
        codes_provider=lambda: list(codes),
        ledger_db_path=tmp_path / "ledger.sqlite3",
        request_fn=request_fn,
        clock=(lambda: now) if now else None,
    )


# ----------------------------------------------------------------------
# 1. 档位判定
# ----------------------------------------------------------------------

def test_tier_for_periods_matrix():
    # 1m/5m 必须 60 秒 → t0
    assert tier_for_periods({"1m"}) == TIER_T0
    assert tier_for_periods({"5m"}) == TIER_T0
    # 15m/30m/1h → 5 分钟一次足够
    assert tier_for_periods({"15m"}) == TIER_T1
    assert tier_for_periods({"30m"}) == TIER_T1
    assert tier_for_periods({"1h"}) == TIER_T1
    # 日线以上 → 当日一根
    assert tier_for_periods({"1d"}) == TIER_T2
    assert tier_for_periods({"1w"}) == TIER_T2
    assert tier_for_periods({"1mon"}) == TIER_T2
    # 同组多周期取最严
    assert tier_for_periods({"1d", "15m"}) == TIER_T1
    assert tier_for_periods({"15m", "5m"}) == TIER_T0
    assert tier_for_periods({"1d", "1w"}) == TIER_T2
    # 空集/未知周期一律 t0（保守：宁可多拉，不可少拉）
    assert tier_for_periods(set()) == TIER_T0
    assert tier_for_periods(None) == TIER_T0
    assert tier_for_periods({"2m"}) == TIER_T0
    assert tier_for_periods({"1d", "2m"}) == TIER_T0
    assert tier_for_periods({"", None}) == TIER_T0


def test_stricter_takes_strictest():
    assert stricter(None, TIER_T1) == TIER_T1
    assert stricter(TIER_T1, None) == TIER_T1
    assert stricter(TIER_T0, TIER_T2) == TIER_T0
    assert stricter(TIER_T2, TIER_T0) == TIER_T0
    assert stricter(TIER_T2, TIER_T1) == TIER_T1
    assert stricter(TIER_T1, TIER_T2) == TIER_T1
    # 未知档位按最严处理（不放大成 t2）
    assert stricter(TIER_T2, "bogus") == TIER_T0
    assert stricter("bogus", TIER_T2) == TIER_T0


def test_build_tier_map_multi_coverage_and_positions():
    rows = [
        # 组合 A：15m 策略，覆盖 600000/600001
        ({"15m"}, {"600000", "600001"}),
        # 组合 B：1m 策略，也覆盖 600001（多策略覆盖取最严 → t0）
        ({"1m"}, {"600001"}),
        # 组合 C：日线策略，覆盖 600002（risk_eval_periods 已在现场并入 periods）
        ({"1d", "5m"}, {"600002"}),
        # 组合 D：未知周期 → t0
        ({"7m"}, {"600003"}),
    ]
    tiers = build_tier_map(rows, positions={"600009"})
    assert tiers["600000"] == TIER_T1
    assert tiers["600001"] == TIER_T0
    assert tiers["600002"] == TIER_T0
    assert tiers["600003"] == TIER_T0
    # 持仓无条件 t0
    assert tiers["600009"] == TIER_T0
    # 未出现在任何 row 的代码不写入（由下载器按 t0 兜底）
    assert "600010" not in tiers
    # 持仓即使被池覆盖成 t2 也强制 t0
    tiers2 = build_tier_map([({"1d"}, {"600009"})], positions={"600009"})
    assert tiers2["600009"] == TIER_T0
    # 代码带市场后缀时规整成 6 位
    assert build_tier_map([({"1d"}, {"600004.SH"})])["600004"] == TIER_T2


# ----------------------------------------------------------------------
# 2. provider 契约（同一 DB 会话算 codes + tiers）
# ----------------------------------------------------------------------

class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *args, **kwargs):
        return self

    def all(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, links):
        self._links = links

    def query(self, model):
        from core.models import LiveSessionPortfolio
        return _FakeQuery(
            self._links if model is LiveSessionPortfolio else [])

    def close(self):
        pass


def test_session_provider_returns_codes_tiers(monkeypatch):
    from core.services import live_service

    links = [SimpleNamespace(portfolio_strategy_id=1),
             SimpleNamespace(portfolio_strategy_id=2)]
    pools = {1: {"600000", "600001"}, 2: {"600002"}}
    periods = {1: {"15m"}, 2: {"1d"}}
    monkeypatch.setattr(live_service, "SessionLocal", lambda: _FakeSession(links))
    monkeypatch.setattr(
        live_service, "resolve_stock_codes", lambda db, pid: pools[pid])
    monkeypatch.setattr(
        live_service, "_portfolio_eval_periods", lambda db, pid: periods[pid])
    engine = SimpleNamespace(portfolios=[SimpleNamespace(
        book_lock=None,
        strategies=[SimpleNamespace(positions={"600519": object()})])])

    payload = live_service.session_minute_codes_provider(1, engine)()
    assert payload["codes"] == ["600000", "600001", "600002", "600519"]
    assert payload["tiers"] == {
        "600000": TIER_T1, "600001": TIER_T1, "600002": TIER_T2,
        "600519": TIER_T0,
    }


def test_session_provider_marks_tiers_unavailable_when_periods_fail(monkeypatch):
    """周期查询异常 / 有票却读到空周期集合 → ``tiers: None``（沿用上一轮）。"""
    from core.services import live_service

    links = [SimpleNamespace(portfolio_strategy_id=1)]
    engine = SimpleNamespace(portfolios=[])
    monkeypatch.setattr(live_service, "SessionLocal", lambda: _FakeSession(links))
    monkeypatch.setattr(
        live_service, "resolve_stock_codes", lambda db, pid: {"600000"})

    def _boom(db, pid):
        raise RuntimeError("strategy table locked")

    monkeypatch.setattr(live_service, "_portfolio_eval_periods", _boom)
    payload = live_service.session_minute_codes_provider(1, engine)()
    assert payload["codes"] == ["600000"]
    assert payload["tiers"] is None

    monkeypatch.setattr(live_service, "_portfolio_eval_periods",
                        lambda db, pid: set())
    payload = live_service.session_minute_codes_provider(1, engine)()
    assert payload["codes"] == ["600000"]
    assert payload["tiers"] is None

    # 周期正常时仍按原契约给档位（不能把「瞬时不可用」写成常态）
    monkeypatch.setattr(live_service, "_portfolio_eval_periods",
                        lambda db, pid: {"15m"})
    payload = live_service.session_minute_codes_provider(1, engine)()
    assert payload["tiers"] == {"600000": TIER_T1}


def test_transient_missing_tiers_keeps_previous_round_stats(tmp_path):
    """瞬时失败那一轮的观测不得塌成 unknown（=必须 60 秒）。"""
    codes = ["600000", "600001"]
    feeds = [
        {"codes": list(codes), "tiers": {"600000": "t0", "600001": "t1"}},
        {"codes": list(codes), "tiers": {}},        # 瞬时拿不到周期
        {"codes": list(codes), "tiers": None},      # provider 明确标记不可用
    ]
    svc = _service(tmp_path, lambda *a: [], codes=())
    svc.codes_provider = \
        lambda: feeds.pop(0) if feeds else {"codes": list(codes)}
    first = svc.run_once()
    assert (first["tiers"]["t0"], first["tiers"]["t1"],
            first["tiers"]["unknown"]) == (1, 1, 0)
    for _ in (0, 1):
        summary = svc.run_once()
        assert summary["tiers"]["unknown"] == 0
        assert (summary["tiers"]["t0"], summary["tiers"]["t1"]) == (1, 1)


def test_refresh_codes_parses_tiers_and_keeps_them_on_failure(tmp_path):
    svc = _service(tmp_path, lambda *a: [])
    payload = {"codes": ["600000", "600001"],
               "tiers": {"600000": "t2", "600001": "t1"}}
    svc.codes_provider = lambda: dict(payload)
    assert svc._refresh_codes() == ["600000", "600001"]
    assert svc._tier_of("600000") == "t2"
    assert svc._tier_of("600001") == "t1"
    # 缺档位的票 → t0（保守兜底）
    assert svc._tier_of("600002") == TIER_T0
    # provider 不可用（None）→ 清单与档位都沿用上一轮
    svc.codes_provider = lambda: None
    assert svc._refresh_codes() == ["600000", "600001"]
    assert svc._tier_of("600000") == "t2"


def test_refresh_codes_keeps_previous_tiers_when_round_lacks_any(tmp_path):
    """本轮拿不到策略周期（tiers 空/None/缺键）→ 沿用上一轮，不整池 unknown。

    实测事故（2026-12-25 14:15:57）：一轮 ``t0=0 t1=0 t2=0 unknown=506
    需60秒=100%``，下一轮即恢复——瞬时失败被放大成「全池必须 60 秒」。
    """
    svc = _service(tmp_path, lambda *a: [])
    svc.codes_provider = lambda: {
        "codes": ["600000", "600001"],
        "tiers": {"600000": "t2", "600001": "t1"},
    }
    assert svc._refresh_codes() == ["600000", "600001"]
    for payload in (
        {"codes": ["600000", "600001"], "tiers": {}},
        {"codes": ["600000", "600001"], "tiers": None},
        ["600000", "600001"],                     # 旧契约：压根没有档位
    ):
        svc.codes_provider = lambda p=payload: p
        assert svc._refresh_codes() == ["600000", "600001"]
        assert svc._tier_of("600000") == "t2"
        assert svc._tier_of("600001") == "t1"
        stats = tier_plan(svc._codes, svc._tiers, 60)
        assert (stats["t0"], stats["t1"], stats["unknown"]) == (0, 1, 0)
        assert stats["must60"] == 0


def test_first_run_without_history_falls_back_to_t0(tmp_path):
    """真正首次运行且无历史档位时才按 t0 兜底（保守：宁可多拉）。"""
    svc = _service(tmp_path, lambda *a: [])
    svc.codes_provider = lambda: {"codes": ["600000"], "tiers": None}
    assert svc._refresh_codes() == ["600000"]
    assert svc._tier_of("600000") == TIER_T0
    assert tier_plan(svc._codes, svc._tiers, 60)["unknown"] == 1



# ----------------------------------------------------------------------
# 3. 只观测：统计不影响请求数
# ----------------------------------------------------------------------

def test_tier_observation_does_not_change_requests(tmp_path):
    codes = ["600000", "600001", "600002"]
    calls = {"n": 0}
    lock = threading.Lock()

    def req(host, port, market, code, start, count):
        with lock:
            calls["n"] += 1
        return []

    # 对照组：旧契约（纯列表）
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    control = _service(tmp_path / "a", req, codes=tuple(codes))
    ctl_summary = control.run_once()

    # 实验组：新契约（带 tiers），tiering 关闭
    assert DownloadConfig.from_section({"tiering_enabled": False}) \
        .tiering_enabled is False
    svc = _service(tmp_path / "b", req, codes=tuple(codes),
                   tiering_enabled=False)
    svc.codes_provider = lambda: {
        "codes": list(codes),
        "tiers": {"600000": "t0", "600001": "t1", "600002": "t2"},
    }
    summary = svc.run_once()

    # 请求量与派发集合逐字一致：观测不改变行为
    assert summary["requests"] == ctl_summary["requests"] == 3
    assert summary["codes"] == ctl_summary["codes"] == 3
    # 观测落进 summary（status().last_summary 可见）与 status().tiers
    stats = summary["tiers"]
    assert (stats["t0"], stats["t1"], stats["t2"], stats["unknown"]) == \
        (1, 1, 1, 0)
    assert stats["must60"] == 1
    assert stats["must60_ratio"] == round(1 / 3, 4)
    # interval=60 → t1 五轮一取 → 需求请求量 = 1 + 1/5
    assert stats["t1_rounds"] == 5
    assert stats["required_requests"] == round(1 + 1 / 5, 2)
    assert stats["required_rps"] == round(1.2 / 60, 3)
    assert stats["tiering_enabled"] is False
    assert svc.status()["tiers"] == stats


def test_tier_plan_counts_unknown_as_must60():
    stats = tier_plan(["600000", "600001", "600002"], {"600000": "t1"}, 60)
    assert (stats["t0"], stats["t1"], stats["t2"], stats["unknown"]) == \
        (0, 1, 0, 2)
    assert stats["must60"] == 2
    assert stats["must60_ratio"] == round(2 / 3, 4)


# ----------------------------------------------------------------------
# 4. 自适应档位用全量代码数
# ----------------------------------------------------------------------

def test_adaptive_uses_full_pool_not_round_subset(tmp_path):
    codes = ["6%05d" % i for i in range(400)]
    svc = _service(tmp_path, lambda *a: [], codes=tuple(codes))
    svc._codes = list(codes)
    # 模拟分层后「本轮只派发 t0 子集」：档位仍必须按全池 400 只算。
    svc._refresh_codes = lambda: ["600000"]
    seen = []
    svc._apply_adaptive = lambda pool_size: seen.append(pool_size)
    summary = svc.run_once()
    assert summary["codes"] == 1
    assert seen == [len(codes)]
    # 回落/抬档路径同样按全池（_relax_tier_if_idle 内调用 _apply_adaptive）
    svc._raise_bonus = 1
    svc._relax_tier_if_idle("2026-11-20 10:11:00", 99, 10.0, 60.0, 0.16)
    assert seen[-1] == len(codes)
