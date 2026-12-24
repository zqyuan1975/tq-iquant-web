"""组合策略管理 CRUD 接口测试（TDD）。

覆盖组合（PortfolioStrategy）+ 嵌套子策略（Strategy）的
GET 列表 / GET 详情 / POST 创建 / PUT 编辑 / DELETE 删除。
复用 test_formula_api.py 的 client fixture 模式：内存 SQLite + StaticPool +
按函数对象覆盖 get_db。PRAGMA foreign_keys=ON 让 CASCADE/RESTRICT 生效。

主从策略配置期校验（运行时联动不在 CRUD 范围）：
- role=slave → master_strategy_id 必填且指向同 portfolio 下 role=master 的策略
- role=master/independent → master_strategy_id 必须为 NULL
- 删 master 前 check 无 slave 引用

自引用时序：后端两步 commit —— 先 insert 全部子策略拿 id，再 UPDATE master_strategy_id。
"""
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.main import app
from core.db import get_db
from core.models import (
    Base, IndexEnhancementConfig, PortfolioStrategy, Strategy, StockPool,
    StockPoolStock, Formula,
)


@pytest.fixture
def client(tmp_path):
    """内存 SQLite + TestClient，覆盖 get_db。
    StaticPool 共享单连接（sqlite :memory: 每连接独立库）。
    开 PRAGMA foreign_keys=ON 让 CASCADE/RESTRICT 生效（同 db.py 生产配置）。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c, Session
    app.dependency_overrides.clear()


def _seed_pool(db, code="TQCS", name="tq自选"):
    """建 StockPool（PortfolioStrategy FK 依赖）。

    幂等：同 code 已存在则复用（#19 后 stock_pools.code 唯一）——
    模拟"同一板块被多个组合引用"的真实场景，而非重复建板块。
    """
    existing = db.query(StockPool).filter(StockPool.code == code).first()
    if existing:
        return existing.id
    p = StockPool(code=code, name=name)
    db.add(p); db.flush(); db.commit()
    return p.id


def _seed_pool_with(db, codes, code=None, name=None):
    """建 StockPool + 成分股，返回 pool id。code 缺省时用成分签名保证唯一。"""
    code = code or ("P_" + "_".join(sorted(codes)))
    name = name or code
    p = StockPool(code=code, name=name)
    db.add(p); db.flush()
    for c in codes:
        db.add(StockPoolStock(pool_id=p.id, stock_code=c))
    db.commit()
    return p.id


def _seed_formula(db, name="F1"):
    """建 Formula（Strategy.formula_id FK 依赖）。"""
    f = Formula(name=name, content="REF(CLOSE,1)")
    db.add(f); db.flush(); db.commit()
    return f.id


def _seed_portfolio(db, name="PS1", strategies=None):
    """建 PortfolioStrategy + 若干 Strategy，返回 pid。
    strategies: [(name, role, master_idx)]，master_idx 指向同批 strategies 的索引（从策略用）。
    为简化 seed，这里 master_strategy_id 留空（直接 ORM 建，不走两步 commit）。"""
    if strategies is None:
        strategies = [("S1", "independent", None)]
    pid_pool = _seed_pool(db)
    fid = _seed_formula(db)
    p = PortfolioStrategy(
        name=name, stock_pool_id=pid_pool,
        initial_capital=Decimal("100000"), max_drawdown=Decimal("0.2"),
        daily_loss_limit=Decimal("0.05"),
    )
    db.add(p); db.flush()
    for sname, role, _ in strategies:
        db.add(Strategy(
            portfolio_id=p.id, name=sname, formula_id=fid,
            period="1d", role=role,
        ))
    db.commit()
    return p.id


# ---------------------------------------------------------------------------
# GET /api/portfolios — 列表，每条附 strategies 子列表
# ---------------------------------------------------------------------------
def test_list_portfolios_empty(client):
    c, Session = client
    assert c.get("/api/portfolios").json() == {"code": 0, "message": "ok", "data": []}


def test_list_portfolios_returns_seeded_with_strategies(client):
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("S1", "independent", None), ("S2", "independent", None)])
    db.close()

    body = c.get("/api/portfolios").json()
    assert body["code"] == 0
    assert len(body["data"]) == 1
    item = body["data"][0]
    assert item["name"] == "PS1"
    assert "strategies" in item
    assert len(item["strategies"]) == 2
    assert item["strategies"][0]["name"] == "S1"


# ---------------------------------------------------------------------------
# GET /api/portfolios/{pid} — 详情
# ---------------------------------------------------------------------------
def test_get_portfolio_detail(client):
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db)
    db.close()

    body = c.get(f"/api/portfolios/{pid}").json()
    assert body["code"] == 0
    assert body["data"]["id"] == pid
    assert len(body["data"]["strategies"]) == 1


def test_get_portfolio_not_found(client):
    c, Session = client
    body = c.get("/api/portfolios/9999").json()
    assert body["code"] == 404


# ---------------------------------------------------------------------------
# POST /api/portfolios — 创建
# ---------------------------------------------------------------------------
def _create_payload(**overrides):
    """构造最小可用的创建请求。"""
    base = {
        "name": "NEW_PS",
        "stock_pool_id": 1,  # 测试里先 seed pool id=1
        "initial_capital": 100000,
        "max_drawdown": 0.2,
        "daily_loss_limit": 0.05,
        "max_holdings": 10,
        "trading_session": "full",
        "status": "active",
        "strategies": [
            {"name": "S1", "formula_id": 1, "period": "1d", "role": "independent",
             "capital_ratio": 0.6, "max_positions": 5},
        ],
    }
    base.update(overrides)
    return base


def test_create_portfolio_with_strategies(client):
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload()).json()
    assert body["code"] == 0
    data = body["data"]
    assert data["id"] is not None
    assert data["name"] == "NEW_PS"
    assert len(data["strategies"]) == 1
    assert data["strategies"][0]["role"] == "independent"

    # 落库校验
    db = Session()
    assert db.query(PortfolioStrategy).count() == 1
    assert db.query(Strategy).count() == 1
    db.close()


def test_portfolio_risk_defaults_aligned_and_edit_semantics(client):
    """组合级默认值三处一致（#12）：成交量约束开/0.05、分钟 0.04、自适应滑点开。

    同时锁定编辑语义：未携带这些字段 → 不动已有值（不被默认值反向覆盖）；
    显式 False / 0 是合法关闭配置，必须原样落库。
    """
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    data = c.post("/api/portfolios", json=_create_payload()).json()["data"]
    assert data["volume_limit_enabled"] is True
    assert float(data["volume_limit_ratio"]) == 0.05
    assert float(data["minute_volume_limit_ratio"]) == 0.04
    assert data["adaptive_slippage_enabled"] is True

    pid = data["id"]
    off = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        volume_limit_enabled=False, volume_limit_ratio=0.02,
        minute_volume_limit_ratio=0, adaptive_slippage_enabled=False)).json()["data"]
    assert off["volume_limit_enabled"] is False
    assert float(off["volume_limit_ratio"]) == 0.02
    assert float(off["minute_volume_limit_ratio"]) == 0.0
    assert off["adaptive_slippage_enabled"] is False

    renamed = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        name="RENAMED_ONLY")).json()["data"]
    assert renamed["name"] == "RENAMED_ONLY"
    assert renamed["volume_limit_enabled"] is False
    assert float(renamed["volume_limit_ratio"]) == 0.02
    assert renamed["adaptive_slippage_enabled"] is False


def test_create_portfolio_default_benchmark_is_sse(client):
    """未携带 benchmark_index → 新建默认上证指数；显式值原样落库（编辑回显存量）。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload()).json()
    assert body["code"] == 0
    assert body["data"]["benchmark_index"] == "000001.SH"

    body = c.post("/api/portfolios", json=_create_payload(
        name="OLD_BENCH", benchmark_index="000985.CSI")).json()
    assert body["code"] == 0
    assert body["data"]["benchmark_index"] == "000985.CSI"


def test_create_portfolio_persists_live_position_limits(client):
    """单票上限/现金下限必须真正落库（曾因后端 schema 缺字段被 pydantic 静默丢弃）。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(
        max_single_position_pct=0.3, min_cash_reserve_pct=0.05)).json()
    assert body["code"] == 0
    data = body["data"]
    assert data["max_single_position_pct"] == pytest.approx(0.3)
    assert data["min_cash_reserve_pct"] == pytest.approx(0.05)

    db = Session()
    row = db.query(PortfolioStrategy).first()
    assert float(row.max_single_position_pct) == pytest.approx(0.3)
    assert float(row.min_cash_reserve_pct) == pytest.approx(0.05)
    db.close()


def test_create_portfolio_position_limit_out_of_range_rejected(client):
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(
        max_single_position_pct=1.5)).json()
    assert body["code"] != 0
    assert "max_single_position_pct" in body["message"]


def test_update_portfolio_keeps_equity_cap_when_field_omitted(client):
    """仓位模型切 fixed 时前端不携带 equity_cap，编辑保存不得清空已有上限。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    created = c.post("/api/portfolios", json=_create_payload(equity_cap=200000)).json()
    assert created["code"] == 0
    pid = created["data"]["id"]

    payload = _create_payload()
    assert "equity_cap" not in payload  # 模拟 fixed 仓位（字段被 showIf 隐藏）
    body = c.put(f"/api/portfolios/{pid}", json=payload).json()
    assert body["code"] == 0
    assert body["data"]["equity_cap"] == pytest.approx(200000)


def test_create_portfolio_pool_not_found(client):
    c, Session = client
    db = Session()
    _seed_formula(db)  # 不 seed pool
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(stock_pool_id=999)).json()
    assert body["code"] == 400
    assert "股票池" in body["message"]


def test_create_portfolio_formula_not_found(client):
    c, Session = client
    db = Session()
    _seed_pool(db)  # 不 seed formula
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["formula_id"] = 999
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400
    assert "公式" in body["message"]


def test_create_portfolio_invalid_period(client):
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["period"] = "60m"  # 两端都不认（TQ periodstr error + xtdata 白名单是 1h）
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400
    assert "period" in body["message"]


@pytest.mark.parametrize("period", ["1m", "5m", "15m", "30m", "1h", "1d", "1w", "1mon"])
def test_create_portfolio_valid_period(client, period):
    """8 个合法周期（C6 三段式：分钟走桥、1d 快照、1w/1mon 通达信）应放行。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["period"] = period
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 0
    assert body["data"]["strategies"][0]["period"] == period


@pytest.mark.parametrize("period", ["60m", "3m", "2h"])
def test_create_portfolio_rejected_period(client, period):
    """非法周期（60m 两端不认 / 3m/2h TQ 不支持）应在组合创建时被拒绝。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["period"] = period
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400
    assert "period" in body["message"]


def test_create_portfolio_invalid_trading_session(client):
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(trading_session="morning")).json()
    assert body["code"] == 400
    assert "trading_session" in body["message"]


def test_create_portfolio_capital_ratio_out_of_range(client):
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["capital_ratio"] = 1.5  # >1
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400


# ---------------------------------------------------------------------------
# POST — 加仓阈值特殊值 -1 / max_add_count 范围校验
# -1=特殊值（任何价格都加），0=不涨即加，正常 (0,1]；max_add_count [0,10]（0=禁加仓）
# ---------------------------------------------------------------------------
def test_create_portfolio_add_position_threshold_minus_one_accepted(client):
    """threshold=-1 特殊值（跳过回撤检查，任何价格都加）应放行。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["add_position_threshold"] = -1
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 0


def test_create_portfolio_add_position_threshold_zero_accepted(client):
    """threshold=0（不涨即加，drop≥0）应放行——别用 (0,1] 把 0 排除。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["add_position_threshold"] = 0
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 0


@pytest.mark.parametrize("threshold", [-0.5, -2, 1.5, 2])
def test_create_portfolio_add_position_threshold_invalid_rejected(client, threshold):
    """-1 与 [0,1] 之外的值（如 -0.5/-2/1.5）应拒绝。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["add_position_threshold"] = threshold
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400
    assert "加仓阈值" in body["message"]


def test_create_portfolio_max_add_count_zero_accepted(client):
    """max_add_count=0（禁加仓）应放行——0 是合法值。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["max_add_count"] = 0
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 0


@pytest.mark.parametrize("count", [-1, 11, 100])
def test_create_portfolio_max_add_count_out_of_range_rejected(client, count):
    """max_add_count 须在 [0,10]，越界应拒绝。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["max_add_count"] = count
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400
    assert "加仓次数" in body["message"]


# ---------------------------------------------------------------------------
# POST — 主从策略配置（两步 commit + 配置期校验）
# ---------------------------------------------------------------------------
def test_create_portfolio_master_slave_two_step_commit(client):
    """主+从同批提交：从策略 master_strategy_id 指向同批主策略。
    后端两步 commit 后，从策略 master_strategy_id 应正确落库为 master 的真实 id。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload(strategies=[
        {"name": "MASTER", "formula_id": 1, "period": "1d", "role": "master",
         "capital_ratio": 0.6, "max_positions": 5, "master_strategy_id": None},
        {"name": "SLAVE", "formula_id": 1, "period": "1d", "role": "slave",
         "capital_ratio": 0.4, "max_positions": 5, "master_strategy_id": 0},  # 0=指向本批第0个
    ])
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 0
    strategies = body["data"]["strategies"]
    assert len(strategies) == 2
    master = next(s for s in strategies if s["name"] == "MASTER")
    slave = next(s for s in strategies if s["name"] == "SLAVE")
    assert master["role"] == "master"
    assert slave["role"] == "slave"
    # 从策略 master_strategy_id 指向 master 的真实 id（非 0）
    assert slave["master_strategy_id"] == master["id"]

    # 落库校验
    db = Session()
    db_slave = db.query(Strategy).filter(Strategy.name == "SLAVE").first()
    db_master = db.query(Strategy).filter(Strategy.name == "MASTER").first()
    assert db_slave.master_strategy_id == db_master.id
    db.close()


def test_create_portfolio_slave_without_master_rejected(client):
    """role=slave 但 master_strategy_id=None → 400。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload(strategies=[
        {"name": "S1", "formula_id": 1, "period": "1d", "role": "slave",
         "capital_ratio": 0.4, "max_positions": 5, "master_strategy_id": None},
    ])
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400
    assert "master" in body["message"].lower() or "主策略" in body["message"]


def test_create_portfolio_master_with_master_id_rejected(client):
    """role=master 但带 master_strategy_id → 400。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload(strategies=[
        {"name": "M", "formula_id": 1, "period": "1d", "role": "master",
         "capital_ratio": 0.6, "max_positions": 5, "master_strategy_id": 0},
    ])
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400


def test_create_portfolio_slave_master_not_master_role(client):
    """slave 的 master 指向本批另一个 slave（非 master 角色）→ 400。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload(strategies=[
        {"name": "S1", "formula_id": 1, "period": "1d", "role": "independent",
         "capital_ratio": 0.6, "max_positions": 5, "master_strategy_id": None},
        {"name": "S2", "formula_id": 1, "period": "1d", "role": "slave",
         "capital_ratio": 0.4, "max_positions": 5, "master_strategy_id": 0},  # 指向 independent
    ])
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400


# ---------------------------------------------------------------------------
# PUT /api/portfolios/{pid} — 编辑（只更新组合字段，子策略不受影响）
# ---------------------------------------------------------------------------
def test_update_portfolio_preserves_strategies(client):
    """编辑组合不得动子策略（原「子表全量替换」的 bug：前端编辑弹窗只发
    strategies: []，一保存子策略全被清空；即使传回也换 strategy id 破坏
    backtest_trades 等历史引用）。子策略走独立 CRUD 端点管理。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("S1", "independent", None), ("S2", "independent", None)])
    old_ids = [s.id for s in db.query(Strategy).filter(Strategy.portfolio_id == pid).all()]
    db.close()

    # 前端编辑弹窗实际发送的形态：strategies=[]
    payload = _create_payload(name="PS1-renamed", stock_pool_id=1, strategies=[])
    body = c.put(f"/api/portfolios/{pid}", json=payload).json()
    assert body["code"] == 0
    assert body["data"]["name"] == "PS1-renamed"

    # 子策略原样保留（数量、名字、id 都不变）
    db = Session()
    strategies = db.query(Strategy).filter(Strategy.portfolio_id == pid).all()
    assert {s.name for s in strategies} == {"S1", "S2"}
    assert sorted(s.id for s in strategies) == sorted(old_ids)
    db.close()

    # 即使误传 strategies 也不生效（忽略，不走删旧建新）
    payload2 = _create_payload(name="PS1-renamed2", stock_pool_id=1, strategies=[
        {"name": "NEW1", "formula_id": 1, "period": "1d", "role": "independent",
         "capital_ratio": 0.6, "max_positions": 5},
    ])
    body2 = c.put(f"/api/portfolios/{pid}", json=payload2).json()
    assert body2["code"] == 0
    db = Session()
    names = {s.name for s in db.query(Strategy).filter(Strategy.portfolio_id == pid).all()}
    db.close()
    assert names == {"S1", "S2"}


def test_update_portfolio_target_utilization(client):
    """组合级目标仓位上限：可改、未携带不清空、越界 400。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db)
    db.close()

    body = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        stock_pool_id=1, target_utilization=0.8)).json()
    assert body["code"] == 0
    assert body["data"]["target_utilization"] == 0.8

    # 未携带 target_utilization 的编辑不得清空已有配置
    body2 = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        stock_pool_id=1)).json()
    assert body2["code"] == 0
    assert body2["data"]["target_utilization"] == 0.8

    # 越界拒绝
    body3 = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        stock_pool_id=1, target_utilization=1.2)).json()
    assert body3["code"] == 400


def test_update_portfolio_not_found(client):
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.put("/api/portfolios/9999", json=_create_payload()).json()
    assert body["code"] == 404


# ---------------------------------------------------------------------------
# DELETE /api/portfolios/{pid} — 删除（CASCADE + master 引用检查）
# ---------------------------------------------------------------------------
def test_delete_portfolio_cascades_strategies(client):
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("S1", "independent", None)])
    db.close()

    body = c.delete(f"/api/portfolios/{pid}").json()
    assert body["code"] == 0

    db = Session()
    assert db.get(PortfolioStrategy, pid) is None
    assert db.query(Strategy).filter(Strategy.portfolio_id == pid).count() == 0
    db.close()


def test_delete_portfolio_with_master_slave_cascades(client):
    """组合内含 master/slave 自引用时，删组合也应成功。

    回归：strategies.master_strategy_id 是 RESTRICT 外键，级联删子策略时先删 master
    会让仍引用它的 slave 触发 IntegrityError，被路由误报为"被回测记录或实盘 session
    引用，无法删除"。删除前需先解除组合内的主从自引用。
    """
    c, Session = client
    db = Session()
    pid_pool = _seed_pool(db)
    fid = _seed_formula(db)
    p = PortfolioStrategy(
        name="ps", stock_pool_id=pid_pool, initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
    )
    db.add(p); db.flush()
    master = Strategy(portfolio_id=p.id, name="M", formula_id=fid, period="1d", role="master")
    db.add(master); db.flush()
    slave = Strategy(portfolio_id=p.id, name="S", formula_id=fid, period="1d",
                     role="slave", master_strategy_id=master.id)
    db.add(slave)
    db.commit()
    pid = p.id
    db.close()

    body = c.delete(f"/api/portfolios/{pid}").json()
    assert body["code"] == 0

    db = Session()
    assert db.get(PortfolioStrategy, pid) is None
    assert db.query(Strategy).filter(Strategy.portfolio_id == pid).count() == 0
    db.close()


def test_delete_portfolio_not_found(client):
    c, Session = client
    body = c.delete("/api/portfolios/9999").json()
    assert body["code"] == 404


def test_delete_master_strategy_blocked_by_slave(client):
    """独立删除被从策略引用的主策略 → 400（防孤儿引用）。"""
    c, Session = client
    db = Session()
    pid_pool = _seed_pool(db)
    fid = _seed_formula(db)
    p = PortfolioStrategy(
        name="ps", stock_pool_id=pid_pool, initial_capital=Decimal("100000"),
        max_drawdown=Decimal("0.2"), daily_loss_limit=Decimal("0.05"),
    )
    db.add(p); db.flush()
    master = Strategy(portfolio_id=p.id, name="M", formula_id=fid, period="1d", role="master")
    db.add(master); db.flush()
    slave = Strategy(portfolio_id=p.id, name="S", formula_id=fid, period="1d",
                     role="slave", master_strategy_id=master.id)
    db.add(slave)
    db.commit()
    master_id = master.id
    pid = p.id
    db.close()

    body = c.delete(f"/api/portfolios/{pid}/strategies/{master_id}").json()
    assert body["code"] == 400
    assert "引用" in body["message"] or "从策略" in body["message"]

    # 主策略仍在
    db = Session()
    assert db.get(Strategy, master_id) is not None
    db.close()


# ===========================================================================
# 独立子策略 CRUD — /api/portfolios/{pid}/strategies
# 两层设计：组合与子策略分开管理。新建/编辑/删除单个子策略。
# ===========================================================================
def _strategy_payload(**overrides):
    """单个子策略请求体。"""
    base = {
        "name": "S1", "formula_id": 1, "period": "1d", "role": "independent",
        "master_strategy_id": None, "capital_ratio": 0.6, "max_positions": 5,
        "single_open_ratio": 0.1, "stop_loss_ratio": 0.05, "take_profit_ratio": 0.15,
        "trailing_stop_ratio": 0.03, "add_position_threshold": 0.05, "max_add_count": 2,
        "add_position_ratio": 0.1, "reduce_position_ratio": 0.3,
    }
    base.update(overrides)
    return base


def test_list_strategies(client):
    """GET /api/portfolios/{pid}/strategies — 列出某组合的子策略。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("S1", "independent", None), ("S2", "independent", None)])
    db.close()

    body = c.get(f"/api/portfolios/{pid}/strategies").json()
    assert body["code"] == 0
    assert len(body["data"]) == 2


def test_list_strategies_portfolio_not_found(client):
    c, Session = client
    assert c.get("/api/portfolios/9999/strategies").json()["code"] == 404


def test_create_strategy(client):
    """POST — 在某组合下新建单个子策略。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])  # 空子策略
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(name="NEW_S")).json()
    assert body["code"] == 0
    assert body["data"]["name"] == "NEW_S"
    assert body["data"]["portfolio_id"] == pid

    db = Session()
    assert db.query(Strategy).filter(Strategy.portfolio_id == pid).count() == 1
    db.close()


def test_create_strategy_portfolio_not_found(client):
    c, Session = client
    db = Session()
    _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios/9999/strategies", json=_strategy_payload()).json()
    assert body["code"] == 404


def test_create_strategy_invalid_period(client):
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(period="60m")).json()
    assert body["code"] == 400


@pytest.mark.parametrize("period", ["1m", "5m", "15m", "30m", "1h", "1d", "1w", "1mon"])
def test_create_strategy_valid_period(client, period):
    """8 个合法周期（C6 三段式：分钟走桥、1d 快照、1w/1mon 通达信）应放行。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(
        f"/api/portfolios/{pid}/strategies",
        json=_strategy_payload(name=f"S_{period}", period=period),
    ).json()
    assert body["code"] == 0
    assert body["data"]["period"] == period


@pytest.mark.parametrize("period", ["60m", "3m", "2h", "1q"])
def test_create_strategy_rejected_period(client, period):
    """非法周期应拒绝：
    60m — 两端都不认（TQ periodstr error + xtdata 白名单是 1h）；
    3m/2h/1q — TQ 不支持。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(
        f"/api/portfolios/{pid}/strategies",
        json=_strategy_payload(period=period),
    ).json()
    assert body["code"] == 400
    assert "period" in body["message"]


def test_create_strategy_formula_not_found(client):
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(formula_id=999)).json()
    assert body["code"] == 400


def test_create_strategy_add_position_threshold_minus_one_accepted(client):
    """单策略路径 threshold=-1 特殊值应放行。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(
        f"/api/portfolios/{pid}/strategies",
        json=_strategy_payload(add_position_threshold=-1),
    ).json()
    assert body["code"] == 0


@pytest.mark.parametrize("threshold", [-0.5, -2, 1.5])
def test_create_strategy_add_position_threshold_invalid_rejected(client, threshold):
    """单策略路径非法加仓阈值应拒绝。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(
        f"/api/portfolios/{pid}/strategies",
        json=_strategy_payload(add_position_threshold=threshold),
    ).json()
    assert body["code"] == 400
    assert "加仓阈值" in body["message"]


@pytest.mark.parametrize("count", [-1, 11])
def test_create_strategy_max_add_count_out_of_range_rejected(client, count):
    """单策略路径 max_add_count 越界应拒绝。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(
        f"/api/portfolios/{pid}/strategies",
        json=_strategy_payload(max_add_count=count),
    ).json()
    assert body["code"] == 400
    assert "加仓次数" in body["message"]


def test_create_strategy_slave_with_master(client):
    """独立新建 slave：master_strategy_id 指向已存在的同组合 master id。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("M", "master", None)])
    db.close()

    # 取 master id
    db = Session()
    master = db.query(Strategy).filter(Strategy.portfolio_id == pid, Strategy.role == "master").first()
    master_id = master.id
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(
        name="SLAVE", role="slave", master_strategy_id=master_id,
    )).json()
    assert body["code"] == 0
    assert body["data"]["master_strategy_id"] == master_id


def test_create_strategy_slave_without_master_rejected(client):
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(
        role="slave", master_strategy_id=None,
    )).json()
    assert body["code"] == 400


def test_create_strategy_slave_master_wrong_portfolio(client):
    """slave 的 master 指向另一组合的策略 → 400。"""
    c, Session = client
    db = Session()
    pid1 = _seed_portfolio(db, strategies=[("M", "master", None)])
    pid2 = _seed_portfolio(db, strategies=[])
    # 取 pid1 的 master id
    master_id = db.query(Strategy).filter(Strategy.portfolio_id == pid1).first().id
    db.close()

    body = c.post(f"/api/portfolios/{pid2}/strategies", json=_strategy_payload(
        role="slave", master_strategy_id=master_id,
    )).json()
    assert body["code"] == 400


def test_create_strategy_slave_pool_subset_ok(client):
    """slave 独立池 ⊆ master 独立池 → 允许创建。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("M", "master", None)])
    master_pool = _seed_pool_with(db, ["000001.SZ", "600000.SH"])
    slave_pool = _seed_pool_with(db, ["000001.SZ"])
    master = db.query(Strategy).filter(Strategy.portfolio_id == pid).first()
    master.stock_pool_id = master_pool
    db.commit()
    master_id = master.id
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(
        name="SLAVE", role="slave", master_strategy_id=master_id,
        stock_pool_id=slave_pool,
    )).json()
    assert body["code"] == 0
    assert body["data"]["stock_pool_id"] == slave_pool


def test_create_strategy_slave_pool_not_subset_rejected(client):
    """slave 独立池存在 master 池之外的股票 → 400（避免永久静默失效）。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("M", "master", None)])
    master_pool = _seed_pool_with(db, ["000001.SZ"])
    slave_pool = _seed_pool_with(db, ["000001.SZ", "000003.SZ"])
    master = db.query(Strategy).filter(Strategy.portfolio_id == pid).first()
    master.stock_pool_id = master_pool
    db.commit()
    master_id = master.id
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(
        name="SLAVE", role="slave", master_strategy_id=master_id,
        stock_pool_id=slave_pool,
    )).json()
    assert body["code"] == 400
    assert "股票池" in body["message"]


def test_create_strategy_slave_pool_inherit_portfolio_ok(client):
    """master/slave 均继承组合级池（组合池为超集）→ 允许。"""
    c, Session = client
    db = Session()
    portfolio_pool = _seed_pool_with(db, ["000001.SZ", "600000.SH"])
    pid = _seed_portfolio(db, strategies=[("M", "master", None)])
    # _seed_portfolio 建了自带组合池，改指向我们可控的组合池
    db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).update(
        {"stock_pool_id": portfolio_pool}
    )
    db.commit()
    master_id = db.query(Strategy).filter(Strategy.portfolio_id == pid).first().id
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(
        name="SLAVE", role="slave", master_strategy_id=master_id,
        stock_pool_id=None,
    )).json()
    assert body["code"] == 0


def test_create_portfolio_batch_slave_pool_not_subset_rejected(client):
    """批量建组合：slave 独立池越出 master 池 → 400（master_strategy_id=0 指本批索引）。"""
    c, Session = client
    db = Session()
    _seed_pool(db)  # 组合级池 id=1
    _seed_formula(db)
    master_pool = _seed_pool_with(db, ["000001.SZ"])
    slave_pool = _seed_pool_with(db, ["000009.SZ"])
    db.close()

    payload = _create_payload(strategies=[
        {"name": "M", "formula_id": 1, "period": "1d", "role": "master",
         "stock_pool_id": master_pool, "capital_ratio": 0.6, "max_positions": 5},
        {"name": "S", "formula_id": 1, "period": "1d", "role": "slave",
         "master_strategy_id": 0, "stock_pool_id": slave_pool,
         "capital_ratio": 0.3, "max_positions": 5},
    ])
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400
    assert "股票池" in body["message"]


def test_update_strategy(client):
    """PUT — 编辑单个子策略。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("S1", "independent", None)])
    sid = db.query(Strategy).filter(Strategy.portfolio_id == pid).first().id
    db.close()

    body = c.put(f"/api/portfolios/{pid}/strategies/{sid}", json=_strategy_payload(
        name="RENAMED", capital_ratio=0.8,
    )).json()
    assert body["code"] == 0
    assert body["data"]["name"] == "RENAMED"
    assert body["data"]["capital_ratio"] == 0.8


# ===========================================================================
# #1 涨跌停约束开关：新组合默认开、显式设置按值、编辑未携带不动
# ===========================================================================
def test_create_portfolio_price_limit_default_on(client):
    """创建请求未携带 price_limit_check_enabled → 新组合默认开启。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload()).json()
    assert body["code"] == 0
    assert body["data"]["price_limit_check_enabled"] is True


def test_create_portfolio_price_limit_explicit_off(client):
    """创建请求显式 price_limit_check_enabled=false → 按值关闭。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(
        price_limit_check_enabled=False,
    )).json()
    assert body["code"] == 0
    assert body["data"]["price_limit_check_enabled"] is False


def test_update_portfolio_price_limit_untouched_when_omitted(client):
    """PUT 未携带该字段 → 不动已存值（关闭的旧组合编辑后不偷改）。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()
    pid = c.post("/api/portfolios", json=_create_payload(
        price_limit_check_enabled=False,
    )).json()["data"]["id"]

    body = c.put(f"/api/portfolios/{pid}", json=_create_payload(name="RENAMED")).json()
    assert body["code"] == 0
    assert body["data"]["price_limit_check_enabled"] is False
    # 显式开启 → 按值更新
    body = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        price_limit_check_enabled=True,
    )).json()
    assert body["code"] == 0
    assert body["data"]["price_limit_check_enabled"] is True


# ===========================================================================
# #2 成交量约束开关：默认关 + 显式设置按值 + 比例校验
# ===========================================================================
def test_portfolio_volume_limit_default_on(client):
    """创建未携带 volume_limit_* → 默认开、ratio 0.05（2026-12-22 与前端对齐）。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload()).json()
    assert body["code"] == 0
    assert body["data"]["volume_limit_enabled"] is True
    assert body["data"]["volume_limit_ratio"] == 0.05


def test_portfolio_volume_limit_explicit_on_roundtrip(client):
    """显式开启 + 自定义比例 → 按值落库并回显；非法比例 → 400。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(
        volume_limit_enabled=True, volume_limit_ratio=0.2,
    )).json()
    assert body["code"] == 0
    assert body["data"]["volume_limit_enabled"] is True
    assert body["data"]["volume_limit_ratio"] == 0.2

    body = c.post("/api/portfolios", json=_create_payload(
        volume_limit_ratio=1.5,
    )).json()
    assert body["code"] == 400
    assert "volume_limit_ratio" in body["message"]


# ===========================================================================
# W2 仓位模型 / 现金管理增强字段
# ===========================================================================
def test_portfolio_position_sizing_default_dynamic(client):
    """新建组合未携带 → position_sizing='dynamic'，现金管理默认关/阈值 None。"""
    c, Session = client
    db = Session(); _seed_pool(db); _seed_formula(db); db.close()

    body = c.post("/api/portfolios", json=_create_payload()).json()
    assert body["code"] == 0
    d = body["data"]
    assert d["position_sizing"] == "dynamic"
    assert d["cash_enhance_enabled"] is False
    assert d["cash_enhance_equity_threshold"] is None
    assert d["cash_enhance_position_ratio_threshold"] is None


def test_portfolio_position_sizing_fixed_roundtrip(client):
    """显式 fixed + 现金管理字段 → 回显；非法 position_sizing → 400。"""
    c, Session = client
    db = Session(); _seed_pool(db); _seed_formula(db); db.close()

    body = c.post("/api/portfolios", json=_create_payload(
        position_sizing="fixed",
        cash_enhance_enabled=True,
        cash_enhance_equity_threshold=1000000,
        cash_enhance_position_ratio_threshold=0.3,
    )).json()
    assert body["code"] == 0
    d = body["data"]
    assert d["position_sizing"] == "fixed"
    assert d["cash_enhance_enabled"] is True
    assert d["cash_enhance_equity_threshold"] == 1000000
    assert d["cash_enhance_position_ratio_threshold"] == 0.3

    bad = c.post("/api/portfolios", json=_create_payload(position_sizing="bogus")).json()
    assert bad["code"] == 400
    assert "position_sizing" in bad["message"]


# ===========================================================================
# #3 策略级敞口上限开关：默认关 + 显式开启回显
# ===========================================================================
def test_strategy_exposure_cap_default_off(client):
    """子策略未携带 exposure_cap_enabled → 默认关。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload()).json()
    assert body["code"] == 0
    assert body["data"]["strategies"][0]["exposure_cap_enabled"] is False


def test_strategy_exposure_cap_explicit_on_roundtrip(client):
    """显式 exposure_cap_enabled=true → 按值落库并回显；PUT 子策略可编辑。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload(strategies=[
        {"name": "S1", "formula_id": 1, "period": "1d", "role": "independent",
         "capital_ratio": 0.6, "max_positions": 5, "exposure_cap_enabled": True},
    ])
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 0
    s = body["data"]["strategies"][0]
    assert s["exposure_cap_enabled"] is True

    body = c.put(f"/api/portfolios/{body['data']['id']}/strategies/{s['id']}",
                 json=_strategy_payload(name="S1", exposure_cap_enabled=False)).json()
    assert body["code"] == 0
    assert body["data"]["exposure_cap_enabled"] is False


def test_update_strategy_not_found(client):
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.put(f"/api/portfolios/{pid}/strategies/9999", json=_strategy_payload()).json()
    assert body["code"] == 404


def test_delete_strategy(client):
    """DELETE — 删除单个子策略（无引用时成功）。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("S1", "independent", None)])
    sid = db.query(Strategy).filter(Strategy.portfolio_id == pid).first().id
    db.close()

    body = c.delete(f"/api/portfolios/{pid}/strategies/{sid}").json()
    assert body["code"] == 0

    db = Session()
    assert db.get(Strategy, sid) is None
    db.close()


def test_delete_strategy_not_found(client):
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.delete(f"/api/portfolios/{pid}/strategies/9999").json()
    assert body["code"] == 404


def test_delete_strategy_referenced_by_backtest_trade(client):
    """删被回测交易引用的子策略 → 不应 500，应给出可读错误或先清引用。

    backtest_trades.strategy_id 无 ondelete（默认 RESTRICT），直删触发 IntegrityError。
    修复后端点应捕获并返回 400/409 可读消息，而非 500。"""
    from core.models import BacktestRecord, BacktestTrade
    from datetime import datetime
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("S1", "independent", None)])
    sid = db.query(Strategy).filter(Strategy.portfolio_id == pid).first().id
    # 建一条回测记录 + 交易引用该策略
    rec = BacktestRecord(
        portfolio_strategy_id=pid, name="bt1",
        start_date=datetime(2026, 7, 1).date(), end_date=datetime(2026, 7, 31).date(),
        status="completed",
    )
    db.add(rec); db.flush()
    db.add(BacktestTrade(
        backtest_record_id=rec.id, strategy_id=sid,
        signal_name="open_sig", signal_type="OPEN",
        stock_code="000001.SZ", trade_type="BUY",
        price=Decimal("10"), quantity=100, amount=Decimal("1000"),
        commission=Decimal("5"), stamp_duty=Decimal("0"),
        bar_time=datetime(2026, 7, 2, 9, 30),
    ))
    db.commit()
    db.close()

    resp = c.delete(f"/api/portfolios/{pid}/strategies/{sid}")
    # 修复前：500（IntegrityError 未捕获上抛）。修复后：可读 400/409。
    assert resp.status_code != 500
    body = resp.json()
    assert body["code"] != 0  # 不是成功


# ---------------------------------------------------------------------------
# 编辑场景约束：跨池子集回校 + master 降级拦截 + 自引用/空名校验
# ---------------------------------------------------------------------------
def test_update_strategy_slave_self_reference_rejected(client):
    """PUT slave 指向自身 → 400。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("M", "master", None), ("S", "slave", None)])
    fid = db.query(Formula).first().id
    m = db.query(Strategy).filter_by(portfolio_id=pid, role="master").first()
    s = db.query(Strategy).filter_by(portfolio_id=pid, role="slave").first()
    s.master_strategy_id = m.id
    db.commit()
    sid = s.id
    db.close()

    body = c.put(
        f"/api/portfolios/{pid}/strategies/{sid}",
        json=_strategy_payload(name="S", role="slave",
                               master_strategy_id=sid, formula_id=fid),
    ).json()
    assert body["code"] == 400
    assert "自身" in body["message"]


def test_update_strategy_master_demotion_rejected(client):
    """被 slave 引用的 master 不能改为 independent/slave → 400。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("M", "master", None), ("S", "slave", None)])
    fid = db.query(Formula).first().id
    m = db.query(Strategy).filter_by(portfolio_id=pid, role="master").first()
    s = db.query(Strategy).filter_by(portfolio_id=pid, role="slave").first()
    s.master_strategy_id = m.id
    db.commit()
    mid = m.id
    db.close()

    body = c.put(
        f"/api/portfolios/{pid}/strategies/{mid}",
        json=_strategy_payload(name="M", role="independent",
                               master_strategy_id=None, formula_id=fid),
    ).json()
    assert body["code"] == 400
    assert "被从策略引用" in body["message"]


def test_update_strategy_master_pool_change_rechecks_slaves(client):
    """改 master 股票池导致既存 slave 越界 → 400。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("M", "master", None)])
    fid = db.query(Formula).first().id
    master_pool = _seed_pool_with(db, ["000001.SZ", "600000.SH"], code="MP1")
    slave_pool = _seed_pool_with(db, ["000001.SZ"], code="SP1")
    m = db.query(Strategy).filter_by(portfolio_id=pid).first()
    m.stock_pool_id = master_pool
    db.flush()
    db.add(Strategy(portfolio_id=pid, name="S", formula_id=fid, period="1d",
                    role="slave", master_strategy_id=m.id, stock_pool_id=slave_pool))
    db.commit()
    mid = m.id
    new_master_pool = _seed_pool_with(db, ["600000.SH"], code="MP2")
    db.close()

    body = c.put(
        f"/api/portfolios/{pid}/strategies/{mid}",
        json=_strategy_payload(name="M", role="master", master_strategy_id=None,
                               formula_id=fid, stock_pool_id=new_master_pool),
    ).json()
    assert body["code"] == 400
    assert "股票池" in body["message"]


def test_update_portfolio_pool_change_rechecks_slaves(client):
    """改组合级股票池导致继承/独立 slave 越界 → 400。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[("M", "master", None)])
    fid = db.query(Formula).first().id
    pool_wide = _seed_pool_with(db, ["000001.SZ", "600000.SH", "000002.SZ"], code="PP1")
    slave_pool = _seed_pool_with(db, ["000002.SZ"], code="SPX")
    db.query(PortfolioStrategy).filter(PortfolioStrategy.id == pid).update(
        {"stock_pool_id": pool_wide}
    )
    m = db.query(Strategy).filter_by(portfolio_id=pid).first()
    m.stock_pool_id = None  # 继承组合级池
    db.flush()
    db.add(Strategy(portfolio_id=pid, name="S", formula_id=fid, period="1d",
                    role="slave", master_strategy_id=m.id, stock_pool_id=slave_pool))
    db.commit()
    pool_narrow = _seed_pool_with(db, ["000001.SZ", "600000.SH"], code="PP2")
    db.close()

    body = c.put(
        f"/api/portfolios/{pid}",
        json=_create_payload(name="PS1", stock_pool_id=pool_narrow),
    ).json()
    assert body["code"] == 400
    assert "股票池" in body["message"]


def test_create_strategy_empty_name_rejected(client):
    """空名 → 400。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(name="")).json()
    assert body["code"] == 400
    assert "名称" in body["message"]


def test_create_portfolio_empty_name_rejected(client):
    """组合空名 → 400。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(name="")).json()
    assert body["code"] == 400
    assert "名称" in body["message"]


def test_create_portfolio_numeric_range_rejected(client):
    """组合数值范围校验：负本金/负佣金/负滑点/0 持仓数/非法基准格式 → 400。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    bad_cases = [
        {"initial_capital": -1},
        {"max_holdings": 0},
        {"min_commission": -5},
        {"buy_commission_rate": -0.001},
        {"transfer_fee_rate": -0.001},
        {"slippage": -0.01},
        {"slippage": 0.6},
        {"benchmark_index": "bad idx"},
    ]
    for over in bad_cases:
        body = c.post("/api/portfolios", json=_create_payload(**over)).json()
        assert body["code"] == 400, over

    # 合法边界（0 佣金/0 滑点/最小本金）应放行
    ok = c.post("/api/portfolios", json=_create_payload(
        initial_capital=1, max_holdings=1, min_commission=0,
        buy_commission_rate=0, sell_commission_rate=0, stamp_duty_rate=0, slippage=0,
        transfer_fee_rate=0,
    )).json()
    assert ok["code"] == 0

    # 过户费率缺省 → 组合落库 0.000010（回测成本含费新默认）
    created = c.post("/api/portfolios", json=_create_payload(name="TF_DEFAULT")).json()
    assert created["code"] == 0
    detail = c.get(f"/api/portfolios/{created['data']['id']}").json()
    assert detail["data"]["transfer_fee_rate"] == 0.00001


def test_portfolio_transfer_fee_rate_zero_and_none(client):
    """过户费：显式 0 原样落库；未传/传 None 落默认 0.00001；非法值仍拒（create/update 同口径）。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    # create：显式 0 → 0
    created = c.post("/api/portfolios", json=_create_payload(
        name="TF_ZERO", transfer_fee_rate=0,
    )).json()
    assert created["code"] == 0
    pid = created["data"]["id"]
    assert c.get(f"/api/portfolios/{pid}").json()["data"]["transfer_fee_rate"] == 0

    # create：显式 None → 默认 0.00001
    created = c.post("/api/portfolios", json=_create_payload(
        name="TF_NONE", transfer_fee_rate=None,
    )).json()
    assert created["code"] == 0
    assert c.get(
        f"/api/portfolios/{created['data']['id']}"
    ).json()["data"]["transfer_fee_rate"] == 0.00001

    # create：不传 → 默认 0.00001
    payload = _create_payload(name="TF_OMIT")
    payload.pop("transfer_fee_rate", None)
    created = c.post("/api/portfolios", json=payload).json()
    assert created["code"] == 0
    assert c.get(
        f"/api/portfolios/{created['data']['id']}"
    ).json()["data"]["transfer_fee_rate"] == 0.00001

    # update：显式 0 → 0；显式 None → 默认 0.00001
    body = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        name="TF_ZERO", transfer_fee_rate=0.00005,
    )).json()
    assert body["code"] == 0 and body["data"]["transfer_fee_rate"] == 0.00005
    body = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        name="TF_ZERO", transfer_fee_rate=0,
    )).json()
    assert body["code"] == 0 and body["data"]["transfer_fee_rate"] == 0
    body = c.put(f"/api/portfolios/{pid}", json=_create_payload(
        name="TF_ZERO", transfer_fee_rate=None,
    )).json()
    assert body["code"] == 0 and body["data"]["transfer_fee_rate"] == 0.00001

    # 非法值仍被拒（create + update）
    assert c.post("/api/portfolios", json=_create_payload(
        name="TF_BAD", transfer_fee_rate=-0.001,
    )).json()["code"] == 400
    assert c.put(f"/api/portfolios/{pid}", json=_create_payload(
        name="TF_ZERO", transfer_fee_rate=-0.001,
    )).json()["code"] == 400


def test_create_portfolio_batch_strategy_numeric_rejected(client):
    """组合批量子策略数值越界 → 400（max_positions=0）。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    payload = _create_payload()
    payload["strategies"][0]["max_positions"] = 0
    body = c.post("/api/portfolios", json=payload).json()
    assert body["code"] == 400
    assert "max_positions" in body["message"]


def test_create_strategy_numeric_range_rejected(client):
    """独立子策略数值范围校验：0/负/超 1 比例 → 400；0=禁用风控合法放行。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, strategies=[])
    db.close()

    bad_cases = [
        {"max_positions": 0},
        {"single_open_ratio": -0.1},
        {"single_open_ratio": 1.5},
        {"stop_loss_ratio": -0.05},
        {"take_profit_ratio": -0.2},
        {"trailing_stop_ratio": 1.5},
        {"add_position_ratio": 2},
        {"reduce_position_ratio": -1},
    ]
    for over in bad_cases:
        body = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(**over)).json()
        assert body["code"] == 400, over

    # 0 = 禁用止损/止盈/移动止损（合法）→ 放行
    ok = c.post(f"/api/portfolios/{pid}/strategies", json=_strategy_payload(
        stop_loss_ratio=0, take_profit_ratio=0, trailing_stop_ratio=0,
    )).json()
    assert ok["code"] == 0


# ---------------------------------------------------------------------------
# 组合列表的指增卫星绑定（index_enhancement_satellites）——只做提示，不参与执行
# ---------------------------------------------------------------------------
def _seed_index_config(db, pid, name, exit_mode="hybrid", bars=20):
    row = IndexEnhancementConfig(
        name=name, portfolio_strategy_id=pid,
        satellite_exit_mode=exit_mode, satellite_time_stop_bars=bars,
    )
    db.add(row); db.commit()
    return row.id


def test_list_portfolios_satellite_bindings_grouped(client):
    """一个组合挂多档指增配置 → 列表一次批量查并按组合分组全量返回。"""
    c, Session = client
    db = Session()
    pid = _seed_portfolio(db, name="卫星组合", strategies=[])
    _seed_index_config(db, pid, "指增8:2", exit_mode="hybrid", bars=20)
    _seed_index_config(db, pid, "指增9:1", exit_mode="signal", bars=5)
    db.close()

    body = c.get("/api/portfolios").json()
    assert body["code"] == 0
    sats = body["data"][0]["index_enhancement_satellites"]
    assert [s["config_name"] for s in sats] == ["指增8:2", "指增9:1"]
    assert sats[0]["config_id"] > 0
    assert sats[0]["satellite_exit_mode"] == "hybrid"
    assert sats[0]["satellite_time_stop_bars"] == 20
    assert sats[1]["satellite_exit_mode"] == "signal"
    assert sats[1]["satellite_time_stop_bars"] == 5
    # 每项只带展示所需四个键（不夹带其余指增参数）
    assert set(sats[0]) == {
        "config_id", "config_name", "satellite_exit_mode",
        "satellite_time_stop_bars"}


def test_list_portfolios_satellite_bindings_absent_is_empty(client):
    """无指增绑定的组合 → 空列表（前端据此不显示徽标/不弹口径确认）。"""
    c, Session = client
    db = Session()
    pid_bound = _seed_portfolio(db, name="有卫星", strategies=[])
    _seed_portfolio(db, name="无卫星", strategies=[])
    _seed_index_config(db, pid_bound, "指增7:3")
    db.close()

    items = {it["name"]: it for it in c.get("/api/portfolios").json()["data"]}
    assert len(items["有卫星"]["index_enhancement_satellites"]) == 1
    assert items["无卫星"]["index_enhancement_satellites"] == []
    # 详情接口同口径（单组合一次查询）
    detail = c.get(f"/api/portfolios/{pid_bound}").json()["data"]
    assert detail["index_enhancement_satellites"][0]["config_name"] == "指增7:3"


# ---------------------------------------------------------------------------
# XB-2：外部信号显式绑定（来源=外部文件的公式）
# ---------------------------------------------------------------------------
def _seed_external_formula(db, name="短线突击", signal_types=("OPEN",)):
    from core.models import FormulaSignal
    f = Formula(name=name, content="", engine="external")
    db.add(f); db.flush()
    for i, t in enumerate(signal_types):
        db.add(FormulaSignal(
            formula_id=f.id, signal_name="sig%d" % i, signal_type=t,
            trigger_value=1))
    db.commit()
    return f.id


def test_create_portfolio_external_binding_annotation(client):
    """绑定可见：策略序列化带 formula_name / signal_source / external_binding。"""
    c, Session = client
    db = Session()
    _seed_pool(db)
    fid = _seed_external_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(strategies=[{
        "name": "短线突击@动量1号", "formula_id": fid, "period": "1m",
        "role": "independent", "capital_ratio": 0.6, "max_positions": 1,
        "stop_loss_ratio": 0.03, "take_profit_ratio": 0.06,
    }])).json()
    assert body["code"] == 0
    st = body["data"]["strategies"][0]
    assert st["formula_name"] == "短线突击"
    assert st["signal_source"] == "external_file"
    assert st["external_binding"] == {
        "formula_name": "短线突击", "source": "external_file",
        "direction": "buy", "period": "1m",
    }


def test_create_portfolio_default_formula_source_unchanged(client):
    """关闭态：普通 tq 公式 → internal_formula、无绑定（与改前一致）。"""
    c, Session = client
    db = Session()
    _seed_pool(db); _seed_formula(db)
    db.close()

    st = c.post("/api/portfolios", json=_create_payload()).json()["data"]["strategies"][0]
    assert st["signal_source"] == "internal_formula"
    assert st["external_binding"] is None


def test_create_portfolio_external_sell_semantics_rejected(client):
    """方向 v1 只允许买入语义：外部公式配 CLOSE → 400。"""
    c, Session = client
    db = Session()
    _seed_pool(db)
    fid = _seed_external_formula(db, signal_types=("CLOSE",))
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(strategies=[{
        "name": "S1", "formula_id": fid, "period": "1m",
        "role": "independent", "capital_ratio": 0.6, "max_positions": 1,
    }])).json()
    assert body["code"] == 400
    assert "买入语义" in body["message"]


def test_create_portfolio_duplicate_external_binding_rejected(client):
    """同一公式名挂两个策略 → 拒绝 + 别名提示（同一会话内只允许一条绑定）。"""
    c, Session = client
    db = Session()
    _seed_pool(db)
    fid = _seed_external_formula(db)
    db.close()

    body = c.post("/api/portfolios", json=_create_payload(strategies=[
        {"name": "短线突击A", "formula_id": fid, "period": "1m",
         "role": "independent", "capital_ratio": 0.3, "max_positions": 1},
        {"name": "短线突击B", "formula_id": fid, "period": "1m",
         "role": "independent", "capital_ratio": 0.3, "max_positions": 1},
    ])).json()
    assert body["code"] == 400
    assert "别名" in body["message"]
