"""参与率回测启动前的本地分钟数据覆盖预检。

2026-01-02 核查实证：本地通达信 ``vipdoc`` 分钟文件（参与率模型的唯一输入，
平台只读不写、无自动更新入口）尾部停在 2026-12-30，而回测区间常跑到 12-31——
缺日时段参与率引擎只能退化（``fallback_open`` 开盘价单笔 / ``reject`` 顺延），
且这一事实要到**回测跑完后**才在告警里可见。本预检在启动时就把「本地分钟数据
尾部日期」与回测截止日比对，缺失即告警（与单笔金额上限预检同一管道：只写日志、
不改参数与结果），让用户先补数据或调整区间，不白跑。
"""
import struct
from datetime import date

import pytest

from core.services.backtest_service import (
    build_participation_minute_precheck,
    minute_file_tail_date,
)


def _lc(path, yyyymmdd: int) -> None:
    """写一条 32 字节的通达信分钟记录（首 2 字节 = 日期压缩编码）。

    编码：``raw = (年-2004)*2048 + 月*100 + 日``（解码 raw//2048+2004 等）。
    """
    raw = (yyyymmdd // 10000 - 2004) * 2048 + (yyyymmdd // 100 % 100) * 100 \
        + yyyymmdd % 100
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as fh:
        fh.write(struct.pack("<H", raw) + b"\x00" * 30)


def _tree(tmp_path, last_day: int) -> str:
    """造一个最小 vipdoc：sh/sz 各一只票的 .lc5，尾部日期 = last_day。"""
    for mkt, code in (("sh", "600000"), ("sz", "000001")):
        _lc(tmp_path / mkt / "fzline" / f"{code}.lc5", last_day)
    return str(tmp_path)


def test_tail_date_reads_last_record(tmp_path):
    root = _tree(tmp_path, 20261230)
    assert minute_file_tail_date(root, "5m") == date(2026, 12, 30)


def test_tail_date_none_when_missing(tmp_path):
    assert minute_file_tail_date(str(tmp_path / "empty"), "5m") is None
    assert minute_file_tail_date(None, "5m") is None


def test_precheck_warns_when_backtest_exceeds_minute_tail(tmp_path):
    root = _tree(tmp_path, 20261230)
    msg = build_participation_minute_precheck(
        True, "2026-12-31", "5m", minute_root=root)
    assert msg and "2026-12-30" in msg and "2026-12-31" in msg
    assert "缺分钟切片处置" in msg  # 提示两种处置语义
    assert "通达信" in msg  # 指明补数据途径


def test_precheck_silent_when_covered(tmp_path):
    root = _tree(tmp_path, 20261231)
    assert build_participation_minute_precheck(
        True, "2026-12-31", "5m", minute_root=root) is None


def test_precheck_silent_when_disabled(tmp_path):
    root = _tree(tmp_path, 20261230)
    assert build_participation_minute_precheck(
        False, "2026-12-31", "5m", minute_root=root) is None


def test_precheck_warns_when_no_minute_files(tmp_path):
    msg = build_participation_minute_precheck(
        True, "2026-12-31", "5m", minute_root=str(tmp_path / "novipdoc"))
    assert msg and "找到" in msg and "minute_root" in msg
