"""缠论子进程解释器：封装态的命令构造与 vendored 命名空间隔离。

对应两起实机事故（1.0.8 封装版）：
1. 子进程命令用了 ``sys.executable``（打包后指向不存在的构建机 python.exe），
   参数被桌面壳忽略，于是又起了一个主实例；→ 统一走 ``--py-subproc``；
2. 2026-11-30 实机日志：``--py-subproc -c "<内联代码>"`` 被 Nuitka 的
   self-execution 保护在进入 Python 前拦下（exit 2），以及 ``--py-subproc``
   内联执行的 vendored ``from core.chan import week_trend`` 命中平台 core
   （``ImportError``）→ 内联代码必须落临时脚本，且入口前要把同名顶层包指向
   vendor（:func:`vendor_command` 的引导脚本）。
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading

import pytest

import desktop


@pytest.fixture(autouse=True)
def _restore_frozen_marker():
    """``_run_python_subprocess`` 会在本进程打 sys.frozen，用例后必须还原。"""
    had = hasattr(sys, "frozen")
    saved = getattr(sys, "frozen", None)
    yield
    if had:
        sys.frozen = saved
    elif hasattr(sys, "frozen"):
        del sys.frozen


def test_python_command_source_mode_uses_python(monkeypatch):
    from core.chan import subproc

    monkeypatch.setattr(subproc, "is_frozen_app", lambda: False)
    cmd = subproc.python_command(["runner.py", "root", "inp"])
    assert cmd == [sys.executable, "runner.py", "root", "inp"]


def test_python_command_frozen_mode_uses_own_exe(monkeypatch):
    from core.chan import subproc

    monkeypatch.setattr(subproc, "is_frozen_app", lambda: True)
    monkeypatch.setattr(subproc.sys, "argv", [r"C:\app\tq-iquant.exe", "--no-open"])
    cmd = subproc.python_command(["runner.py", "root", "inp"])
    assert cmd == [r"C:\app\tq-iquant.exe", "--py-subproc", "runner.py", "root", "inp"]


def test_python_command_frozen_rejects_inline_code(monkeypatch):
    """封装态绝不允许 -c/-m：Nuitka 会先于我们的代码拦下并 exit 2。"""
    from core.chan import subproc

    monkeypatch.setattr(subproc, "is_frozen_app", lambda: True)
    monkeypatch.setattr(subproc.sys, "argv", [r"C:\app\tq-iquant.exe"])
    for flag in ("-c", "-m"):
        with pytest.raises(RuntimeError) as exc:
            subproc.python_command([flag, "print(1)"])
        assert "inline_script" in str(exc.value)


def test_vendor_command_source_mode_runs_target(monkeypatch):
    from core.chan import subproc

    monkeypatch.setattr(subproc, "is_frozen_app", lambda: False)
    cmd = subproc.vendor_command("/v/chan_v12", "main.py", ["reconcile", "--date", "20261130"])
    assert cmd == [sys.executable, "main.py", "reconcile", "--date", "20261130"]


def test_vendor_command_frozen_mode_prepends_bootstrap(monkeypatch):
    from core.chan import subproc

    monkeypatch.setattr(subproc, "is_frozen_app", lambda: True)
    monkeypatch.setattr(subproc.sys, "argv", [r"C:\app\tq-iquant.exe"])
    cmd = subproc.vendor_command(r"C:\app\vendor\chan_v12", "main.py",
                                 ["reconcile", "--date", "20261130"])
    assert cmd[0] == r"C:\app\tq-iquant.exe"
    assert cmd[1] == "--py-subproc"
    bootstrap = cmd[2]
    assert bootstrap.endswith(".py")
    assert cmd[3:] == [r"C:\app\vendor\chan_v12", "main.py", "reconcile",
                       "--date", "20261130"]
    assert "-c" not in cmd and "-m" not in cmd
    with open(bootstrap, encoding="utf-8") as fh:
        assert "_VendorFirstFinder" in fh.read()


def test_bootstrap_script_is_reused():
    from core.chan import subproc

    assert subproc.bootstrap_script() == subproc.bootstrap_script()


def test_bootstrap_script_created_once_under_concurrency(monkeypatch):
    """并发调用只生成一个引导脚本（曾出现 1ms 内落两个 chan_vendor_boot_*.py）。"""
    from core.chan import subproc

    monkeypatch.setattr(subproc, "_BOOTSTRAP_PATH", None)
    results = []

    def worker():
        results.append(subproc.bootstrap_script())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 8
    assert len(set(results)) == 1
    assert os.path.isfile(results[0])


def _load_bootstrap():
    from core.chan import subproc

    path = subproc.bootstrap_script()
    spec = importlib.util.spec_from_file_location("_chan_vendor_boot", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bootstrap_finder_prefers_vendor_core(tmp_path, monkeypatch):
    """vendored 同名顶层包必须解析到 vendor 根目录，而不是平台 core。"""
    vendor = tmp_path / "vendor"
    pkg = vendor / "core"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "indicators.py").write_text("VALUE = 42\n", encoding="utf-8")

    boot = _load_bootstrap()
    finder = boot._VendorFirstFinder(str(vendor))
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    for name in [n for n in list(sys.modules) if n.split(".")[0] == "core_probe"]:
        sys.modules.pop(name, None)

    spec = finder.find_spec("core", None)
    assert spec is not None and spec.origin
    assert str(spec.origin).replace("\\", "/").endswith("vendor/core/__init__.py")
    # 非同名包不接管
    assert finder.find_spec("json", None) is None
    # 子模块也必须留在 vendor 命名空间内（即便调用方传来平台包的 __path__）
    sub = finder.find_spec("core.indicators", [str(tmp_path / "elsewhere")])
    assert sub is not None and str(sub.origin).replace("\\", "/").endswith(
        "vendor/core/indicators.py")


def test_inline_script_is_removed_after_use(tmp_path):
    from core.chan import subproc

    with subproc.inline_script("print('x')\n") as path:
        assert path.endswith(".py")
        with open(path, encoding="utf-8") as fh:
            assert fh.read() == "print('x')\n"
    assert not __import__("os").path.exists(path)


def test_py_subproc_runs_code_with_args(tmp_path):
    out = tmp_path / "out.txt"
    code = ("import sys, pathlib; pathlib.Path(sys.argv[1]).write_text("
            "'|'.join(sys.argv[2:]))")
    rc = desktop._run_python_subprocess(
        ["tq-iquant.exe", "--py-subproc", "-c", code, str(out), "a", "b"])
    assert rc == 0
    assert out.read_text(encoding="utf-8") == "a|b"


def test_py_subproc_runs_script(tmp_path, monkeypatch):
    script = tmp_path / "cli.py"
    script.write_text(
        "import sys, pathlib\npathlib.Path('cli_out.txt').write_text(sys.argv[1])\n",
        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    rc = desktop._run_python_subprocess(
        ["tq-iquant.exe", "--py-subproc", "cli.py", "hello"])
    assert rc == 0
    assert (tmp_path / "cli_out.txt").read_text(encoding="utf-8") == "hello"


def test_py_subproc_marks_frozen_for_nested_spawns(tmp_path):
    """子进程里 is_frozen_app() 必须仍为 True，否则嵌套 python 子进程会找不到解释器。"""
    script = tmp_path / "probe.py"
    script.write_text(
        "import pathlib, sys\n"
        "pathlib.Path(sys.argv[1]).write_text(str(getattr(sys, 'frozen', 'missing')))\n",
        encoding="utf-8")
    out = tmp_path / "frozen.txt"
    rc = desktop._run_python_subprocess(
        ["tq-iquant.exe", "--py-subproc", str(script), str(out)])
    assert rc == 0
    assert out.read_text(encoding="utf-8") == "True"


def test_py_subproc_propagates_exit_code():
    rc = desktop._run_python_subprocess(
        ["tq-iquant.exe", "--py-subproc", "-c", "raise SystemExit(3)"])
    assert rc == 3


def test_looks_like_python_argv():
    assert desktop._looks_like_python_argv(["-c", "print(1)"])
    assert desktop._looks_like_python_argv(["-m", "core.chan.cli"])
    assert desktop._looks_like_python_argv(["main.py", "reconcile"])
    assert not desktop._looks_like_python_argv(["--no-open"])
    assert not desktop._looks_like_python_argv(["--serve", "--port", "8899"])
    assert not desktop._looks_like_python_argv([])


# ---------------- vendor 子进程：内存/OpenBLAS 失败重试与留痕（2026-12-02） ----------------

class _FakeProc:
    def __init__(self, returncode, stderr=""):
        self.returncode = returncode
        self.stdout = ""
        self.stderr = stderr


def test_subprocess_env_pins_blas_threads():
    from core.chan import chan_engine_runner as runner

    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS",
                "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        assert runner.SUBPROCESS_ENV[key] == "1"


def test_run_vendor_retries_commit_limit_and_logs(monkeypatch, caplog):
    from core.chan import chan_engine_runner as runner

    seq = [_FakeProc(3221225773, "OpenBLAS: memory allocation failed"),
           _FakeProc(0)]
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return seq.pop(0)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner, "_available_memory_bytes", lambda: 4 * 1024 ** 3)
    monkeypatch.setattr(runner.time, "sleep", lambda _s: None)

    with caplog.at_level("WARNING", logger="core.chan.engine_runner"):
        runner._run_vendor("信号计算", "print('x')", ["root", "inp"],
                           os.getcwd(), timeout=10)

    assert len(calls) == 2, "可重试失败应重试一次后成功"
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert any("信号计算" in m and "3221225773" in m for m in warnings)
    # 日志必须带命令前 4 段，便于定位是哪一类子进程
    assert any("命令前 4 段" in m for m in warnings)


def test_run_vendor_retry_stops_when_memory_low(monkeypatch):
    from core.chan import chan_engine_runner as runner

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _FakeProc(-1073741523)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    monkeypatch.setattr(runner, "_available_memory_bytes", lambda: 10 * 1024 ** 2)

    with pytest.raises(RuntimeError):
        runner._run_vendor("信号计算", "print('x')", ["root", "inp"],
                           os.getcwd(), timeout=10)
    assert len(calls) == 1, "可用内存不足时不应继续重试"


def test_run_vendor_non_retryable_failure_raises_immediately(monkeypatch):
    from core.chan import chan_engine_runner as runner

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _FakeProc(2, "ModuleNotFoundError: no module named core")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError):
        runner._run_vendor("信号计算", "print('x')", ["root", "inp"],
                           os.getcwd(), timeout=10)
    assert len(calls) == 1
