"""缠论链路防串护栏 + 数据下限显式化（代码级拦截，不靠文档约定）。

拦两件事：
1. **口径独立**：缠论链路（票池/三步选股/30 分钟判定/纪律/复盘）不得 import 平台
   条件选股的闸门模块（`core.selection` 等）。唯一的例外是 `chan_universe_service`
   的「口径对照」工具函数 `_selection_thresholds()`——它只读一个数字用于页面披露，
   不允许进入任何筛选/判定路径；白名单在这里写死，加新函数就会被拦下。
2. **数据下限**：日线 60 根 / 30 分钟 30 根必须与 vendored 引擎实际使用的数字一致，
   一旦 vendor 改了数字、平台没同步，这个测试就会红。
"""
from __future__ import annotations

import ast
from pathlib import Path

from core.chan import chan_scope

CORE = Path(__file__).resolve().parents[2]          # main/core
CHAN = CORE / "chan"
VENDOR = CORE.parent / "vendor" / "chan_v12"

#: 禁止出现在缠论链路的模块（前缀匹配）
FORBIDDEN_MODULES = ("core.selection", "core.screener", "core.screening",
                     "core.conditions", "core.xuangu")

#: 允许 import core.selection 的「披露专用」函数（chan_universe_service 内）
DISCLOSURE_WHITELIST = {("chan_universe_service.py", "_selection_thresholds")}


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
    """扫描给定文件里的越界引用（白名单除外）。"""
    out = []
    for path in paths:
        for module, func in _imports(path):
            if not any(module == m or module.startswith(m + ".") for m in FORBIDDEN_MODULES):
                continue
            if (path.name, func) in DISCLOSURE_WHITELIST:
                continue
            out.append(f"{path.name}:{func or '<module>'} → {module}")
    return out


def test_chan_chain_never_imports_selection_gates():
    violations = _violations(sorted(CHAN.glob("*.py")))
    assert not violations, "缠论链路引用了条件选股闸门（口径必须独立）：" + "；".join(violations)


def test_guard_detects_synthetic_violation(tmp_path):
    """护栏不是空转：构造一个越界文件，必须被拦下。"""
    fake = tmp_path / "chan_fake_screen.py"
    fake.write_text("from core.selection import engine\nMIN_FLOAT_MV = 20.0\n",
                    encoding="utf-8")
    assert _violations([fake]), "护栏没有拦住合成的越界引用"


def test_selection_import_is_confined_to_disclosure():
    """core.selection 只允许出现在披露函数里，且该函数不得被判定路径调用。"""
    hits = []
    for path in sorted(CHAN.glob("*.py")):
        for module, func in _imports(path):
            if any(module == m or module.startswith(m + ".") for m in FORBIDDEN_MODULES):
                hits.append((path.name, func))
    assert hits, "预期至少有一处披露用途的对照读取"
    assert set(hits) <= DISCLOSURE_WHITELIST, f"越界引用：{set(hits) - DISCLOSURE_WHITELIST}"

    # 披露函数只能被 pool_status（接口披露）调用，不得进入判定/候选/建单路径
    text = (CHAN / "chan_universe_service.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    callers = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                        and sub.func.id == "_selection_thresholds"):
                    callers.add(node.name)
    assert callers <= {"pool_status"}, f"对照阈值被非披露函数使用：{callers}"


def test_scope_declares_independence():
    scope = chan_scope.SCOPE
    assert scope["independent_of_selection"] is True
    assert scope["forbidden_selection_gates"] == list(chan_scope.FORBIDDEN_SELECTION_GATES)
    assert "流通市值20亿" in scope["forbidden_selection_gates"]
    assert "次新365天" in scope["forbidden_selection_gates"]


def test_v12_source_fingerprint_matches_vendor():
    """页面展示的 _v1.2 出处指纹必须与 vendor 实际文件一致（否则展示的哈希就是假的）。"""
    import hashlib

    path = VENDOR / "strategy" / "three_step.py"
    data = path.read_bytes()
    src = chan_scope.V12_SOURCE
    assert len(data) == src["bytes"]
    assert hashlib.sha256(data).hexdigest()[:16] == src["sha256_prefix"]
    assert src["byte_identical"] is True
    assert "scripts\\strategy\\three_step.py" in src["external_path"]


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
