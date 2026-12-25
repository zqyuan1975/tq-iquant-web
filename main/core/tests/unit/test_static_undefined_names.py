"""静态门禁：``main/`` 下不得存在「未定义名」（回归 2026-12-25 实盘 500）。

背景：``build_engine`` 里新增的 PIT 分支引用了 ``portfolio_pool_ids`` 但没 import。
该分支只有 ``pool_pit_enabled=True`` 才走到，而当时没有一条用例走这条路 →
三条实盘会话启动全部 500，pytest 全绿。语法/导入层面一切"看起来正常"，
只有执行到那一行才会 NameError。

本文件把这类错误固化成 pytest 门禁：AST 能解析、但引用处**模块级与所在函数
作用域内均无任何绑定**的名字，直接报红。

为什么不用 pyflakes/ruff：``main/pyproject.toml`` 的 dev 依赖只有
nuitka/pytest，环境里也没装任何 lint 工具（``importlib.util.find_spec`` 实测
全为 None）。为一道门禁新增运行时依赖不合适，故用标准库 ``ast`` 实现一个
**只报未定义名**的最小检查器。

口径（宁可漏报，不可误报）：
- 只报「整片名字从未被定义」——这正是会 500 的那一类；不做未使用导入、
  未使用变量、未达代码等检查；
- 函数作用域内的绑定按**扁平**口径收集（同一函数内任何位置的赋值/import/
  循环目标/with as/except as/解包/海象都算已绑定），因此不会误报"先引用后
  赋值"；推导式变量与 lambda 参数也并入所在函数作用域（同为宽松方向）；
- 类体是独立作用域，方法体**看不到**类体绑定（与 Python 语义一致）；
- 模块级 ``from x import *`` 无法静态解析 → 整文件跳过（本仓库当前 0 处）；
- 真正合法但静态不可判的写法（惰性导入再导出、``globals()`` 动态注入等）
  用 ``_WHITELIST`` 逐条列名 + 写明原因，并断言白名单不得残留失效条目。
"""
from __future__ import annotations

import ast
import builtins
from pathlib import Path

import pytest


#: ``main/`` 根（本文件 = main/core/tests/unit/xxx.py）
_MAIN_ROOT = Path(__file__).resolve().parents[3]
#: 仓库根（白名单键按 ``main/...`` 显示）
_REPO_ROOT = _MAIN_ROOT.parent


def _rel(path: Path) -> str:
    return path.resolve().relative_to(_REPO_ROOT).as_posix()


#: 不扫描的目录（键为路径片段，值为原因）
_EXCLUDED_DIR_PARTS = {
    ".venv": "虚拟环境，第三方代码不归本仓库维护",
    "node_modules": "Node 依赖",
    "__pycache__": "字节码缓存",
    # 与 main/pyproject.toml 的 pytest norecursedirs 同口径：技能包原样副本，
    # 自带顶层 core/data/strategy 导入路径，一致性由 test_vendor_sync.py 守护。
    "vendor": "技能包原样副本（自带同名 core 包），其一致性由 test_vendor_sync.py 守护",
}

#: 模块/类/函数级隐式存在的名字（解释器注入，无需绑定）
_IMPLICIT_NAMES = frozenset({
    "__file__", "__name__", "__doc__", "__package__", "__spec__", "__loader__",
    "__builtins__", "__path__", "__all__", "__annotations__", "__dict__",
    "__qualname__", "__module__", "__class__", "__debug__",
})

_BUILTIN_NAMES = frozenset(dir(builtins)) | _IMPLICIT_NAMES

#: 显式白名单：``("main/相对路径", "未定义名"): 原因``。
#: 只允许"静态不可判定但合法"的写法，不得为绿而放行真正的未定义名。
_WHITELIST: dict[tuple[str, str], str] = {}


# ---------------------------------------------------------------------------
# 最小未定义名检查器
# ---------------------------------------------------------------------------
def _arg_names(args: ast.arguments, out: set) -> None:
    for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
        out.add(a.arg)
    if args.vararg is not None:
        out.add(args.vararg.arg)
    if args.kwarg is not None:
        out.add(args.kwarg.arg)


def _type_param_names(node, out: set) -> None:
    """PEP 695 ``def f[T]`` / ``class C[T]`` 的类型参数（3.12+）。"""
    for tp in getattr(node, "type_params", None) or ():
        name = getattr(tp, "name", None)
        if isinstance(name, str) and name:
            out.add(name)


def _bind(node, out: set) -> None:
    """收集 ``node`` 子树内绑定的名字（不进入嵌套函数/类体）。"""
    if isinstance(node, ast.Name):
        if isinstance(node.ctx, ast.Store):
            out.add(node.id)
        return
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        # 名字绑定在外层；装饰器/默认值/注解里的**绑定**（如 ``ids=lambda p: ...``
        # 的 p）也属于外层，故一并按宽松口径收集，避免误报装饰器里的 lambda 参数。
        out.add(node.name)
        _type_param_names(node, out)
        for dec in node.decorator_list:
            _bind(dec, out)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _bind(node.args, out)
            if node.returns is not None:
                _bind(node.returns, out)
        else:
            for base in node.bases:
                _bind(base, out)
            for kw in node.keywords:
                _bind(kw, out)
        return
    if isinstance(node, ast.Lambda):
        _arg_names(node.args, out)
        _bind(node.body, out)
        return
    if isinstance(node, ast.arguments):
        _arg_names(node, out)
        return
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        # 推导式变量按宽松口径并入所在作用域（不区分 3.x 推导式自带 scope）
        for gen in node.generators:
            _bind(gen.target, out)
            _bind(gen.iter, out)
            for cond in gen.ifs:
                _bind(cond, out)
        _bind(node.elt, out)
        return
    if isinstance(node, ast.DictComp):
        for gen in node.generators:
            _bind(gen.target, out)
            _bind(gen.iter, out)
            for cond in gen.ifs:
                _bind(cond, out)
        _bind(node.key, out)
        _bind(node.value, out)
        return
    if isinstance(node, ast.Import):
        for alias in node.names:
            out.add(alias.asname or alias.name.split(".")[0])
        return
    if isinstance(node, ast.ImportFrom):
        for alias in node.names:
            if alias.name != "*":
                out.add(alias.asname or alias.name)
        return
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        out.update(node.names)
        return
    if isinstance(node, ast.ExceptHandler):
        if node.name:
            out.add(node.name)
    elif isinstance(node, ast.MatchAs):
        if node.name:
            out.add(node.name)
    elif isinstance(node, ast.MatchStar):
        if node.name:
            out.add(node.name)
    elif isinstance(node, ast.MatchMapping):
        if node.rest:
            out.add(node.rest)
    elif isinstance(node, ast.TypeAlias):
        # ``type X = ...``：X 是 Store 名字
        _bind(node.name, out)
        return
    for child in ast.iter_child_nodes(node):
        _bind(child, out)


def _bindings(nodes) -> set:
    out: set = set()
    for node in nodes:
        _bind(node, out)
    return out


def _has_star_import(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(
                alias.name == "*" for alias in node.names):
            return True
    return False


class _UndefinedNameChecker:
    """遍历作用域树，报告「本作用域及所有外层作用域都没有绑定」的 Name 引用。"""

    def __init__(self, filename: str):
        self.filename = filename
        self.violations: list = []  # [(lineno, name)]

    # -- 作用域 ------------------------------------------------------------
    def check_scope(self, body, outer_visible: frozenset, params=(),
                    is_class: bool = False) -> None:
        bindings = set(params) | _bindings(body)
        visible = frozenset(outer_visible | bindings)
        loads: list = []
        nested: list = []
        for stmt in body:
            self._collect(stmt, loads, nested)
        for lineno, name in loads:
            if name not in visible and name not in _BUILTIN_NAMES:
                self.violations.append((lineno, name))
        # 类体不是"外层作用域"：类里的方法/嵌套类看不到类体绑定（与 Python 语义
        # 一致——只有模块/函数/推导式才是 enclosing scope）。
        child_outer = outer_visible if is_class else visible
        for node in nested:
            if isinstance(node, ast.ClassDef):
                self.check_scope(
                    node.body, child_outer,
                    params=_type_param_names_of(node), is_class=True)
                continue
            params = _type_param_names_of(node)
            _arg_names(node.args, params)
            self.check_scope(node.body, child_outer, params=params)

    # -- 引用收集 ----------------------------------------------------------
    def _collect(self, node, loads: list, nested: list) -> None:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                loads.append((node.lineno, node.id))
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # 装饰器 / 默认值 / 注解 / 返回注解属于**外层**作用域
            for dec in node.decorator_list:
                self._collect(dec, loads, [])
            for default in list(node.args.defaults) + [
                    d for d in node.args.kw_defaults if d is not None]:
                self._collect(default, loads, [])
            for a in (list(node.args.posonlyargs) + list(node.args.args)
                      + list(node.args.kwonlyargs)):
                if a.annotation is not None:
                    self._collect(a.annotation, loads, [])
            for extra in (node.args.vararg, node.args.kwarg):
                if extra is not None and extra.annotation is not None:
                    self._collect(extra.annotation, loads, [])
            if node.returns is not None:
                self._collect(node.returns, loads, [])
            nested.append(node)
            return
        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                self._collect(dec, loads, [])
            for base in node.bases:
                self._collect(base, loads, [])
            for kw in node.keywords:
                self._collect(kw, loads, [])
            nested.append(node)
            return
        for child in ast.iter_child_nodes(node):
            self._collect(child, loads, nested)


def _type_param_names_of(node) -> set:
    out: set = set()
    _type_param_names(node, out)
    return out


def check_source(source, filename: str = "<source>") -> list:
    """返回 ``[(lineno, name)]``（空列表 = 无未定义名）。语法错误原样抛出。"""
    tree = ast.parse(source, filename=filename)
    if _has_star_import(tree):
        return []
    # ``global X`` + 赋值可在函数内创建模块级全局（运行时才存在）。这类名字按
    # "模块级已绑定"处理：否则会误报「只有某个入口函数跑过才存在」的全局缓存。
    global_declared = {
        name for node in ast.walk(tree) if isinstance(node, ast.Global)
        for name in node.names
    }
    checker = _UndefinedNameChecker(filename)
    checker.check_scope(tree.body, frozenset(), params=global_declared)
    return sorted(set(checker.violations))


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------
def _iter_module_files() -> list:
    files = []
    for path in sorted(_MAIN_ROOT.rglob("*.py")):
        parts = set(path.relative_to(_MAIN_ROOT).parts)
        if parts & set(_EXCLUDED_DIR_PARTS):
            continue
        files.append(path)
    return files


_SCAN_CACHE: dict = {}


def _scan_all() -> dict:
    """``{相对路径: [(行号, 名字)]}``（只保留有命中的文件），进程内缓存一次。"""
    if "result" not in _SCAN_CACHE:
        found: dict = {}
        for path in _iter_module_files():
            rel = _rel(path)
            try:
                violations = check_source(path.read_bytes(), str(path))
            except SyntaxError as exc:  # 语法错误不混进未定义名报告
                raise AssertionError("%s 无法解析：%s" % (rel, exc)) from exc
            if violations:
                found[rel] = violations
        _SCAN_CACHE["result"] = found
    return _SCAN_CACHE["result"]


def test_no_undefined_names():
    """全仓库一次扫描（≈900 个模块），一条用例聚合报错，红时逐条给文件/行/名字。"""
    found = _scan_all()
    unexplained = []
    for rel, violations in sorted(found.items()):
        for lineno, name in violations:
            if (rel, name) not in _WHITELIST:
                unexplained.append("%s:%d  %s" % (rel, lineno, name))
    assert not unexplained, (
        "以下引用处无任何绑定（执行到该行必 NameError；本仓库用例不一定走到）：\n  "
        + "\n  ".join(unexplained)
    )


def test_whitelist_entries_still_needed():
    """白名单不得残留失效条目：缺陷修好/代码删掉后必须同步删原因，否则会掩盖新问题。"""
    seen = {
        (rel, name)
        for rel, violations in _scan_all().items()
        for _lineno, name in violations
    }
    stale = sorted(set(_WHITELIST) - seen)
    assert not stale, (
        "白名单条目已不再命中（对应代码已修复/删除），请删除并说明：\n%s"
        % "\n".join("  %s :: %s（%s）" % (rel, name, _WHITELIST[(rel, name)])
                    for rel, name in stale)
    )


def test_checker_flags_undefined_name():
    """检查器自检：真缺陷必须报（否则门禁静默失效）。"""
    src = (
        "def build(depth):\n"
        "    if depth:\n"
        "        return missing_helper(1)\n"
        "    return None\n"
    )
    assert check_source(src) == [(3, "missing_helper")]


def test_checker_accepts_legal_patterns():
    """检查器自检：合法写法不得误报（否则会被迫加白名单放行真问题）。"""
    src = (
        "import os\n"
        "from typing import Optional\n"
        "TYPE_CHECKING = True\n"
        "if TYPE_CHECKING:\n"
        "    import json\n"
        "try:\n"
        "    import orjson as fast\n"
        "except ImportError:\n"
        "    fast = None\n"
        "MODULE_CONST = 1\n"
        "\n"
        "\n"
        "def lazy():\n"
        "    from core.config import load_config\n"
        "    return load_config()\n"
        "\n"
        "\n"
        "def closure(a, *args, **kwargs):\n"
        "    total = a\n"
        "    for i in args:\n"
        "        total += i\n"
        "    for k, v in kwargs.items():\n"
        "        total += v\n"
        "    pairs = [(x, y) for x in range(3) for y in range(2)]\n"
        "    return [item for item in pairs if item], os.sep, MODULE_CONST, total\n"
        "\n"
        "\n"
        "class Holder:\n"
        "    attr = 1\n"
        "\n"
        "    def method(self, value=None):\n"
        "        with open('x') as fh:\n"
        "            data = fh.read()\n"
        "        try:\n"
        "            raise ValueError('x')\n"
        "        except ValueError as exc:\n"
        "            self.note = str(exc)\n"
        "        fn = lambda q: q + 1\n"
        "        return (data, value, fn(self.attr), Optional, fast, json)\n"
        "\n"
        "\n"
        "def nested_scope():\n"
        "    outer = 1\n"
        "\n"
        "    def inner():\n"
        "        return outer\n"
        "\n"
        "    return inner()\n"
    )
    assert check_source(src) == []


def test_scan_covers_repo_modules():
    """扫描范围护栏：真的扫到了 main/ 下的业务代码（而不是空集合）。"""
    rels = [_rel(p) for p in _iter_module_files()]
    assert len(rels) > 300, "扫描到的模块数异常偏少：%d" % len(rels)
    assert any(r.startswith("main/core/services/") for r in rels)
    assert not any("/.venv/" in r or "/vendor/" in r for r in rels)
