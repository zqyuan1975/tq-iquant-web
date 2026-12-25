"""系统配置保存（PUT /api/system/configs）回归：绝不允许 500。

2026-12-25 现场：系统配置 → 通达信 TQ 通道填「资金账号 11297321」保存，连续 8 次
500（前端只显示 "Request failed with status code 500"）。堆栈根因是
``core.config.save_config`` 的 ``os.replace`` 抛 ``PermissionError: [WinError 5]
拒绝访问``（目标文件被其它句柄短暂占用），与 account 的取值/类型/校验无关。

本文件锁定两条口径（用临时目录里的配置，绝不碰仓库里的真实 config.yaml）：
1. 填该值保存 → 200，且 ``tq_trade.account`` 以字符串形式落盘；
2. 写盘被占用/不可写/入参非法 → 4xx + 可读原因（含可重试的短暂占用会自愈）。
"""
import logging
import os

import pytest
import yaml
from fastapi.testclient import TestClient

import core.config as cfgmod
from core.main import app

#: 现场填的资金账号（前端按字符串提交）。
LIVE_ACCOUNT = "11297321"


@pytest.fixture
def cfg_path(tmp_path, monkeypatch):
    """把配置读写锚到临时目录（load_config/save_config 共用同一默认路径）。"""
    path = tmp_path / "config.yaml"
    path.write_text(
        "tq_trade:\n"
        "  account: ''\n"
        "  account_type: stock\n"
        "  client_path: ''\n"
        "  default_engine: tdx\n"
        "  cancel_unfilled_minutes: 3\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfgmod, "_default_config_path", lambda: path)
    # 重试间隔归零：用例只验证次数与结果，不真的等磁盘/杀毒扫描周期。
    monkeypatch.setattr(cfgmod, "_SAVE_REPLACE_RETRY_DELAYS", (0.0, 0.0))
    return path


def _put(payload):
    # 不用 with TestClient(app)：避免触发 lifespan（真实库迁移/调度/实盘）。
    return TestClient(app).put("/api/system/configs", json=payload)


def _saved(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_put_configs_saves_tdx_account(cfg_path):
    """现场复现路径：填入 11297321 → 200，account 落盘为字符串。"""
    resp = _put({"tq_trade": {
        "account": LIVE_ACCOUNT,
        "account_type": "stock",
        "default_engine": "tdx",
        "cancel_unfilled_minutes": 3,
    }})

    assert resp.status_code == 200, resp.text
    assert resp.json()["code"] == 0

    saved = _saved(cfg_path)["tq_trade"]
    assert saved["account"] == LIVE_ACCOUNT
    assert isinstance(saved["account"], str)
    assert saved["account_type"] == "stock"
    assert saved["cancel_unfilled_minutes"] == 3
    # 原子写不留残渣、原文件仍是完整 YAML
    assert not cfg_path.with_name(cfg_path.name + ".tmp").exists()


def test_put_configs_clearing_account_also_saves(cfg_path):
    """反向：清空账号同样落盘（空串不是错误输入，不该 4xx/500）。"""
    resp = _put({"tq_trade": {"account": ""}})

    assert resp.status_code == 200, resp.text
    assert _saved(cfg_path)["tq_trade"]["account"] == ""


def test_put_configs_locked_config_returns_400_not_500(cfg_path, monkeypatch, caplog):
    """目标文件一直被占用：重试后 4xx + 可读原因，原配置一个字都不改，日志留堆栈。"""
    original = cfg_path.read_text(encoding="utf-8")

    def _locked(src, dst):
        raise PermissionError(5, "拒绝访问。", str(src))

    monkeypatch.setattr(cfgmod.os, "replace", _locked)

    with caplog.at_level(logging.ERROR):
        resp = _put({"tq_trade": {"account": LIVE_ACCOUNT}})

    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert "配置保存失败" in detail
    assert "拒绝访问" in detail
    # 失败不落半截文件：原配置未变、tmp 已清理
    assert cfg_path.read_text(encoding="utf-8") == original
    assert not cfg_path.with_name(cfg_path.name + ".tmp").exists()
    # 日志里必须有完整堆栈（traceback），否则线上只能看到一句 message
    assert any(
        rec.exc_info and "保存系统配置失败" in rec.getMessage()
        for rec in caplog.records
    )


def test_put_configs_retries_transient_lock(cfg_path, monkeypatch):
    """短暂占用（如杀毒扫描刚写好的文件）→ 重试后成功 200，不是 400/500。"""
    real_replace = os.replace
    calls = {"n": 0}

    def _flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(5, "拒绝访问。", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(cfgmod.os, "replace", _flaky)

    resp = _put({"tq_trade": {"account": LIVE_ACCOUNT}})

    assert resp.status_code == 200, resp.text
    assert calls["n"] == 3
    assert _saved(cfg_path)["tq_trade"]["account"] == LIVE_ACCOUNT


def test_put_configs_unwritable_disk_returns_400_without_retry(cfg_path, monkeypatch):
    """非占用类失败（磁盘满等）不空转重试：一次即 4xx + 可读原因。"""
    original = cfg_path.read_text(encoding="utf-8")
    calls = {"n": 0}

    def _no_space(src, dst):
        calls["n"] += 1
        raise OSError(28, "磁盘空间不足")

    monkeypatch.setattr(cfgmod.os, "replace", _no_space)

    resp = _put({"tq_trade": {"account": LIVE_ACCOUNT}})

    assert resp.status_code == 400, resp.text
    assert calls["n"] == 1
    assert "配置保存失败" in resp.json()["detail"]
    assert cfg_path.read_text(encoding="utf-8") == original


def test_put_configs_cleans_stale_tmp(cfg_path):
    """上次写盘残留的 config.yaml.tmp（现场 9493B 那个）→ 写前清理，保存仍成功。"""
    stale = cfg_path.with_name(cfg_path.name + ".tmp")
    stale.write_text("tq_trade:\n  account: '旧值'\n", encoding="utf-8")

    resp = _put({"tq_trade": {"account": LIVE_ACCOUNT}})

    assert resp.status_code == 200, resp.text
    assert _saved(cfg_path)["tq_trade"]["account"] == LIVE_ACCOUNT
    assert not stale.exists()


def test_put_configs_invalid_payload_returns_4xx(cfg_path):
    """入参不是对象（非 dict）→ 422，同样不能是 500。"""
    resp = TestClient(app).put("/api/system/configs", json=["tq_trade"])

    assert resp.status_code == 422, resp.text
    assert cfg_path.read_text(encoding="utf-8").startswith("tq_trade:")
