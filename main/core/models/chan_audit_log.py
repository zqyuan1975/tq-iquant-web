"""缠论独立线审计台账（删除 / 隐藏 / 恢复留痕）。

缠论线此前没有任何事件表（``/sheet/{id}/events`` 只是 SSE 心跳），删除命令单
或回测记录后无法回答「谁在什么时候删了什么」。本表只追加不修改，且**无任何
指向平台主链的外键**，不污染 LiveDecisionEvent / backtest_records 统计。

写入约束：与业务删除放在**同一个事务**里提交（见 ``core.chan.chan_audit.record``），
保证「删掉了却没有审计」不会发生——审计写失败则整体回滚、删除不生效。
"""
from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from .base import Base


class ChanAuditLog(Base):
    __tablename__ = "chan_audit_log"

    id = Column(Integer, primary_key=True)
    #: backtest_delete / sheet_delete / sheet_hide / sheet_unhide
    action = Column(String(40), nullable=False, index=True)
    #: chan_backtest_run / chan_order_sheet
    target_type = Column(String(40), nullable=False)
    target_id = Column(Integer, nullable=False, index=True)
    #: 供删除后仍可辨认的标签（名称/区间/代码+信号+状态）
    target_label = Column(String(200), nullable=True)
    operator = Column(String(40), nullable=True)
    reason = Column(String(500), nullable=True)
    #: JSON：删除前的关键字段快照 / 产物路径 / 失败的路径
    detail = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False,
                        index=True)
