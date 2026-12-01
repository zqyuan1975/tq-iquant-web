"""统一股票代码归一化（全链唯一入口）。

为什么要有：TQ/风控链路会返回 ``000156.SZ``、``600000.SH``、``830799.BJ`` 这类带
市场后缀的代码，而平台缓存文件名是 ``A_000156_day.json``。任何一处自己
``str(code).zfill(6)`` 都会留着后缀 → 查不到缓存 → 被静默算作「未过闸/无数据」，
实盘出池漏票。

规则（唯一口径）：
1. 取字符串里第一段连续 6 位数字（``000156.SZ`` / ``SZ000001`` / ``sz.600000`` 均可）；
2. 没有 6 位数字时退化为「去掉所有非数字后左补 0 到 6 位」（``1`` → ``000001``）；
3. 大小写、``.SH/.SS/.SZ/.BJ/.BSE/.XSHG/.XSHE`` 后缀一律忽略；
4. 空值返回空串（不伪造 ``000000``）。

禁止在业务代码里再写裸 ``zfill(6)``（时间戳/秒数除外）——由
``tests/unit/test_chan_scope_guard.py`` 做 AST 扫描钉住。
"""
from __future__ import annotations

import re
from typing import Any

_SIX = re.compile(r"(\d{6})")


def norm_code(raw: Any) -> str:
    """把任意形式的股票代码统一成 6 位纯数字。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _SIX.search(s)
    if m:
        return m.group(1)
    digits = re.sub(r"\D", "", s)
    return digits.zfill(6) if digits else ""
