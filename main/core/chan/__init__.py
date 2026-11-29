"""缠论 v1.2 投研/实盘线（vendored 单一事实源适配层）。

纪律数值唯一出口是 vendor/chan_v12/strategy/discipline_config.py::FROZEN_V12，
平台侧禁止出现任何仓位/止损/止盈/风控数字字面量。
"""
from .adapter import D, VendorUnavailable, chan_module, require_discipline, vendor_path

__all__ = ["D", "VendorUnavailable", "chan_module", "require_discipline", "vendor_path"]
