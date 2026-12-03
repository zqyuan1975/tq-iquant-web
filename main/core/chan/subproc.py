"""缠论子进程的解释器命令：源码态与封装态（Nuitka standalone）通用。

封装态的 ``sys.executable`` 指向构建机的 python.exe（安装目录里并没有这个文件），
真正能执行的是 ``sys.argv[0]``，也就是本程序 exe。历史实现直接拼
``sys.executable``，在封装版会变成「再启动一个平台主实例」——子进程参数被桌面壳
忽略，于是主窗口里又套出一个新的平台窗口（用户实测：点缠论复盘后套娃）。

所以缠论所有子进程统一走 :func:`python_command`：

- 源码态：``[python.exe, ...args]``；
- 封装态：``[<本程序.exe>, "--py-subproc", ...args]``，由 desktop.py 分派成
  ``python ...args`` 的等价执行。

**封装态禁止 ``-c`` / ``-m``**（2026-12-01 实证）：Nuitka 的 self-execution 保护
会在进入我们的 Python 代码之前就拦下这两个参数并直接退出——

    Error, the program tried to call itself with '-c' argument: 'import json...'
    （exit=2，``--py-subproc`` 分派根本没机会执行）

因此内联脚本一律先落成临时 ``.py`` 文件，再以「脚本路径」形式交给
``--py-subproc``（:func:`inline_script`），参数照旧走 argv。

**封装态还要绕开 Nuitka 的内置模块表**（2026-12-01 实测验明）：standalone 把平台
``core`` 编译进 exe，并注册在 ``sys.meta_path`` 的 ``nuitka_module_loader``（位于
``PathFinder`` **之前**）。于是子进程里 ``import core`` 永远命中平台包，vendor 根
目录即使排在 ``sys.path[0]`` 也无效 → vendored ``from core.indicators import …``
报 ``ModuleNotFoundError: No module named 'core.indicators'``。所以在封装态，每个
vendored 入口都先经 :func:`vendor_command` 套一层 :func:`bootstrap_script`：在
``sys.meta_path`` 最前面插一个只对 ``core/data/strategy/backtest`` 生效的
PathFinder 转发器，让同名顶层包解析到 vendored 源码。
"""
from __future__ import annotations

import atexit
import contextlib
import os
import sys
import tempfile
import threading
from typing import Iterator, Optional, Sequence

from core.config import is_frozen_app

SUBPROC_FLAG = "--py-subproc"

#: 封装态禁用：Nuitka 会在 Python 代码之前拦截这两个参数
FORBIDDEN_FROZEN_FLAGS = ("-c", "-m")

#: 与 vendored 同名、会被平台包抢占的顶层包名
SHADOWED_PACKAGES = ("core", "data", "strategy", "backtest")


def python_command(args: Sequence[str]) -> list:
    """构造「用本平台 Python 执行 args」的子进程命令行。"""
    argv = [str(a) for a in args]
    if is_frozen_app():
        if argv and argv[0] in FORBIDDEN_FROZEN_FLAGS:
            raise RuntimeError(
                f"封装态不允许用 {argv[0]} 启动 Python 子进程：Nuitka 的 "
                f"self-execution 保护会在进入 Python 前拦截该参数并 exit 2"
                f"（Error, the program tried to call itself with "
                f"'{argv[0]}' argument）。请改用 chan.subproc.inline_script() "
                f"把内联代码落成临时脚本，再以脚本路径调用。")
        return [sys.argv[0], SUBPROC_FLAG, *argv]
    return [sys.executable, *argv]


_BOOTSTRAP_CODE = '''\
"""封装态 vendored 入口引导（由 core.chan.subproc 自动生成，请勿手改）。

argv 约定：``<vendor_root> <target_script> [args...]``。
作用：①切到 vendor 根目录并前置 sys.path；②在 sys.meta_path 最前面插入转发器，
让 core/data/strategy/backtest 解析到 vendored 源码（否则命中编译进 exe 的平台包）；
③按 python 语义 ``runpy.run_path`` 目标脚本，sys.argv 还原成 ``[script, *args]``。
"""
import importlib.machinery
import os
import runpy
import sys

SHADOWED = ("core", "data", "strategy", "backtest")


class _VendorFirstFinder:
    """接管同名顶层包及其子模块：一律转交给 vendor 根目录的 PathFinder。

    必须连**子模块**一起接管（2026-12-01 实测）：封装态下 Nuitka 把平台 ``core``
    注册在 ``sys.meta_path`` 的 ``nuitka_module_loader``（排在 ``PathFinder`` 前）。
    只接管顶层 ``core`` 时，``core`` 会正确解析到 vendor，但随后的 ``core.chan``
    仍被 Nuitka 的内置模块表抢走 → ``ImportError: cannot import name 'find_bi'
    from 'core.chan' (…/core/chan/__init__.py)``。
    """

    def __init__(self, root):
        self.root = root

    def find_spec(self, fullname, path=None, target=None):
        parts = fullname.split(".")
        if parts[0] not in SHADOWED:
            return None
        # 父级目录一律按 vendor 根目录推算（不信任调用方传来的 path：那可能是
        # 平台包的 __path__），从而保证同名命名空间整棵子树都落在 vendor 内。
        base = os.path.join(self.root, *parts[:-1]) if len(parts) > 1 else self.root
        return importlib.machinery.PathFinder.find_spec(fullname, [base])


def _bootstrap(root):
    root = os.path.abspath(root)
    os.chdir(root)
    sys.path.insert(0, root)
    sys.meta_path.insert(0, _VendorFirstFinder(root))
    for name in [n for n in list(sys.modules) if n.split(".")[0] in SHADOWED]:
        sys.modules.pop(name, None)
    importlib.invalidate_caches()


def main():
    if len(sys.argv) < 3:
        sys.stderr.write("vendor bootstrap: 需要 <vendor_root> <script> [args...]\\n")
        return 2
    root, target = sys.argv[1], sys.argv[2]
    args = sys.argv[3:]
    _bootstrap(root)
    script = os.path.abspath(target)
    if not os.path.isfile(script):
        sys.stderr.write("vendor bootstrap: 脚本不存在 %s\\n" % script)
        return 2
    sys.argv = [script, *args]
    sys.path.insert(0, os.path.dirname(script))
    runpy.run_path(script, run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

_BOOTSTRAP_PATH: Optional[str] = None
_BOOTSTRAP_LOCK = threading.Lock()


def bootstrap_script() -> str:
    """封装态引导脚本的落盘路径（进程内复用一份，退出时删除）。

    创建过程加锁：并发调用曾出现同一瞬间生成两个
    ``chan_vendor_boot_*.py``（随后一个被 atexit 删掉、另一个残留在 %TEMP%）。
    """
    global _BOOTSTRAP_PATH
    with _BOOTSTRAP_LOCK:
        if _BOOTSTRAP_PATH and os.path.isfile(_BOOTSTRAP_PATH):
            return _BOOTSTRAP_PATH
        fd, path = tempfile.mkstemp(prefix="chan_vendor_boot_", suffix=".py", text=True)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(_BOOTSTRAP_CODE)

        def _cleanup() -> None:
            try:
                os.unlink(path)
            except OSError:
                pass

        atexit.register(_cleanup)
        _BOOTSTRAP_PATH = path
        return path


def vendor_command(root: str, target: str, args: Sequence[str] = ()) -> list:
    """构造「以 vendor 命名空间运行某个 vendored 脚本」的子进程命令。

    - 源码态：``[python.exe, <target>, *args]``（cwd 必须是 vendor 根目录）；
    - 封装态：``[<本程序.exe>, --py-subproc, <bootstrap.py>, <root>, <target>, *args]``，
      由 bootstrap 绕开 Nuitka 内置模块表后再执行 target。
    """
    argv = [str(a) for a in args]
    if is_frozen_app():
        return python_command([bootstrap_script(), str(root), str(target), *argv])
    return python_command([str(target), *argv])


@contextlib.contextmanager
def inline_script(code: str, prefix: str = "chan_sub_") -> Iterator[str]:
    """把内联脚本落成临时 ``.py`` 文件，供 :func:`python_command` 以脚本方式执行。

    封装态下这是唯一合法的「内联代码」通道（``-c`` 会被 Nuitka 拦截）。文件用
    UTF-8 写出、退出时删除；子进程侧 ``runpy.run_path`` 读取。
    """
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".py", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(code)
        yield path
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _tail(text: Optional[str], limit: int = 2000) -> str:
    """取 stderr/stdout 末尾若干行（跳过纯空行）。"""
    lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
    return "\n".join(lines)[-limit:]


def startup_log_tail(text: Optional[str], lines: int = 4) -> str:
    """从子进程输出里的「详情见 <path>」取出启动异常日志的末几行。

    封装态 ``--py-subproc`` 的启动异常只有 traceback 落在 ``logs/startup_error.log``，
    父进程能看到的 stderr 只有一行「启动失败：<异常>」+ 日志路径。把日志末行带进
    错误提示，用户就不必自己去翻文件才知道是 ``ModuleNotFoundError``。
    """
    import re
    from pathlib import Path

    m = re.search(r"详情见\s*(.+?\.log)", text or "")
    if not m:
        return ""
    try:
        rows = [ln for ln in Path(m.group(1)).read_text(
            encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return ""
    return "\n".join(rows[-max(int(lines), 1):])[-800:]


def failure_message(label: str, proc, cmd: Optional[Sequence[str]] = None) -> str:
    """把子进程失败翻译成人能看懂的提示（不要只丢退出码）。

    常见两类：①封装态误用 ``-c``/``-m`` 被 Nuitka 拦截；②子进程内部启动异常
    （desktop 只打「启动失败，详情见 logs\\startup_error.log」）。
    """
    tail = _tail(getattr(proc, "stderr", "")) or _tail(getattr(proc, "stdout", "")) or "（无输出）"
    msg = f"vendored {label}失败（退出码 {getattr(proc, 'returncode', '?')}）：{tail}"
    joined = f"{getattr(proc, 'stderr', '')}\n{getattr(proc, 'stdout', '')}"
    if "tried to call itself with" in joined:
        msg += ("\n原因：封装版 exe 的 Nuitka 自我保护拦截了 -c/-m 参数，子进程没能进入 "
                "Python。请改用 chan.subproc.inline_script() 落临时脚本后以脚本路径启动。")
    elif "启动失败" in joined:
        detail = startup_log_tail(joined)
        if detail:
            msg += f"\n启动日志末行：{detail}"
        msg += ("\n原因：子进程在导入 vendored 代码时异常退出（上面的末行即真实异常），"
                "常见为 vendored 的 core/data/strategy 包被平台同名包抢占。")
    if cmd:
        msg += f"\n命令：{' '.join(str(c) for c in cmd[:4])}{' …' if len(cmd) > 4 else ''}"
    return msg
