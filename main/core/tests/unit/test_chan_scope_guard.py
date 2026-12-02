"""缠论链路防串护栏 + 数据下限显式化（代码级拦截，不靠文档约定）。

拦两件事：
1. **口径独立**：缠论链路（票池/三步选股/30 分钟判定/纪律/复盘）不得 import 平台
   其他选股模块（`core.selection` 等）。护栏约束的是代码引用，不要求页面展示差异；
   缠论的筛选口径由 ``chan_scope.SCOPE`` 自述，不列对照项。
2. **数据下限**：日线 60 根 / 30 分钟 30 根必须与 vendored 引擎实际使用的数字一致，
   一旦 vendor 改了数字、平台没同步，这个测试就会红。
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

from core.chan import chan_scope

CORE = Path(__file__).resolve().parents[2]          # main/core
CHAN = CORE / "chan"
VENDOR = CORE.parent / "vendor" / "chan_v12"

#: 禁止出现在缠论链路的模块（前缀匹配）
FORBIDDEN_MODULES = ("core.selection", "core.screener", "core.screening",
                     "core.conditions", "core.xuangu")


def _enclosing_func(tree: ast.AST) -> dict:
    parent = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            cur, name = node, None
            while cur in parent:
                cur = parent[cur]
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = cur.name
                    break
            out[id(node)] = name
    return out


def _imports(path: Path):
    """产出 (module, enclosing_func) —— 只认真实 import，不认注释/文档字符串。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    funcs = _enclosing_func(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            yield (node.module or ""), funcs.get(id(node))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, funcs.get(id(node))


def _violations(paths) -> list:
    """扫描给定文件里的越界引用。"""
    out = []
    for path in paths:
        for module, func in _imports(path):
            if not any(module == m or module.startswith(m + ".") for m in FORBIDDEN_MODULES):
                continue
            out.append(f"{path.name}:{func or '<module>'} → {module}")
    return out


def test_chan_chain_never_imports_selection_gates():
    violations = _violations(sorted(CHAN.glob("*.py")))
    assert not violations, "缠论链路引用了其他选股模块（口径必须独立）：" + "；".join(violations)

    # 没有任何「披露豁免」通道：对照阈值函数已移除，页面只展示缠论自有口径
    text = (CHAN / "chan_universe_service.py").read_text(encoding="utf-8")
    assert "_selection_thresholds" not in text


def test_guard_detects_synthetic_violation(tmp_path):
    """护栏不是空转：构造一个越界文件，必须被拦下。"""
    fake = tmp_path / "chan_fake_screen.py"
    fake.write_text("from core.selection import engine\nMIN_FLOAT_MV = 20.0\n",
                    encoding="utf-8")
    assert _violations([fake]), "护栏没有拦住合成的越界引用"


def test_scope_declares_independence_without_contrast_items():
    scope = chan_scope.SCOPE
    assert scope["independent_of_selection"] is True
    # 口径声明只讲缠论自己怎么筛，不再列其他模块的闸门做对照
    assert "forbidden_selection_gates" not in scope
    dumped = json.dumps(scope, ensure_ascii=False)
    for word in ("条件选股", "流通市值", "次新365天", "流通市值20亿"):
        assert word not in dumped, f"口径声明仍含对照项：{word}"
    assert "总市值分档" in scope["pool_rule"] and "不设次新剔除" in scope["pool_rule"]


def test_data_limits_match_vendored_engine():
    """平台声明的下限必须与 vendored 引擎实际判据一致（改一处就红）。"""
    screening = (VENDOR / "strategy" / "screening.py").read_text(encoding="utf-8")
    assert chan_scope.DAILY_MIN_BARS == 60
    assert screening.count("< 60") >= 2, "vendored 买点判据不再是 60 根，平台口径需同步"

    runner = (CHAN / "chan_engine_runner.py").read_text(encoding="utf-8")
    assert chan_scope.MIN30_MIN_BARS == 30
    assert "len(df) < 30" in runner, "30 分钟下限不再是 30 根，平台口径需同步"

    limits = chan_scope.data_limits()
    assert limits["daily_min_bars"] == 60 and limits["min30_min_bars"] == 30
