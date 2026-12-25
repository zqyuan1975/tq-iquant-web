"""配置口径守卫（2026-12-02）。

覆盖两处配置一致性问题：

1. 价格笼子的键名归属：引擎只读 ``tq_trade.price_cage_ratios``；写成
   ``live.price_cage_*`` 会静默不生效 → 配置加载告警 + 出包校验失败；
2. 分钟链默认值三处对齐：代码默认值改为开启，但下载线程只在实盘会话运行时启动
   （启动前置判断见 ``live_service.maybe_start_minute_download``）。
"""
import importlib.util
import logging
from pathlib import Path

import pytest

from core import config as cfg_mod

REPO_ROOT = Path(__file__).resolve().parents[4]  # 仓库根（含 packaging/）


def _write(tmp_path: Path, text: str, name: str = "config.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_minute_chain_defaults_are_enabled():
    """代码默认值与生产 config.yaml / 封装模板口径一致：分钟链开启。"""
    live = cfg_mod._defaults()["live"]
    assert live["native_minute"]["enabled"] is True
    assert live["minute_download"]["enabled"] is True
    assert live["minute_download"]["store_first"] is True


def test_iquant_path_dead_key_removed_from_defaults_and_template():
    """遗留键 ``iquant_path`` 已删除：代码默认值不提供、封装模板不再列出。

    该键全仓无读取点（QMT 桥由客户端自身加载），留在模板里只会让装机用户
    以为「填了路径就生效」，属于静默失效的假开关。
    """
    assert "iquant_path" not in cfg_mod._defaults()
    template = REPO_ROOT / "packaging" / "config.template.yaml"
    if template.is_file():
        assert "iquant_path" not in template.read_text(encoding="utf-8")


def test_minute_download_quality_keys_defaults_and_template_agree():
    """``intraday_count`` 与 ``minute_download.cross_check`` 两处配置同值。

    读取点：``services/minute_download/downloader.DownloadConfig.from_section``
    （intraday_count，缺省 10）与 ``live_engine._daily_1m_cross_check``
    （cross_check，缺省 0.1/0.5）。模板与代码默认值不一致时，装机后的实际
    口径会随「有没有显式写这一行」而漂移。
    """
    md = cfg_mod._defaults()["live"]["minute_download"]
    assert md["intraday_count"] == 10
    assert md["cross_check"] == {"max_close_dev_pct": 0.1,
                                 "max_volume_dev_pct": 0.5}
    template = REPO_ROOT / "packaging" / "config.template.yaml"
    if not template.is_file():
        pytest.skip("封装模板不存在（精简部署）")
    import yaml

    tmpl = yaml.safe_load(template.read_text(encoding="utf-8"))
    tmpl_md = tmpl["live"]["minute_download"]
    assert tmpl_md["intraday_count"] == md["intraday_count"]
    assert tmpl_md["cross_check"] == md["cross_check"]


def test_minute_download_tiering_and_post_close_defaults_agree():
    """分层/盘后补全的新键：代码默认值 = 封装模板 = 保守（关闭）。

    读取点：``DownloadConfig.from_section``。默认 release 口径是「分层关、
    盘后补全关、补全批量 400、缺口扫描时点交给代码推导（空串）」。
    """
    md = cfg_mod._defaults()["live"]["minute_download"]
    assert md["tiering_enabled"] is False
    assert md["post_close_fill_enabled"] is False
    assert md["post_close_fill_batch"] == 400
    assert md["gap_scan_time"] == ""
    template = REPO_ROOT / "packaging" / "config.template.yaml"
    if not template.is_file():
        pytest.skip("封装模板不存在（精简部署）")
    import yaml

    tmpl_md = yaml.safe_load(template.read_text(encoding="utf-8"))[
        "live"]["minute_download"]
    for key in ("tiering_enabled", "post_close_fill_enabled",
                "post_close_fill_batch", "gap_scan_time"):
        assert tmpl_md[key] == md[key], key
    # 解析口径同样保守：缺省 = 关 / 400 / 空串（时点交代码推导）
    from core.services.minute_download.downloader import DownloadConfig

    cfg = DownloadConfig.from_section(tmpl_md)
    assert cfg.tiering_enabled is False
    assert cfg.post_close_fill_enabled is False
    assert cfg.post_close_fill_batch == 400
    assert cfg.gap_scan_time == ""


def test_snapshot_persist_defaults_and_template_agree():
    """快照合成 bar 落库的四个键：代码默认值 = 封装模板 = 保守（全关/影子）。

    读取点：``services/minute_download/snapshot_persist.resolve_snapshot_persist_config``
    （入参是 ``live.minute_download`` 段，键为其下 ``snapshot_persist``）。写入
    quality=0、只补缺口，读层只认 quality>=1 → 不进信号判定链。
    """
    md = cfg_mod._defaults()["live"]["minute_download"]
    expected = {
        "enabled": False,
        "shadow_only": True,
        "only_when_gap": True,
        "flush_interval_seconds": 60,
    }
    assert md["snapshot_persist"] == expected
    template = REPO_ROOT / "packaging" / "config.template.yaml"
    if not template.is_file():
        pytest.skip("封装模板不存在（精简部署）")
    import yaml

    tmpl_md = yaml.safe_load(template.read_text(encoding="utf-8"))[
        "live"]["minute_download"]
    assert tmpl_md["snapshot_persist"] == md["snapshot_persist"]
    # 解析口径一致：模板段喂给读取函数得到同样的保守值
    from core.services.minute_download.snapshot_persist import (
        resolve_snapshot_persist_config,
    )

    assert resolve_snapshot_persist_config(tmpl_md) == {
        "enabled": False,
        "shadow_only": True,
        "only_when_gap": True,
        "flush_interval_seconds": 60.0,
    }


def test_misplaced_price_cage_keys_detected():
    cfg = {
        "live": {"price_cage_ratios": {"main": 0.02}},
        "tq_trade": {"price_cage_ratios": {"main": 0.02}},
        "price_cage_enabled": True,
    }
    keys = cfg_mod.misplaced_price_cage_keys(cfg)
    assert keys == ["live.price_cage_ratios", "price_cage_enabled"]


def test_load_config_warns_misplaced_cage_key(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(cfg_mod, "_WARNED_MISPLACED_CAGE_KEYS", set())
    path = _write(tmp_path, "live:\n  price_cage_ratios:\n    main: 0.02\n")
    caplog.set_level(logging.WARNING, logger="core.config")
    cfg = cfg_mod.load_config(str(path))
    # 不自动迁移：原键仍在，正确键仍取默认值
    assert cfg["live"]["price_cage_ratios"] == {"main": 0.02}
    assert cfg["tq_trade"]["price_cage_ratios"]["main"] == 0.02
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("live.price_cage_ratios" in m and "tq_trade.price_cage_ratios" in m
               for m in messages)
    assert any("09:25–14:57" in m and "没有总开关" in m for m in messages)


def test_load_config_warns_only_once_per_key(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(cfg_mod, "_WARNED_MISPLACED_CAGE_KEYS", set())
    path = _write(tmp_path, "live:\n  price_cage_ratios:\n    main: 0.02\n")
    caplog.set_level(logging.WARNING, logger="core.config")
    cfg_mod.load_config(str(path))
    cfg_mod.load_config(str(path))
    hits = [r for r in caplog.records
            if "live.price_cage_ratios" in r.getMessage()]
    assert len(hits) == 1


def test_load_config_no_warn_on_correct_placement(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(cfg_mod, "_WARNED_MISPLACED_CAGE_KEYS", set())
    path = _write(tmp_path, "tq_trade:\n  price_cage_ratios:\n    main: 0.02\n")
    caplog.set_level(logging.WARNING, logger="core.config")
    cfg_mod.load_config(str(path))
    assert not [r for r in caplog.records if "price_cage" in r.getMessage()]


def _load_parity_module():
    root = Path(__file__).resolve().parents[3]  # main/
    spec = importlib.util.spec_from_file_location(
        "check_config_parity", root / "tools" / "check_config_parity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_check_parity_entry_profile_uses_code_default_not_runtime_switch(tmp_path):
    """热切换值不随包：运行时 loose + 模板 strict（代码默认）通过；模板 loose 失败。"""
    parity = _load_parity_module()
    source = _write(tmp_path, "chan:\n  entry_profile: loose\n", "source.yaml")
    strict = _write(tmp_path, "chan:\n  entry_profile: strict\n", "template-strict.yaml")
    loose = _write(tmp_path, "chan:\n  entry_profile: loose\n", "template-loose.yaml")
    assert not [p for p in parity.check_parity(strict, source)
                if "entry_profile" in p]
    assert any("发布口径不符" in p and "entry_profile" in p
               for p in parity.check_parity(loose, source))


def test_check_parity_rejects_misplaced_cage_key(tmp_path):
    parity = _load_parity_module()
    source = _write(tmp_path, "live:\n  price_cage_ratios:\n    main: 0.02\n",
                    "source.yaml")
    template = _write(tmp_path, "tq_trade:\n  price_cage_ratios:\n    main: 0.02\n",
                      "template.yaml")
    problems = parity.check_parity(template, source)
    assert any("live.price_cage_ratios" in p for p in problems)
