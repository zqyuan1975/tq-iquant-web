# -*- coding: utf-8 -*-
"""通达信板块列表比对：空列表 ≠ 板块被删（2026-12-10 误标「通达信已删除」回归）。

背景：``get_user_sector`` 在 TQ 抖动/重连窗口里「打印型失败」返回 []（SDK 不抛
异常）。原实现把空列表当成「通达信里没这些板块」，于是本地池全部落到残留分支，
前端显示「通达信已删除」并带删除按钮——用户照做就真删了（实测 7 个池同时中招，
含 500 只的 JYBX，刷新后全部恢复）。这里锁定：本地有「通达信来源」的池却取到
空列表 → 抛通道错误、明确「本次不做删除判定」。
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import Base, StockPool
from core.services import stock_pool_service as svc
from core.tq.utils import TDXConnectionError


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _pool(db, code, name=None, source=None):
    row = StockPool(code=code, name=name or code, source=source)
    db.add(row)
    db.commit()
    return row


def test_empty_tdx_list_with_local_pools_raises(db, monkeypatch):
    """本地有通达信板块、通达信却返回 [] → 报「未取到」，不当删除。"""
    _pool(db, "JYBX", "交易备选")
    _pool(db, "JZJX", "价值精选")
    monkeypatch.setattr(svc.TQData, "get_stock_pools", lambda self: [])

    with pytest.raises(TDXConnectionError) as exc:
        svc.list_tdx_pools(db)
    msg = str(exc.value)
    assert "未返回任何用户板块列表" in msg
    assert "不做删除判定" in msg


def test_empty_tdx_list_without_local_pools_is_ok(db, monkeypatch):
    """本地本来就没有通达信池（首次使用）→ 空列表是正常结果，不报错。"""
    monkeypatch.setattr(svc.TQData, "get_stock_pools", lambda self: [])
    assert svc.list_tdx_pools(db) == []


def test_empty_tdx_list_only_internal_and_index_pools_is_ok(db, monkeypatch):
    """只有 SEL_ 内部池 / 指数池时，通达信空列表不代表删除，不能误报。"""
    _pool(db, "SEL_INDUSTRY_AGRI", "农林牧渔（序列池）")
    _pool(db, "IDX_000300_SH", "沪深300", source="tq_index")
    monkeypatch.setattr(svc.TQData, "get_stock_pools", lambda self: [])

    rows = svc.list_tdx_pools(db)          # 不抛错
    codes = [r["code"] for r in rows]
    assert "IDX_000300_SH" not in codes    # 指数池不参与通达信板块比对
    # SEL_ 内部池仍按原语义列出（origin=internal，前端归“内部池”分组）
    assert next(r for r in rows if r["code"] == "SEL_INDUSTRY_AGRI")["origin"] == "internal"


def test_real_residue_still_flagged_when_tdx_has_other_pools(db, monkeypatch):
    """通达信能取到列表、但确实没有该板块 → 仍按残留标记（保留原语义）。"""
    _pool(db, "GONE_POOL", "已删板块")
    monkeypatch.setattr(
        svc.TQData, "get_stock_pools",
        lambda self: [{"code": "JYBX", "name": "交易备选"}])

    rows = svc.list_tdx_pools(db)
    gone = next(r for r in rows if r["code"] == "GONE_POOL")
    assert gone["exists_in_tdx"] is False
    assert gone["synced"] is True
