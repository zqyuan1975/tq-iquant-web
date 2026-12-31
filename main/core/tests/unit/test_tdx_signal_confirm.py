"""通达信「交易信号」下单确认自动化单测（纯逻辑 + 假窗口，不触真实客户端）。"""
import time as _time
from datetime import datetime

import pytest

from core.engine.live import tdx_signal_confirm as mod
from core.engine.live.tdx_signal_confirm import (
    BatchConfirmOutcome,
    Cell,
    QUEUE_BASELINE_CLEARED,
    QUEUE_BASELINE_EMPTY,
    QUEUE_BASELINE_RESIDUAL,
    QUEUE_BASELINE_UNKNOWN,
    SignalSpec,
    TdxSignalConfirmer,
    WindowRef,
    _all_send_queue_precheck,
    _build_rows,
    _classify_residual_rows,
    _match_batch_rows,
    _match_row,
    _norm_digits,
    _parse_all_send_cell,
    _parse_bottom_label,
    _pick_window_impl,
    _row_fingerprint,
    _row_is_pending,
)


def _row_words(code, vol, hh, mm, ss, y, direction="卖出", name="测试",
               price="17.05"):
    """按真机 OCR 布局合成一行词表（坐标=窗口内 1x 像素）。"""
    return [
        ("0", 30, y, 8, 11),
        (hh, 70, y, 18, 11), (":", 88, y, 3, 11),
        (mm, 91, y, 18, 11), (":", 109, y, 3, 11),
        (ss, 112, y, 18, 11),
        ("28500208", 160, y, 70, 11),
        (code, 516, y, 52, 11),
        (name, 580, y, 40, 11),
        (direction, 600, y, 20, 11),
        (price, 620, y, 30, 11),
        (vol, 660, y, 30, 11),
        ("发", 677, y, 13, 11), ("送", 689, y, 13, 11),
        ("取", 727, y, 13, 11), ("消", 739, y, 13, 11),
    ]


def _rows(*args):
    words = []
    for item in args:
        words.extend(item)
    return _build_rows(words)


SPEC = SignalSpec(code6="002056", direction="sell", volume=300,
                  price=17.05, sent_at=datetime(2026, 11, 4, 14, 52, 42))


def test_norm_digits_handles_ocr_confusions():
    assert _norm_digits("0020S6") == "002056"
    assert _norm_digits("60O888") == "600888"
    assert _norm_digits("lOO") == "100"


def test_row_cancel_cell_is_detected_for_pending_row():
    """「取消」按钮单元格（OCR 常拆成「取」「消」两格）必须能定位，
    14:50 撤掉未发送的残留行靠它——定位不到只能如实报失败，不猜坐标。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70))
    row = rows[0]
    assert row.cancel is not None and row.cancel.text == "取消"
    hit = _match_row(rows, SPEC, allow_price_missing=False)
    assert hit is not None and hit.cancel is not None


def test_cancel_without_window_reports_reason(monkeypatch):
    c = TdxSignalConfirmer(timeout=0.1)
    monkeypatch.setattr(c, "_pick_window", lambda: None)
    out = c.cancel(SPEC)
    assert out.ok is False
    assert "交易信号" in out.detail


def test_build_rows_groups_by_y_and_exposes_row_fields():
    """只按 y 聚行（列不合并）：语义（时间/按钮）由 Row 属性按 x 邻近精确处理。"""
    rows = _rows(_row_words("0020S6", "300", "14", "43", "09", 70))
    assert len(rows) == 1
    row = rows[0]
    assert row.code == "002056"         # S→5 归一；时间单元格不参与代码判定
    assert row.volume == "300"
    assert row.direction == "sell"
    assert row.seconds == 14 * 3600 + 43 * 60 + 9   # 时间碎片按 x 拼接后取正则
    assert row.send is not None and row.send.text == "发送"


def test_match_row_prefers_time_window_and_bottom_most():
    rows = _rows(
        _row_words("0020S6", "300", "14", "43", "09", 70),
        _row_words("0020S6", "300", "14", "51", "20", 170),
        _row_words("0020S6", "300", "14", "52", "42", 220),
    )
    hit = _match_row(rows, SPEC)
    assert hit is not None
    assert hit.seconds == 14 * 3600 + 52 * 60 + 42


def test_match_row_picks_closest_time_when_two_rows_in_window():
    """同代码/数量/方向的两笔（时间窗内）→ 取时间最接近本次下单的那行。

    连续两笔止损（两个组合都卖同一只）时，不能因上一笔行还没消失就点它。
    """
    spec = SignalSpec(code6="002056", direction="sell", volume=300, price=17.05,
                      sent_at=datetime(2026, 11, 4, 14, 52, 46))
    rows = _rows(
        _row_words("0020S6", "300", "14", "52", "42", 70),
        _row_words("0020S6", "300", "14", "52", "46", 220),
    )
    hit = _match_row(rows, spec)
    assert hit is not None
    assert hit.seconds == 14 * 3600 + 52 * 60 + 46


def test_match_row_rejects_stale_rows_outside_time_window():
    rows = _rows(_row_words("0020S6", "300", "14", "49", "33", 70))
    assert _match_row(rows, SPEC) is None


def test_match_row_rejects_volume_mismatch():
    rows = _rows(_row_words("0020S6", "100", "14", "52", "42", 70))
    assert _match_row(rows, SPEC) is None


def test_match_row_rejects_wrong_direction():
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70,
                            direction="买入"))
    assert _match_row(rows, SPEC) is None


def test_match_row_without_time_only_accepts_single_candidate():
    spec = SignalSpec(code6="002056", direction="sell", volume=300)
    one = _rows(_row_words("0020S6", "300", "14", "52", "42", 70))
    assert _match_row(one, spec) is not None
    two = _rows(
        _row_words("0020S6", "300", "14", "43", "09", 70),
        _row_words("0020S6", "300", "14", "52", "42", 220),
    )
    assert _match_row(two, spec) is None


def test_match_row_uses_send_button_not_cancel():
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70))
    send = rows[0].send
    assert send is not None
    assert send.cx < 700   # 「发送」在「取消」左侧


def test_pick_window_prefers_visible_cef():
    hidden_cef = WindowRef(1, "交易信号", (0, 0, 800, 450), False, True)
    visible_no_cef = WindowRef(2, "交易信号", (0, 0, 800, 450), True, False)
    visible_cef = WindowRef(3, "交易信号", (0, 0, 800, 450), True, True)
    pick = _pick_window_impl([hidden_cef, visible_no_cef, visible_cef])
    assert pick.hwnd == 3
    assert _pick_window_impl([hidden_cef, visible_no_cef]).hwnd == 2
    assert _pick_window_impl([hidden_cef]).hwnd == 1
    assert _pick_window_impl([]) is None


def _fake_confirmer(monkeypatch, rows, visible=True, click_method="mouse",
                    dump_dir=None):
    c = TdxSignalConfirmer(timeout=0.5, dump_dir=dump_dir)
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), visible, True)
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    # 换档重抓会带 scale/threshold 关键字参数
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: rows)
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)
    clicks = []

    def _click(window, sx, sy, hit):
        clicks.append((sx, sy))
        return click_method

    monkeypatch.setattr(c, "_click", _click)
    monkeypatch.setattr("core.engine.live.tdx_signal_confirm.time.sleep",
                        lambda _s: None)
    return c, clicks


def test_confirm_clicks_and_waits_for_submission(monkeypatch, tmp_path):
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    state = {"n": 0}

    def submitted():
        state["n"] += 1
        return state["n"] >= 3

    out = c.confirm(SPEC, is_submitted=submitted, deadline=_time.time() + 1.0,
                    baseline=())
    assert out.ok is True
    # 复核仍读作『发送』→ 补点一次（2026-11-18 改动 2），上限 2 次
    assert len(clicks) == 2 and out.clicks == 2
    # 点击坐标 = 窗口内「发送」按钮中心（相对窗口偏移）
    assert 670 <= clicks[0][0] <= 700 and 210 <= clicks[0][1] <= 235


def test_confirm_does_not_click_when_occluded(monkeypatch, tmp_path):
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, click_method="",
                                dump_dir=str(tmp_path))
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.3, baseline=())
    assert out.ok is False
    # 假 _click 会记录「尝试坐标」，但遮挡时不得计入已点击次数
    assert out.clicks == 0
    assert "遮挡" in out.detail


def test_confirm_failure_dumps_diagnostics(monkeypatch, tmp_path):
    c = TdxSignalConfirmer(timeout=0.2, dump_dir=str(tmp_path))
    monkeypatch.setattr(c, "_pick_window", lambda: None)
    monkeypatch.setattr("core.engine.live.tdx_signal_confirm.time.sleep",
                        lambda _s: None)
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.1, baseline=())
    assert out.ok is False
    assert "交易信号" in out.detail
    dumps = list(tmp_path.glob("*/meta.txt"))
    assert dumps, "失败必须落盘诊断"
    assert "code6=002056" in dumps[0].read_text(encoding="utf-8")


# ---------------------------------------------------------------- 加固（2026-11-05）


def test_row_price_reads_split_ocr_fragments():
    """真机 OCR 会把 17.64 拆成「1」「7」「·」「64」——必须按 x 邻近拼接。"""
    words = [
        ("0", 30, 70, 8, 11),
        ("09", 70, 70, 18, 11), ("：", 88, 70, 3, 11),
        ("51", 91, 70, 18, 11), ("：", 109, 70, 3, 11),
        ("08", 112, 70, 18, 11),
        ("28500208", 160, 70, 70, 11),
        ("0020S6", 516, 70, 52, 11),
        ("测试", 580, 70, 40, 11),
        ("卖出", 600, 70, 20, 11),
        ("1", 620, 70, 7, 11), ("7", 628, 70, 7, 11),
        ("·", 636, 70, 4, 11), ("64", 641, 70, 14, 11),
        ("300", 675, 70, 30, 11),
        ("发", 700, 70, 13, 11), ("送", 712, 70, 13, 11),
        ("取", 750, 70, 13, 11), ("消", 762, 70, 13, 11),
    ]
    row = _build_rows(words)[0]
    assert abs(row.price - 17.64) <= 1e-9


def test_match_row_excludes_baseline_even_if_old_row_time_closer():
    """基线里的旧行一律排除：即使它离 sent_at 更近，也只点基线之后的新行。"""
    old = _rows(_row_words("0020S6", "300", "14", "52", "42", 70))
    new = _rows(_row_words("0020S6", "300", "14", "52", "43", 220))
    baseline = tuple(_row_fingerprint(r) for r in old)
    rows = old + new
    hit = _match_row(rows, SPEC, baseline=baseline)
    assert hit is not None
    assert hit.seconds == 14 * 3600 + 52 * 60 + 43
    # 对照：不传基线时旧逻辑会点更近的旧行（这正是 09:51 误点的成因）
    assert _match_row(rows, SPEC).seconds == 14 * 3600 + 52 * 60 + 42


def test_match_row_requires_price_match():
    """同代码/数量/方向、不同价格的两行（分批减仓），只点价格一致的那行。"""
    rows = _rows(
        _row_words("0020S6", "300", "14", "52", "42", 70, price="17.05"),
        _row_words("0020S6", "300", "14", "52", "42", 150, price="16.98"),
    )
    hit = _match_row(rows, SPEC)
    assert hit is not None
    assert abs(hit.price - 17.05) <= 0.011
    # 价格读不出（市价/OCR 缺失）且当帧唯一命中「代码+方向+数量+时间」→ 认这行
    opaque = _rows(_row_words("0020S6", "300", "14", "52", "42", 70,
                              price="市价"))
    assert _match_row(opaque, SPEC) is not None
    # 价格读不出且有两行候选（无法唯一确定）→ 不猜、不点
    two = _rows(
        _row_words("0020S6", "300", "14", "52", "42", 70, price="市价"),
        _row_words("0020S6", "300", "14", "52", "42", 220, price="市价"),
    )
    assert _match_row(two, SPEC) is None


def test_match_row_price_missing_requires_unique_time_match():
    """价格缺失兜底必须「代码+方向+数量+行时间」唯一：时间窗外的同代码行不算。"""
    rows = _rows(
        _row_words("0020S6", "300", "14", "52", "42", 70, price="市价"),
        _row_words("0020S6", "300", "09", "35", "00", 220, price="市价"),
    )
    hit = _match_row(rows, SPEC)
    assert hit is not None
    assert hit.seconds == 14 * 3600 + 52 * 60 + 42
    # 同代码/数量但数量不同 → 不参与候选
    other_vol = _rows(
        _row_words("0020S6", "300", "14", "52", "42", 70, price="市价"),
        _row_words("0020S6", "100", "14", "52", "42", 220, price="市价"),
    )
    assert _match_row(other_vol, SPEC) is not None


def test_confirm_never_clicks_old_row_when_new_row_not_rendered(
        monkeypatch, tmp_path):
    """新行未渲染时：旧行虽在基线外的时间窗内，也不得点击，直接判失败落盘。"""
    old = _rows(_row_words("0020S6", "300", "14", "52", "42", 70))
    c, clicks = _fake_confirmer(monkeypatch, old, dump_dir=str(tmp_path))
    baseline = tuple(_row_fingerprint(r) for r in old)
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.3, baseline=baseline)
    assert out.ok is False
    assert out.clicks == 0
    assert clicks == []          # 一次都没尝试点旧行
    assert "基线" in out.detail
    dumps = list(tmp_path.glob("*/meta.txt"))
    assert dumps, "新行未渲染也必须落盘诊断"
    assert "stale_matching_rows=1" in dumps[0].read_text(encoding="utf-8")


def test_confirm_reports_leftover_row_without_clicking(monkeypatch, tmp_path, caplog):
    """未点击即失败：只告警并记录候选行内容（代码/方向/数量/价格/行时间），
    绝不自动点『取消』——匹配失败时无法确定哪一行属于本单。"""
    # 同代码/同量/同价，但行时间 09:35 远早于下单时间 14:52:42 → 不匹配、不点击
    rows = _rows(_row_words("0020S6", "300", "09", "35", "00", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    with caplog.at_level("WARNING", logger="core.engine.live.tdx_signal_confirm"):
        out = c.confirm(SPEC, is_submitted=lambda: False,
                        deadline=_time.time() + 0.3, baseline=())
    assert out.ok is False
    assert out.clicks == 0
    assert clicks == []                     # 含『取消』在内一次都没点
    assert "未发送行" in out.detail
    text = caplog.text
    assert "002056" in text and "300@17.05" in text and "09:35:00" in text


# ------------------------------------------------ 跨引擎 UI 互斥（2026-11-06 P1）


def test_click_returns_busy_when_ui_lock_held(monkeypatch):
    """UI 互斥被 THS 占用：不阻塞、不点击，返回 "busy" 交由调用方下轮重试。"""
    from core.engine.live import win_dialog_scope

    c = TdxSignalConfirmer(timeout=0.2, dump_dir=None)
    monkeypatch.setattr(c, "_ensure_topmost", lambda w, x, y: True)
    monkeypatch.setattr(c, "_button_at", lambda hwnd, x, y: None)

    class _Lock:
        def acquire(self, timeout=None):
            assert timeout is not None and timeout <= 2.0
            return False

        def release(self):
            raise AssertionError("未取到锁不得释放")

    monkeypatch.setattr(win_dialog_scope, "UI_AUTO_LOCK", _Lock())
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    assert c._click(win, 10, 10, None) == "busy"


def test_confirm_retries_when_ui_lock_busy(monkeypatch, tmp_path):
    """锁忙不是「被遮挡放弃」：confirm 应继续下一轮，而不是 break。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, click_method="busy",
                               dump_dir=str(tmp_path))
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.2, baseline=())
    assert out.ok is False
    assert out.clicks == 0
    assert len(clicks) >= 2, "锁忙应重试，而不是一次就放弃"
    assert "互斥" in out.detail


# ---------------------------------------------------------------- 真机回归（2026-11-10）


def _incident_row_20261110(*, with_code=True):
    """真机 2026-11-10 09:31:46 落盘的 OCR 行（logs/tdx_confirm/...001311.../ocr_rows.txt）。

    关键缺陷形态：代码列被拆成「001 | 31 | 1」、方向列整个漏识别、价格拆成
    「1 | 4 | · | 95」——单格 code 判 "" 导致 ``_match_row`` 判「无本单行」放弃，
    委托行滞留在「交易信号」窗口未发送。with_code=False 时连代码碎片也没有
    （走「时间+价格+数量唯一命中」降级路径）。
    """
    y = 60.0
    words = [
        ("0", 30, y, 8, 11),
        ("09", 70, y, 18, 11), ("：", 88, y, 3, 11),
        ("31", 91, y, 18, 11), ("：", 109, y, 3, 11),
        ("37", 112, y, 18, 11),
        ("28S00208", 160, y, 70, 11),
    ]
    if with_code:
        words += [("001", 402, y, 18, 11), ("31", 421, y, 18, 11),
                  ("1", 441, y, 6, 11)]
    words += [
        ("多", 470, y, 14, 11), ("利", 484, y, 14, 11),
        ("科", 498, y, 14, 11), ("技", 512, y, 14, 11),
        # 间距 > 8px 会让 _row_text 插空格 → 正则只能读到 4·95
        ("1", 620, y, 6, 11), ("4", 640, y, 6, 11),
        ("·", 654, y, 4, 11), ("95", 664, y, 12, 11),
        ("3600", 690, y, 30, 11),
        ("发", 740, y, 13, 11), ("送", 752, y, 13, 11),
        ("取", 790, y, 13, 11), ("消", 802, y, 13, 11),
    ]
    return words


INCIDENT_SPEC = SignalSpec(
    code6="001311", direction="buy", volume=3600, price=14.95,
    sent_at=datetime(2026, 11, 10, 9, 31, 37),
)


def test_row_reassembles_code_split_by_ocr_20261110():
    """001|31|1 → 001311；14|·|95 → 14.95（价格间距大，正则只读到 4·95）。"""
    row = _build_rows(_incident_row_20261110())[0]
    assert row.code == "001311"
    assert row.volume == "3600"
    assert row.direction == ""                 # 方向列整列漏识别
    assert abs(row.price - 14.95) <= 1e-9


def test_match_row_hits_incident_ocr_row_20261110():
    """回归：该真机 OCR 行必须被匹配到（原先 code 判空 → 自动确认放弃）。"""
    rows = _rows(_incident_row_20261110())
    hit = _match_row(rows, INCIDENT_SPEC)
    assert hit is not None
    assert hit.code == "001311"
    assert hit.seconds == 9 * 3600 + 31 * 60 + 37


def test_match_row_loose_degrades_only_when_unique():
    """代码列完全读不出时：时间+价格+数量唯一命中才降级放行，多候选一律不放。"""
    one = _rows(_incident_row_20261110(with_code=False))
    assert one[0].code == ""
    spec = SignalSpec(code6="001311", direction="buy", volume=3600,
                      price=14.95, sent_at=datetime(2026, 11, 10, 9, 31, 37))
    assert _match_row(one, spec) is not None

    # 两行都是同一时间/价格/数量（无法区分）→ 不猜、不点
    shifted = [(t, x, y + 100, w, h)
               for (t, x, y, w, h) in _incident_row_20261110(with_code=False)]
    two = _rows(_incident_row_20261110(with_code=False), shifted)
    assert len(two) == 2
    assert _match_row(two, spec) is None

    # 价格不符 → 不降级
    spec2 = SignalSpec(code6="001311", direction="buy", volume=3600,
                       price=15.20, sent_at=datetime(2026, 11, 10, 9, 31, 37))
    assert _match_row(one, spec2) is None


# -------------------------------------- 真机回归（2026-11-18 置顶 / 价格缺失）


def test_ensure_topmost_uses_setwindowpos_and_retries(monkeypatch):
    """SetWindowPos 为主：第一次仍被遮挡 → 置顶重试，复核通过即放行。"""
    c = TdxSignalConfirmer(timeout=0.2, dump_dir=None)
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    roots = [788804, 100]          # 第一次：平台 Edge 窗口压住；重试后归位
    monkeypatch.setattr(mod, "_front_root_at",
                        lambda _x, _y: roots.pop(0) if roots else 100)
    monkeypatch.setattr(mod, "_is_topmost", lambda _h: False)
    calls = []
    monkeypatch.setattr(mod, "_set_topmost",
                        lambda h, top: calls.append((h, top)) or True)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    assert c._ensure_topmost(win, 900, 300) is True
    assert calls[0] == (100, True)          # 置顶过
    assert c._topmost_raised == 100
    c._restore_topmost()
    assert calls[-1] == (100, False)        # 点击结束必须还原
    assert c._topmost_raised == 0


def test_ensure_topmost_fails_closed_after_retries(monkeypatch):
    """三次置顶复核都失败 → fail-closed 放弃（绝不按坐标偏移猜测）。"""
    c = TdxSignalConfirmer(timeout=0.2, dump_dir=None)
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    monkeypatch.setattr(mod, "_front_root_at", lambda _x, _y: 788804)
    monkeypatch.setattr(mod, "_is_topmost", lambda _h: False)
    calls = []
    monkeypatch.setattr(mod, "_set_topmost",
                        lambda h, top: calls.append((h, top)) or True)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    assert c._ensure_topmost(win, 900, 300) is False
    assert sum(1 for _h, top in calls if top) == mod._TOPMOST_ATTEMPTS
    assert calls[-1] == (100, False)        # 失败也还原，不留置顶残留
    assert c._topmost_raised == 0


def test_ensure_topmost_leaves_already_topmost_window_untouched(monkeypatch):
    """窗口原本已置顶（用户自己设的）：不重复改状态、失败也不取消置顶。"""
    c = TdxSignalConfirmer(timeout=0.2, dump_dir=None)
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    monkeypatch.setattr(mod, "_front_root_at", lambda _x, _y: 788804)
    monkeypatch.setattr(mod, "_is_topmost", lambda _h: True)
    calls = []
    monkeypatch.setattr(mod, "_set_topmost",
                        lambda h, top: calls.append((h, top)) or True)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    assert c._ensure_topmost(win, 900, 300) is False
    assert not [x for x in calls if x[1] is True]
    assert c._topmost_raised == 0


def test_click_restores_topmost_after_mouse_click(monkeypatch):
    """鼠标点击路径结束后必须撤销本次置顶（通达信不长期悬浮）。"""
    from core.engine.live import win_dialog_scope

    c = TdxSignalConfirmer(timeout=0.2, dump_dir=None)
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    monkeypatch.setattr(c, "_ensure_topmost", lambda w, x, y: True)
    monkeypatch.setattr(c, "_button_at", lambda hwnd, x, y: None)
    c._topmost_raised = 100

    class _Lock:
        def acquire(self, timeout=None):
            return True

        def release(self):
            pass

    monkeypatch.setattr(win_dialog_scope, "UI_AUTO_LOCK", _Lock())

    class _U:
        def SetCursorPos(self, _x, _y):
            return True

        def mouse_event(self, *a):
            pass

    monkeypatch.setattr(mod, "_user32", _U())
    calls = []
    monkeypatch.setattr(mod, "_set_topmost",
                        lambda h, top: calls.append((h, top)) or True)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    assert c._click(win, 10, 10, None) == "mouse"
    assert (100, False) in calls
    assert c._topmost_raised == 0


def test_confirm_retries_with_alt_ocr_scale_when_price_unreadable(
        monkeypatch, tmp_path):
    """价格列读不出且不唯一 → 换档（放大倍率/阈值）重抓一次再判。"""
    rows_opaque = _rows(
        _row_words("0020S6", "300", "14", "52", "42", 70, price="市价"),
        _row_words("0020S6", "300", "14", "52", "42", 220, price="市价"),
    )
    rows_ok = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c = TdxSignalConfirmer(timeout=0.5, dump_dir=str(tmp_path))
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    scales = []

    def _read(_w, scale=None, threshold=None):
        scales.append(scale)
        return rows_ok if scale else rows_opaque

    monkeypatch.setattr(c, "_read_rows", _read)
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)
    monkeypatch.setattr(c, "_click", lambda w, x, y, hit: "mouse")
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    out = c.confirm(SPEC, is_submitted=lambda: True,
                    deadline=_time.time() + 0.5, baseline=())
    assert any(s for s in scales if s), "价格读不出时必须换档重抓一次"
    assert out.ok is True


def test_confirm_reports_price_missing_distinctly(monkeypatch, tmp_path):
    """失败文案必须区分「OCR 未读出价格」与「可视区未见委托行」。"""
    rows = _rows(
        _row_words("0020S6", "300", "14", "52", "42", 70, price="市价"),
        _row_words("0020S6", "300", "14", "52", "42", 220, price="市价"),
    )
    c, clicks = _fake_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.2, baseline=())
    assert out.ok is False
    assert out.clicks == 0
    assert clicks == []
    assert "价格" in out.detail
    assert "可视区未见" not in out.detail


def test_confirm_success_when_clicked_row_disappears(monkeypatch, tmp_path):
    """点击后该行消失（已发送并移除）→ 无需等委托表即算报出。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c = TdxSignalConfirmer(timeout=0.4, dump_dir=str(tmp_path))
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    state = {"clicked": False}
    monkeypatch.setattr(c, "_pick_window", lambda: win)

    def _read(_w, **_kw):
        return [] if state["clicked"] else rows

    def _click(_w, _x, _y, _hit):
        state["clicked"] = True
        return "mouse"

    monkeypatch.setattr(c, "_read_rows", _read)
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)
    monkeypatch.setattr(c, "_click", _click)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.4, baseline=())
    assert out.ok is True
    assert out.clicks == 1
    assert "消失" in out.detail


def test_confirm_fails_when_clicked_row_still_pending(monkeypatch, tmp_path):
    """点击后该行仍待发送且委托表未出现 → 按失败返回（交由既有兜底路径）。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.2, baseline=())
    assert out.ok is False
    # 首次点击 + 复核仍读作『发送』→ 补点一次（改动 2）
    assert out.clicks == 2
    assert "待发送" in out.detail
    dumps = list(tmp_path.glob("*/meta.txt"))
    assert dumps, "点击后确认失败也必须落盘诊断"


# --------------------------------- 价格列 ROI 单独识别（2026-11-18 加固）


def test_parse_price_block_restricts_charset():
    """价格块只留数字/小数点/负号；丢字、多段数字、双负号一律不可用。"""
    assert mod._parse_price_block("64.83") == 64.83
    assert mod._parse_price_block("6 4 . 8 3") == 64.83
    assert mod._parse_price_block("64.83元") == 64.83
    assert mod._parse_price_block("·83") is None        # 缺整数位（真机丢「64」）
    assert mod._parse_price_block("64.83532") is None   # 拼进数量等多段数字
    assert mod._parse_price_block("--64.83") is None


def test_otsu_threshold_adapts_per_block_and_falls_back():
    PIL = pytest.importorskip("PIL.Image")
    img = PIL.new("L", (40, 10), 20)
    for x in range(20, 40):
        for y in range(10):
            img.putpixel((x, y), 230)
    thr = mod._otsu_threshold(img)
    assert thr is not None and 20 <= thr < 230
    assert mod._otsu_threshold(PIL.new("L", (40, 10), 128)) is None


def test_price_column_band_derived_from_row_anchors():
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220, price="·83"))
    band = mod._price_column_band(rows)
    assert band is not None
    x0, x1 = band
    assert x0 <= 620 and x1 >= 650      # 覆盖完整价格块（含被丢掉的整数位）
    assert x1 <= 660                     # 不吃进数量列


def test_price_column_band_none_without_price_fragments():
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220, price="市价"))
    assert mod._price_column_band(rows) is None


def test_majority_price_requires_two_agreeing_frames():
    assert mod._majority_price([17.05, None, 17.05]) == 17.05
    assert mod._majority_price([17.05, 17.06, None]) is None
    assert mod._majority_price([None, None, None]) is None


def test_price_constraints_reject_implausible_values():
    spec = SignalSpec(code6="301600", direction="sell", volume=532,
                      price=17.05, sent_at=datetime(2026, 11, 18, 9, 31, 41))
    assert mod._price_within_deviation(17.05, spec)
    assert mod._price_within_deviation(17.30, spec)       # +1.47% 合法
    assert not mod._price_within_deviation(20.00, spec)   # +17% 不可用
    assert mod._price_within_daily_limits(17.05, spec)    # 未给涨跌停 → 跳过
    limited = SignalSpec(code6="301600", direction="sell", volume=532,
                         price=17.05, sent_at=datetime(2026, 11, 18, 9, 31, 41),
                         limit_up=17.10, limit_down=17.00)
    assert mod._price_within_daily_limits(17.05, limited)
    assert not mod._price_within_daily_limits(17.30, limited)


def _roi_confirmer(monkeypatch, rows, votes, dump_dir=None):
    """价格列 ROI 路径的假确认器：价格帧按 votes 循环返回（便于断言）。"""
    from itertools import cycle

    c = TdxSignalConfirmer(timeout=0.5, dump_dir=dump_dir)
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: rows)
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)
    monkeypatch.setattr(c, "_grab", lambda _w: None)
    monkeypatch.setattr(c, "_click", lambda w, x, y, hit: "mouse")
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    seq = cycle(list(votes))
    calls = []

    def _ocr(_img, x0, y0, x1, y1):
        calls.append((x0, y0, x1, y1))
        return next(seq)

    monkeypatch.setattr(c, "_ocr_price_roi", _ocr)
    return c, calls


def test_confirm_adopts_roi_voted_price_when_row_price_missing(
        monkeypatch, tmp_path):
    """整行价格读不出 → 价格列 ROI 多帧投票采纳后唯一命中并点击。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220, price="·83"))
    c, calls = _roi_confirmer(monkeypatch, rows, [17.05, 17.05, None],
                              dump_dir=str(tmp_path))
    out = c.confirm(SPEC, is_submitted=lambda: True,
                    deadline=_time.time() + 0.4, baseline=())
    assert calls, "应走价格列 ROI 识别"
    # 首次点击 + 复核仍读作『发送』→ 补点一次（改动 2）
    assert out.ok is True and out.clicks == 2
    assert c._price_probe is not None
    assert c._price_probe["adopted"] == 17.05
    assert c._price_probe["accepted"] is True
    assert c._price_probe["band"] is not None


def test_confirm_rejects_roi_price_outside_deviation(monkeypatch, tmp_path):
    """采纳价偏离委托价 >2% → 判不可用，不点击。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220, price="·83"))
    c, _ = _roi_confirmer(monkeypatch, rows, [20.00, 20.00, 20.00],
                          dump_dir=str(tmp_path))
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.2, baseline=())
    assert out.ok is False and out.clicks == 0
    assert c._price_probe["adopted"] == 20.0
    assert c._price_probe["accepted"] is False
    assert "价格" in out.detail


def test_confirm_rejects_roi_price_outside_daily_limits(
        monkeypatch, tmp_path):
    """采纳价在偏离范围内但越过当日涨停 → 判不可用，不点击。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220, price="·83"))
    spec = SignalSpec(code6="002056", direction="sell", volume=300,
                      price=17.05, sent_at=datetime(2026, 11, 4, 14, 52, 42),
                      limit_up=17.10, limit_down=17.00)
    c, _ = _roi_confirmer(monkeypatch, rows, [17.30, 17.30, 17.30],
                          dump_dir=str(tmp_path))
    out = c.confirm(spec, is_submitted=lambda: False,
                    deadline=_time.time() + 0.2, baseline=())
    assert out.ok is False and out.clicks == 0
    assert c._price_probe["adopted"] == 17.3
    assert c._price_probe["accepted"] is False


def test_price_roi_skipped_when_multiple_candidates(monkeypatch):
    """同代码/方向/数量/时间窗出现两行 → 不投票、不回填（不许猜）。"""
    rows = _rows(
        _row_words("0020S6", "300", "14", "52", "42", 220, price="·83"),
        _row_words("0020S6", "300", "14", "52", "40", 320, price="·83"),
    )
    c = TdxSignalConfirmer(timeout=0.2)
    calls = []
    monkeypatch.setattr(c, "_ocr_price_roi",
                        lambda *a, **k: calls.append(a) or 17.05)
    monkeypatch.setattr(c, "_grab", lambda _w: None)
    hit, conflict = c._recover_hit_via_price_roi(
        WindowRef(100, "交易信号", (0, 0, 800, 500), True, True),
        rows, SPEC, ())
    assert hit is None
    assert conflict is False
    assert calls == []
    assert c._price_probe["candidates"] == 2
    assert c._price_probe["accepted"] is False


# ------------------------------------------------ 2026-11-18 点击未生效收口


def _win():
    return WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)


def test_wait_frame_ready_needs_two_stable_frames(monkeypatch):
    """画面就绪 = 行非空 + 价格列区间可推 + 连续两帧行指纹一致。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c = TdxSignalConfirmer(timeout=0.2)
    seq = iter([[], rows, rows])
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: next(seq))
    monkeypatch.setattr(mod, "_READY_TIMEOUT", 0.5)
    monkeypatch.setattr(mod, "_READY_INTERVAL", 0.0)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    assert c._wait_frame_ready(_win()) is True


def test_wait_frame_ready_times_out_without_price_band(monkeypatch):
    """价格列整体缺失（强制显示后仍在重绘）→ 超上限返回 False，不抛异常。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220,
                            price="市价"))
    c = TdxSignalConfirmer(timeout=0.2)
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: rows)
    monkeypatch.setattr(mod, "_READY_TIMEOUT", 0.02)
    monkeypatch.setattr(mod, "_READY_INTERVAL", 0.0)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    assert c._wait_frame_ready(_win()) is False


def test_confirm_reclicks_once_when_verify_false(monkeypatch, tmp_path):
    """点击后复核仍读作『发送』→ 重取帧补点一次，第二次复核通过即成功。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    states = iter([False, True])
    monkeypatch.setattr(c, "_verify_clicked_row",
                        lambda _w, _h: next(states))
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 1.0, baseline=())
    assert out.ok is True
    assert len(clicks) == 2 and out.clicks == 2


def test_confirm_reclick_stops_after_one_retry(monkeypatch, tmp_path):
    """补点上限 1 次：仍复核 False → 不再点第三次，走既有失败路径。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    monkeypatch.setattr(c, "_verify_clicked_row", lambda _w, _h: False)
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.3, baseline=())
    assert out.ok is False
    assert len(clicks) == 2


def test_confirm_no_reclick_when_verify_none(monkeypatch, tmp_path):
    """_verify_clicked_row 返回 None 的语义不变：不补点，继续等委托表。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    monkeypatch.setattr(c, "_verify_clicked_row", lambda _w, _h: None)
    out = c.confirm(SPEC, is_submitted=lambda: False,
                    deadline=_time.time() + 0.3, baseline=())
    assert out.ok is False
    assert len(clicks) == 1


def test_pending_row_state_three_states(monkeypatch):
    """仍在待发送/已发送/不可判 三态（引擎据此决定重排还是保持 expire）。"""
    words = _row_words("0020S6", "300", "14", "52", "42", 220)
    c = TdxSignalConfirmer(timeout=0.2)
    monkeypatch.setattr(c, "_pick_window", _win)
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: _rows(words))
    assert c.pending_row_state(SPEC) == "pending"

    sent_words = [w for w in words if w[0] not in ("发", "送")]
    sent_words.append(("已发送", 677, 220, 39, 11))
    monkeypatch.setattr(c, "_read_rows",
                        lambda _w, **_kw: _rows(sent_words))
    assert c.pending_row_state(SPEC) == "absent"

    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: [])
    assert c.pending_row_state(SPEC) == "unknown"
    monkeypatch.setattr(c, "_pick_window", lambda: None)
    assert c.pending_row_state(SPEC) == "unknown"
    # 空壳窗口（无 CEF）：OCR 只会读到空白，绝不能当成「行已消失/已发送」
    monkeypatch.setattr(
        c, "_pick_window",
        lambda: WindowRef(1, "交易信号", (0, 0, 800, 500), True, False))
    assert c.pending_row_state(SPEC) == "unknown"


# ---------------------------------------- 2026-12-15 默认档漏识『发送』→ 换档


def _row_words_no_send(*args, **kwargs):
    """默认 OCR 档只读到『取消』、漏掉『发送』按钮的同一行词表（真机形态）。"""
    return [w for w in _row_words(*args, **kwargs)
            if w[0] not in ("发", "送")]


def test_confirm_falls_back_to_alt_profile_when_send_button_missing(
        monkeypatch, tmp_path):
    """默认档行尾无『发送』（row.send None）→ 逐档换抓，换档命中后点击。"""
    rows_default = _rows(
        _row_words_no_send("0020S6", "300", "14", "52", "42", 220))
    rows_alt = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c = TdxSignalConfirmer(timeout=0.8, dump_dir=str(tmp_path))
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    seen = []

    def _read(_w, scale=None, threshold=None):
        seen.append((scale, threshold))
        return rows_alt if scale else rows_default

    monkeypatch.setattr(c, "_read_rows", _read)
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)
    clicks = []
    monkeypatch.setattr(c, "_click",
                        lambda w, x, y, hit: clicks.append(
                            (x, y, hit.profile)) or "mouse")
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    out = c.confirm(SPEC, is_submitted=lambda: True,
                    deadline=_time.time() + 0.8, baseline=())
    assert out.ok is True
    assert any(s for s, _t in seen if s), "send 按钮缺失时必须换档重抓"
    # 复核/补点也用命中档位重读（不跨档位比指纹）
    assert len(clicks) == 2
    assert all(prof == mod._OCR_PROFILES[1] for _x, _y, prof in clicks)


def test_pending_row_state_falls_back_to_alt_profile(monkeypatch):
    """默认档只看到『取消』→ 换档判定为仍待发送（不再误判 unknown）。"""
    rows_default = _rows(
        _row_words_no_send("0020S6", "300", "14", "52", "42", 220))
    rows_alt = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c = TdxSignalConfirmer(timeout=0.2)
    monkeypatch.setattr(c, "_pick_window", _win)
    monkeypatch.setattr(
        c, "_read_rows",
        lambda _w, scale=None, threshold=None: (
            rows_alt if scale else rows_default))
    assert c.pending_row_state(SPEC) == "pending"


def test_verify_clicked_row_uses_hit_profile(monkeypatch):
    """点击后复核按命中行所属 OCR 档位重读（避免跨档位抖动误判行已消失）。"""
    rows_alt = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    hit = rows_alt[0]
    hit.profile = mod._OCR_PROFILES[1]
    c = TdxSignalConfirmer(timeout=0.2)
    calls = []

    def _read(_w, scale=None, threshold=None):
        calls.append((scale, threshold))
        return rows_alt

    monkeypatch.setattr(c, "_read_rows", _read)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    assert c._verify_clicked_row(_win(), hit) is False
    assert calls == [mod._OCR_PROFILES[1]]





# ---------------------------------------- 2026-12-15 时间/价格 OCR 缺失兜底


def _strip_words(words, *, time=False, price=False, buttons=False):
    out = []
    for w in words:
        text, x, y, _w, _h = w
        if time and x < 160:
            continue
        if price and 615 <= x <= 655:
            continue
        if buttons and w[1] >= 670:
            continue
        out.append(w)
    return out


def test_match_row_allows_missing_time_when_new_row_unique():
    """行时间 OCR 碎片（无 09:30:44）但代码+数量+价格+发送均对且唯一 → 命中。"""
    words = _strip_words(
        _row_words("0020S6", "300", "14", "52", "42", 220), time=True)
    rows = _rows(words)
    hit = _match_row(rows, SPEC)
    assert hit is not None
    assert hit.code == "002056" and hit.volume == "300"


def test_match_row_allows_missing_time_and_price_when_new_row_unique():
    """时间与价格列同时读不出，仅凭代码+数量+待发送按钮且扣除基线后唯一 → 命中。"""
    words = _strip_words(
        _row_words("0020S6", "300", "14", "52", "42", 220),
        time=True, price=True)
    rows = _rows(words)
    assert rows[0].seconds is None and rows[0].price is None
    hit = _match_row(rows, SPEC, baseline=())
    assert hit is not None and hit.volume == "300"
    # 同帧存在两条待发送同量行（时间/价格均不可读）→ 多候选不猜，拒绝点击
    words2 = _strip_words(
        _row_words("0020S6", "300", "14", "52", "42", 340),
        time=True, price=True)
    rows2 = _rows(words, words2)
    assert len(rows2) == 2
    assert _match_row(rows2, SPEC, baseline=()) is None
    # 价格可读但不符的待发送行（时间缺失）→ 仍拒绝（价格冲突不放行）
    bad = _rows(_strip_words(
        _row_words("0020S6", "300", "14", "52", "42", 220, price="18.00"),
        time=True))
    assert _match_row(bad, SPEC, baseline=()) is None


def test_verify_clicked_row_true_when_pending_buttons_removed(monkeypatch):
    """点击后同行指纹仍在但操作列按钮消失（已发送 OCR 读不出）→ 判定已发送。"""
    full = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    hit = full[0]
    c = TdxSignalConfirmer(timeout=0.2)
    monkeypatch.setattr(
        c, "_read_rows",
        lambda _w, **_kw: _rows(_strip_words(
            _row_words("0020S6", "300", "14", "52", "42", 220), buttons=True)))
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    assert c._verify_clicked_row(_win(), hit) is True


# ---------------------------------------- 2026-12-15 批量确认（三档推送模式）


SPEC_B = SignalSpec(code6="603171", direction="buy", volume=2500,
                    price=38.14, sent_at=datetime(2026, 12, 15, 9, 35, 44))


def _row_b(y=170):
    return _row_words("603171", "2500", "09", "35", "44", y,
                      direction="买入", name="税友股份", price="38.14")


def _sent_words(*args, **kwargs):
    """已发送行：去掉『发送/取消』按钮，操作列写回『已发送』。"""
    y = args[5] if len(args) > 5 else kwargs.get("y", 70)
    return _strip_words(_row_words(*args, **kwargs), buttons=True) + [
        ("已发送", 677, y, 40, 11)]


def test_match_batch_rows_matches_distinct_rows_and_rejects_conflict():
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    matched = _match_batch_rows(rows, [SPEC, SPEC_B], baseline=())
    assert len(matched) == 2
    assert matched[0].code == "002056" and matched[1].code == "603171"
    assert id(matched[0]) != id(matched[1])
    # 两个 spec 完全同形（同代码/方向/量/价/时间）→ 同一行被两笔命中 → 歧义丢弃
    matched2 = _match_batch_rows(rows, [SPEC, SPEC], baseline=())
    assert matched2 == {}


def test_all_send_queue_precheck_requires_empty_baseline_and_no_residual():
    """2026-12-28 判据：只看「队列基线为空 + 无残留」，不再要求逐行唯一定位。"""
    rows_ab = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    specs = [SPEC, SPEC_B]
    # 基线为空 + 两行都在本批 → 通过（不关心能否唯一匹配到 spec）
    ok, why = _all_send_queue_precheck(
        rows_ab, specs, baseline=(), baseline_state=QUEUE_BASELINE_EMPTY)
    assert ok is True and "2 笔" in why and "不要求逐行定位" in why
    # 只读出一行、另一行 OCR 没读出来 → 仍然通过（旧判据在这里会拒绝）
    only_one = _rows(_row_words("0020S6", "300", "14", "52", "42", 70))
    ok_one, why_one = _all_send_queue_precheck(
        only_one, specs, baseline=(), baseline_state=QUEUE_BASELINE_EMPTY)
    assert ok_one is True and "可读待发送行 1 行" in why_one
    # 推送前队列已有历史待发送行 → 一律不点底栏『全部发送』
    ok2, why2 = _all_send_queue_precheck(
        rows_ab, specs, baseline=(), baseline_state=QUEUE_BASELINE_RESIDUAL)
    assert ok2 is False and "基线非空" in why2
    # 当前帧里存在「推送前就已在」的待发送行（指纹命中基线）→ 残留 → 不通过
    sent = _rows(_sent_words("600841", "20500", "09", "30", "44", 270,
                             direction="买入", name="动力新科", price="4.79"))
    old_pending = _rows(_row_words("600841", "20500", "09", "30", "44", 270,
                                   direction="买入", name="动力新科", price="4.79"))
    base = tuple(_row_fingerprint(r) for r in old_pending)
    ok3, why3 = _all_send_queue_precheck(
        list(rows_ab) + list(old_pending), specs, baseline=base,
        baseline_state=QUEUE_BASELINE_EMPTY)
    assert ok3 is False and "残留" in why3
    # 已发送/已取消的行不算待发送 → 不影响判定
    ok4, _ = _all_send_queue_precheck(
        list(rows_ab) + list(sent), specs, baseline=(),
        baseline_state=QUEUE_BASELINE_EMPTY)
    assert ok4 is True
    # 待发送行数多于本批笔数 → 必有残留 → 不通过
    ok5, why5 = _all_send_queue_precheck(
        list(rows_ab) + list(old_pending), [SPEC], baseline=(),
        baseline_state=QUEUE_BASELINE_EMPTY)
    assert ok5 is False and "多于本批" in why5
    # 窗口读不到任何待发送行（未入队/OCR 全盲）→ 不点（无从验证）
    ok6, why6 = _all_send_queue_precheck(
        _rows(_sent_words("0020S6", "300", "14", "52", "42", 70)), specs,
        baseline=(), baseline_state=QUEUE_BASELINE_EMPTY)
    assert ok6 is False and "未识别到待发送行" in why6


def test_all_send_queue_precheck_when_baseline_unknown_uses_stability():
    """基线没拍到（窗口刚建/空壳）→ 不再要求逐行时间可读，交连续两帧稳定判据。"""
    rows_ab = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    specs = [SPEC, SPEC_B]          # sent_at 14:52:42 / 09:35:44
    ok, why = _all_send_queue_precheck(
        rows_ab, specs, baseline=(), baseline_state=QUEUE_BASELINE_UNKNOWN)
    assert ok is True and "基线=unknown" in why and "连续两帧队列稳定" in why
    # 行时间读不出不再 fail-closed（2026-12-30 09:15 故障根因）
    blind = _rows(_row_words("0020S6", "300", "??", "??", "??", 70))
    assert blind[0].seconds is None
    ok_b, why_b = _all_send_queue_precheck(
        blind, [SPEC], baseline=(), baseline_state=QUEUE_BASELINE_UNKNOWN)
    assert ok_b is True and "时间全可读" in why_b
    # 但基线非空且残留行无法归属本引擎 → 仍 fail-closed
    stranger = _rows(_row_words("600841", "20500", "09", "10", "00", 270,
                                direction="买入", name="动力新科", price="4.79"))
    fp_s = _row_fingerprint(stranger[0])
    ok2, why2 = _all_send_queue_precheck(
        list(rows_ab) + list(stranger), specs, baseline=(fp_s,),
        baseline_state=QUEUE_BASELINE_RESIDUAL, owned_baseline=(),
        account_id="11297321")
    assert ok2 is False and "无法归属" in why2


def test_parse_all_send_cell_reads_split_chars_and_rejects_cancel():
    def _cells(chars, x0=649.0):
        out, x = [], x0
        for ch in chars:
            out.append(Cell(ch, x, 422.0, 11.5, 11.0))
            x += 11.5
        return out
    cell = _parse_all_send_cell(_cells("全部发送"))
    assert cell is not None and cell.text == "全部发送"
    assert 649.0 <= cell.cx <= 696.0 and abs(cell.cy - 427.5) <= 1.0
    assert _parse_all_send_cell(_cells("全部取消")) is None
    # 单个整词也能定位
    single = [Cell("全部发送", 650.0, 422.0, 46.0, 11.0)]
    assert _parse_all_send_cell(single) is not None


def _batch_confirmer(monkeypatch, rows, dump_dir=None, click_method="mouse",
                     after_click_rows=None, on_click_rows=None):
    """批量确认假窗口：_click 记录坐标；可选点击后切到「已发送」帧。

    ``on_click_rows(click_count)`` 可在每次点击后返回新帧（用于模拟行上移重定位）。
    """
    c = TdxSignalConfirmer(timeout=0.5, dump_dir=dump_dir)
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    state = {"rows": rows}
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: state["rows"])
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)
    clicks = []

    def _click(window, sx, sy, hit):
        clicks.append((sx, sy))
        if on_click_rows is not None:
            state["rows"] = on_click_rows(len(clicks))
        elif after_click_rows is not None and len(clicks) == 1:
            state["rows"] = after_click_rows
        return click_method

    monkeypatch.setattr(c, "_click", _click)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    return c, clicks


def test_confirm_batch_row_mode_clicks_each_row_with_refresh(monkeypatch, tmp_path):
    """row 档：每点一行后重读帧重定位，再点下一行『发送』，不碰底栏按钮。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    first_sent = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70),
                       _row_b())
    all_sent = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70),
                     _sent_words("603171", "2500", "09", "35", "44", 170,
                                 direction="买入", name="税友股份", price="38.14"))
    c, clicks = _batch_confirmer(
        monkeypatch, rows, dump_dir=str(tmp_path),
        on_click_rows=lambda n: first_sent if n == 1 else all_sent)
    c._locate_all_send_cell = lambda _w: pytest.fail("row 模式不得定位底栏按钮")
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="row")
    assert out.ok is True and out.mode_used == "row"
    assert [o.ok for o in out.per_spec] == [True, True]
    # 两笔各点一次，坐标分别是两行各自『发送』按钮中心
    assert len(clicks) == 2
    assert 670 <= clicks[0][0] <= 700 and 60 <= clicks[0][1] <= 90
    assert 670 <= clicks[1][0] <= 700 and 160 <= clicks[1][1] <= 190


def test_confirm_batch_row_repositions_after_row_shift(monkeypatch, tmp_path):
    """row 档：点击首行后剩余行整体上移 → 第二击必须用新 y 坐标，不串列。"""
    first = _rows(_row_words("0020S6", "300", "14", "52", "42", 70),
                  _row_b(y=170))
    # 首行点击后转『已发送』留在原 y=170，第二行整体上移到 y=70
    shifted = _rows(_sent_words("0020S6", "300", "14", "52", "42", 170),
                    _row_b(y=70))
    both_sent = _rows(_sent_words("0020S6", "300", "14", "52", "42", 170),
                      _sent_words("603171", "2500", "09", "35", "44", 70,
                                  direction="买入", name="税友股份",
                                  price="38.14"))
    c, clicks = _batch_confirmer(
        monkeypatch, first, dump_dir=str(tmp_path),
        on_click_rows=lambda n: shifted if n == 1 else both_sent)
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="row")
    assert out.ok is True and len(clicks) == 2
    assert 60 <= clicks[0][1] <= 90, "首击在首行 y≈70"
    assert 60 <= clicks[1][1] <= 90, "第二击用行上移后的新 y≈70，而非旧帧 y≈170"


def test_confirm_batch_auto_clicks_all_send_when_precheck_passes(monkeypatch, tmp_path):
    """auto 模式：整窗预检通过 + 定位到底栏『全部发送』→ 只点一次底栏按钮。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    sent_rows = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70),
                      _sent_words("603171", "2500", "09", "35", "44", 170,
                                  direction="买入", name="税友股份", price="38.14"))
    c, clicks = _batch_confirmer(monkeypatch, rows, dump_dir=str(tmp_path),
                                 after_click_rows=sent_rows)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="auto")
    assert out.ok is True and out.mode_used == "all"
    assert clicks == [(700.0, 437.0)]     # 只点一次底栏『全部发送』中心


def test_confirm_batch_auto_fail_closed_when_precheck_fails(
        monkeypatch, tmp_path):
    """auto 模式：窗口有残留待发送行 → 预检不通过 → fail-closed，绝不逐行点击。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b(),
                 _row_words("600841", "20500", "09", "30", "44", 270,
                            direction="买入", name="动力新科", price="4.79"))
    c, clicks = _batch_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    c._locate_all_send_cell = lambda _w: pytest.fail("预检不通过不得定位/点击底栏按钮")
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 0.6, baseline=(), mode="auto")
    assert out.ok is False and out.mode_used == "all"
    assert "fail-closed" in out.detail and "预检未通过" in out.detail
    assert clicks == [], "auto 预检失败绝不退回逐行坐标点击"


def test_confirm_batch_auto_fail_closed_when_all_send_unlocatable(
        monkeypatch, tmp_path):
    """auto 模式：预检通过但底栏 OCR 读不出『全部发送』→ fail-closed，不逐行点。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    c, clicks = _batch_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    c._locate_all_send_cell = lambda _w: None
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 0.6, baseline=(), mode="auto")
    assert out.ok is False and out.mode_used == "all"
    assert "fail-closed" in out.detail and "未能定位底栏" in out.detail
    assert clicks == []


def test_confirm_batch_auto_all_send_when_batch_exceeds_one_screen(monkeypatch,
                                                                  tmp_path):
    """26 笔只读出 3 行（一屏放不下）→ 仍点一次底栏『全部发送』，靠队列清空判成功。

    2026-12-28 实测回放：旧判据要求 26 行全部唯一定位，只认出 10~11 行 → 预检
    不通过 → 回退逐行点 → 只点出一部分导致丢单。新判据只看「基线为空 + 无残留」，
    点击后队列清空即判整批发出（不依赖逐行 OCR，也不依赖委托表回显）。
    """
    specs = [SignalSpec(code6="%06d" % (600000 + i), direction="buy",
                        volume=100 + i, price=10.0 + i,
                        sent_at=datetime(2026, 12, 28, 9, 35, 44))
             for i in range(26)]
    readable = _rows(
        _row_words("600000", "100", "09", "35", "44", 70, direction="买入",
                   name="甲", price="10.00"),
        _row_words("600001", "101", "09", "35", "44", 170, direction="买入",
                   name="乙", price="11.00"),
        _row_words("600002", "102", "09", "35", "44", 270, direction="买入",
                   name="丙", price="12.00"))
    after = _rows(_sent_words("600000", "100", "09", "35", "44", 70,
                              direction="买入", name="甲", price="10.00"))
    c, clicks = _batch_confirmer(monkeypatch, readable, dump_dir=str(tmp_path),
                                 after_click_rows=after)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        specs, is_submitted_list=[lambda: False] * 26,
        deadline=_time.time() + 3.0, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_EMPTY)
    assert out.mode_used == "all" and out.ok is True
    assert len(clicks) == 1, "整批只点一次底栏『全部发送』"
    assert clicks[0] == (700.0, 437.0)
    assert all(o.ok for o in out.per_spec) and len(out.per_spec) == 26
    assert "队列已清空" in out.detail and "26" in out.detail


def test_confirm_batch_auto_all_send_even_when_no_row_matches(monkeypatch,
                                                             tmp_path):
    """一行都没匹配上（真机 15 笔 0/15 现场）→ 仍点『全部发送』，靠队列清空判成功。"""
    specs = [SignalSpec(code6="%06d" % (600000 + i), direction="buy",
                        volume=100 + i, price=10.0 + i,
                        sent_at=datetime(2026, 12, 28, 9, 35, 44))
             for i in range(15)]
    # 代码全被 OCR 读错（与本批任何一笔都对不上）→ 逐行点路径无从下手
    readback = _rows(
        _row_words("688999", "888", "09", "35", "44", 70, direction="买入",
                   name="错", price="1.00"))
    after = _rows(_sent_words("688999", "888", "09", "35", "44", 70,
                              direction="买入", name="错", price="1.00"))
    c, clicks = _batch_confirmer(monkeypatch, readback, dump_dir=str(tmp_path),
                                 after_click_rows=after)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        specs, is_submitted_list=[lambda: False] * 15,
        deadline=_time.time() + 3.0, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_EMPTY)
    assert out.mode_used == "all" and out.ok is True
    assert len(clicks) == 1 and clicks[0] == (700.0, 437.0)
    assert all(o.ok for o in out.per_spec)


def test_confirm_batch_auto_queue_cleared_when_rows_removed(monkeypatch, tmp_path):
    """发送后客户端整表移除（行数从 n 变为 0）→ 仍判整批发出（连续两帧读空）。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    c, clicks = _batch_confirmer(monkeypatch, rows, dump_dir=str(tmp_path),
                                 after_click_rows=[])
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: False, lambda: False],
        deadline=_time.time() + 3.0, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_EMPTY)
    assert out.mode_used == "all" and out.ok is True
    assert len(clicks) == 1
    assert "队列已清空" in out.detail


def test_confirm_batch_auto_refuses_all_send_when_baseline_not_empty(
        monkeypatch, tmp_path):
    """推送前队列已有历史待发送行（基线非空）→ fail-closed，不点底栏也不逐行。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    c, clicks = _batch_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    c._locate_all_send_cell = lambda _w: pytest.fail(
        "队列基线非空时不得定位/点击底栏『全部发送』")
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 0.6, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_RESIDUAL)
    assert out.mode_used == "all" and out.ok is False
    assert "fail-closed" in out.detail and "基线非空" in out.detail
    assert clicks == [], "基线非空时绝不回退逐行点『发送』"


def test_confirm_batch_auto_fail_closed_when_queue_not_cleared(monkeypatch,
                                                              tmp_path):
    """点完『全部发送』队列仍未清空 → 不重复点底栏，也不退回逐行补点。"""
    pending = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    c, clicks = _batch_confirmer(monkeypatch, pending, dump_dir=str(tmp_path),
                                 after_click_rows=pending)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        [SPEC, SPEC_B], deadline=_time.time() + 0.6, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_EMPTY)
    assert out.mode_used == "all" and out.ok is False
    assert "队列仍有" in out.detail
    assert clicks == [(700.0, 437.0)], "只点一次底栏，绝不逐行补点"
    assert all(o.ok is False for o in out.per_spec)


def test_confirm_batch_single_spec_delegates_to_single_confirm(monkeypatch, tmp_path):
    """N==1 批次复用单笔 confirm（行为与串行模式逐字一致）。"""
    rows = _rows(_row_words("0020S6", "300", "14", "52", "42", 220))
    c, clicks = _fake_confirmer(monkeypatch, rows, dump_dir=str(tmp_path))
    state = {"n": 0}

    def _sub():
        state["n"] += 1
        return state["n"] >= 3

    out = c.confirm_batch([SPEC], is_submitted_list=[_sub],
                          deadline=_time.time() + 1.0, baseline=(), mode="row")
    assert out.ok is True and out.mode_used == "single"
    assert len(out.per_spec) == 1 and out.per_spec[0].ok is True
    assert len(clicks) == 2      # 与 test_confirm_clicks_and_waits_for_submission 同口径


# ---- 2026-12-30：归属残留先取消去重，再点一次『全部发送』 ----

def _row_words_acct(code, vol, hh, mm, ss, y, account="11297321",
                    direction="卖出", name="测试", price="17.05"):
    """带账号列的合成行（时间列右侧、代码列左侧的 8 位账号）。"""
    return [((account, *w[1:]) if w[0] == "28500208" else w)
            for w in _row_words(code, vol, hh, mm, ss, y,
                                direction=direction, name=name, price=price)]


def test_row_account_parses_between_time_and_code():
    rows = _rows(_row_words_acct("0020S6", "300", "14", "52", "42", 70))
    assert rows[0].account == "11297321"


def test_classify_residual_rows_owned_vs_stranger():
    old = _rows(_row_words_acct("600841", "20500", "09", "30", "44", 270,
                                direction="买入", name="动力新科", price="4.79"))
    fp_old = _row_fingerprint(old[0])
    owned, unknown = _classify_residual_rows(
        old, baseline=(fp_old,), owned_baseline=(fp_old,),
        account_id="11297321", baseline_state=QUEUE_BASELINE_EMPTY)
    assert len(owned) == 1 and not unknown
    # 行账号读出但与本引擎账号不一致 → 属他人单，绝不放行
    owned, unknown = _classify_residual_rows(
        old, baseline=(fp_old,), owned_baseline=(fp_old,),
        account_id="99999999", baseline_state=QUEUE_BASELINE_EMPTY)
    assert not owned and len(unknown) == 1
    # 未命中本引擎近期推送指纹 → 陌生残留
    owned, unknown = _classify_residual_rows(
        old, baseline=(fp_old,), owned_baseline=(),
        account_id="11297321", baseline_state=QUEUE_BASELINE_EMPTY)
    assert not owned and len(unknown) == 1


def test_all_send_queue_precheck_allows_owned_residual_and_refuses_stranger():
    old = _rows(_row_words_acct("600841", "20500", "09", "30", "44", 270,
                                direction="买入", name="动力新科", price="4.79"))
    fp_old = _row_fingerprint(old[0])
    rows_ab = _rows(_row_words_acct("0020S6", "300", "14", "52", "42", 70),
                    _row_words_acct("603171", "2500", "09", "35", "44", 170,
                                    direction="买入", name="税友股份",
                                    price="38.14"))
    specs = [SPEC, SPEC_B]
    # 归属残留：允许放『全部发送』，但预检文案必须提示先取消去重
    ok, why = _all_send_queue_precheck(
        list(rows_ab) + list(old), specs, baseline=(fp_old,),
        baseline_state=QUEUE_BASELINE_RESIDUAL,
        owned_baseline=(fp_old,), account_id="11297321")
    assert ok is True and "取消" in why
    # 陌生残留（非本引擎已推送）→ fail-closed
    ok2, why2 = _all_send_queue_precheck(
        list(rows_ab) + list(old), specs, baseline=(fp_old,),
        baseline_state=QUEUE_BASELINE_RESIDUAL,
        owned_baseline=(), account_id="11297321")
    assert ok2 is False and "无法归属" in why2


def test_confirm_batch_auto_cancels_owned_residual_before_all_send(
        monkeypatch, tmp_path):
    """归属残留先点『取消』去重，确认清干净后才点底栏『全部发送』一次。"""
    old = _rows(_row_words_acct("600841", "20500", "09", "30", "44", 270,
                                direction="买入", name="动力新科", price="4.79"))
    fp_old = _row_fingerprint(old[0])
    batch_rows = _rows(_row_words_acct("0020S6", "300", "14", "52", "42", 70),
                       _row_words_acct("603171", "2500", "09", "35", "44", 170,
                                       direction="买入", name="税友股份",
                                       price="38.14"))
    sent_rows = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70),
                      _sent_words("603171", "2500", "09", "35", "44", 170,
                                  direction="买入", name="税友股份",
                                  price="38.14"))
    c = TdxSignalConfirmer(timeout=0.5, dump_dir=str(tmp_path))
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    state = {"rows": list(batch_rows) + list(old), "clicks": []}
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: state["rows"])
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)
    monkeypatch.setattr(c, "_wait_queue_cleared", lambda *_a, **_kw: (True, 0))

    def _click(_window, sx, sy, _hit):
        state["clicks"].append((sx, sy))
        if len(state["clicks"]) == 1:
            state["rows"] = list(batch_rows)   # 残留行取消后从窗口消失
        else:
            state["rows"] = list(sent_rows)
        return "mouse"

    monkeypatch.setattr(c, "_click", _click)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(fp_old,), mode="auto",
        baseline_state=QUEUE_BASELINE_RESIDUAL,
        owned_baseline=(fp_old,), account_id="11297321")
    assert out.ok is True and out.mode_used == "all"
    assert len(state["clicks"]) == 2
    assert 720 <= state["clicks"][0][0] <= 750 and 265 <= state["clicks"][0][1] <= 285, \
        "首次应点残留行的『取消』按钮"
    assert state["clicks"][1] == (700.0, 437.0), "第二次才点底栏『全部发送』"


def test_confirm_batch_auto_refuses_all_send_when_residual_cancel_fails(
        monkeypatch, tmp_path):
    """归属残留取消失败（行仍在）→ fail-closed，不点『全部发送』也不逐行点。"""
    old = _rows(_row_words_acct("600841", "20500", "09", "30", "44", 270,
                                direction="买入", name="动力新科", price="4.79"))
    fp_old = _row_fingerprint(old[0])
    batch_rows = _rows(_row_words_acct("0020S6", "300", "14", "52", "42", 70),
                       _row_words_acct("603171", "2500", "09", "35", "44", 170,
                                       direction="买入", name="税友股份",
                                       price="38.14"))
    c = TdxSignalConfirmer(timeout=0.6, dump_dir=str(tmp_path))
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    state = {"rows": list(batch_rows) + list(old), "clicks": []}
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: state["rows"])
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)
    monkeypatch.setattr(c, "_click", lambda _w, sx, sy, _h: (
        state["clicks"].append((sx, sy)) or "mouse"))
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    c._locate_all_send_cell = lambda _w: pytest.fail(
        "归属残留取消失败时不得点底栏『全部发送』")
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(fp_old,), mode="auto",
        baseline_state=QUEUE_BASELINE_RESIDUAL,
        owned_baseline=(fp_old,), account_id="11297321")
    assert out.mode_used == "all" and out.ok is False
    assert "fail-closed" in out.detail
    assert state["clicks"] == [(739.5, 275.5)], \
        "仅点一次残留行『取消』；取消失败后既不点『全部发送』也不逐行点『发送』"


def test_confirm_batch_row_scrolls_for_offscreen_pending(monkeypatch, tmp_path):
    """row 档：只点中可视区行时向下滚动，继续定位并点剩余行（不再成批丢单）。"""
    first = _rows(_row_words_acct("0020S6", "300", "14", "52", "42", 70))
    first_sent = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70))
    second = _rows(_row_words_acct("603171", "2500", "09", "35", "44", 170,
                                   direction="买入", name="税友股份",
                                   price="38.14"))
    second_sent = _rows(_sent_words("603171", "2500", "09", "35", "44", 170,
                                    direction="买入", name="税友股份",
                                    price="38.14"))
    c = TdxSignalConfirmer(timeout=0.6, dump_dir=str(tmp_path))
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    state = {"rows": first, "clicks": [], "scrolls": 0}
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: state["rows"])

    def _scroll(_w, _r):
        state["scrolls"] += 1
        if state["scrolls"] == 1:
            state["rows"] = second
            return True
        return False

    def _click(_window, sx, sy, _hit):
        state["clicks"].append((sx, sy))
        state["rows"] = second_sent if len(state["clicks"]) >= 2 else first_sent
        return "mouse"

    monkeypatch.setattr(c, "_scroll_down", _scroll)
    monkeypatch.setattr(c, "_click", _click)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="row")
    assert out.ok is True and out.mode_used == "row"
    assert state["scrolls"] >= 1 and len(state["clicks"]) == 2
    assert [o.ok for o in out.per_spec] == [True, True]


def test_confirm_batch_auto_waits_for_stable_queue_and_ignores_unreadable_time(
        monkeypatch, tmp_path):
    """窗口首开基线 unknown + 1 行时间读不出：等连续两帧稳定后点一次『全部发送』。"""
    rows = _rows(_row_words("0020S6", "300", "??", "??", "??", 70), _row_b())
    assert rows[0].seconds is None
    sent_rows = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70),
                      _sent_words("603171", "2500", "09", "35", "44", 170,
                                  direction="买入", name="税友股份",
                                  price="38.14"))
    c, clicks = _batch_confirmer(monkeypatch, rows, dump_dir=str(tmp_path),
                                 after_click_rows=sent_rows)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_UNKNOWN)
    assert out.ok is True and out.mode_used == "all"
    assert clicks == [(700.0, 437.0)], "只点一次底栏『全部发送』，不退回逐行"


def test_confirm_batch_auto_does_not_click_before_queue_stabilizes(
        monkeypatch, tmp_path):
    """队列仍在增长（帧1→帧2 指纹不同）时不得提前点『全部发送』。"""
    r1 = _rows(_row_words("0020S6", "300", "14", "52", "42", 70))
    r2 = _rows(_row_words("0020S6", "300", "14", "52", "42", 70), _row_b())
    sent_rows = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70),
                      _sent_words("603171", "2500", "09", "35", "44", 170,
                                  direction="买入", name="税友股份",
                                  price="38.14"))
    c = TdxSignalConfirmer(timeout=0.8, dump_dir=str(tmp_path))
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    state = {"frames": 0, "clicks": [], "done": False}
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    monkeypatch.setattr(c, "_scroll_down", lambda _w, _r: False)

    def _read(_w, **_kw):
        state["frames"] += 1
        if state["done"]:
            return sent_rows
        return r2 if state["frames"] >= 2 else r1

    def _click(_w, sx, sy, _hit):
        state["clicks"].append((sx, sy))
        state["done"] = True
        return "mouse"

    monkeypatch.setattr(c, "_read_rows", _read)
    monkeypatch.setattr(c, "_click", _click)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_UNKNOWN)
    assert out.ok is True and out.mode_used == "all"
    assert state["frames"] >= 3, "至少读到连续两帧一致才点击"
    assert state["clicks"] == [(700.0, 437.0)]


def test_row_is_pending_when_send_button_ocr_missing():
    """2026-12-30 真机 50 笔：行尾『发送』全档漏读，仍须判为待发送。"""
    no_send = _rows(_row_words_no_send("0020S6", "300", "14", "52", "42", 70))
    assert no_send[0].send is None and no_send[0].cancel is not None
    assert _row_is_pending(no_send[0]) is True
    sent = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70))
    assert _row_is_pending(sent[0]) is False
    header = _rows([("编号", 30, 36, 20, 11), ("买卖", 600, 36, 20, 11)])
    assert _row_is_pending(header[0]) is False
    ok, why = _all_send_queue_precheck(
        no_send, [SPEC], baseline=(), baseline_state=QUEUE_BASELINE_EMPTY)
    assert ok is True and "可读待发送行 1 行" in why


def test_confirm_batch_auto_clicks_all_send_when_send_button_ocr_missing(
        monkeypatch, tmp_path):
    """OCR 全档漏读行尾『发送』→ 连续两帧指纹一致后仍点一次底栏『全部发送』。"""
    rows = _rows(_row_words_no_send("0020S6", "300", "14", "52", "42", 70),
                 _row_words_no_send("603171", "2500", "09", "35", "44", 170,
                                    direction="买入", name="税友股份",
                                    price="38.14"))
    sent_rows = _rows(_sent_words("0020S6", "300", "14", "52", "42", 70),
                      _sent_words("603171", "2500", "09", "35", "44", 170,
                                  direction="买入", name="税友股份",
                                  price="38.14"))
    c, clicks = _batch_confirmer(monkeypatch, rows, dump_dir=str(tmp_path),
                                 after_click_rows=sent_rows)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        [SPEC, SPEC_B], is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_UNKNOWN)
    assert out.ok is True and out.mode_used == "all"
    assert clicks == [(700.0, 437.0)], "只点一次底栏『全部发送』"


def _row_words_garbled_cancel(code, vol, hh, mm, ss, y, **kwargs):
    """真机 13:16 形态：行尾『发送』漏读、『已取消』被 OCR 读成「口|三」。"""
    words = _row_words_no_send(code, vol, hh, mm, ss, y, **kwargs)
    out = []
    for w in words:
        if w[0] == "取":
            out.append(("口",) + w[1:])
        elif w[0] == "消":
            out.append(("三",) + w[1:])
        else:
            out.append(w)
    return out


def test_all_send_precheck_excludes_garbled_history_by_batch_time_window():
    """历史已取消行 OCR 读成「口|三」→ 按本批时间窗排除，不误当待发送残留。"""
    history = _rows(*[_row_words_garbled_cancel("300100", "300", "13", "06", str(19 + i), 74 + 24 * i)
                      for i in range(12)])
    current = _rows(_row_words_no_send("000009", "1500", "13", "16", "05", 363),
                    _row_words_no_send("000039", "800", "13", "16", "05", 387))
    assert all(not _row_is_pending(r) for r in history), "历史已取消行不算待发送"
    assert all(_row_is_pending(r) for r in current), "本批行有『取消』按钮即待发送"
    ok, why = _all_send_queue_precheck(
        list(history) + list(current), [SPEC, SPEC_B],
        baseline=(), baseline_state=QUEUE_BASELINE_EMPTY)
    assert ok is True and "可读待发送行 2 行" in why


def test_confirm_batch_auto_clicks_all_send_with_garbled_history_rows(
        monkeypatch, tmp_path):
    """窗口累积历史已取消行（OCR 不可读）→ 仍点一次底栏『全部发送』且判清空。"""
    history = _rows(*[_row_words_garbled_cancel("300100", "300", "13", "06", str(19 + i), 74 + 24 * i)
                      for i in range(12)])
    current = _rows(_row_words_no_send("000009", "1500", "13", "16", "05", 363,
                                       direction="买入", name="中国宝安",
                                       price="6.49"),
                    _row_words_no_send("000039", "800", "13", "16", "06", 387,
                                       direction="买入", name="中集集团",
                                       price="11.46"))
    sent_current = _rows(_sent_words("000009", "1500", "13", "16", "05", 363,
                                     direction="买入", name="中国宝安",
                                     price="6.49"),
                         _sent_words("000039", "800", "13", "16", "06", 387,
                                     direction="买入", name="中集集团",
                                     price="11.46"))
    specs_now = [
        SignalSpec(code6="000009", direction="buy", volume=1500, price=6.49,
                   sent_at=datetime(2026, 12, 30, 13, 16, 5)),
        SignalSpec(code6="000039", direction="buy", volume=800, price=11.46,
                   sent_at=datetime(2026, 12, 30, 13, 16, 6)),
    ]
    c, clicks = _batch_confirmer(monkeypatch, list(history) + list(current),
                                 dump_dir=str(tmp_path),
                                 after_click_rows=list(history) + list(sent_current))
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    out = c.confirm_batch(
        specs_now, is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_UNKNOWN)
    assert out.ok is True and out.mode_used == "all"
    assert clicks == [(700.0, 437.0)], "只点一次底栏『全部发送』，不退回逐行"


def test_parse_bottom_label_distinguishes_send_and_cancel():
    """底栏 OCR 拆字识别：『全部发送』与『全部取消』严格区分，绝不互认。"""
    send_cells = [Cell(t, 680.0 + 10 * i, 430.0, 10.0, 14.0)
                  for i, t in enumerate("全部发送")]
    cancel_cells = [Cell(t, 680.0 + 10 * i, 430.0, 10.0, 14.0)
                    for i, t in enumerate("全部取消")]
    assert _parse_bottom_label(send_cells, "全部发送") is not None
    assert _parse_bottom_label(send_cells, "全部取消") is None
    assert _parse_bottom_label(cancel_cells, "全部取消") is not None
    assert _parse_bottom_label(cancel_cells, "全部发送") is None


def test_parse_bottom_label_survives_subpixel_cy_jitter():
    """2026-12-31 真机 50 笔实证：同排字框高差 0.1px 也不得打乱 x 顺序。

    旧实现按 (cy, x) 精确排序会把『部』(cy=427.45) 排到『全』(cy=427.55)
    之前，导致『全部发送』拼不出来、批量 fail-closed 全回 deferred。
    """
    bottom = [
        Cell("全", 649.2, 422.2, 10.8, 10.8),
        Cell("部", 660.0, 422.2, 12.8, 10.5),
        Cell("发", 673.2, 422.2, 11.2, 10.8),
        Cell("送", 685.2, 422.2, 11.2, 10.8),
        Cell("全", 723.5, 422.2, 11.0, 10.8),
        Cell("部", 734.0, 422.2, 12.8, 10.5),
        Cell("取", 747.2, 422.2, 11.5, 10.5),
        Cell("消", 759.5, 422.5, 10.8, 10.5),
    ]
    send = _parse_bottom_label(bottom, "全部发送")
    cancel = _parse_bottom_label(bottom, "全部取消")
    assert send is not None and abs(send.cx - 673.2) < 1.0
    assert cancel is not None and abs(cancel.cx - 747.2) < 1.0
    assert _parse_bottom_label(bottom[:4], "全部取消") is None


def test_snapshot_queue_baseline_clears_before_push(monkeypatch):
    """推送前清窗：一次底栏『全部取消』清空历史行 → cleared；定位不到则 fail-closed。"""
    win = WindowRef(100, "交易信号", (0, 0, 800, 500), True, True)
    history = _rows(_row_words_no_send("000009", "1500", "13", "06", "19", 70))
    c = TdxSignalConfirmer(timeout=0.5)
    monkeypatch.setattr(c, "_pick_window", lambda: win)
    monkeypatch.setattr(c, "_locate_all_cancel_cell",
                        lambda _w: Cell("全部取消", 680.0, 430.0, 40.0, 14.0))
    monkeypatch.setattr(c, "_locate_all_send_cell",
                        lambda _w: pytest.fail("推送前不得点『全部发送』"))
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    clicks = []

    state = {"rows": history}

    def _click(_w, sx, sy, _hit):
        clicks.append((sx, sy))
        state["rows"] = []          # 点『全部取消』后窗口待发送队列清空
        return "mouse"

    monkeypatch.setattr(c, "_click", _click)
    monkeypatch.setattr(c, "_read_rows", lambda _w, **_kw: state["rows"])
    prints, st = c.snapshot_queue_baseline()
    assert st == QUEUE_BASELINE_CLEARED and prints == ()
    assert clicks == [(700.0, 437.0)], "只点一次底栏『全部取消』"

    # 定位不到「全部取消」→ 绝不盲点，返回 residual 走旧逐行安全路径
    clicks.clear()
    state["rows"] = history
    c._locate_all_cancel_cell = lambda _w: None
    prints2, st2 = c.snapshot_queue_baseline()
    assert st2 == QUEUE_BASELINE_RESIDUAL and prints2
    assert clicks == []


def test_confirm_batch_auto_cleared_skips_residual_cancel(monkeypatch, tmp_path):
    """推送前已清窗（cleared）→ 不做推送后归属分类/逐行取消，直接一次『全部发送』。"""
    rows = _rows(_row_words_no_send("000009", "1500", "13", "16", "05", 363,
                                    direction="买入", name="中国宝安",
                                    price="6.49"),
                 _row_words_no_send("000039", "800", "13", "16", "06", 387,
                                    direction="买入", name="中集集团",
                                    price="11.46"))
    sent_rows = _rows(_sent_words("000009", "1500", "13", "16", "05", 363,
                                  direction="买入", name="中国宝安",
                                  price="6.49"),
                      _sent_words("000039", "800", "13", "16", "06", 387,
                                  direction="买入", name="中集集团",
                                  price="11.46"))
    specs_now = [
        SignalSpec(code6="000009", direction="buy", volume=1500, price=6.49,
                   sent_at=datetime(2026, 12, 30, 13, 16, 5)),
        SignalSpec(code6="000039", direction="buy", volume=800, price=11.46,
                   sent_at=datetime(2026, 12, 30, 13, 16, 6)),
    ]
    c, clicks = _batch_confirmer(monkeypatch, rows, dump_dir=str(tmp_path),
                                 after_click_rows=sent_rows)
    c._locate_all_send_cell = lambda _w: Cell("全部发送", 680.0, 430.0, 40.0, 14.0)
    c._cancel_owned_residual_rows = lambda _w, _r: pytest.fail(
        "推送前已清窗，不得在推送后逐行取消残留")
    out = c.confirm_batch(
        specs_now, is_submitted_list=[lambda: True, lambda: True],
        deadline=_time.time() + 2.0, baseline=(), mode="auto",
        baseline_state=QUEUE_BASELINE_CLEARED,
        owned_baseline=(_row_fingerprint(rows[0]),), account_id="11297321")
    assert out.ok is True and out.mode_used == "all"
    assert clicks == [(700.0, 437.0)], "只点一次底栏『全部发送』"

    ok, why = _all_send_queue_precheck(
        rows, specs_now, baseline=(), baseline_state=QUEUE_BASELINE_CLEARED)
    assert ok is True and "推送前已清窗" in why
    ok_more, why_more = _all_send_queue_precheck(
        list(rows) * 2, specs_now, baseline=(),
        baseline_state=QUEUE_BASELINE_CLEARED)
    assert ok_more is False and "多于本批" in why_more
