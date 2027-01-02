"""TQ 通道状态类异常 → 统一业务响应口径（路由层与全局异常处理器共用）。

背景（2027-01-02 实证）：通达信未启动时 POST /api/backtest/records/{id}/resume
溢出 TDXConnectionError → 全局 ``Exception`` 处理器 → HTTP 500「服务器内部错误」
+ ``Unhandled exception`` 日志。此前各入口各自处理：回测五入口只捕获
TDXLockTimeout / TdxTaskBlocked，真正的「连接不可用」无人承接。

异常族与语义（见 ``core.tq.gate``）：

- ``TdxTaskBlocked``：通道闸**按规则拒绝现在跑**，路由层 ``raise`` 交 ``main``
  专用处理器 → 409 + 下次可用时刻。**不在本模块处理。**
- ``TDXLockTimeout``：通道被其它任务占用 → 409。
- 其它 ``TDXConnectionError``：通达信未启动/未登录 → 503。

三者均返回 HTTP 200 + body-code（``core.api.response.err`` 口径），前端拦截器
见 ``code !== 0`` 即弹 message。路由层已显式捕获的入口优先于全局兜底。
"""
import logging

from core.api.response import err
from core.tq.gate import TDXConnectionError, TDXLockTimeout

logger = logging.getLogger(__name__)

TQ_CHANNEL_BUSY_MESSAGE = (
    "TQ 通道正被其它任务占用，回测取数超时。这不是数据缺失，请稍后重试；"
    "若正在运行实盘或分钟下载，请待其释放通道后再发起回测。"
)

TQ_OFFLINE_MESSAGE = (
    "通达信未连接：回测取数依赖本机通达信（TQ 中心）在线。"
    "请先启动通达信并登录 TQ 中心，再重新发起回测。"
)


def tq_channel_busy_error(exc: TDXLockTimeout):
    """通道占用 → 409 业务提示。"""
    logger.warning("任务因 TQ 通道占用被拒：%s", exc)
    return err(409, TQ_CHANNEL_BUSY_MESSAGE)


def tq_offline_error(exc: TDXConnectionError):
    """通达信未启动/未登录 → 503 业务提示（只承接非 TDXLockTimeout 的子类）。"""
    logger.warning("任务因通达信未连接被拒：%s", exc)
    return err(503, f"{TQ_OFFLINE_MESSAGE}（原始错误：{str(exc)[:200]}）")
