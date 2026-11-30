"""缠论子进程的解释器命令：源码态与封装态（Nuitka standalone）通用。

封装态的 ``sys.executable`` 指向构建机的 python.exe（安装目录里并没有这个文件），
真正能执行的是 ``sys.argv[0]``，也就是本程序 exe。历史实现直接拼
``sys.executable``，在封装版会变成「再启动一个平台主实例」——子进程参数被桌面壳
忽略，于是主窗口里又套出一个新的平台窗口（用户实测：点缠论复盘后套娃）。

所以缠论所有子进程统一走 :func:`python_command`：

- 源码态：``[python.exe, ...args]``；
- 封装态：``[<本程序.exe>, "--py-subproc", ...args]``，由 desktop.py 分派成
  ``python ...args`` 的等价执行（``script.py`` / ``-m module`` / ``-c code``）。
"""
from __future__ import annotations

import sys
from typing import Sequence

from core.config import is_frozen_app

SUBPROC_FLAG = "--py-subproc"


def python_command(args: Sequence[str]) -> list:
    """构造「用本平台 Python 执行 args」的子进程命令行。"""
    argv = [str(a) for a in args]
    if is_frozen_app():
        return [sys.argv[0], SUBPROC_FLAG, *argv]
    return [sys.executable, *argv]
