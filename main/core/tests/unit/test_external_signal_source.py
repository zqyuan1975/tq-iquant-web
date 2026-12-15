"""外部信号注入源单测 — 通达信条件预警文本文件解析（0011 外部信号注入链路）。

文件形态（真机样本，当前版本）：GBK 编码、CRLF、追加写入、制表符分隔，每行
一条预警（无行号列，行尾常带多余 TAB）：
  代码(6位)\t名称\tYYYY-MM-DD HH:MM\t价格\t涨跌幅%\t现量\t公式名\t
早期版本带行号（首列行号、次列代码）仍兼容。ExternalSignalFileSource 时间窗口
增量读取（时间戳游标 + 已消费行数 + lookback 窗口）→ 公式名匹配过滤 →
标准化信号 dict。

时间窗口模型（批次1 外部信号改造）：通达信条件预警启动时会补齐全部历史信号
写入文件——按行号游标处理会消费所有旧信号（旧信号股价已拉升/条件已消失）。
改为：时间戳游标（初始=启动时当前时间，只处理时间 > 游标的行）+ lookback
窗口（只返回 signal_time >= now - lookback_seconds 的信号）。
"""
import logging
from datetime import datetime
from decimal import Decimal

from core.engine.live.external_signal_source import (
    ExternalSignalFileSource, normalize_external_symbol)

NAMES = {"分时突击"}


def test_normalize_external_symbol_bse_92_prefix():
    """920xxx 属北交所新股段 → .BJ（原实现按 9 开头误归一成 .SH）。"""
    assert normalize_external_symbol("920718") == "920718.BJ"
    assert normalize_external_symbol("600000") == "600000.SH"
    assert normalize_external_symbol("000001") == "000001.SZ"
    assert normalize_external_symbol("430047") == "430047.BJ"
    assert normalize_external_symbol("920718.BJ") == "920718.BJ"

# 固定测试时钟基准：早于用例全部信号时间（游标与 lookback 窗口均放行），
# 供解析/去重/公式匹配等基础用例使用。
TEST_NOW = datetime(2026, 10, 30, 9, 49)


class _Clock:
    """可推进的固定时钟：read_new_signals 的窗口/游标判定可测。"""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def _line(no, code, name, ts, price, pct, vol, formula):
    return "%d\t%s\t%s\t%s\t %s\t %s\t %s\t%s" % (
        no, code, name, ts, price, pct, vol, formula)


def _write_bytes(path, data: bytes, append=False):
    if append:
        with open(path, "ab") as f:
            f.write(data)
    else:
        path.write_bytes(data)


def _write_lines(tmp_path, lines, append=False):
    data = "".join(l + "\n" for l in lines).encode("gbk")
    p = tmp_path / "alert.txt"
    _write_bytes(p, data, append=append)
    return p


def _source(path, names=NAMES, clock=None, lookback_seconds=300):
    return ExternalSignalFileSource(
        str(path), names, lookback_seconds=lookback_seconds,
        clock=clock or _Clock(TEST_NOW))


# ---------------- 基本解析 ----------------

def test_parse_normal_lines(tmp_path):
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
        _line(2, "605377", "科兴科技", "2026-10-30 09:51", "7.74", "0.91%", "12", "分时突击"),
    ])
    sigs = _source(p).read_new_signals()
    assert len(sigs) == 2
    s0, s1 = sigs
    assert s0["code"] == "920718"
    assert s0["name"] == "六合高科"
    assert s0["time"] == datetime(2026, 10, 30, 9, 50)
    assert s0["price"] == Decimal("9.83")
    assert s0["formula_name"] == "分时突击"
    assert s1["code"] == "605377"
    assert s1["time"] == datetime(2026, 10, 30, 9, 51)
    assert s1["price"] == Decimal("7.74")


def test_parse_real_sample_plain_layout(tmp_path):
    """真机样本（BDXH.txt）：无行号列、7 列 + 行尾 TAB、GBK、CRLF → 正确解析。"""
    p = tmp_path / "BDXH.txt"
    p.write_bytes((
        "300456\t赛微电子\t2026-09-08 23:08\t37.61\t-2.77%\t 5387\t波段加仓\t\r\n"
        "300623\t捷捷微电\t2026-09-08 23:08\t28.95\t-1.23%\t 1381\t波段清仓\t\r\n"
    ).encode("gbk"))
    src = ExternalSignalFileSource(
        str(p), {"波段加仓", "波段清仓"}, lookback_seconds=300,
        clock=_Clock(datetime(2026, 9, 8, 23, 7)))
    sigs = src.read_new_signals()
    assert [(s["code"], s["name"], s["formula_name"]) for s in sigs] == [
        ("300456", "赛微电子", "波段加仓"),
        ("300623", "捷捷微电", "波段清仓"),
    ]
    assert sigs[0]["time"] == datetime(2026, 9, 8, 23, 8)
    assert sigs[0]["price"] == Decimal("37.61")
    assert sigs[1]["price"] == Decimal("28.95")


def test_plain_layout_appended_line_consumed(tmp_path):
    """真实格式追加写：新增行（CRLF + 行尾 TAB）能被增量消费且不重放。"""
    clock = _Clock(datetime(2026, 9, 8, 9, 29))
    p = tmp_path / "BDXH.txt"
    p.write_bytes(b"")
    src = ExternalSignalFileSource(
        str(p), {"波段加仓"}, lookback_seconds=300, clock=clock)
    assert src.read_new_signals() == []
    _write_bytes(p, (
        "300456\t赛微电子\t2026-09-08 09:30\t37.61\t-2.77%\t 5387\t波段加仓\t\r\n"
    ).encode("gbk"), append=True)
    clock.now = datetime(2026, 9, 8, 9, 30, 10)
    assert [s["code"] for s in src.read_new_signals()] == ["300456"]
    assert src.read_new_signals() == []


def test_legacy_row_number_layout_still_supported(tmp_path):
    """早期带行号（8 列）格式继续兼容：首列行号、次列代码。"""
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
    ])
    sigs = _source(p).read_new_signals()
    assert [(s["code"], s["name"]) for s in sigs] == [("920718", "六合高科")]


def test_header_line_skipped_without_warning(tmp_path, caplog):
    """表头行静默跳过（不算坏行、不刷 WARNING），后续数据行正常消费。"""
    p = tmp_path / "BDXH.txt"
    p.write_bytes((
        "代码\t名称\t时间\t价格\t涨幅\t现量\t公式名\t\r\n"
        "300456\t赛微电子\t2026-09-08 09:30\t37.61\t-2.77%\t 5387\t波段加仓\t\r\n"
    ).encode("gbk"))
    src = ExternalSignalFileSource(
        str(p), {"波段加仓"}, lookback_seconds=300,
        clock=_Clock(datetime(2026, 9, 8, 9, 29)))
    with caplog.at_level(logging.WARNING):
        sigs = src.read_new_signals()
    assert [s["code"] for s in sigs] == ["300456"]
    assert "跳过" not in caplog.text


def test_unchanged_file_skips_parse(tmp_path):
    """size+mtime 未变 → 跳过读盘/解析（独立 5s 轮询下多数轮次无新行）。"""
    p = _write_lines(tmp_path, [
        _line(1, "600000", "浦发银行", "2026-10-30 09:50", "9.83", "0.1%", "1", "分时突击"),
    ])
    src = _source(p)
    assert len(src.read_new_signals()) == 1

    def _boom(_line):
        raise AssertionError("文件无变化时不应重新解析")

    src._parse_line = _boom
    assert src.read_new_signals() == []


def test_truncated_file_keeps_cursor_and_warns(tmp_path, caplog):
    """文件被截断/重建：保留游标（宁漏不重），并留 WARNING 痕迹。"""
    clock = _Clock(datetime(2026, 10, 30, 9, 49))
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "0.1%", "1", "分时突击"),
    ])
    src = _source(p, clock=clock)
    assert len(src.read_new_signals()) == 1
    with caplog.at_level(logging.WARNING):
        # 重建为更短的新文件（游标时刻的行数从 1 变 1，不做重放）
        _write_lines(tmp_path, [
            _line(1, "605377", "科兴", "2026-10-30 09:50", "7.74", "0.1%", "1", "分时突击"),
        ])
        sigs = src.read_new_signals()
    assert sigs == []  # 宁漏不重：游标时间戳上已消费 1 行，新文件同时间首行不重放
    assert "截断/重建" in caplog.text


def test_missing_file_returns_empty(tmp_path):
    p = tmp_path / "alert.txt"
    src = _source(p)
    assert src.read_new_signals() == []
    # 文件随后出现（通达信客户端启动后才开始写）→ 正常读到
    _write_lines(tmp_path, [
        _line(1, "600000", "浦发银行", "2026-10-30 09:50", "9.83", "0.1%", "1", "分时突击"),
    ])
    sigs = src.read_new_signals()
    assert len(sigs) == 1
    assert sigs[0]["code"] == "600000"


def test_empty_file_and_blank_lines(tmp_path):
    p = _write_lines(tmp_path, ["", _line(1, "600000", "浦发银行", "2026-10-30 09:50", "9.83", "0.1%", "1", "分时突击"), ""])
    sigs = _source(p).read_new_signals()
    assert len(sigs) == 1
    assert sigs[0]["code"] == "600000"


def test_cursor_incremental_read(tmp_path):
    """时间戳游标：消费后旧行不重放（时间 <= 游标），新行（时间 > 游标）正常读出。"""
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
    ])
    src = _source(p)
    assert len(src.read_new_signals()) == 1
    # 追加写入（通达信动态输出）→ 只读到新增行
    _write_lines(tmp_path, [
        _line(2, "605377", "科兴科技", "2026-10-30 09:51", "7.74", "0.91%", "12", "分时突击"),
    ], append=True)
    sigs = src.read_new_signals()
    assert len(sigs) == 1
    assert sigs[0]["code"] == "605377"
    # 无新增 → 空列表（游标不回退）
    assert src.read_new_signals() == []


def test_incomplete_trailing_line_not_consumed(tmp_path):
    """通达信正在写半行（无换行符结尾）→ 不消费，待写完整后下一轮读出。"""
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
    ])
    src = _source(p)
    assert len(src.read_new_signals()) == 1
    # 半行（未写完，无换行）
    _write_bytes(p, "3\t600000".encode("gbk"), append=True)
    assert src.read_new_signals() == []
    # 补全换行
    _write_bytes(p, "\t浦发银行\t2026-10-30 09:52\t 9.84\t 0.10%\t 1\t分时突击\n".encode("gbk"),
                 append=True)
    sigs = src.read_new_signals()
    assert len(sigs) == 1
    assert sigs[0]["code"] == "600000"


# ---------------- 时间窗口 / 时间戳游标（批次1 外部信号改造）----------------

def test_startup_backfill_not_consumed(tmp_path):
    """通达信启动补齐全部历史信号 → 时间戳游标（初始=启动时当前时间）全挡。

    即使部分补齐行落在 lookback 窗口内（09:58 距启动 10:00:30 不足 300s），
    启动前的存量行也不消费——旧信号股价已拉升/条件已消失，不应交易。
    """
    clock = _Clock(datetime(2026, 10, 30, 10, 0, 30))
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
        _line(2, "605377", "科兴科技", "2026-10-30 09:58", "7.74", "0.91%", "12", "分时突击"),
    ])
    src = ExternalSignalFileSource(str(p), NAMES, lookback_seconds=300, clock=clock)
    assert src.read_new_signals() == []


def test_new_signal_after_startup_consumed_and_cursor_advances(tmp_path):
    """启动后新触发的信号（时间 > 游标）→ 消费；游标推进 = 文件中最晚信号时间。"""
    clock = _Clock(datetime(2026, 10, 30, 10, 0, 30))
    p = _write_lines(tmp_path, [])
    src = ExternalSignalFileSource(str(p), NAMES, lookback_seconds=300, clock=clock)
    assert src.read_new_signals() == []
    _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 10:02", "9.83", "-1.90%", "1", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 2, 40)
    sigs = src.read_new_signals()
    assert [s["code"] for s in sigs] == ["920718"]
    # 游标 = 已消费文件中最晚信号时间
    assert src._last_read_time == datetime(2026, 10, 30, 10, 2)
    # 同文件重读：时间 <= 游标 → 不重放
    assert src.read_new_signals() == []


def test_stale_row_beyond_lookback_window_filtered(tmp_path):
    """晚到的陈旧行（时间 > 游标但超出 lookback 窗口）→ 被窗口过滤，不交易。"""
    clock = _Clock(datetime(2026, 10, 30, 10, 0, 30))
    p = _write_lines(tmp_path, [])
    src = ExternalSignalFileSource(str(p), NAMES, lookback_seconds=300, clock=clock)
    # 启动后首个信号：正常消费，游标推进到 10:01
    _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 10:01", "9.83", "0.1%", "1", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 1, 30)
    assert [s["code"] for s in src.read_new_signals()] == ["920718"]
    # 迟写的 10:02 行（> 游标 10:01，但距 now 10:30 超出 300s 窗口）→ 过滤
    _write_lines(tmp_path, [
        _line(2, "605377", "科兴科技", "2026-10-30 10:02", "7.74", "0.91%", "12", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 30, 0)
    assert src.read_new_signals() == []
    # 窗口内的新信号（10:28 >= now 10:30 - 300s）仍通过
    _write_lines(tmp_path, [
        _line(3, "600000", "浦发银行", "2026-10-30 10:28", "9.80", "0.1%", "1", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 30, 10)
    assert [s["code"] for s in src.read_new_signals()] == ["600000"]


def test_window_boundary_inclusive(tmp_path):
    """窗口边界：signal_time == now - lookback_seconds（含边界）→ 通过。"""
    clock = _Clock(datetime(2026, 10, 30, 9, 50, 0))
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 10:00", "9.83", "0.1%", "1", "分时突击"),
    ])
    src = ExternalSignalFileSource(str(p), NAMES, lookback_seconds=300, clock=clock)
    assert [s["code"] for s in src.read_new_signals()] == ["920718"]
    # 边界信号：10:05 恰好 = now 10:10 - 300s → 含边界通过
    _write_lines(tmp_path, [
        _line(2, "605377", "科兴科技", "2026-10-30 10:05", "7.74", "0.91%", "12", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 10, 0)
    assert [s["code"] for s in src.read_new_signals()] == ["605377"]


# ---------------- 异常行 / 编码 ----------------

def test_malformed_rows_skipped_with_warning(tmp_path, caplog):
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
        "bad-line-no-tabs",
        _line(2, "605377", "科兴科技", "2026-10-30 09:51", "7.74", "0.91%", "12", "分时突击"),
        _line(3, "ABC123", "非法代码", "2026-10-30 09:52", "9.9", "0.1%", "1", "分时突击"),
        _line(4, "600000", "浦发银行", "不是时间", "9.9", "0.1%", "1", "分时突击"),
        _line(5, "600000", "浦发银行", "2026-10-30 09:53", "abc", "0.1%", "1", "分时突击"),
    ])
    src = _source(p)
    with caplog.at_level(logging.WARNING):
        sigs = src.read_new_signals()
    assert [s["code"] for s in sigs] == ["920718", "605377"]
    assert caplog.text  # 异常行有告警留痕
    # 异常行同样推进游标（不会重复出现）
    assert src.read_new_signals() == []


# ---------------- 公式名匹配过滤 ----------------

def test_formula_name_filter(tmp_path):
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "别的公式"),
        _line(2, "605377", "科兴科技", "2026-10-30 09:51", "7.74", "0.91%", "12", "分时突击"),
    ])
    sigs = _source(p, {"分时突击"}).read_new_signals()
    assert [s["code"] for s in sigs] == ["605377"]
    # 不匹配的行不占去重名额：同代码换匹配公式后可再触发
    src = _source(p, {"别的公式"})
    sigs2 = src.read_new_signals()
    assert [s["code"] for s in sigs2] == ["920718"]


# ---------------- 信号去重 / 每日重置 ----------------

def test_same_code_multiple_lines_returned_for_engine_direction_dedup(tmp_path):
    """同代码同日多行都由源返回：方向去重在引擎按「代码+方向」做。

    旧实现在源层按代码去重，会让「先买后卖」的两行只留买入行、卖出行被吞。
    源层只保证时间窗增量读取，买卖方向由策略公式配置决定，故两行都要返回。
    """
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
        _line(2, "920718", "六合高科", "2026-10-30 09:55", "9.90", "-1.20%", "2", "分时突击"),
    ])
    sigs = _source(p).read_new_signals()
    assert [s["code"] for s in sigs] == ["920718", "920718"]
    assert [s["time"] for s in sigs] == [
        datetime(2026, 10, 30, 9, 50), datetime(2026, 10, 30, 9, 55)]


def test_same_minute_late_row_not_dropped(tmp_path):
    """同一分钟内晚到的第二/第 N 行：不被 <= 游标判定静默丢弃，且只消费一次。

    旧实现游标 = 最晚信号时间，判定 `<=` 游标直接 continue——10:02 第一行消费后，
    同分钟再触发的第二行在下轮被丢弃（实盘漏信号）。
    """
    clock = _Clock(datetime(2026, 10, 30, 10, 0, 30))
    p = _write_lines(tmp_path, [])
    src = ExternalSignalFileSource(str(p), NAMES, lookback_seconds=300, clock=clock)
    assert src.read_new_signals() == []
    _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 10:02", "9.83", "0.1%", "1", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 2, 10)
    assert [s["code"] for s in src.read_new_signals()] == ["920718"]
    # 同一分钟（10:02）晚到第二行 → 必须消费
    _write_lines(tmp_path, [
        _line(2, "605377", "科兴科技", "2026-10-30 10:02", "7.74", "0.91%", "12", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 2, 20)
    assert [s["code"] for s in src.read_new_signals()] == ["605377"]
    # 全量重读不重放已消费行
    clock.now = datetime(2026, 10, 30, 10, 2, 30)
    assert src.read_new_signals() == []
    # 同分钟第三行仍能消费
    _write_lines(tmp_path, [
        _line(3, "600000", "浦发银行", "2026-10-30 10:02", "9.80", "0.1%", "2", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 2, 40)
    assert [s["code"] for s in src.read_new_signals()] == ["600000"]
    assert src.read_new_signals() == []
    # 游标行数 = 该时间戳在文件中的总行数
    assert src._last_read_time == datetime(2026, 10, 30, 10, 2)
    assert src._cursor_count == 3


def test_same_minute_row_consumption_logged(tmp_path, caplog):
    """同一分钟晚到行被消费时 INFO 留痕（可看出「这一行被消费了」而非静默跳过）。"""
    clock = _Clock(datetime(2026, 10, 30, 10, 0, 0))
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 10:01", "9.83", "0.1%", "1", "分时突击"),
    ])
    src = ExternalSignalFileSource(str(p), NAMES, lookback_seconds=300, clock=clock)
    clock.now = datetime(2026, 10, 30, 10, 1, 30)
    assert len(src.read_new_signals()) == 1
    _write_lines(tmp_path, [
        _line(2, "605377", "科兴科技", "2026-10-30 10:01", "7.74", "0.1%", "1", "分时突击"),
    ], append=True)
    with caplog.at_level(logging.INFO):
        assert [s["code"] for s in src.read_new_signals()] == ["605377"]
    assert "same-minute row consumed" in caplog.text


def test_same_minute_row_still_subject_to_lookback(tmp_path):
    """同一分钟的行同样受 lookback 新鲜度约束；被挡掉的也计入已消费，不重放。"""
    clock = _Clock(datetime(2026, 10, 30, 10, 0, 0))
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 10:01", "9.83", "0.1%", "1", "分时突击"),
    ])
    src = ExternalSignalFileSource(str(p), NAMES, lookback_seconds=300, clock=clock)
    clock.now = datetime(2026, 10, 30, 10, 1, 30)
    assert len(src.read_new_signals()) == 1
    # 同分钟第二行延迟到 10:10 才被读到（超出 300s 窗口）→ 不交易
    _write_lines(tmp_path, [
        _line(2, "605377", "科兴科技", "2026-10-30 10:01", "7.74", "0.1%", "1", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 10, 0)
    assert src.read_new_signals() == []
    # 之后也不会把它当新行重放
    clock.now = datetime(2026, 10, 30, 10, 10, 5)
    assert src.read_new_signals() == []


def test_reset_daily_resets_cursor(tmp_path):
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
    ])
    src = _source(p)
    assert len(src.read_new_signals()) == 1
    src.reset_daily()
    # 时间戳游标归位当日 00:00（当日盘前写入的行不再被重置时刻跳过）
    assert src._last_read_time == datetime(2026, 10, 30, 0, 0)
    assert src._cursor_count == 0
    # 重置后重读（文件按日轮转场景）：当日行仍在 lookback 内 → 消费
    assert len(src.read_new_signals()) == 1


def test_empty_formula_names_matches_nothing(tmp_path):
    p = _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 09:50", "9.83", "-1.90%", "1", "分时突击"),
    ])
    assert _source(p, set()).read_new_signals() == []


# ---------------- 2026-12-15 健壮性缺陷修复 ----------------

def test_utf8_file_supported(tmp_path):
    """UTF-8 编码（含中文公式名）也能解析，不再因固定 GBK 解码成乱码而整行丢弃。"""
    p = tmp_path / "utf8.txt"
    p.write_bytes((
        "600000\t浦发银行\t2026-10-30 09:50\t9.83\t0.10%\t1\t分时突击\r\n"
    ).encode("utf-8"))
    sigs = _source(p).read_new_signals()
    assert [s["code"] for s in sigs] == ["600000"]
    assert sigs[0]["name"] == "浦发银行"
    assert sigs[0]["formula_name"] == "分时突击"


def test_utf8_bom_file_supported(tmp_path):
    p = tmp_path / "utf8bom.txt"
    p.write_bytes(b"\xef\xbb\xbf" + (
        "600000\t浦发银行\t2026-10-30 09:50\t9.83\t0.10%\t1\t分时突击\n"
    ).encode("utf-8"))
    sigs = _source(p).read_new_signals()
    assert [s["code"] for s in sigs] == ["600000"]


def test_prefixed_symbol_column_supported(tmp_path):
    """代码列支持 SH600000 / sh600000 / SZ.000001 等前缀/分隔写法与带后缀写法。"""
    p = _write_lines(tmp_path, [
        _line(1, "SH600000", "浦发银行", "2026-10-30 09:50", "9.83", "0.1%", "1", "分时突击"),
        _line(2, "sz000001", "平安银行", "2026-10-30 09:50", "9.80", "0.1%", "1", "分时突击"),
        _line(3, "600000.SH", "浦发银行", "2026-10-30 09:51", "9.84", "0.1%", "1", "分时突击"),
    ])
    sigs = _source(p).read_new_signals()
    assert [s["code"] for s in sigs] == ["600000", "000001", "600000"]
    assert normalize_external_symbol("SH600000") == "600000.SH"
    assert normalize_external_symbol("sz000001") == "000001.SZ"
    assert normalize_external_symbol("BJ920718") == "920718.BJ"


def test_trailing_line_without_newline_consumed_after_stable_poll(tmp_path):
    """无结尾换行的文件：首轮挂起，下一轮 stat 未变（写稳定）即消费，不再永远丢弃。"""
    p = tmp_path / "no_newline.txt"
    p.write_bytes((
        "600000\t浦发银行\t2026-10-30 09:50\t9.83\t0.10%\t1\t分时突击"
    ).encode("gbk"))
    src = _source(p)
    assert src.read_new_signals() == []  # 首轮视为可能仍在写
    sigs = src.read_new_signals()  # 写稳定后消费
    assert [s["code"] for s in sigs] == ["600000"]
    assert src.read_new_signals() == []  # 已消费不重放


def test_default_clock_uses_shanghai():
    from core.engine.live.timing import now_shanghai
    src = ExternalSignalFileSource("dummy.txt", NAMES)
    assert src._clock is now_shanghai


def test_restart_restores_cursor_from_state(tmp_path):
    """同日重启：从持久化游标续读，停机期间写入的新行不丢。"""
    p = tmp_path / "alert.txt"
    p.write_bytes(b"")
    clock = _Clock(datetime(2026, 10, 30, 10, 0, 0))
    state = str(tmp_path / "state.json")
    src1 = ExternalSignalFileSource(
        str(p), NAMES, lookback_seconds=300, clock=clock, state_path=state)
    assert src1.read_new_signals() == []
    # 停机期间（10:02）通达信写入一条新信号，10:03 重启
    _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 10:02", "9.83", "0.1%", "1", "分时突击"),
    ], append=True)
    clock.now = datetime(2026, 10, 30, 10, 3, 0)
    src2 = ExternalSignalFileSource(
        str(p), NAMES, lookback_seconds=300, clock=clock, state_path=state)
    sigs = src2.read_new_signals()
    assert [s["code"] for s in sigs] == ["920718"]
    # 再次重启不重放
    clock.now = datetime(2026, 10, 30, 10, 4, 0)
    src3 = ExternalSignalFileSource(
        str(p), NAMES, lookback_seconds=300, clock=clock, state_path=state)
    assert src3.read_new_signals() == []


def test_state_ignored_for_different_signal_path(tmp_path):
    p1 = tmp_path / "a.txt"
    p2 = tmp_path / "b.txt"
    p1.write_bytes(b"")
    clock = _Clock(datetime(2026, 10, 30, 10, 0, 0))
    state = str(tmp_path / "state.json")
    ExternalSignalFileSource(
        str(p1), NAMES, lookback_seconds=300, clock=clock, state_path=state)
    _write_lines(tmp_path, [
        _line(1, "920718", "六合高科", "2026-10-30 10:02", "9.83", "0.1%", "1", "分时突击"),
    ], append=True)
    # p2 为另一路径的旧文件（时间早于新源启动时刻）→ 不加载 p1 状态，按首次启动屏蔽
    alt = tmp_path / "b.txt"
    alt.write_bytes((
        "920718\t六合高科\t2026-10-30 10:02\t9.83\t0.1%\t1\t分时突击\n"
    ).encode("gbk"))
    clock.now = datetime(2026, 10, 30, 10, 3, 0)
    src = ExternalSignalFileSource(
        str(alt), NAMES, lookback_seconds=300, clock=clock, state_path=state)
    assert src.read_new_signals() == []
