"""平台自检（只读门禁）。

用法::

    cd main
    .venv\\Scripts\\python.exe -m core.selfcheck --strict

    # 或在仓库根
    main\\.venv\\Scripts\\python.exe main\\scripts\\selfcheck.py --probe

只读保证：不写业务库、不写配置、不下单、不启停实盘会话、默认不发任何网络请求
（``--probe`` 才访问本地后端与桥）。唯一会写的是 ``logs/selfcheck/<时间戳>/``
下的报告文件。
"""
from __future__ import annotations

from .model import Finding, Report
from .paths import Paths
from .runner import Options, Outcome, execute, run_checks

__all__ = [
    "Finding",
    "Options",
    "Outcome",
    "Paths",
    "Report",
    "execute",
    "run_checks",
]
