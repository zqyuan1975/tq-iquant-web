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
import os
import sys
from types import ModuleType
from typing import Any

_VENDOR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "vendor", "chan_v12")
)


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
    _ensure_path()
    from strategy.discipline_config import D as _D  # type: ignore
    return _D


D = _load_discipline()

__all__ = ["D", "chan_module", "chan_file_module", "vendor_path"]
