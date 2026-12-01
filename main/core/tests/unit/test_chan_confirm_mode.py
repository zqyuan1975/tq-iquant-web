"""30 分钟确认口径 ``chan.confirm_mode``：last_bar（默认） / any_bar（可选）。

实盘与回测必须同一开关、同源判定：
  * 交换机唯一出口：``core.chan.chan_engine_runner.confirm_mode_cfg()``
    （读 config ``chan.confirm_mode``，非法值回落 last_bar）；
  * 回测：``chan_backtest_service._engine_config()`` → vendored 引擎
    ``run_portfolio_backtest(confirm_mode=...)`` → ``CodeMinute.confirm(mode=...)``；
  * 实盘：``run_intraday`` 只在 14:30 建单轮次带 ``confirm_mode``，
    子进程逐根判 10:00…14:30（首个成立根写 ``first_hit_bar``）。
两条链都不允许读 15:00 根、都不改成交窗口（14:31–14:50）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from core.chan import chan_engine_runner as runner
from core.chan.adapter import vendor_path
from core.chan.chan_engine_runner import SUBPROCESS_ENV
from core.chan.subproc import python_command

REPO_ROOT = Path(__file__).resolve().parents[4]


# ---------------------------------------------------------------- 交换机

def test_confirm_mode_default_is_last_bar(monkeypatch):
    """缺省/非法值都必须回落 last_bar：默认口径不得因新增开关而改变。"""
    monkeypatch.setattr("core.config.load_config", lambda *a, **k: {"chan": {}})
    assert runner.confirm_mode_cfg() == "last_bar"
    monkeypatch.setattr("core.config.load_config",
                        lambda *a, **k: {"chan": {"confirm_mode": "ANY_BAR"}})
    assert runner.confirm_mode_cfg() == "last_bar"
    monkeypatch.setattr("core.config.load_config",
                        lambda *a, **k: {"chan": {"confirm_mode": "any_bar"}})
    assert runner.confirm_mode_cfg() == "any_bar"
    monkeypatch.setattr("core.config.load_config", lambda *a, **k: {})
    assert runner.confirm_mode_cfg() == "last_bar"


def test_confirm_mode_synced_in_config_py_yaml_and_template():
    """三处配置同步：config.py 默认值 / config.yaml / packaging 模板。"""
    from core.config import _defaults
    assert _defaults()["chan"]["confirm_mode"] == "last_bar"
    for rel in ("config.yaml", "packaging/config.template.yaml"):
        p = REPO_ROOT / rel
        if not p.is_file():
            pytest.skip(f"{rel} 不存在（打包/精简部署）")
        text = p.read_text(encoding="utf-8")
        assert "confirm_mode: last_bar" in text, rel
    assert runner.CONFIRM_BARS[-1] == "14:30"
    assert "15:00" not in runner.CONFIRM_BARS


def test_backtest_engine_config_inherits_confirm_mode(monkeypatch):
    """回测口径由同一个开关注入引擎配置（不另设 backtest.confirm_mode）。"""
    from core.chan import chan_backtest_service as svc
    monkeypatch.setattr("core.config.load_config",
                        lambda *a, **k: {"chan": {"confirm_mode": "any_bar",
                                                  "backtest": {}}})
    cfg = svc._engine_config()
    assert cfg["confirm_mode"] == "any_bar"


# ---------------------------------------------------------------- 实盘判定链

_STUB_ENV = '''
import os
import pandas as pd

HIT = os.environ.get("STUB_HIT_BAR", "")
ROWS = os.environ.get("STUB_ROWS", "")


def load_kline_cache(code, period):
    if not ROWS:
        return None
    rows = json.loads(open(ROWS, encoding="utf-8").read())
    return pd.DataFrame(rows)
'''


def _build_stub_root(root: Path, rows_path: Path) -> None:
    """在临时目录里造一个「vendored 根」：data/tdx_client + core.chan 桩。"""
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "core").mkdir(parents=True, exist_ok=True)
    (root / "data" / "tdx_client.py").write_text(
        "import json\n" + _STUB_ENV, encoding="utf-8")
    (root / "data" / "__init__.py").write_text("", encoding="utf-8")
    (root / "core" / "__init__.py").write_text(
        "from .chan import min30_entry_check\n", encoding="utf-8")
    # 判据桩：只有「最后一根恰好是 HIT bar」才成立（模拟 bar 级判定语义）
    (root / "core" / "chan.py").write_text(
        "import os\n"
        "def min30_entry_check(df):\n"
        "    hit = os.environ.get('STUB_HIT_BAR', '')\n"
        "    last = ''\n"
        "    if len(df):\n"
        "        r = df.iloc[-1]\n"
        "        last = str(r['date'])[:10].replace('-', '') + str(r['second']).zfill(6)[:4]\n"
        "    ok = bool(hit) and last == hit\n"
        "    return {'entry_ok': ok, 'macd_golden_cross': ok, 'bottom_fractal': True,\n"
        "            'detail': ('金叉' if ok else '未金叉')}\n",
        encoding="utf-8")
    (root / "core" / "indicators.py").write_text(
        "def vol_ma(v, n):\n"
        "    return v.rolling(n).mean()\n"
        "def volume_ratio_vs(v, ma, i):\n"
        "    x = float(ma.iloc[i])\n"
        "    return float(v.iloc[i]) / x if x else 1.0\n",
        encoding="utf-8")


def _run_intraday_runner(cfg: dict, stub_hit: str, rows: list) -> dict:
    root = Path(tempfile.mkdtemp())
    rows_path = root / "rows.json"
    rows_path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    _build_stub_root(root, rows_path)
    script = root / "intraday_runner.py"
    script.write_text(runner._INTRADAY_RUNNER, encoding="utf-8")
    inp = root / "input.json"
    out = root / "output.json"
    payload = {"codes": ["000001"], "include_forming": False,
               "expected_bar": "14:30", "as_of": "2026-11-03", "bar": "14:30",
               "confirm_bars": list(runner.CONFIRM_BARS),
               "volume_shadow": {"enabled": True}, "out": str(out)}
    payload.update(cfg or {})
    inp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        python_command([str(script), str(root), str(inp), str(out)]),
        cwd=str(root), capture_output=True, text=True, timeout=120,
        env={**SUBPROCESS_ENV, "STUB_HIT_BAR": stub_hit,
             "STUB_ROWS": str(rows_path)},
        encoding="utf-8", errors="replace")
    assert proc.returncode == 0, proc.stderr[-3000:]
    return json.loads(out.read_text(encoding="utf-8"))


def _rows(last_bar: str = "14:30") -> list:
    """前一日 40 根 + 当日 9:31…14:30（按秒）；保证 ≥30 根且末根可指定。"""
    rows = []
    for i in range(40):
        rows.append({"date": "2026-11-02", "second": "%06d" % (93100 + i),
                     "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.05,
                     "volume": 1000})
    for mm in (1000, 1030, 1100, 1130, 1330, 1400, 1430):
        label = f"{mm // 100:02d}:{mm % 100:02d}"
        rows.append({"date": "2026-11-03", "second": "%04d00" % mm,
                     "open": 10.0, "high": 10.1, "low": 9.9,
                     "close": 10.6 if label < last_bar else 10.2, "volume": 1000})
    return rows


def test_live_any_bar_uses_first_hit_bar():
    """any_bar：首个成立根留档，判定集合只到 14:30（15:00 永不参与）。"""
    out = _run_intraday_runner({"confirm_mode": "any_bar"}, "202611031030", _rows())
    row = out["rows"][0]
    assert row["entry_ok"] is True
    assert row["first_hit_bar"] == "10:30"
    assert row["hit_bars"] == ["10:30"]
    assert row["checked_bars"] == list(runner.CONFIRM_BARS)
    assert "15:00" not in row["checked_bars"]


def test_live_any_bar_ignores_15_bar_only():
    """只有 15:00 那根成立 → any_bar 也不得入场（15:00 不参与交易）。"""
    out = _run_intraday_runner({"confirm_mode": "any_bar"}, "202611031500", _rows())
    row = out["rows"][0]
    assert row["entry_ok"] is False
    assert row["first_hit_bar"] is None
    assert "15:00" not in (row["checked_bars"] or [])


def test_live_last_bar_default_unchanged():
    """默认 last_bar：只看 14:30 那根，不产出 first_hit_bar。"""
    out = _run_intraday_runner({"confirm_mode": "last_bar"}, "202611031030", _rows())
    row = out["rows"][0]
    assert row["entry_ok"] is False            # 10:30 成立也不算
    assert "first_hit_bar" not in row
    out2 = _run_intraday_runner({"confirm_mode": "last_bar"}, "202611031430", _rows())
    assert out2["rows"][0]["entry_ok"] is True


def test_live_any_bar_still_gated_by_1430_freshness():
    """缓存最后一根不是 14:30 → 仍记 stale（不拿 10:30 的成立去建单）。"""
    rows = [r for r in _rows() if r["second"] != "143000"]
    out = _run_intraday_runner({"confirm_mode": "any_bar"}, "202611031030", rows)
    row = out["rows"][0]
    assert row["status"] == "stale_bar"
    assert row["entry_ok"] is False


# ---------------------------------------------------------------- 回测判定链

_PROBE = r'''
import json, tempfile
from backtest.minute_provider import MinuteProvider, CONFIRM_BARS

tmp = tempfile.mkdtemp()
mins = day_minutes()
DAY, PREV = "2026-11-09", "2026-11-06"

def build(day, px=10.0):
    rows = []
    for mm in mins:
        hh, mi = f"{mm//60:02d}:{mm%60:02d}".split(":")
        rows.append((day, f"{hh}:{mi}", px, px, px, px, round(px * 100, 2), 100))
    return rows

rows = build(PREV) + build(DAY)
for extra in ("2026-10-29", "2026-10-30", "2026-11-02", "2026-11-03", "2026-11-04"):
    rows = rows + build(extra)
write_lc1(tmp, "600919", rows)
p = MinuteProvider(tmp)
cm = p.get("600919")

import core.chan as _chan
seen = {}
def _all_ok(frame):
    seen["labels"] = seen.get("labels", []) + [str(frame["date"].iloc[-1])]
    return {"entry_ok": True, "detail": "stub"}
_chan.min30_entry_check = _all_ok
c_any = cm.confirm(DAY, mode="any_bar")
out = {"hit_bar": c_any.get("hit_bar"), "hits": c_any.get("hits"),
       "checked": c_any.get("checked_bars"),
       "max_label": max(seen["labels"]), "n_calls": len(seen["labels"])}

# 只有 13:30 那根成立 → hit_bar 必须精确到那一根
seen.clear()
def _only_1330(frame):
    last = str(frame["date"].iloc[-1])
    ok = last.endswith(" 13:30")
    return {"entry_ok": ok, "detail": "stub"}
_chan.min30_entry_check = _only_1330
c2 = cm.confirm(DAY, mode="any_bar")
out["hit_1330"] = c2.get("hit_bar")
out["hits_1330"] = c2.get("hits")

# 默认口径（last_bar）不受影响：只判一根、无 hit_bar 字段
seen.clear()
_chan.min30_entry_check = _all_ok
c3 = cm.confirm(DAY)
out["last_bar_hit"] = c3.get("hit_bar")
out["last_bar_calls"] = len(seen["labels"])
out["last_bar_last"] = seen["labels"][-1]
out["confirm_bars"] = list(CONFIRM_BARS)
print(json.dumps(out, ensure_ascii=False))
'''

_LC1_HELPER = r'''
import json, os, struct
from pathlib import Path

def lc1_rec(day, hhmm, o, h, l, c, amount, volume):
    y, mo, dd = int(day[:4]), int(day[5:7]), int(day[8:10])
    hh, mi = int(hhmm[:2]), int(hhmm[3:])
    date_code = (y - 2004) * 2048 + mo * 100 + dd
    return struct.pack("<HHfffffII", date_code, hh * 60 + mi,
                       o, h, l, c, amount, int(volume), 0)

def write_lc1(root, code, rows):
    market = "sh" if str(code)[0] in ("6", "9") else "sz"
    d = Path(root) / market / "minline"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{market}{code}.lc1"
    p.write_bytes(b"".join(lc1_rec(*r) for r in rows))
    return str(p)

def day_minutes():
    out = []
    for mm in range(9 * 60 + 31, 11 * 60 + 31):
        out.append(mm)
    for mm in range(13 * 60 + 1, 15 * 60 + 1):
        out.append(mm)
    return out
'''


@pytest.fixture(scope="module")
def backtest_probe() -> dict:
    root = str(vendor_path())
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "probe.py")
        Path(path).write_text(_LC1_HELPER + "\n" + _PROBE, encoding="utf-8")
        proc = subprocess.run(
            python_command([path]), cwd=root, capture_output=True, text=True,
            timeout=600, env={**SUBPROCESS_ENV, "PYTHONPATH": root},
            encoding="utf-8", errors="replace")
        assert proc.returncode == 0, proc.stderr[-3000:]
        lines = [ln for ln in (proc.stdout or "").strip().splitlines()
                 if ln.startswith("{")]
        assert lines, proc.stdout[-2000:]
        return json.loads(lines[-1])


def test_backtest_any_bar_takes_first_hit_and_never_reads_1500(backtest_probe):
    assert backtest_probe["hit_bar"] == "10:00"
    assert backtest_probe["checked"] == list(backtest_probe["confirm_bars"])
    assert backtest_probe["max_label"] == "2026-11-09 14:30"
    assert backtest_probe["n_calls"] == len(backtest_probe["confirm_bars"])


def test_backtest_any_bar_hit_bar_is_the_confirming_bar(backtest_probe):
    assert backtest_probe["hit_1330"] == "13:30"
    assert backtest_probe["hits_1330"] == ["13:30"]


def test_backtest_last_bar_default_unchanged(backtest_probe):
    """默认口径仍只判 14:30 那一根（一次调用、无 hit_bar 字段）。"""
    assert backtest_probe["last_bar_hit"] is None
    assert backtest_probe["last_bar_calls"] == 1
    assert backtest_probe["last_bar_last"] == "2026-11-09 14:30"
