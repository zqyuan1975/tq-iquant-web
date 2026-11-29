"""桌面壳启动兜底：GUI 版没有 stderr，未捕获异常必须落盘，不能静默消失。

对应 2026-11-29 1.0.8 实机事故：后端 import 失败后进程静默退出，
事件日志只剩 CRT 层的 MSVCP140.dll 0xc0000005，用户与运维都查不到真实原因。
"""
from __future__ import annotations

from pathlib import Path

import desktop


def test_write_startup_error_writes_traceback(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "_startup_error_paths", lambda: [tmp_path])

    try:
        raise ModuleNotFoundError("No module named 'strategy'")
    except ModuleNotFoundError as exc:
        path = desktop._write_startup_error(exc)

    assert path == str(tmp_path / "logs" / "startup_error.log")
    text = Path(path).read_text(encoding="utf-8")
    assert "启动失败" in text
    assert "ModuleNotFoundError" in text
    assert "No module named 'strategy'" in text


def test_write_startup_error_falls_back_to_next_root(tmp_path, monkeypatch):
    """第一个候选目录不可写时继续尝试后续候选，不能因为写日志失败再抛异常。"""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a dir", encoding="utf-8")  # 同名文件挡住 logs/ 的创建
    monkeypatch.setattr(desktop, "_startup_error_paths", lambda: [blocked, tmp_path / "ok"])

    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        path = desktop._write_startup_error(exc)

    assert path == str(tmp_path / "ok" / "logs" / "startup_error.log")
    assert "RuntimeError" in Path(path).read_text(encoding="utf-8")
