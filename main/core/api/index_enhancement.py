"""指数增强（ETF 核心 + hybrid 卫星）配置与回测编排接口。

- 组合配置 CRUD：/api/index-enhancement/configs
- 编排执行与结果查询：/api/index-enhancement/runs

统一 envelope（ok/err）；编排复用已经过验证的 run_backtest 主链路，
不绕过 PIT、公式信号、退出模式与撮合风控。
"""
from datetime import date

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core.api.response import err, ok
from core.db import get_db
from core.services import index_enhancement as svc

router = APIRouter(prefix="/api/index-enhancement", tags=["index-enhancement"])


class ConfigBody(BaseModel):
    name: str
    portfolio_strategy_id: int
    etf_code: str = "512500.SH"
    benchmark_index: str = "000905.SH"
    total_return_index: str | None = "H00905.CSI"
    core_weight: float = 0.8
    rebalance_mode: str = "threshold"
    rebalance_threshold: float = 0.02
    satellite_exit_mode: str = "hybrid"
    satellite_time_stop_bars: int | None = 20
    etf_commission_rate: float = 0.00025
    etf_slippage: float = 0.0002
    enabled: bool = True


class RunBody(BaseModel):
    config_id: int
    start_date: date
    end_date: date


class PresetBody(BaseModel):
    portfolio_strategy_id: int | None = None


class BatchRunBody(BaseModel):
    config_ids: list[int]
    start_date: date
    end_date: date


@router.get("/presets")
def list_presets():
    """讨论定稿的四档核心:卫星预设参数（9:1 / 8:2 / 7.5:2.5 / 7:3）。"""
    return ok(svc.preset_configs())


@router.post("/presets/ensure")
def deploy_presets(body: PresetBody, db: Session = Depends(get_db)):
    """幂等部署四档预设配置；同名配置对齐 daily 再平衡与 hybrid 卫星口径。"""
    try:
        return ok(svc.ensure_preset_configs(db, body.portfolio_strategy_id))
    except ValueError as exc:
        return err(400, str(exc))


@router.get("/configs")
def list_configs(db: Session = Depends(get_db)):
    return ok(svc.list_configs(db))


@router.get("/configs/{config_id}")
def get_config(config_id: int, db: Session = Depends(get_db)):
    data = svc.get_config(db, config_id)
    return ok(data) if data else err(404, "指增配置不存在")


@router.post("/configs")
def create_config(body: ConfigBody, db: Session = Depends(get_db)):
    data, error = svc.create_config(db, body.model_dump())
    return err(*error) if error else ok(data)


@router.put("/configs/{config_id}")
def update_config(config_id: int, body: ConfigBody, db: Session = Depends(get_db)):
    data, error = svc.update_config(db, config_id, body.model_dump())
    return err(*error) if error else ok(data)


@router.delete("/configs/{config_id}")
def delete_config(config_id: int, db: Session = Depends(get_db)):
    done, message = svc.delete_config(db, config_id)
    return ok({"deleted": True}) if done else err(400, message or "指增配置不存在")


@router.get("/runs")
def list_runs(config_id: int | None = Query(None), db: Session = Depends(get_db)):
    return ok(svc.list_runs(db, config_id=config_id))


@router.post("/runs/batch")
def run_index_enhancement_batch(body: BatchRunBody, db: Session = Depends(get_db)):
    if not body.config_ids or len(body.config_ids) > 10:
        return err(400, "config_ids 须为 1~10 个配置 ID")
    if body.start_date >= body.end_date:
        return err(400, "开始日期须早于结束日期")
    return ok({"runs": svc.run_batch(db, body.config_ids, body.start_date, body.end_date)})


@router.get("/runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_db)):
    data = svc.get_run(db, run_id)
    return ok(data) if data else err(404, "指增运行不存在")


@router.post("/runs")
def run_index_enhancement(body: RunBody, db: Session = Depends(get_db)):
    result = svc.run_index_enhancement(db, body.config_id, body.start_date, body.end_date)
    if result.get("status") == "failed":
        return err(400, result.get("error") or "指增编排失败", result)
    return ok(result)
