"""30 分钟回退判据（2026-12-04）：按「已收线根数」比对，不再只看最后一行日期。

回归背景：原判据 `merged30[-1]["date"] != today` 在盘中 10:00 写入首根后永久为假，
10:30–14:30 的根再也不会补 → 当日 30m 永远停在 1 根 → 14:30 确认恒为「无确认」。
"""
from datetime import datetime

import pytest

from core.chan.chan_data_service import (
    M30_SECONDS, _closed_m30_expected, _need_min30_fallback, pull_minutes,
)

DAY = "2026-12-04"
ALL8 = ["100000", "103000", "110000", "113000",
        "133000", "140000", "143000", "150000"]


def _rows(seconds, date=DAY):
    return [{"date": date, "second": s} for s in seconds]


@pytest.mark.parametrize("hhmm,expected", [
    ("09:20", 0),    # 开盘前：一根都还没收线
    ("09:59", 0),
    ("10:00", 1),    # 10:00 那根到点即收线
    ("10:29", 1),
    ("10:30", 2),
    ("13:29", 4),
    ("14:30", 7),    # 建单边界：此时应有 7 根（15:00 那根还没出）
    ("15:00", 8),
    ("23:00", 8),
])
def test_expected_closed_bars(hhmm, expected):
    h, m = (int(x) for x in hhmm.split(":"))
    assert _closed_m30_expected(datetime(2026, 12, 4, h, m)) == expected


def test_fallback_needed_when_only_first_bar_written():
    """盘中 14:35 只有 10:00 一根 —— 旧实现会跳过回退，新实现必须回退。"""
    assert _need_min30_fallback(_rows(["100000"]), DAY,
                                datetime(2026, 12, 4, 14, 35)) is True


def test_fallback_not_needed_when_all_closed_bars_present():
    assert _need_min30_fallback(_rows(ALL8), DAY,
                                datetime(2026, 12, 4, 15, 5)) is False


def test_fallback_needed_when_only_yesterday_rows():
    """当日一根都没有（缓存停在昨天末行）→ 必须回退。"""
    rows = _rows(["150000"], date="2026-12-03")
    assert _need_min30_fallback(rows, DAY, datetime(2026, 12, 4, 10, 5)) is True


def test_fallback_skipped_before_open():
    """开盘前期望 0 根：不触发分钟库回退（避免无意义的读库空转）。"""
    assert _need_min30_fallback([], DAY, datetime(2026, 12, 4, 9, 20)) is False


def test_expected_closed_bars_zero_on_weekend():
    """周末 20:00 不该算出 8 根「已收线」（2026-12-10 修订）。

    旧实现只看时分：周六 20:00 → expected=8 → 每只票都去分钟库回退一次，
    整批空转取数（节假日同样靠调用方的交易日门控兜住）。
    """
    assert _closed_m30_expected(datetime(2026, 12, 5, 20, 0)) == 0   # 周六
    assert _closed_m30_expected(datetime(2026, 12, 6, 15, 30)) == 0  # 周日
    assert _need_min30_fallback([], "2026-12-05",
                                datetime(2026, 12, 5, 20, 0)) is False


def test_fallback_ignores_offgrid_rows():
    """非 30 分钟刻度的伪行不计入已覆盖根数（否则缺根会被掩盖）。"""
    rows = _rows(["100000", "100500"])
    assert _need_min30_fallback(rows, DAY, datetime(2026, 12, 4, 10, 35)) is True


def test_pull_minutes_rejects_empty_codes():
    out = pull_minutes([], DAY)
    assert out["ok"] is False and out["reason"] == "no_codes"
    assert out["requested"] == 0


def test_m30_seconds_shape():
    """刻度集合必须是 8 个 30 分钟标签（改口径时这条先炸）。"""
    assert len(M30_SECONDS) == 8 and M30_SECONDS == set(ALL8)
