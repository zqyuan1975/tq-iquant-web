import os
import sys
import tempfile
from pathlib import Path

# 测试环境禁用内嵌备份调度：集成测试用 `with TestClient(app)` 会触发 lifespan，
# 否则 15:10 之后会真的 VACUUM 真实 dev.db 并写备份记录/文件（测试不应有副作用）。
os.environ.setdefault("TQ_BACKUP_SCHEDULER_DISABLED", "1")
# 回测信号字典缓存（2026-12-26）：测试进程统一关闭，避免同公式/同区间的 mock
# 返回结果跨用例命中磁盘缓存；缓存功能由 test_signal_cache.py 显式注入验证。
os.environ.setdefault("TQ_SIGNAL_CACHE_ENABLED", "0")
# P0-1（2026-11-23）：公司行为审计在回测启动/15:05 轮次后台自动触发，
# 会卡通道取数并写诊断表。测试进程统一关闭自动触发，避免异步写库与取数。
os.environ.setdefault("TQ_AUTO_CA_AUDIT_DISABLED", "1")
# N3（2026-11-23）：体检轮换抽样游标落临时文件，避免测试写仓库 data/。
import tempfile as _tempfile
_CURSOR_TEST_PATH = Path(_tempfile.gettempdir()) / (
    "tq_health_sample_cursor_test_%d.json" % os.getpid())
os.environ.setdefault("TQ_HEALTH_CURSOR_PATH", str(_CURSOR_TEST_PATH))
# 同理禁用增量回测调度（每日 15:10 会读真实 DB 并卡通达信取数）。
os.environ.setdefault("TQ_INCREMENTAL_SCHEDULER_DISABLED", "1")
# 投资看板自动刷新调度（交易日 09:05/16:00 全量取数）：测试进程禁用，
# 否则 `with TestClient(app)` 触发 lifespan 后会在时点后真的刷新临时库/取数。
os.environ.setdefault("TQ_BOARD_AUTO_REFRESH_DISABLED", "1")
# 告警外发（飞书 Webhook）：测试期间强制关闭，绝不给真实机器人发消息
# （本机 config.yaml 可能已配真实 webhook_url 且 enabled=true）。
os.environ.setdefault("TQ_NOTIFY_DISABLED", "1")
# 告警限频待发队列落盘：测试进程不写仓库 data/（需要持久化的用例显式传
# pending_path=tmp_path/...，显式路径不受本开关影响）。
os.environ.setdefault("TQ_NOTIFY_PENDING_DISABLED", "1")
# 僵尸实盘会话清理：lifespan 用的是真实 SessionLocal（dependency_overrides 管不到），
# 集成用例 `with TestClient(app)` 会把正在运行的实盘会话写成 stopped
# （2026-11-19 09:45:27 实证：测试进程借 lifespan 改真实 dev.db）。
os.environ.setdefault("TQ_LIVE_STALE_RECOVERY_DISABLED", "1")
# 开机自启（2026-11-25）：lifespan 会按 live_sessions.autostart 真正拉起引擎并连
# 通道/下单链路；测试进程一律关闭，避免误启动真实会话（需要验证的用例直接调
# core.api.live.autostart_live_sessions 并注入临时库/假引擎）。
os.environ.setdefault("TQ_LIVE_AUTOSTART_DISABLED", "1")
# 迁移闸（2026-11-20）：lifespan → core.db.init_db() → alembic upgrade head，
# 用的是真实配置解析出的库。`with TestClient(app)` 曾把生产 dev.db 从
# g4a5b6c7d8e9 静默迁到 h5b6c7d8e9f0（12:35 实证）。测试进程一律不迁移。
os.environ.setdefault("TQ_INIT_DB_DISABLED", "1")
# 缠论命令单妖股/暴雷闸（2026-12-01）：真实实现要起 vendored 子进程读缓存，
# 测试进程统一旁路（专项用例先 delenv 再 monkeypatch）。
os.environ.setdefault("TQ_CHAN_RISK_GATE_DISABLED", "1")
# 14:30 建单边界前的「补拉当日 1m」（2026-12-05）：真实实现要连 7709 行情端口。
# 测试进程一律不联网；验证该链路的用例显式 monkeypatch 对应函数。
os.environ.setdefault("TQ_CHAN_MIN30_PULL_DISABLED", "1")
# 安全防护守卫测试禁用（2026-11-28）：vendor 完整性/单实例锁等在测试环境不适用
os.environ.setdefault("TQ_SECURITY_CHECK_DISABLED", "1")
# 双保险：库路径重定向到临时文件。即便闸被人关掉，lifespan 的初始化也不会落到
# main/data/dev.db；同时让「测试进程写真实库」这类事故从根上断掉。
# 双保险：库路径**硬**重定向到临时文件（不用 setdefault：外部 shell 若残留
# TQ_DB_PATH 指向 main/data/dev.db，setdefault 不会覆盖，lifespan/任何走
# SessionLocal 的路径就会写生产库——2026-12-01 生产库里的 chan_order_sheet
# id=1「端到端测试样本 / e2e-test」就是这类回落留下的）。会话开始还会再断言一次
# 库路径不在 main/data 下（见 _assert_db_not_production）。
_TEST_DB_PATH = Path(tempfile.gettempdir()) / ("tq_test_%d.db" % os.getpid())
os.environ["TQ_DB_PATH"] = str(_TEST_DB_PATH)
# 旧交接目录清理按「库里的 running/stopping 会话」决定保留哪些目录；库切到临时
# 文件后读不到真实 running 会话，会误归档正在消费的会话目录 → 测试进程禁用。
os.environ.setdefault("TQ_HANDOFF_ARCHIVE_DISABLED", "1")
# TQ 通道闸（core/tq/gate.py）：测试进程默认关闭分级/时段策略，避免用例结果
# 依赖墙上时钟（例如 14:55–15:10 保护窗口会把默认 P1 调用整体拒掉）。
# 闸自身的用例走 reset_for_tests 注入配置，不受此开关影响；它们会显式
# monkeypatch.delenv 后再注入，因此这里**硬置**（而不是 setdefault）：外部
# shell 若残留 TQ_GATE_FORCE_ALLOW=0/空串，setdefault 不会覆盖，整批用例就会
# 在保护窗时段内随墙上时钟变红（2026-12-01 两个会话同时报的 6–8 项即此）。
os.environ["TQ_GATE_FORCE_ALLOW"] = "1"
# N4（2026-11-23）：lifespan 会把仓库根 data/ 的 runtime 文件迁到 main/data。
# 测试进程绝不动真实文件（需要验证迁移的用例显式传 old_dir/new_dir）。
os.environ.setdefault("TQ_DATA_DIR_MIGRATION_DISABLED", "1")
# 真实通达信通道（core/tq/utils.py）：测试进程禁止真连 tqcenter.dll。
# 2026-12-01 实证：只要有一个用例真连上，DLL 原生 printf 会按 GBK 往 fd 1 写中文，
# 被 pytest 的 fd 级捕获收进临时文件 → 之后每个用例 readouterr() 都抛
# UnicodeDecodeError('0x86' …)，全量跑从该点起整片 ERROR；同时用例会读到真实
# 账户资产而不是桩数据。需要通道的用例用替身注入（monkeypatch get_tq）；
# 真要连真柜台的用例加 @pytest.mark.external 并显式置 0 单跑。
os.environ["TQ_TQ_CHANNEL_DISABLED"] = "1"
# 通达信链路守护（core/tq/link_watchdog.py，2026-12-14）：lifespan 会拉起的 daemon
# 线程每 15s 真探活一次并可能 close/re-initialize DLL。测试进程一律禁用；
# 需要验证守护逻辑的用例直接实例化 TdxLinkWatchdog 并注入替身。
os.environ.setdefault("TQ_TDX_LINK_WATCHDOG_DISABLED", "1")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session
from fastapi.testclient import TestClient

from core.models import Base
from core.main import app
from core.db import engine as _test_engine
from core.db import get_db

# 临时库没有走 alembic 迁移（init_db 已禁用），用模型元数据建表即可满足
# lifespan 的只读/恢复查询（僵尸回测、watchdog、归档调度等）。
Base.metadata.create_all(_test_engine)


def pytest_sessionfinish(session, exitstatus):
    """结束清理临时库（保留文件会在 %TEMP% 里累积）。"""
    try:
        _test_engine.dispose()
    except Exception:  # noqa: BLE001
        pass
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(_TEST_DB_PATH) + suffix).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        _CURSOR_TEST_PATH.unlink(missing_ok=True)
    except OSError:
        pass


@pytest.fixture(autouse=True)
def _reset_tq_gate_state():
    """用例结束后还原 TQ 闸的注入态（配置/时钟/实盘判定）。

    防御「用例内 reset_for_tests 注入后中途失败、finally 未执行」把注入时钟
    （如 15:00 + live_running=True）泄漏给后续文件，使默认 P1 调用被保护窗
    拒绝。闸自身的用例在用例体内注入，不受本清理影响。
    """
    yield
    try:
        from core.tq import gate
        gate.clear_override()
        gate.reset_for_tests()
        gate.GATE.reset_state()
    except Exception:  # noqa: BLE001 — 清理失败不改变用例结论
        pass


@pytest.fixture(autouse=True)
def _release_minute_wal_anchors():
    """用例结束后释放分钟库的进程级 WAL 锚连接。

    锚按库路径缓存、进程生命周期内常驻（生产语义，见
    ``minute_download.store._ensure_wal_anchor``）。测试里各用例的 tmp 库各不相同，
    不清理会让锚跨用例累积：既持有 tmp 文件句柄妨碍 pytest 清理，也让
    ``wal_anchor_count()`` 全局计数在用例间失真。生产代码不调用本清理。
    """
    yield
    try:
        from core.services.minute_download.store import close_wal_anchors

        close_wal_anchors()
    except Exception:  # noqa: BLE001 — 清理失败不改变用例结论
        pass


# ---------------------------------------------------------------- 全局态隔离
# 「逐文件单跑全绿、全量串跑成批变红」= 进程级全局态在用例之间泄漏。这里统一做
# 「用例前快照 → 用例后还原」（只还原，不放宽断言、不跳过），覆盖已实证的泄漏点：
#
#   0. 模块对象身份：`desktop._run_python_subprocess()`（test_chan_subproc 直接调用）
#      会执行 `_drop_shadow_packages()`，把 core/data/strategy/backtest 整棵从
#      sys.modules 弹掉 —— 之后每个 `import core.x` 都会重建一份新的模块对象，而用例
#      文件在收集期已 import 的类/函数仍指向旧对象：`monkeypatch.setattr(
#      "core.engine.live_engine.now_shanghai", ...)` 这类字符串 patch 打在**新**模块上，
#      被测代码走**旧**模块的真实实现（读到真实账户资产 246629.22 / 真实墙钟 / 真实
#      data 目录），表现就是「单跑绿、串跑红」且断言全是「补丁没生效」。
#   1. 模块级「注入缝」被替换后未还原：mock.patch(...).start() 忘了 stop，或直接
#      赋值 —— 后续用例要么拿到上一轮的假对象（断言全空），要么绕过自己的 patch
#      拿到真实对象；
#   2. TQ 单例 core.tq.utils._tq：某个集成用例真的连上过通达信，单例与
#      _tq_initialized/_lock_timeout_cache 残留 —— 后续用例读到真实账户资产、
#      「资金账户未登录」这类真实柜台错误；
#   3. TQ 闸注入态：_reset_tq_gate_state 已覆盖，这里一并快照 _cfg_cache 等；
#   4. 实盘引擎注册表 live_service.ENGINES/MINUTE_DOWNLOADERS：某个用例 start_session
#      后没清，注册表非空 → 闸的 _live_running() 恒真 → 全量跑时按墙上时钟把 P1/P2
#      整体拒掉（保护窗 14:55–15:10 / 午休 11:30–13:00 随跑的时间点漂移）；
#   5. 配置与路径锚点 core.config._APP_ROOT、runtime 的 _BOUND_PORT/_SERVING，以及
#      TQ_* 环境变量（TQ_APP_ROOT 一旦残留，runtime.data_dir() 就锚到仓库根 data/）；
#   6. sys.path / sys.argv / sys.frozen（alembic env、vendored 引导脚本、打包态桩
#      都会改它们，且 sys.path 会无界增长、把 vendor/chan_v12 顶到前面）；
#   7. FastAPI app.dependency_overrides（test_client 覆盖 get_db 后没清）；
#   8. 交易互斥占位 core.services.trade_mutex._RESERVATIONS（用例后调 reset()）；
#   9. app.router.routes：有用例往全局 app 上 include_router，路由表会永久变长
#      （test_chan_data 的路由计数断言在串跑时多出 1 条即此）；
#  10. logging 的 handler/level/disable：用例加 handler、改级别后不还原，后续用例
#      的日志断言与文件句柄都受影响；
#  11. 模块级 HTTP 客户端实例（httpx.Client / requests.Session）：连接池与
#      MockTransport 一起被后续用例复用；
#  12. 生产库回落：TQ_DB_PATH 强制指到临时库，并在会话开始断言库路径不在
#      main/data 下（详见 _assert_db_not_production）。
#
# 需要真实外部环境的用例不受影响：它们在用例体内自行注入/连接，还原发生在用例之后。

_MISSING = object()

#: 需要保持「模块对象身份」不变的模块（被替换/重载会让后续用例的
#: monkeypatch.setattr("模块.属性") 打空——用例自己的类来自旧模块对象）。
_ISOLATION_MODULES = (
    "core.config", "core.runtime", "core.db", "core.main",
    "core.tq.utils", "core.tq.formula", "core.tq.data", "core.tq.alert", "core.tq.gate",
    "core.tq.link_watchdog",
    "core.engine.live_engine", "core.engine.tdx_tq_dispatcher",
    "core.engine.http_bridge_dispatcher", "core.engine.ths_ui_dispatcher",
    "core.engine.market_rules", "core.services.live_service",
    "core.services.live_data_health", "core.services.trade_mutex",
    "core.selection.field_dict", "core.selection.replay",
    "core.selection.engine", "core.selection.warehouse",
)

#: 模块级注入缝（测试用字符串路径 patch 的目标）。被替换成假对象/替身函数后
#: 必须还原成原始对象，否则后续用例的 patch 会打在替身上、代码走真实实现。
_ISOLATION_SEAMS = (
    ("core.config", ("app_root", "is_frozen_app", "load_config", "use_app_root",
                     "ensure_config", "get_config_path")),
    ("core.runtime", ("app_root", "use_app_root", "data_dir", "data_path",
                      "legacy_data_dir")),
    ("core.tq.utils", ("get_tq", "get_tdx_lock", "is_frozen_app", "load_config",
                       "probe_link", "reconnect_link", "link_state",
                       "note_probe_failure", "ensure_tdx_ready",
                       "_find_tdx_pid", "_list_tdx_processes", "_pid_alive",
                       "_tdx_path")),
    ("core.tq.formula", ("get_tq", "get_tdx_lock")),
    ("core.tq.data", ("get_tq", "TQData")),
    ("core.tq.alert", ("get_tq",)),
    ("core.engine.tdx_tq_dispatcher", ("get_tq", "_tqconst", "load_config")),
    ("core.engine.live_engine", ("now_shanghai", "load_config")),
    ("core.engine.http_bridge_dispatcher", ("load_config",)),
    ("core.engine.ths_ui_dispatcher", ("get_tq",)),
    ("core.services.live_data_health", ("data_path",)),
)

#: 进程级单值全局（直接赋值型缓存）。
_ISOLATION_GLOBALS = (
    ("core.config", ("_APP_ROOT",)),
    ("core.runtime", ("_BOUND_PORT", "_SERVING")),
    ("core.tq.utils", ("_tq", "_tq_initialized", "_lock_timeout_cache",
                       "_tdx_pid", "_pid_check_at",
                       "_link_generation", "_link_state", "_link_last_ok_at",
                       "_link_last_error", "_link_reconnect_count",
                       "_probe_fail_streak", "_link_settings_cache")),
    ("core.tq.link_watchdog", ("_watchdog", "_settings_cache")),
)

#: 进程级注册表（dict）：用例后清回原样。
_ISOLATION_DICTS = (
    ("core.services.live_service", ("ENGINES", "MINUTE_DOWNLOADERS")),
    ("core.selection.field_dict", ("FIELD_REGISTRY",)),
    ("core.selection.replay", ("_CTX_CACHE", "_CTX_ORDER")),
)

#: 模块自带 reset() 的进程级状态：直接调用（覆盖 _SEQ 这类不可快照的量）。
_ISOLATION_RESET_HOOKS = (
    ("core.services.trade_mutex", "reset"),
)

#: 需要「模块内函数/类方法被替换后还原」的模块。用例里 `obj.fn = 替身`（直接赋值、
#: 不走 monkeypatch）不会自动还原，后面读到的是替身：例如某个用例把
#: `TdxTqDispatcher.check_price_limit` 换成恒返回 None，后续用例的涨跌停校验就
#: 静默失效；把 `core.api.chan.sheet_fill` 换成别处的函数，源码断言读到的就是
#: 另一个函数的源码。
_ISOLATION_ATTR_MODULES = _ISOLATION_MODULES + (
    "core.api.chan", "core.api.live", "core.api.backtest",
    "core.chan.chan_monitor_service", "core.chan.chan_execution_service",
    "core.selection.engine", "core.selection.service",
    "core.selection.warehouse", "core.selection.field_dict",
)

#: 需要恢复的环境变量前缀（TQ_APP_ROOT 残留会让数据目录锚错，TQ_DB_PATH 同理）。
_ISOLATION_ENV_PREFIX = "TQ_"

#: 平台自有顶层包前缀：这些包的模块对象身份全程保持，不做「弹出后重建」。
_ISOLATION_PKG_PREFIXES = ("core", "desktop", "tq_iquant_shared")

_ISOLATION_STATE = {
    "modules": {}, "seams": {}, "globals": {}, "dicts": {},
    "callables": {}, "methods": {}, "clients": {}, "scanned": set(),
    "routes": None, "loggers": None, "log_disable": None,
    "syspath": None, "argv": None, "frozen": _MISSING, "env": None,
}


def _client_types() -> tuple:
    """模块级 HTTP 客户端实例类型（未安装则只按 duck-typing 兜底）。"""
    types = []
    try:
        import httpx
        types += [httpx.Client, httpx.AsyncClient]
    except Exception:  # noqa: BLE001
        pass
    try:
        import requests
        types.append(requests.Session)
    except Exception:  # noqa: BLE001
        pass
    return tuple(types)

_ATTR_KINDS = (staticmethod, classmethod, property)


def _is_attr_swap_target(obj) -> bool:
    """是否是「可被替身覆盖」的模块级/类级成员（函数、类、描述符）。"""
    return (isinstance(obj, _ATTR_KINDS) or isinstance(obj, type)
            or callable(obj))


def _capture_isolation_state() -> None:
    """增量快照：只记录第一次见到的值（作为「原始态」）。"""
    import importlib

    st = _ISOLATION_STATE
    for name in _ISOLATION_MODULES:
        if name in st["modules"]:
            continue
        try:
            st["modules"][name] = importlib.import_module(name)
        except Exception:  # noqa: BLE001 — 导入失败不参与隔离
            continue
    # 全量记录平台自有模块对象：任何一处「弹出 + 重新导入」都会让后续用例的
    # 字符串 patch（"core.xx.yy"）打到另一份模块对象上，或者直接解析不到。
    for name, mod in list(sys.modules.items()):
        if mod is None or name in st["modules"]:
            continue
        if name.split(".")[0] in _ISOLATION_PKG_PREFIXES:
            st["modules"][name] = mod
    # 模块级函数/类 + 类方法：用例里 `obj.attr = 替身`（不走 monkeypatch）不会自动
    # 还原，快照原始对象供用例后装回。
    for name in _ISOLATION_ATTR_MODULES:
        mod = st["modules"].get(name)
        if mod is None:
            continue
        for attr_name, obj in list(vars(mod).items()):
            if attr_name.startswith("__") or not _is_attr_swap_target(obj):
                continue
            key = (name, attr_name)
            if key not in st["callables"]:
                st["callables"][key] = obj
            if isinstance(obj, type) and obj.__module__ == name:
                if key not in st["methods"]:
                    st["methods"][key] = {
                        k: v for k, v in list(vars(obj).items())
                        if not k.startswith("__") and _is_attr_swap_target(v)
                    }
    for mod_name, attrs in _ISOLATION_SEAMS:
        mod = st["modules"].get(mod_name)
        if mod is None:
            continue
        for attr in attrs:
            key = (mod_name, attr)
            if key in st["seams"]:
                continue
            if hasattr(mod, attr):
                st["seams"][key] = getattr(mod, attr)
    # 模块级 HTTP 客户端实例：只用首次见到的那个（每个模块只扫一次）
    client_types = _client_types()
    if client_types:
        for name, mod in st["modules"].items():
            if name in st["scanned"]:
                continue
            st["scanned"].add(name)
            for attr_name, obj in list(vars(mod).items()):
                if attr_name.startswith("__") or not isinstance(obj, client_types):
                    continue
                st["clients"].setdefault((name, attr_name), obj)
    # 全局 app 的路由表 + logging 配置：都是用例会改、又不会自动还原的进程级状态
    if st["routes"] is None:
        st["routes"] = list(app.router.routes)
    if st["loggers"] is None:
        import logging as _logging
        root = _logging.getLogger()
        snap = {"__root__": (root.level, list(root.handlers), root.propagate)}
        for lname, lg in list(_logging.Logger.manager.loggerDict.items()):
            if isinstance(lg, _logging.Logger):
                snap[lname] = (lg.level, list(lg.handlers), lg.propagate)
        st["loggers"] = snap
        st["log_disable"] = _logging.root.manager.disable
    for mod_name, attrs in _ISOLATION_GLOBALS:
        mod = st["modules"].get(mod_name)
        if mod is None:
            continue
        for attr in attrs:
            key = (mod_name, attr)
            if key in st["globals"]:
                continue
            if hasattr(mod, attr):
                st["globals"][key] = getattr(mod, attr)
    for mod_name, attrs in _ISOLATION_DICTS:
        mod = st["modules"].get(mod_name)
        if mod is None:
            continue
        for attr in attrs:
            key = (mod_name, attr)
            if key in st["dicts"]:
                continue
            value = getattr(mod, attr, None)
            if isinstance(value, dict):
                st["dicts"][key] = dict(value)
            elif isinstance(value, list):
                st["dicts"][key] = list(value)
    if st["syspath"] is None:
        st["syspath"] = list(sys.path)
    if st["argv"] is None:
        st["argv"] = list(sys.argv)
    if st["frozen"] is _MISSING:
        st["frozen"] = getattr(sys, "frozen", _MISSING)
    if st["env"] is None:
        st["env"] = {k: v for k, v in os.environ.items()
                     if k.startswith(_ISOLATION_ENV_PREFIX)}


def _restore_isolation_state() -> None:
    """把上面快照到的全局态还原回原始值（失败项只记录，不影响用例结论）。"""
    st = _ISOLATION_STATE
    # 1) 模块对象身份：被替换/重载/弹出重建的模块装回原对象，并保证父包属性指回
    #    同一个对象——否则 pytest 解析 "core.engine.xxx" 这类 patch 目标时会在
    #    父包上取不到子模块属性（表现为 'module' object ... has no attribute ...）。
    for name, mod in st["modules"].items():
        if sys.modules.get(name) is not mod:
            sys.modules[name] = mod
        parent_name, _, child = name.rpartition(".")
        if not parent_name:
            continue
        parent = st["modules"].get(parent_name) or sys.modules.get(parent_name)
        if parent is None:
            continue
        try:
            if getattr(parent, child, _MISSING) is not mod:
                setattr(parent, child, mod)
        except Exception:  # noqa: BLE001
            pass
    # 2.0) 白名单注入缝（配置/路径/时钟/TQ 取数入口）
    for (mod_name, attr), original in st["seams"].items():
        mod = sys.modules.get(mod_name) or st["modules"].get(mod_name)
        if mod is None:
            continue
        try:
            if getattr(mod, attr, _MISSING) is not original:
                setattr(mod, attr, original)
        except Exception:  # noqa: BLE001
            pass
    # 2) 模块级函数/类被替身覆盖 → 装回原对象（先于类方法还原，保证类对象是原的）
    for (mod_name, attr), original in st["callables"].items():
        mod = st["modules"].get(mod_name) or sys.modules.get(mod_name)
        if mod is None:
            continue
        try:
            if getattr(mod, attr, _MISSING) is not original:
                setattr(mod, attr, original)
        except Exception:  # noqa: BLE001
            pass
    # 2.1) 类方法被实例/直接赋值型替身覆盖 → 装回原始描述符
    for (mod_name, cls_name), snapshot in st["methods"].items():
        mod = st["modules"].get(mod_name) or sys.modules.get(mod_name)
        cls = getattr(mod, cls_name, None) if mod is not None else None
        if not isinstance(cls, type):
            continue
        current = vars(cls)
        for attr, original in snapshot.items():
            if current.get(attr, _MISSING) is original:
                continue
            try:
                setattr(cls, attr, original)
            except Exception:  # noqa: BLE001
                pass
    # 3) 单值全局
    for (mod_name, attr), original in st["globals"].items():
        mod = sys.modules.get(mod_name) or st["modules"].get(mod_name)
        if mod is None:
            continue
        try:
            if getattr(mod, attr, _MISSING) is not original:
                setattr(mod, attr, original)
        except Exception:  # noqa: BLE001
            pass
    # 4) 注册表：清回原始内容；期间新建的引擎尽力置停，别让它继续跑
    for (mod_name, attr), original in st["dicts"].items():
        mod = sys.modules.get(mod_name) or st["modules"].get(mod_name)
        if mod is None:
            continue
        current = getattr(mod, attr, None)
        if isinstance(current, list):
            try:
                if list(current) != original:
                    current[:] = original
            except Exception:  # noqa: BLE001
                pass
            continue
        if not isinstance(current, dict):
            continue
        for key, value in list(current.items()):
            if key in original:
                continue
            try:
                if hasattr(value, "_stop_requested"):
                    value._stop_requested = True
            except Exception:  # noqa: BLE001
                pass
        try:
            current.clear()
            current.update(original)
        except Exception:  # noqa: BLE001
            pass
    # 4.1) 模块级 HTTP 客户端实例（连接池/MockTransport 不串用例）
    for (mod_name, attr), original in st["clients"].items():
        mod = sys.modules.get(mod_name) or st["modules"].get(mod_name)
        if mod is None:
            continue
        try:
            if getattr(mod, attr, _MISSING) is not original:
                setattr(mod, attr, original)
        except Exception:  # noqa: BLE001
            pass
    # 4.2) 全局 app 路由表：用例 include_router 加进来的路由要摘掉
    if st["routes"] is not None:
        try:
            routes = app.router.routes
            if len(routes) != len(st["routes"]) or any(
                    a is not b for a, b in zip(routes, st["routes"])):
                routes[:] = st["routes"]
        except Exception:  # noqa: BLE001
            pass
    # 4.3) logging：handler/level/propagate/全局 disable
    import logging as _logging
    if st["loggers"] is not None:
        root = _logging.getLogger()
        for lname, (level, handlers, propagate) in st["loggers"].items():
            lg = root if lname == "__root__" else _logging.Logger.manager.loggerDict.get(lname)
            if not isinstance(lg, _logging.Logger):
                continue
            try:
                if lg.level != level:
                    lg.setLevel(level)
                if list(lg.handlers) != handlers:
                    lg.handlers[:] = handlers
                if lg.propagate != propagate:
                    lg.propagate = propagate
            except Exception:  # noqa: BLE001
                pass
        if (st["log_disable"] is not None
                and _logging.root.manager.disable != st["log_disable"]):
            _logging.disable(st["log_disable"])
    # 5) 环境变量（只还原 TQ_*：新增的删掉、改过的改回）
    env_base = st["env"] or {}
    for key in [k for k in os.environ
                if k.startswith(_ISOLATION_ENV_PREFIX) and k not in env_base]:
        os.environ.pop(key, None)
    for key, value in env_base.items():
        if os.environ.get(key) != value:
            os.environ[key] = value
    # 6) 解释器级：sys.path / argv / frozen
    if st["syspath"] is not None and list(sys.path) != st["syspath"]:
        sys.path[:] = st["syspath"]
    if st["argv"] is not None and list(sys.argv) != st["argv"]:
        sys.argv[:] = st["argv"]
    if st["frozen"] is not _MISSING:
        if getattr(sys, "frozen", _MISSING) is not st["frozen"]:
            sys.frozen = st["frozen"]
    # 7) FastAPI 依赖覆盖（test_client 注入 get_db 后未清会串到后续用例）
    try:
        app.dependency_overrides.clear()
    except Exception:  # noqa: BLE001
        pass
    # 8) 模块自带 reset() 的进程级状态（交易互斥占位等）
    for mod_name, fn_name in _ISOLATION_RESET_HOOKS:
        mod = st["modules"].get(mod_name) or sys.modules.get(mod_name)
        if mod is None:
            continue
        try:
            getattr(mod, fn_name)()
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(scope="session", autouse=True)
def _isolation_baseline():
    """会话级：记录第一次见到的原始全局态（供逐用例还原）。"""
    _capture_isolation_state()
    yield


@pytest.fixture(scope="session", autouse=True)
def _assert_db_not_production():
    """护栏：测试进程的库必须在临时目录，绝不能落到 main/data（生产 dev.db）。

    背景：TQ_DB_PATH 缺失时 core.db._db_path() 会按 config.yaml 的
    ``database.sqlite_path`` 解析到 main/data/dev.db；生产库里那条
    ``chan_order_sheet id=1（000003 端到端测试样本 / operator=e2e-test）``
    就是某次回落写进去的。这里在会话开始就断言，任何回落都直接报错而不是静默写库。
    """
    from core import db as core_db

    db_file = Path(str(core_db._db_file)).resolve()
    assert db_file == Path(str(_TEST_DB_PATH)).resolve(), (
        f"测试库未重定向到临时文件：{db_file}（期望 {_TEST_DB_PATH}）")
    project_data = (Path(__file__).resolve().parents[2] / "data").resolve()
    assert project_data not in db_file.parents, f"测试库落在生产数据目录：{db_file}"
    assert "tq_test_" in db_file.name, f"测试库文件名不合规：{db_file}"
    yield


@pytest.fixture(autouse=True)
def _isolate_process_globals(_isolation_baseline):
    """逐用例还原进程级全局态（详见本节顶部说明）。"""
    _capture_isolation_state()
    yield
    _restore_isolation_state()


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def test_client(db_session):
    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


#: 共用账户钉住值（三通道）。用例不再各自写一份，避免漂移。
PINNED_TDX_ACCOUNT = "TEST-TDX-8888"
PINNED_THS_ACCOUNT = "TEST-THS-8888"
PINNED_GOLDMINER_ACCOUNT = "TEST-GOLDMINER-8888"


@pytest.fixture
def pinned_account_config(monkeypatch):
    """把 ``live_service.load_config`` 包一层，钉住三通道账户号（其余键沿用本机配置）。

    钉住的键（缺一个都会踩 fail-closed）：
    - ``tq_trade.account`` → tdx 通道账户键；
    - ``ths_ui.account`` → 同花顺通道账户键；
    - ``goldminer.account_id`` → goldminer 桥账户键。

    为什么必须钉住：同一用例内启动两个实盘会话时，``_account_key_guard`` 按
    「账户身份」判独占；账户键解析不到（本机 config.yaml 常为空）会降级成
    ``engine:<key>`` 并按 fail-closed 返回 409 ``account_exclusive_degraded``，
    把「不同引擎可并行」「键鼠软拦需 ack」这类断言整体挡住（且随机器配置漂移）。
    钉住后账户身份恒定，用例只验证它真正要验证的规则。

    用法：在用例参数里加 ``pinned_account_config`` 即可；若该用例还需要改别的
    config 键，在用例体里再 ``monkeypatch.setattr(live_service, "load_config", ...)``
    包住 ``live_service.load_config``（此时它已经是钉好账户的版本）。

    需要构造「账户无法解析」场景的用例**不要**用本 fixture（显式清空账户配置）。
    """
    from core.services import live_service as live_svc

    base_load_config = live_svc.load_config

    def _load():
        cfg = dict(base_load_config() or {})
        tq = dict(cfg.get("tq_trade") or {})
        tq["account"] = PINNED_TDX_ACCOUNT
        cfg["tq_trade"] = tq
        ths = dict(cfg.get("ths_ui") or {})
        ths["account"] = PINNED_THS_ACCOUNT
        cfg["ths_ui"] = ths
        gm = dict(cfg.get("goldminer") or {})
        gm["account_id"] = PINNED_GOLDMINER_ACCOUNT
        cfg["goldminer"] = gm
        return cfg

    monkeypatch.setattr(live_svc, "load_config", _load)
    return _load
