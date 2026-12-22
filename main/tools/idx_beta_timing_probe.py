"""基准转强时 7/3 -> 9/1 动态提 beta 探针（只读试算，T-1 信号 T 日生效）。

卫星腿口径与 idx_dynamic_satellite_probe.py 一致：
TQ 不复权动量1/2/3号并集 + hybrid 退出，单票目标 2%，事件驱动增量买入。
基准为 000905（market_20210101_20261218.pkl['bench']）。
"""
import json
import pickle
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import idx_dynamic_satellite_probe as p

CACHE = Path(__file__).resolve().parent.parent / "data" / "idx_enh_cache"


def load_series(start="2021-01-01", end="2026-12-18"):
    sig = json.loads((CACHE / "tq_momentum_signals_2021.json").read_text(encoding="utf-8"))
    codes, dates, O, C = p.load_prices_none(start, end)
    eq = p.simulate(O, C, p.map_signals(sig, codes, dates, None), "hybrid")["eq"]
    mk = pickle.load(open(CACHE / "market_20210101_20261218.pkl", "rb"))
    b = mk["bench"].copy()
    b.index = pd.to_datetime(b.index)
    br = np.array([float(b.get(pd.Timestamp(d), np.nan)) for d in dates])
    br = pd.Series(br).ffill().bfill().to_numpy()
    bret = np.r_[0.0, br[1:] / br[:-1] - 1]
    sret = np.r_[0.0, np.diff(eq) / eq[:-1]]
    df = pd.DataFrame({"date": pd.to_datetime(dates), "b": br, "br": bret, "sr": sret})
    return df


def build_signals(df: pd.DataFrame) -> dict:
    c = pd.Series(df["b"].to_numpy(), index=df["date"])
    ma5, ma20, ma60 = c.rolling(5).mean(), c.rolling(20).mean(), c.rolling(60).mean()
    mom20 = c.pct_change(20)
    wk = c.resample("W-FRI").last()
    dif = wk.ewm(span=12, adjust=False).mean() - wk.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    wk_gold = (dif > dea).reindex(c.index, method="ffill").fillna(False)

    raw = {
        "ma20>ma60": (c > ma20) & (ma20 > ma60),
        "close>ma60": c > ma60,
        "mom20>5%": mom20 > 0.05,
        "mom20>10%": mom20 > 0.10,
        "缠论近似-强势": (c > ma5) & (ma5 > ma20),  # 000905 指数无成交量，量比条件退化为恒真
        "缠论近似-偏强以上": c > ma20,
        "周线MACD多头": wk_gold,
        "趋势+动量": (c > ma60) & (mom20 > 0.05),
    }
    # 全部右移 1 日：T-1 收盘判定，T 日生效
    return {k: s.shift(1).fillna(False).to_numpy(dtype=bool) for k, s in raw.items()}


def evaluate(df: pd.DataFrame, name: str, strong: np.ndarray | None):
    n = len(df)
    if strong is None:
        wb = np.full(n, 0.7)
        sw = np.zeros(n, dtype=bool)
    else:
        wb = np.where(strong, 0.9, 0.7)
        sw = strong
    rb, rs = df["br"].to_numpy(), df["sr"].to_numpy()
    rp = wb * rb + (1 - wb) * rs
    eb = np.cumprod(1 + rb)
    ep = np.cumprod(1 + rp)
    ae = np.cumprod(1 + (rp - rb))
    yrs = (df["date"].iloc[-1] - df["date"].iloc[0]).days / 365.25
    act = (ep[-1] ** (1 / yrs) - 1) - (eb[-1] ** (1 / yrs) - 1)
    te = np.std(rp - rb, ddof=1) * np.sqrt(252)
    dd = ep / np.maximum.accumulate(ep) - 1
    add = ae / np.maximum.accumulate(ae) - 1
    beta = np.cov(rp, rb)[0, 1] / np.var(rb)
    up2 = rb > 0.02
    roll20 = pd.Series(df["b"].to_numpy()).pct_change(20).to_numpy().copy()
    roll20[:20] = np.nan
    surge = roll20 > 0.10
    bear = (df["date"] >= "2026-07-06") & (df["date"] <= "2026-12-18")
    d = {
        "名称": name,
        "转强占比": float(sw.mean()),
        "切换次数": int(np.sum(sw[1:] != sw[:-1])),
        "累计": float(ep[-1] - 1),
        "主动年化": float(act),
        "TE": float(te),
        "IR": float(act / te) if te > 0 else np.nan,
        "beta": float(beta),
        "MDD": float(dd.min()),
        "超额MDD": float(add.min()),
        "涨>2%日均超额": float(np.mean(rp[up2] - rb[up2])),
        "涨>2%正超额占比": float(np.mean(rp[up2] > rb[up2])),
        "急涨窗口超额": float(np.prod(1 + rp[surge]) - np.prod(1 + rb[surge])),
        "空头期超额": float(np.prod(1 + rp[bear]) - np.prod(1 + rb[bear])),
    }
    yearly = {}
    tmp = df.assign(rp=rp, rb=rb, y=df["date"].dt.year)
    for y, g in tmp.groupby("y"):
        yearly[str(y)] = float(np.prod(1 + g["rp"]) - np.prod(1 + g["rb"]))
    d["分年度超额"] = yearly
    return d


def main():
    df = load_series()
    sigs = build_signals(df)
    rows = [evaluate(df, "固定7/3", None), evaluate(df, "固定9/1", np.ones(len(df), dtype=bool))]
    for k, s in sigs.items():
        rows.append(evaluate(df, f"7/3→9/1 | {k}", s))
    out = pd.DataFrame(rows)
    cols = ["名称", "转强占比", "切换次数", "累计", "主动年化", "TE", "IR", "beta",
            "MDD", "超额MDD", "涨>2%日均超额", "涨>2%正超额占比", "急涨窗口超额", "空头期超额"]
    pd.set_option("display.width", 240)
    pd.set_option("display.max_columns", 20)
    print(out[cols].to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\n=== 分年度超额 ===")
    for r in rows:
        print(r["名称"], " ".join(f"{y}:{v:+.2%}" for y, v in r["分年度超额"].items()))
    (CACHE / "idx_beta_timing_probe_2021.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
