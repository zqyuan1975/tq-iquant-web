"""缠论子进程解释器：封装态不得再用 sys.executable 拉起主程序。

对应实机问题（1.0.8 封装版）：点「缠论复盘」后主窗口里又套出一个平台窗口——
子进程命令用了 ``sys.executable``（打包后指向不存在的构建机 python.exe /
或直接指回本 exe），参数被桌面壳忽略，于是又起了一个主实例。
"""
from __future__ import annotations

import sys

import desktop


def test_python_command_source_mode_uses_python(monkeypatch):
    from core.chan import subproc

    monkeypatch.setattr(subproc, "is_frozen_app", lambda: False)
    cmd = subproc.python_command(["-c", "print(1)", "root", "inp"])
    assert cmd == [sys.executable, "-c", "print(1)", "root", "inp"]


def test_python_command_frozen_mode_uses_own_exe(monkeypatch):
    from core.chan import subproc

    monkeypatch.setattr(subproc, "is_frozen_app", lambda: True)
    monkeypatch.setattr(subproc.sys, "argv", [r"C:\app\tq-iquant.exe", "--no-open"])
    cmd = subproc.python_command(["-c", "print(1)", "root", "inp"])
    assert cmd == [r"C:\app\tq-iquant.exe", "--py-subproc", "-c", "print(1)", "root", "inp"]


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
