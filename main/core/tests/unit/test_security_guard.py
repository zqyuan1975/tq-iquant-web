# -*- coding: utf-8 -*-
"""安全防护守卫单测（2026-11-30：修复源码直启被误判 critical 拦掉回测）。

背景：``check_single_instance_lock`` 原逻辑只要 server.json 存在、lock 文件不在
就判 critical，而 server.lock 只由 ``core.supervisor`` 获取——源码直启
（``uv run uvicorn core.main:app`` / manage.ps1）必然无锁，于是全部新回测/新会话
被 preflight 拦掉，且服务层只回 dict（HTTP 200 + code=0），前端表现为「点了没反应」。
"""
import json

import core.services.security_guard as sg


def _write_server_json(root, supervised: bool) -> None:
    runtime = root / "data" / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "server.json").write_text(
        json.dumps({"app": "tq-iquant", "pid": 4321, "port": 8001,
                    "supervised": supervised}),
        encoding="utf-8")


def test_single_instance_lock_source_run_is_info(tmp_path, monkeypatch):
    """源码直启（supervised=false，无 lock）→ 放行（info），不得 critical。"""
    monkeypatch.setattr(sg, "MAIN", tmp_path)
    monkeypatch.delenv("TQ_SUPERVISED", raising=False)
    _write_server_json(tmp_path, supervised=False)

    r = sg.check_single_instance_lock()
    assert r["ok"] is True
    assert r["level"] == "info"
    assert "源码直启" in r["detail"]


def test_single_instance_lock_supervised_missing_is_critical(tmp_path, monkeypatch):
    """supervised 模式却无 lock 文件 → 仍判 critical（真实异常不放过）。"""
    monkeypatch.setattr(sg, "MAIN", tmp_path)
    monkeypatch.delenv("TQ_SUPERVISED", raising=False)
    _write_server_json(tmp_path, supervised=True)

    r = sg.check_single_instance_lock()
    assert r["ok"] is False
    assert r["level"] == "critical"


def test_single_instance_lock_held_ok(tmp_path, monkeypatch):
    """lock 文件存在（supervisor 模式正常态）→ ok。"""
    monkeypatch.setattr(sg, "MAIN", tmp_path)
    _write_server_json(tmp_path, supervised=True)
    (tmp_path / "data" / "runtime" / "server.lock").write_bytes(b"0")

    r = sg.check_single_instance_lock()
    assert r["ok"] is True and r["level"] == "info"


def test_vendor_fingerprint_keys_not_collide(tmp_path, monkeypatch):
    """多个同名 ``__init__.py`` 不得共用一个指纹键（否则永久误报「变更」）。"""
    vendor = tmp_path / "vendor" / "chan_v12"
    for sub in ("a", "b"):
        d = vendor / sub
        d.mkdir(parents=True)
        (d / "__init__.py").write_text(f"# {sub}\n", encoding="utf-8")
    monkeypatch.setattr(sg, "MAIN", tmp_path)
    monkeypatch.setattr(sg, "_FINGERPRINT_FILE", tmp_path / "fp.json")

    first = sg.check_vendor_integrity()
    assert first["ok"] is True  # 首次登记，不算变更
    second = sg.check_vendor_integrity()
    assert second["ok"] is True and second["level"] == "info"
    assert "指纹一致" in second["detail"]


def test_vendor_dir_follows_config_chan_vendor_dir(tmp_path, monkeypatch):
    """``chan.vendor_dir`` 生效：改配置后指纹守护盯的是新目录（不再写死默认值）。"""
    main_dir = tmp_path / "main"
    main_dir.mkdir()
    vendor = tmp_path / "elsewhere" / "chan_v9"
    vendor.mkdir(parents=True)
    (vendor / "mod.py").write_text("# vendored\n", encoding="utf-8")
    monkeypatch.setattr(sg, "MAIN", main_dir)
    monkeypatch.setattr(sg, "_FINGERPRINT_FILE", tmp_path / "fp.json")
    monkeypatch.setattr(
        sg, "load_config", lambda: {"chan": {"vendor_dir": str(vendor)}})

    assert sg._vendor_dir() == vendor  # 绝对路径原样使用
    first = sg.check_vendor_integrity()
    assert first["ok"] is True  # 首次登记
    second = sg.check_vendor_integrity()
    assert second["ok"] is True and "1 文件指纹一致" in second["detail"]


def test_vendor_dir_falls_back_to_default_when_config_missing(tmp_path, monkeypatch):
    """缺键/空串 → 回落 ``vendor/chan_v12``；相对路径锚定 ``MAIN``。"""
    vendor = tmp_path / "vendor" / "chan_v12"
    vendor.mkdir(parents=True)
    (vendor / "a.py").write_text("# a\n", encoding="utf-8")
    monkeypatch.setattr(sg, "MAIN", tmp_path)
    monkeypatch.setattr(sg, "_FINGERPRINT_FILE", tmp_path / "fp.json")

    for cfg in ({}, {"chan": {}}, {"chan": {"vendor_dir": ""}},
                {"chan": {"vendor_dir": "  "}}):
        monkeypatch.setattr(sg, "load_config", lambda cfg=cfg: cfg)
        assert sg._vendor_dir() == vendor, cfg

    # 配置成相对路径时锚定 MAIN，而不是当前工作目录
    monkeypatch.setattr(
        sg, "load_config", lambda: {"chan": {"vendor_dir": "lib/chan_v9"}})
    assert sg._vendor_dir() == tmp_path / "lib" / "chan_v9"

    monkeypatch.setattr(sg, "load_config", lambda: {"chan": {}})
    assert sg.check_vendor_integrity()["ok"] is True


def test_security_preflight_blocks_only_on_critical(monkeypatch):
    """critical 项才拦（返回 409 文案），warning 项放行。"""
    monkeypatch.delenv("TQ_SECURITY_CHECK_DISABLED", raising=False)

    monkeypatch.setattr(sg, "run_all_checks", lambda db=None: [
        {"check": "vendor 完整性", "ok": False, "detail": "变更", "level": "warning"},
    ])
    assert sg.security_preflight(None) is None

    monkeypatch.setattr(sg, "run_all_checks", lambda db=None: [
        {"check": "单实例锁", "ok": False, "detail": "锁丢失", "level": "critical"},
    ])
    code, msg = sg.security_preflight(None)
    assert code == 409 and "安全防护阻拦" in msg and "锁丢失" in msg
