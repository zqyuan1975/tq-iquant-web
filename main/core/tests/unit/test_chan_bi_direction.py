"""`find_bi` 方向与笔链连续性回归（2026-12-02）。

背景：上证复盘报告曾出现「日线最近一笔为向上笔（3610→3585）」——顶分型
低于前一个底分型时，旧实现仍按「分型类型相反」建笔，产生方向倒挂的笔，
并让后续 `find_zhongshu` 取到数月前的高位中枢。本用例用合成 K 线锁住：

1. 任何笔都必须满足「向上笔终点 > 起点、向下笔终点 < 起点」；
2. 相邻两笔必须首尾相接（``end_idx == 下一笔 start_idx``）；
3. 反向分型不成立时跳过，随后更极端的同向分型应**延长上一笔**而不是新开一笔。

vendored 与平台 `core` 同名，必须在 vendor 目录下用子进程导入（与
``test_chan_v12_alignment.py`` 同做法）。
"""
from __future__ import annotations

import json
import subprocess
import sys

from core.chan.adapter import vendor_path

_SCRIPT = r'''
import json
import pandas as pd
from core.chan import find_bi

# 分型序列：底100 -> 顶120 -> 底98 -> 顶97.4（低于底98，旧实现会建成倒挂向上笔）
# -> 底85（比底98更极端，应延长 120→98 这一笔）-> 顶105
bars = [
    (101.0, 100.5), (101.0, 100.5), (100.8, 100.0), (102, 101), (104, 103),
    (106, 105), (108, 107), (110, 109), (114, 113), (118, 117), (120, 119),
    (117, 116), (115, 114), (113, 112), (111, 110), (109, 108), (107, 106),
    (105, 104), (103, 98), (103, 99), (101, 99.5), (100, 98.5), (99, 97.5),
    (98, 96.5), (97, 95.5), (96.5, 95.6), (97.4, 96.0), (96.8, 95.2), (96, 94),
    (95, 93), (94, 92), (93, 91), (92, 90.5), (91, 89.5), (90, 85.0), (91.5, 85.5),
    (92, 86), (93, 88), (94, 90), (95, 92), (96, 94), (98, 96), (105, 101), (103, 100),
]
df = pd.DataFrame({
    "date": [f"2026-01-{i + 1:02d}" for i in range(len(bars))],
    "open": [(h + l) / 2 for h, l in bars],
    "high": [h for h, l in bars],
    "low": [l for h, l in bars],
    "close": [(h + l) / 2 for h, l in bars],
    "volume": [1e6] * len(bars),
    "amount": [1e8] * len(bars),
})
bi = find_bi(df)
out = {
    "n": len(bi),
    "inverted": [x for x in bi
                 if (x["type"] == "up" and x["end_price"] <= x["start_price"])
                 or (x["type"] == "down" and x["end_price"] >= x["start_price"])],
    "chain_break": [(i, bi[i]["end_idx"], bi[i + 1]["start_idx"])
                    for i in range(len(bi) - 1)
                    if bi[i]["end_idx"] != bi[i + 1]["start_idx"]],
    "bi": [(x["type"], x["start_idx"], x["end_idx"],
            round(x["start_price"], 2), round(x["end_price"], 2)) for x in bi],
}
print(json.dumps(out))
'''


def test_find_bi_direction_and_chain():
    r = subprocess.run([sys.executable, "-c", _SCRIPT], cwd=vendor_path(),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])

    assert not out["inverted"], f"存在方向倒挂的笔：{out['inverted']}"
    assert not out["chain_break"], f"笔画链不连续：{out['chain_break']}"
    # 底98 之后的顶 97.4 不成立笔；底85 把 120→98 延长为 120→85。
    assert out["bi"] == [
        ["up", 2, 10, 100.0, 120.0],
        ["down", 10, 34, 120.0, 85.0],
        ["up", 34, 42, 85.0, 105.0],
    ], out["bi"]
