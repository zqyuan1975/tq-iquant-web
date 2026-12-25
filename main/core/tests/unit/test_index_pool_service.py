"""指数成分股池：种子幂等、一次扫描批量落库、失败不污染旧数据。"""
from contextlib import nullcontext
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import (
    Base, PoolChangeAlert, StockPool, StockPoolMembership, StockPoolSnapshot,
    StockPoolStock,
)
from core.services import index_pool_service as svc
from core.services import pool_member_guard
from core.services.index_pool_providers import INDEX_POOLS, ProviderError


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    s = session()
    yield s
    s.close()


def _use_small_nominal(db, n: int = 2):
    """测试口径：把 26 个池的名义成分数设为 fake 截面数（默认 2），守卫放行。

    真实名义值（300/500/…）下 2 只的假截面必然被守卫拒绝——守卫本身另有
    专门用例（test_guard_*）；其余用例只关心同步/快照/区间行为。
    """
    svc.ensure_index_pools(db)
    for pool in db.query(StockPool).filter_by(source="tq_index").all():
        pool.member_count = n
    db.commit()


def _fake_fetch(codes=None):
    """模拟一次扫描返回多个池的成分（每池 2 只）。"""
    selected = [m for m in INDEX_POOLS if codes is None or m["index_code"] in codes]

    def fetch(arg=None):
        fetch.calls += 1
        return {
            m["index_code"]: [
                {"stock_code": "600000.SH", "stock_name": "浦发银行", "sample_date": "2026-12-10"},
                {"stock_code": "000001.SZ", "stock_name": "平安银行", "sample_date": "2026-12-10"},
            ] for m in selected
        }
    fetch.calls = 0
    return fetch


def _fake_fetch_counts(counts: dict):
    """模拟扫描：按 {指数代码: 截断到几只} 返回成分（连续代码便于断言）。"""
    def fetch(codes=None):
        wanted = codes if codes is not None else [m["index_code"] for m in INDEX_POOLS]
        return {
            code: [{"stock_code": f"{600000 + i:06d}.SH", "stock_name": "",
                    "sample_date": "2026-12-10"}
                   for i in range(int(counts.get(code) or 0))]
            for code in wanted
        }
    return fetch


def test_ensure_index_pools_seeds_26_and_is_idempotent(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    n = len(INDEX_POOLS)
    svc.ensure_index_pools(db)
    first = db.query(StockPool).filter_by(source="tq_index").count()
    assert first == n == 26, "18 宽基/主题/策略 + 8 国证风格"
    svc.ensure_index_pools(db)
    assert db.query(StockPool).filter_by(source="tq_index").count() == n


def test_list_index_pools_keeps_definition_order(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    rows = svc.list_index_pools(db)
    assert [r["index_code"] for r in rows] == [m["index_code"] for m in INDEX_POOLS]
    assert rows[0]["block_name"] == "沪深300"
    assert all(r["stock_count"] == 0 for r in rows)  # 未同步前为空
    cats = {r["index_code"]: r["category"] for r in rows}
    assert cats["000300"] == "broad" and cats["399370"] == "guozheng"


def test_sync_fetches_once_for_all_pools(db, monkeypatch):
    fake = _fake_fetch()
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", fake)
    _use_small_nominal(db)
    result = svc.sync_index_pools(db)
    n = len(INDEX_POOLS)
    assert fake.calls == 1, "26 个池必须共用一轮全市场扫描，不能每个池扫一遍"
    assert len(result) == n
    assert all(r["stock_count"] == 2 for r in result)
    assert db.query(StockPoolStock).count() == n * 2
    assert db.query(StockPoolSnapshot).count() == n


def test_sync_resync_same_day_overwrites_snapshot(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    _use_small_nominal(db)
    svc.sync_index_pools(db)
    svc.sync_index_pools(db)
    assert db.query(StockPoolSnapshot).count() == len(INDEX_POOLS)  # 同日不重复插快照
    assert db.query(StockPoolStock).count() == len(INDEX_POOLS) * 2


def test_sync_failure_keeps_old_members(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    _use_small_nominal(db)
    svc.sync_index_pools(db)
    before = db.query(StockPoolStock).count()

    def boom(arg=None):
        raise ProviderError("TQ 断线")
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", boom)
    with pytest.raises(ProviderError):
        svc.sync_index_pools(db)
    assert db.query(StockPoolStock).count() == before, "抓取失败不得清空旧成分"


def test_provider_aborts_partial_scan_on_any_relation_error(monkeypatch):
    """单票 relation 失败必须整批失败，不能把缺失票误判为指数调出。"""
    from core.services import index_pool_providers as providers
    from core.tq import utils as tq_utils

    class FakeTQ:
        def get_stock_list(self, market="5"):
            return ["600000.SH", "000001.SZ"]

        def get_relation(self, code):
            if code == "000001.SZ":
                raise RuntimeError("relation timeout")
            return [{"BlockType": "指数", "BlockName": "沪深300"}]

    monkeypatch.setattr(tq_utils, "get_tq", lambda: FakeTQ())
    monkeypatch.setattr(tq_utils, "get_tdx_lock", lambda timeout=30: nullcontext())
    with pytest.raises(ProviderError, match="000001.SZ.*本次同步已中止"):
        providers.fetch_tq_index_constituents(["000300"])


def test_get_index_pool_stocks(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    _use_small_nominal(db)
    svc.sync_index_pools(db)
    pool = db.query(StockPool).filter_by(source="tq_index").first()
    rows = svc.get_index_pool_stocks(db, pool.id)
    assert [r["stock_code"] for r in rows] == ["000001.SZ", "600000.SH"]
    tdx = StockPool(code="TDX1", name="通达信池")
    db.add(tdx)
    db.commit()
    with pytest.raises(LookupError):
        svc.get_index_pool_stocks(db, tdx.id)


def test_snapshot_backfilled_pools_are_isolated_from_tq_scan(db, monkeypatch):
    """无 TQ 块的快照池（930955/000824/000925）不得进入扫描/健康观测。

    管理列表要**展示**它们（syncable=False / category=snapshot，前端只读），
    但「同步全部」不能把它们当目标、取不到成分而整批失败。
    有 TQ 块的 7 个新池（含 000010/H30269）则已进入统一扫描白名单。
    """
    fake = _fake_fetch()
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", fake)
    svc.ensure_index_pools(db)
    # 模拟 3 个无块池：与现有池同 source，但 code 不在 INDEX_POOLS 定义里
    for code in ("930955", "000824", "000925"):
        db.add(StockPool(code=code, name=f"{code}成分股", source="tq_index",
                         index_code=code, dynamic_membership=True))
    db.commit()
    _use_small_nominal(db)

    # 全量同步：仍只扫 26 个定义池，无块池不被当成目标
    rows = svc.sync_index_pools(db)
    assert len(rows) == len(INDEX_POOLS)
    assert {r["index_code"] for r in rows} == set(svc.TQ_MANAGED_CODES)
    assert "930955" not in {r["index_code"] for r in rows}
    assert {"000010", "H30269"} <= {r["index_code"] for r in rows}

    # 管理列表：无块池可见但只读，TQ 扫描池（含 7 个新池）标 syncable=True
    listed = svc.list_index_pools(db)
    assert {r["code"] for r in listed} == set(svc.TQ_MANAGED_CODES) | {
        "930955", "000824", "000925"}
    by_code = {r["code"]: r for r in listed}
    assert by_code["930955"]["managed_by"] == "snapshot"
    assert by_code["930955"]["category"] == "snapshot"
    assert by_code["930955"]["syncable"] is False
    assert by_code["000300"]["managed_by"] == "tq_scan"
    assert by_code["000300"]["syncable"] is True
    assert by_code["000010"]["syncable"] is True
    assert by_code["H30269"]["syncable"] is True

    # 健康观测：只统计定义池，无块池（无 synced_at）不算 never_synced
    _patch_session(db, monkeypatch)
    payload = svc.health_snapshot(use_cache=False)
    assert payload["pools"] == len(INDEX_POOLS)
    assert payload["never_synced"] == 0  # 上面全量同步已覆盖 26 池


# ---------------------------------------------------------------------------
# 调样生效日（公告先于生效：快照 + 成员区间按 effective_day 写）
# ---------------------------------------------------------------------------

def test_sync_uses_effective_day_for_snapshot_and_memberships(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    _use_small_nominal(db)
    target = date(2026, 6, 15)

    results = svc.sync_index_pools(db, ["000300"], effective_day="2026-06-15")

    assert results[0]["effective_day"] == "2026-06-15"
    snap = db.query(StockPoolSnapshot).one()
    assert snap.snapshot_date == target
    membership = db.query(StockPoolMembership).first()
    assert membership.effective_from == target
    assert membership.effective_to is None
    # 口径标注（2026-12-25）：TQ 反推单独值 tq_snapshot，PIT 不再「口径未知」
    assert membership.quality == "tq_snapshot"


def test_sync_defaults_effective_day_to_today(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    _use_small_nominal(db)

    results = svc.sync_index_pools(db, ["000300"])

    assert results[0]["effective_day"] == date.today().isoformat()


def test_sync_rejects_bad_effective_day_before_scan(db, monkeypatch):
    fake = _fake_fetch()
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", fake)

    with pytest.raises(ValueError, match="effective_day"):
        svc.sync_index_pools(db, ["000300"], effective_day="2026-13-40")
    assert fake.calls == 0, "参数非法不该先花一轮全市场扫描"


# ---------------------------------------------------------------------------
# /health index_pools 段（synced_at 陈旧观测）
# ---------------------------------------------------------------------------

def _patch_session(db, monkeypatch):
    from core import db as core_db
    monkeypatch.setattr(
        core_db, "SessionLocal", sessionmaker(bind=db.get_bind()))


def test_health_snapshot_flags_never_synced(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    svc.ensure_index_pools(db)
    db.commit()
    _patch_session(db, monkeypatch)

    payload = svc.health_snapshot(use_cache=False)

    assert payload["ok"] is True
    assert payload["pools"] == len(INDEX_POOLS)
    assert payload["never_synced"] == len(INDEX_POOLS)
    assert payload["synced"] == 0
    assert "index_pool_never_synced" in payload["warnings"]


def test_health_snapshot_flags_stale_by_threshold(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    _use_small_nominal(db)
    svc.sync_index_pools(db, ["000300"])
    pool = db.query(StockPool).filter_by(index_code="000300").one()
    pool.synced_at = datetime.now() - timedelta(days=30)
    db.commit()
    _patch_session(db, monkeypatch)

    payload = svc.health_snapshot(use_cache=False)

    assert payload["stale"] == 1
    assert payload["max_synced_days"] >= 30
    assert payload["oldest"]["code"] == "000300"
    assert "index_pool_stale" in payload["warnings"]
    assert payload["stale_threshold_days"] >= 1


def test_health_snapshot_fresh_has_no_warning(db, monkeypatch):
    monkeypatch.setattr(svc, "fetch_tq_index_constituents", _fake_fetch())
    _use_small_nominal(db)
    svc.sync_index_pools(db, ["000300"])
    _patch_session(db, monkeypatch)

    payload = svc.health_snapshot(use_cache=False)

    assert payload["ok"] is True
    assert payload["stale"] == 0
    assert payload["never_synced"] == len(INDEX_POOLS) - 1  # 其余池未种成分
    assert "index_pool_stale" not in payload["warnings"]


# ---------------------------------------------------------------------------
# 名义成分数守卫（2026-12-25）：截断截面拒绝写入 + 待确认告警
# ---------------------------------------------------------------------------

def test_guard_accepts_full_section(db, monkeypatch):
    """完整截面（= 名义值）不误拦：正常同步照旧落库。"""
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 300}))

    results = svc.sync_index_pools(db, ["000300"])

    assert results[0]["status"] == "applied"
    assert db.query(StockPoolStock).count() == 300
    assert db.query(PoolChangeAlert).count() == 0


def test_guard_alerts_resolved_by_next_successful_sync(db, monkeypatch):
    """手动 sync 成功后按池消解 source=index_guard 的 pending 告警。

    拒绝时挂起的待确认告警必须能被「下一次成功同步」收掉（与 pool_member_guard
    的 docstring 一致）；其它来源的告警与其它池的告警都不受影响。
    """
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 300}))
    svc.sync_index_pools(db, ["000300"])
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 25}))
    rejected = svc.sync_index_pools(db, ["000300"])
    assert rejected[0]["status"] == "rejected"
    pool = db.query(StockPool).filter_by(index_code="000300").one()
    assert db.query(PoolChangeAlert).filter_by(
        pool_id=pool.id, source="index_guard", status="pending").count() == 1
    # 同池另一来源的告警（tdx_detect）不应被指数同步顺手消解
    other = PoolChangeAlert(pool_id=pool.id, source="tdx_detect",
                            status="pending", added=[], removed=[])
    db.add(other)
    db.commit()

    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 300}))
    ok = svc.sync_index_pools(db, ["000300"])

    assert ok[0]["status"] == "applied"
    assert ok[0]["guard_alerts_resolved"] == 1
    assert db.query(PoolChangeAlert).filter_by(
        pool_id=pool.id, source="index_guard", status="pending").count() == 0
    assert db.query(PoolChangeAlert).filter_by(
        pool_id=pool.id, source="tdx_detect", status="pending").count() == 1
    # 拒绝路径不消解（下一次成功同步才收）：再截断一次验证告警重新挂起
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 25}))
    svc.sync_index_pools(db, ["000300"])
    assert db.query(PoolChangeAlert).filter_by(
        pool_id=pool.id, source="index_guard", status="pending").count() == 1


def test_guard_rejects_truncated_section_and_keeps_old(db, monkeypatch, caplog):
    """源端截面从 300 截断到 25 → 拒绝写入、旧成分/旧快照原样保留 + 待确认告警。"""
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 300}))
    svc.sync_index_pools(db, ["000300"])
    assert db.query(StockPoolStock).count() == 300
    old_snapshot = db.query(StockPoolSnapshot).one().stock_codes
    pool = db.query(StockPool).filter_by(index_code="000300").one()
    assert pool.member_count == 300

    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 25}))
    with caplog.at_level("WARNING"):
        results = svc.sync_index_pools(db, ["000300"])

    assert results[0]["status"] == "rejected"
    assert results[0]["stock_count"] == 25
    assert results[0]["nominal"] == 300
    assert "25" in (results[0]["reason"] or "")
    # 旧成分 / 旧快照 / 旧区间全部保留（同一生效日快照没被截断截面覆盖）
    assert db.query(StockPoolStock).count() == 300
    assert db.query(StockPoolSnapshot).one().stock_codes == old_snapshot
    assert db.query(StockPoolMembership).filter(
        StockPoolMembership.effective_to.is_(None)).count() == 300
    # 待确认告警：pending、source=index_guard、说明里带本次数/名义
    alert = db.query(PoolChangeAlert).one()
    assert alert.status == "pending"
    assert alert.source == "index_guard"
    assert "25" in (alert.note or "") and "300" in (alert.note or "")
    assert any("被守卫拒绝" in r.getMessage() for r in caplog.records)


def test_guard_rejects_drop_over_threshold(db, monkeypatch):
    """名义值恰好是本次数时，仍拦「比现有开放行数下降超 5%」的截面。"""
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 300}))
    svc.sync_index_pools(db, ["000300"])

    # 284 = 300×(1-5%)-1：降幅超过 5% → 拒绝
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 284}))
    results = svc.sync_index_pools(db, ["000300"])
    assert results[0]["status"] == "rejected"
    assert db.query(StockPoolStock).count() == 300

    # 285 = 恰好 5%：未「超过」阈值 → 放行
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 285}))
    results = svc.sync_index_pools(db, ["000300"])
    assert results[0]["status"] == "applied"
    assert db.query(StockPoolStock).count() == 285


def test_guard_can_be_disabled_by_config(db, monkeypatch):
    """配置关闭守卫后，截断截面按旧行为落库（默认开启，可整体关掉）。"""
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 300}))
    svc.sync_index_pools(db, ["000300"])

    monkeypatch.setattr(
        pool_member_guard, "guard_settings",
        lambda overrides=None: {**pool_member_guard.DEFAULT_GUARD_CONFIG,
                                "enabled": False})
    monkeypatch.setattr(
        svc, "fetch_tq_index_constituents", _fake_fetch_counts({"000300": 10}))
    results = svc.sync_index_pools(db, ["000300"])

    assert results[0]["status"] == "applied"
    assert db.query(StockPoolStock).count() == 10
    assert db.query(PoolChangeAlert).count() == 0


def test_ensure_index_pools_backfills_member_count(db):
    """老库 member_count 为 NULL → 补种时按元数据回填，只动元数据。"""
    db.add(StockPool(code="000300", name="沪深300成分股", source="tq_index",
                     index_code="000300", dynamic_membership=True))
    db.commit()

    svc.ensure_index_pools(db)

    pool = db.query(StockPool).filter_by(index_code="000300").one()
    assert pool.member_count == 300
    assert db.query(StockPoolStock).count() == 0


# ---------------------------------------------------------------------------
# 存量名义成分数启动回填（2026-12-25）：启动后不再留 NULL
# ---------------------------------------------------------------------------

def test_backfill_member_counts_only_fills_null(db):
    """只补 NULL：已有名义值（含被人工校准过的）一律不动。"""
    db.add_all([
        StockPool(code="000300", name="沪深300成分股", source="tq_index",
                  index_code="000300", dynamic_membership=True),
        # 已有值：即使与元数据不同也不覆盖
        StockPool(code="399376", name="小盘成长成分股", source="tq_index",
                  index_code="399376", dynamic_membership=True,
                  member_count=999),
        # 非指数池（通达信用户板块）：无编制口径，不得被写值
        StockPool(code="TDX1", name="用户板块", member_count=None),
    ])
    db.commit()

    result = svc.backfill_member_counts(db)

    assert result["filled"] == 1
    assert db.query(StockPool).filter_by(index_code="000300").one().member_count == 300
    assert db.query(StockPool).filter_by(index_code="399376").one().member_count == 999
    assert db.query(StockPool).filter_by(code="TDX1").one().member_count is None
    # 只动池元数据，不碰成分
    assert db.query(StockPoolStock).count() == 0


def test_backfill_member_counts_is_idempotent(db):
    """重复执行（含启动期因子进程/多服务重复跑）无副作用。"""
    db.add(StockPool(code="000905", name="中证500成分股", source="tq_index",
                     index_code="000905", dynamic_membership=True))
    db.commit()

    first = svc.backfill_member_counts(db)
    second = svc.backfill_member_counts(db)

    assert first["filled"] == 1
    assert second["filled"] == 0
    assert db.query(StockPool).filter_by(index_code="000905").one().member_count == 500


def test_backfill_member_counts_keeps_unknown_nominal_null(db):
    """无编制口径的池保留 NULL 并列入 unresolved（不按现有成分数硬填）。"""
    db.add(StockPool(code="999999", name="未知指数池", source="tq_index",
                     index_code="999999", dynamic_membership=True))
    db.add_all([StockPoolStock(pool_id=1, stock_code=f"{600000 + i:06d}.SH")
                for i in range(7)])
    db.commit()

    result = svc.backfill_member_counts(db)

    assert result["filled"] == 0
    assert [p["code"] for p in result["unresolved"]] == ["999999"]
    assert db.query(StockPool).filter_by(index_code="999999").one().member_count is None


def test_startup_backfill_fills_snapshot_pools(db):
    """权重快照池（无 TQ 块）同样按元数据回填，启动后不留 NULL。"""
    db.add(StockPool(code="930955", name="红利低波100成分股", source="tq_index",
                     index_code="930955", dynamic_membership=True))
    db.commit()

    svc.startup_backfill_member_counts(session_factory=sessionmaker(
        bind=db.get_bind()))

    db.expire_all()
    assert db.query(StockPool).filter_by(index_code="930955").one().member_count == 100


def test_backfilled_nominal_feeds_guard(db):
    """回填后守卫拿得到名义值：截断截面被拒、完整截面放行。"""
    db.add_all([
        StockPool(code="399376", name="小盘成长成分股", source="tq_index",
                  index_code="399376", dynamic_membership=True),
        StockPool(code="000300", name="沪深300成分股", source="tq_index",
                  index_code="000300", dynamic_membership=True),
    ])
    db.commit()
    svc.backfill_member_counts(db)

    small = db.query(StockPool).filter_by(index_code="399376").one()
    assert small.member_count == 166
    rejected = pool_member_guard.evaluate_section(db, small, 25)
    assert rejected["nominal"] == 166
    assert rejected["allowed"] is False

    broad = db.query(StockPool).filter_by(index_code="000300").one()
    accepted = pool_member_guard.evaluate_section(db, broad, 300)
    assert accepted["nominal"] == 300
    assert accepted["allowed"] is True

