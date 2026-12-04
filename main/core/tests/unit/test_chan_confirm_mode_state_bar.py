"""``state_bar`` / ``alive_bar`` 两种新增口径（2026-12-04）。

背景：``min30_entry_check`` 的金叉判的是**当根上穿**（事件），所以 ``last_bar``
等于「金叉必须恰好落在 14:30 那一根」，全市场命中率约 1.8%（金叉落点约 1/15
撞上指定根），实际运行中几乎永不触发。本次新增两种口径：

  * ``state_bar``：14:30 那根按**状态**判（``dif[-1] > dea[-1]``，金叉后未死叉）；
  * ``alive_bar``：盘中出现过「当根金叉 + 底分型」，且 14:30 收线时仍是金叉状态
    + 底分型（对应「成立→消失→又成立，只要 14:30 还成立」）。

本用例锁住三件事：
  1. 四口径登记 + 非法值 fail-closed 回落 ``last_bar``；
  2. **单一出口**：``chan_engine_runner.confirm_mode_cfg()`` 与
     ``chan_confirm_mode.mode()`` 恒等（复盘切换＝实盘继承，不允许各配一份）；
  3. 判据语义（vendored 子进程，合成 K 线）：
     - 金叉发生在更早 → ``last_bar``/``any_bar`` 不成立、``state_bar`` 成立；
     - 盘中命中且尾盘仍成立 → ``any_bar`` 与 ``alive_bar`` 都成立；
     - 盘中命中但尾盘死叉 → ``any_bar`` 成立而 ``alive_bar`` **不**成立。

vendored 与平台 ``core`` 同名，必须在 vendor 目录下用子进程导入（与
``test_chan_bi_direction.py`` 同做法）。
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from core.chan import chan_confirm_mode as cm
from core.chan.adapter import vendor_path


# ---------------------------------------------------------------- 1. 登记与热读

def test_describe_lists_four_modes():
    d = cm.describe()
    assert d["options"] == ["last_bar", "any_bar", "state_bar", "alive_bar"]
    assert len(d["modes"]) == 4
    assert sum(1 for m in d["modes"] if m["current"]) == 1
    assert d["inherited_by_live"] is True
    assert d["scope_note"]


def test_mode_falls_back_on_illegal(monkeypatch):
    monkeypatch.setattr(cm, "_chan_cfg", lambda: {"confirm_mode": "nonsense"})
    assert cm.mode() == "last_bar"
    monkeypatch.setattr(cm, "_chan_cfg", lambda: {})
    assert cm.mode() == "last_bar"
    monkeypatch.setattr(cm, "_chan_cfg", lambda: {"confirm_mode": "STATE_BAR"})
    assert cm.mode() == "last_bar"          # 大小写不宽容：非法即回落
    monkeypatch.setattr(cm, "_chan_cfg", lambda: {"confirm_mode": "state_bar"})
    assert cm.mode() == "state_bar"


def test_set_mode_rejects_unknown():
    with pytest.raises(ValueError):
        cm.set_mode(None, "foo", "tester", "x")


# ---------------------------------------------------------------- 2. 单一出口

def test_single_source_with_engine_runner():
    """复盘（含历史重算）/ 实盘 14:30 / 回测都经同一出口，取值必须恒等。"""
    from core.chan.chan_engine_runner import confirm_mode_cfg, valid_confirm_mode

    assert confirm_mode_cfg() == cm.mode()
    for m in cm.MODES:
        assert valid_confirm_mode(m) == m
    assert valid_confirm_mode("") is None
    assert valid_confirm_mode("bad") is None


# ---------------------------------------------------------------- 3. 判据语义

_SCRIPT = r'''
import json
import numpy as np
import pandas as pd
from backtest.minute_provider import CodeMinute
from core.chan import min30_entry_check, min30_state_check

LABELS = ["10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30"]


def frame(closes, day="2026-06-01"):
    n = len(closes)
    rows = []
    for i, c in enumerate(closes):
        d = "2026-05-29" if i < n - 7 else day
        lb = LABELS[i - (n - 7)] if i >= n - 7 else LABELS[i % 7]
        rows.append({"date": "%s %s" % (d, lb), "open": c, "high": c * 1.004,
                     "low": c * 0.996, "close": c, "volume": 1e6})
    return pd.DataFrame(rows)


BASE = list(np.linspace(22, 15, 45))
# state_only 需要「金叉在前一日已成立」：前段反弹把 DIF 抬到 DEA 上方，本日只
# 小幅震荡 → 本日 7 根都不出现当根上穿（any_bar 全 False），末根仍是金叉状态。
PRE_RALLY = list(np.linspace(22, 15, 40)) + [15.3, 15.6, 15.9, 16.1, 16.2]
SHAPES = {
    "state_only": (PRE_RALLY, [16.2, 16.1, 15.95, 16.0, 16.15, 16.35, 16.55]),
    "alive_ok": (BASE, [15.0, 14.6, 14.9, 15.6, 16.2, 16.8, 17.4]),
    "cross_then_die": (BASE, [14.8, 15.8, 17.2, 18.5, 16.0, 12.5, 10.0]),
}
out = {}
for name, (head, tail) in SHAPES.items():
    df = frame(list(head) + list(tail))
    cm_ = CodeMinute(code="000001", path="x", bars30=df)
    res = {}
    for m in ("last_bar", "any_bar", "state_bar", "alive_bar"):
        r = cm_.confirm("2026-06-01", "14:30", mode=m)
        res[m] = {"ok": bool(r.get("entry_ok")), "hits": r.get("hit_bars"),
                  "end_state": r.get("end_state_ok"),
                  "end_golden": r.get("end_golden_state"),
                  "detail": str(r.get("detail"))[:120]}
    st = min30_state_check(df)
    ev = min30_entry_check(df)
    res["_fn"] = {"state_ok": bool(st["entry_ok"]),
                  "golden_state": bool(st["golden_state"]),
                  "just_crossed": bool(st["just_crossed"]),
                  "event_ok": bool(ev["entry_ok"]),
                  "event_cross": bool(ev["macd_golden_cross"])}
    out[name] = res
print(json.dumps(out))
'''


@pytest.fixture(scope="module")
def shapes():
    r = subprocess.run([sys.executable, "-c", _SCRIPT], cwd=vendor_path(),
                       capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_state_bar_accepts_persistent_golden_state(shapes):
    """金叉发生在更早：last_bar/any_bar 不成立，state_bar 成立。"""
    s = shapes["state_only"]
    assert s["last_bar"]["ok"] is False
    assert s["any_bar"]["ok"] is False
    assert s["state_bar"]["ok"] is True
    assert s["_fn"]["golden_state"] is True
    assert s["_fn"]["just_crossed"] is False      # 状态成立但不是当根金叉
    assert s["_fn"]["event_ok"] is False          # 事件口径不成立
    assert s["alive_bar"]["ok"] is False          # 当日盘中没出现「当根金叉」


def test_alive_bar_true_when_cross_intraday_and_holds(shapes):
    s = shapes["alive_ok"]
    assert s["any_bar"]["ok"] is True
    assert s["alive_bar"]["ok"] is True
    assert s["alive_bar"]["end_state"] is True
    assert s["alive_bar"]["hits"]


def test_alive_bar_false_when_dead_cross_by_1430(shapes):
    """口径核心：盘中成立过，但 14:30 已死叉 → any_bar 买、alive_bar 不买。"""
    s = shapes["cross_then_die"]
    assert s["any_bar"]["ok"] is True
    assert s["state_bar"]["ok"] is False
    assert s["alive_bar"]["ok"] is False
    assert s["alive_bar"]["hits"]
    assert s["alive_bar"]["end_golden"] is False
    assert "不成立" in s["alive_bar"]["detail"]


def test_mode_invariants(shapes):
    """不变量：last_bar ⇒ state_bar；alive_bar ⇒ any_bar 且 state_bar。"""
    for name, s in shapes.items():
        if s["last_bar"]["ok"]:
            assert s["state_bar"]["ok"], name
        if s["alive_bar"]["ok"]:
            assert s["any_bar"]["ok"], name
            assert s["state_bar"]["ok"], name
