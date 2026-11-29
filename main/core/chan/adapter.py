"""vendored 缠论 v1.2 适配层。

把 ~/.workbuddy/skills/chan-woolfolk-quant/scripts/ 的整目录副本
（main/vendor/chan_v12/）以与技能 main.py 一致的方式注入 sys.path，
再按需导入。这样纪律数值、买点、威科夫、回测算法都只有一份实现。

注意：vendored 使用顶层的 ``core`` / ``data`` / ``strategy`` 包名，
与平台 ``core`` 包同名。必须在导入平台 core 子模块之后、且只在本模块内部
临时前置 sys.path 完成 vendored 导入；不要在别名上做假包装。
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
from types import ModuleType
from typing import Any

logger = logging.getLogger(__name__)

_VENDOR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "vendor", "chan_v12")
)


class VendorUnavailable(RuntimeError):
    """vendored 缠论目录缺失/不可导入。

    缠论是可选栏目：依赖缺失时平台必须照常启动，只在真正调用缠论功能时
    抛这个明确错误（而不是让 None 引发 AttributeError，或让整个后端起不来）。
    """


def vendor_path() -> str:
    """vendored 根目录（绝对路径）。"""
    return _VENDOR


def _ensure_path() -> None:
    if _VENDOR not in sys.path:
        sys.path.insert(0, _VENDOR)


def chan_module(name: str) -> ModuleType:
    """导入 vendored 顶层模块（如 ``strategy.buy_points``、``core.chan``）。

    调用点必须显式用本函数，避免与平台同名包混淆。
    """
    _ensure_path()
    import importlib
    return importlib.import_module(name)


def chan_file_module(rel_path: str, alias: str) -> ModuleType:
    """按文件路径加载 vendored 中的独立模块，绕开平台同名包冲突。

    用于 ``core/indicators.py`` 这类只依赖 pandas/numpy、不依赖其他 vendored
    包的模块：主进程已加载平台 ``core``，``import core.indicators`` 会解析到
    平台包而报 ModuleNotFoundError。回测引擎走子进程隔离，此处无需子进程。
    """
    path = os.path.join(_VENDOR, *rel_path.split("/"))
    spec = importlib.util.spec_from_file_location(alias, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 vendored 模块: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_discipline() -> Any:
    """加载 vendored 纪律配置；失败只降级告警，返回 None。

    2026-11-29 1.0.8 实机事故：封装版漏打 vendor/ 时，模块级硬 import 让
    ``import core.api.chan`` 直接 ModuleNotFoundError，整个后端起不来。
    缠论是可选用独立线，缺依赖不得阻断平台主功能，故此处降级。
    """
    try:
        _ensure_path()
        from strategy.discipline_config import D as _D  # type: ignore
        return _D
    except Exception as exc:  # noqa: BLE001 — 可选栏目不得阻断平台启动
        logger.warning(
            "缠论 vendored 依赖不可用（%s）：%s。缠论相关功能将不可用，平台其余功能正常；"
            "封装版请确认 vendor/chan_v12 随包发布。", _VENDOR, exc)
        return None


D = _load_discipline()


def require_discipline() -> Any:
    """缠论功能入口取纪律配置：缺失时抛明确错误，避免 None 引发二次异常。"""
    if D is None:
        raise VendorUnavailable(
            "缠论 vendored 依赖不可用：缺少 %s（封装版请确认 vendor/ 已随包）" % _VENDOR)
    return D


__all__ = ["D", "VendorUnavailable", "require_discipline",
           "chan_module", "chan_file_module", "vendor_path"]
