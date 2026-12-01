import os
import tempfile
from pathlib import Path

# 测试环境禁用内嵌备份调度：集成测试用 `with TestClient(app)` 会触发 lifespan，
# 否则 15:10 之后会真的 VACUUM 真实 dev.db 并写备份记录/文件（测试不应有副作用）。
os.environ.setdefault("TQ_BACKUP_SCHEDULER_DISABLED", "1")
# P0-1（2026-11-23）：公司行为审计在回测启动/15:05 轮次后台自动触发，
# 会卡通道取数并写诊断表。测试进程统一关闭自动触发，避免异步写库与取数。
os.environ.setdefault("TQ_AUTO_CA_AUDIT_DISABLED", "1")
# N3（2026-11-23）：体检轮换抽样游标落临时文件，避免测试写仓库 data/。
import tempfile as _tempfile
os.environ.setdefault(
    "TQ_HEALTH_CURSOR_PATH",
    os.path.join(_tempfile.gettempdir(), "tq_health_sample_cursor_test.json"))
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
# 安全防护守卫测试禁用（2026-11-28）：vendor 完整性/单实例锁等在测试环境不适用
os.environ.setdefault("TQ_SECURITY_CHECK_DISABLED", "1")
# 双保险：库路径重定向到临时文件。即便闸被人关掉，lifespan 的初始化也不会落到
# main/data/dev.db；同时让「测试进程写真实库」这类事故从根上断掉。
_TEST_DB_PATH = Path(tempfile.gettempdir()) / ("tq_test_%d.db" % os.getpid())
os.environ.setdefault("TQ_DB_PATH", str(_TEST_DB_PATH))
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
