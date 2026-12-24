"""拼盘接口（0021 B4 资格 + B6 拼盘表/L2 草稿）。

- ``GET  /api/pairing/eligibility/{portfolio_strategy_id}``：资格只读判定；
- ``POST /api/pairing/plans``：新建 L2 拼盘草稿（含冻结评估）；
- ``GET  /api/pairing/plans`` / ``GET /api/pairing/plans/{id}``：列表/详情；
- ``POST /api/pairing/plans/{id}/evaluate``：按当前策略行重算（漂移即失效）；
- ``POST /api/pairing/plans/{id}/approve``：仅评估 GO 可批准；
- ``DELETE /api/pairing/plans/{id}``：仅草稿/归档可删；
- ``GET  /api/pairing/plans/{id}/loan-model-plan``：给回测用的 B3 计划。

G3 健康指标（0020 §5.5）：

- ``GET  /api/pairing/health``：当前批准/观察/暂停/退役拼盘的最新健康；
- ``GET  /api/pairing/plans/{id}/health``：单拼盘健康历史（含恢复/退役记录）；
- ``POST /api/pairing/plans/{id}/health``：写入当日观测并判定（WATCH/SUSPENDED）；
- ``POST /api/pairing/plans/{id}/health/resume``：人工恢复（连续 5 日正常 + 理由）；
- ``POST /api/pairing/plans/{id}/health/retire``：永久退役（保留历史账本）。

开关关闭（``capital_pool.enabled`` 或 ``pairing_enabled``，默认）一律返回
``enabled=false`` 且不读写业务表；拼盘操作不触碰实盘会话与交易链路。
"""
import logging
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.api.response import err, ok
from core.config import load_config
from core.db import get_db
from core.engine.capital_contracts import CapitalPoolSwitches, STATUS_DISABLED
from core.services import capital_health, pairing_service
from core.services.pairing_eligibility import evaluate_eligibility

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pairing", tags=["capital-pairing"])

#: 0021 E4 预留字段：当前仅落库，不参与额度/门闩推导（2026-12-24 标注）。
#: 接线前不得据这些字段宣称资金口径已生效；响应体同步回传同一说明。
UNWIRED_POLICY_NOTE = (
    "pool_scope / ownership_policy / no_cap_reserve_policy / gate_hysteresis_days "
    "当前仅落库，未参与额度/门闩推导（接线需资金池上线评审）")


def _unwired_note(desc: str) -> str:
    return "%s（当前仅落库，未参与额度/门闩推导）" % desc


def _disabled_reasons() -> Optional[list]:
    switches = CapitalPoolSwitches.from_config(load_config() or {})
    if not switches.capital_pool_enabled:
        return ["资金池开关未启用（capital_pool.enabled=false）"]
    if not switches.pairing_enabled:
        return ["拼盘开关未启用（capital_pool.pairing_enabled=false）"]
    return None


def _disabled() -> dict:
    return ok({"enabled": False, "status": STATUS_DISABLED,
               "reasons": _disabled_reasons() or []})


class PairingPlanRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    portfolio_strategy_id: int = Field(..., ge=1)
    lender_strategy_id: int = Field(..., ge=1)
    borrower_strategy_ids: list[int] | None = None
    # 0021 E4：L3 跨组合借款方（2–3 个）；给了 borrowers 时可省略 ids 列表。
    borrowers: list[dict] | None = None
    queue_policy: str = "queue"  # queue（默认）/ reject
    queue_ttl_days: int = 20
    principal: float = Field(..., gt=0)
    scope: str = "L2"
    loan_term_days: int = 365
    recall_notice_days: int = 2
    release_delay_days: int = 0
    max_share: float = 1.0
    pool_scope: Optional[str] = Field(
        None, description=_unwired_note("池子口径（候选域口径标识）"))
    ownership_policy: Optional[str] = Field(
        None, description=_unwired_note("资金归属策略"))
    no_cap_reserve_policy: Optional[str] = Field(
        None, description=_unwired_note("无单仓上限时的预留策略（p90/p95/max/manual）"))
    gate_hysteresis_days: Optional[int] = Field(
        None, description=_unwired_note("门闩滞回天数"))
    created_by: Optional[str] = None


@router.get("/eligibility/{portfolio_strategy_id}")
def pairing_eligibility(
    portfolio_strategy_id: int,
    record_id: Optional[int] = Query(None, ge=1, description="指定回测记录；缺省取最近已完成"),
    scope: str = Query("L2", description="L2=同组合拼盘（默认）/ L3=跨组合"),
    db: Session = Depends(get_db),
):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(evaluate_eligibility(
            db, portfolio_strategy_id, record_id=record_id, scope=scope))
    except LookupError as exc:
        return err(404, str(exc))


@router.post("/plans")
def create_pairing_plan(payload: PairingPlanRequest,
                        db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        data = pairing_service.create_plan(db, payload.model_dump())
    except LookupError as exc:
        return err(404, str(exc))
    except pairing_service.PairingError as exc:
        return err(422, str(exc))
    if isinstance(data, dict):
        data["unwired_policy_note"] = UNWIRED_POLICY_NOTE
    return ok(data)


@router.get("/plans")
def list_pairing_plans(scope: Optional[str] = Query(None),
                       status: Optional[str] = Query(None),
                       db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    return ok(pairing_service.list_plans(db, scope=scope, status=status))


@router.get("/plans/{plan_id}")
def get_pairing_plan(plan_id: int, db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        data = pairing_service.get_plan(db, plan_id)
    except LookupError as exc:
        return err(404, str(exc))
    if isinstance(data, dict):
        data["unwired_policy_note"] = UNWIRED_POLICY_NOTE
    return ok(data)


@router.post("/plans/{plan_id}/evaluate")
def evaluate_pairing_plan(plan_id: int, db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(pairing_service.evaluate_plan(db, plan_id))
    except LookupError as exc:
        return err(404, str(exc))


@router.post("/plans/{plan_id}/approve")
def approve_pairing_plan(plan_id: int, db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(pairing_service.approve_plan(db, plan_id))
    except LookupError as exc:
        return err(404, str(exc))
    except pairing_service.PairingError as exc:
        return err(409, str(exc))


@router.delete("/plans/{plan_id}")
def delete_pairing_plan(plan_id: int, db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(pairing_service.delete_plan(db, plan_id))
    except LookupError as exc:
        return err(404, str(exc))
    except pairing_service.PairingError as exc:
        return err(409, str(exc))


@router.get("/plans/{plan_id}/loan-model-plan")
def pairing_loan_model_plan(plan_id: int, db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(pairing_service.build_loan_model_plan(db, plan_id))
    except LookupError as exc:
        return err(404, str(exc))
    except pairing_service.PairingError as exc:
        return err(422, str(exc))


# ---------------------------------------------------------------------------
# G3 健康指标与自动暂停（0020 §5.5）
# ---------------------------------------------------------------------------
class HealthObservationRequest(BaseModel):
    as_of: Optional[date] = None
    pairing_id: Optional[int] = Field(None, ge=1)
    metrics: dict = Field(default_factory=dict,
                          description="当日观测：corr_20d/corr_60d/drawdown_excess_pp/"
                                      "adv_participation/grab_ratio_month/"
                                      "recall_per_year/shortfall_ratio/"
                                      "shortfall_quarter_count/borrower_fill_rate/"
                                      "lender_recovery_fill_rate/params_hash_match/"
                                      "reconcile_failed")


class HealthResumeRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)
    valid_until: Optional[str] = Field(
        None, description="恢复有效期（ISO 日期/时间，仅记录）")
    operator: Optional[str] = Field(None, max_length=50)


class HealthRetireRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)
    operator: Optional[str] = Field(None, max_length=50)


@router.get("/health")
def list_pairing_health(db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    return ok(capital_health.list_health(db))


@router.get("/plans/{plan_id}/health")
def get_pairing_health(plan_id: int, limit: int = Query(30, ge=1, le=365),
                       db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(capital_health.health_history(db, plan_id, limit=limit))
    except LookupError as exc:
        return err(404, str(exc))


@router.post("/plans/{plan_id}/health")
def record_pairing_health(plan_id: int, payload: HealthObservationRequest,
                          db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(capital_health.record_health(
            db, plan_id, payload.metrics, as_of=payload.as_of,
            pairing_id=payload.pairing_id))
    except LookupError as exc:
        return err(404, str(exc))
    except capital_health.HealthError as exc:
        return err(409, str(exc))


@router.post("/plans/{plan_id}/health/resume")
def resume_pairing_health(plan_id: int, payload: HealthResumeRequest,
                          db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(capital_health.resume_plan(
            db, plan_id, reason=payload.reason,
            valid_until=payload.valid_until, operator=payload.operator))
    except LookupError as exc:
        return err(404, str(exc))
    except capital_health.HealthError as exc:
        return err(409, str(exc))


@router.post("/plans/{plan_id}/health/retire")
def retire_pairing_health(plan_id: int, payload: HealthRetireRequest,
                          db: Session = Depends(get_db)):
    if _disabled_reasons():
        return _disabled()
    try:
        return ok(capital_health.retire_plan(
            db, plan_id, reason=payload.reason, operator=payload.operator))
    except LookupError as exc:
        return err(404, str(exc))
    except capital_health.HealthError as exc:
        return err(409, str(exc))
