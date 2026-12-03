# -*- coding: utf-8 -*-
"""启动期数据库版本门禁 + 安装器升级快照校验。

两块职责，都在 ``core.db.init_db`` 里被调用，只做「启动前的安全闸」：

1. **版本门禁**：读库里的 ``alembic_version``，与本地迁移图比对——
   - 空库 / 版本是本地 head 的祖先 → 允许 ``upgrade head``；
   - 等于本地 head → 直接启动，不做任何 schema 变更；
   - 不在本地迁移图里（典型是被更新版本的程序迁移过）→ 抛
     :class:`DatabaseVersionError` 拒绝启动，**绝不自动 downgrade**。
2. **升级快照校验**：安装器选择「保留数据升级」时，会在覆盖程序文件前用
   ``VACUUM INTO`` 生成快照，并写 ``data/upgrade/pending.json``。首启迁移前
   从快照读基线（用户表数 + 五张实盘表行数），迁移后复核不得减少；不符或
   迁移过程抛错，都原子还原快照并报错，不留半截库。

设计约束：
- 本模块不创建引擎、不执行迁移，迁移仍由 ``core.db.init_db`` 负责；
- 快照只读（``mode=ro``）；WAL 库在只读介质上打不开时，复制三件套到临时
  目录再读，绝不写原库；
- 还原只做 ``os.replace``（同盘原子替换），并在替换前 dispose 连接池。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from core.config import app_root, is_frozen_app

logger = logging.getLogger(__name__)

#: 安装器/首启约定的升级标记（相对数据根）。
PENDING_MARKER_REL = Path("data") / "upgrade" / "pending.json"

#: 升级后必须「行数不减少」的五张实盘表（安装器数据处置页展示的同一组）。
LIVE_TABLES = (
    "live_sessions",
    "live_orders",
    "live_trades",
    "live_account_snapshots",
    "live_reconciliation_reports",
)

#: 版本不兼容时服务子进程的退出码（supervisor 据此停止自动重试）。
EXIT_DB_INCOMPATIBLE = 4


class DatabaseVersionError(RuntimeError):
    """数据库版本不是本地迁移图的祖先，拒绝启动（绝不 downgrade）。"""


class UpgradeVerificationError(RuntimeError):
    """升级前快照缺失 / 升级后校验不通过（已原子还原快照）。"""


# ---------------------------------------------------------------- 版本门禁
def _revision_ancestors(script, head: str) -> set:
    """收集某个 head 及其在本地迁移图中的全部祖先 revision。"""
    seen = set()
    stack = [head]
    while stack:
        rev_id = stack.pop()
        if rev_id in seen:
            continue
        try:
            rev = script.get_revision(rev_id)
        except Exception:  # noqa: BLE001 — 图上不存在的 revision 不算祖先
            continue
        if rev is None:
            continue
        seen.add(rev_id)
        down = rev.down_revision
        if down is None:
            continue
        if isinstance(down, (tuple, list)):
            stack.extend([str(x) for x in down if x])
        else:
            stack.append(str(down))
    return seen


def classify_revisions(script, current) -> str:
    """返回 ``head`` / ``ancestor`` / ``newer``。

    - ``head``：库版本集合与本地 head 完全一致；
    - ``ancestor``：空库，或每个库版本都在本地迁移图中且是某个 head 的祖先；
    - ``newer``：存在不在本地迁移图中的版本（更新版本迁移过 / 未知分支）。
    """
    current_set = {str(x) for x in current if x}
    heads = {str(x) for x in script.get_heads()}
    if not current_set:
        return "ancestor"
    if current_set == heads:
        return "head"
    known = set()
    for head in heads:
        known |= _revision_ancestors(script, head)
    if current_set <= known:
        return "ancestor"
    return "newer"


def version_mismatch_message(current, heads) -> str:
    cur = ", ".join(sorted(str(x) for x in current if x)) or "空"
    head = ", ".join(sorted(str(x) for x in heads if x)) or "空"
    return (
        "数据库迁移版本（%s）不属于当前程序的本地迁移图（本地 head：%s）。"
        "该库可能由更新版本的程序创建或迁移，当前程序拒绝启动，也不会自动降级。"
        "请安装与数据库版本匹配的新版程序；若刚做升级，请从 "
        "data\\snapshots\\pre-upgrade\\ 下的升级前快照恢复。" % (cur, head)
    )


# ---------------------------------------------------------------- 升级标记
def _marker_paths() -> list:
    """升级标记候选路径：可写数据根 → exe 同级（app_root 回落时两者不同）。"""
    paths = []
    try:
        paths.append(app_root() / PENDING_MARKER_REL)
    except Exception:  # noqa: BLE001 — 路径解析失败只影响标记发现
        pass
    try:
        if is_frozen_app():
            paths.append(Path(sys.argv[0]).resolve().parent / PENDING_MARKER_REL)
    except Exception:  # noqa: BLE001
        pass
    unique = []
    for p in paths:
        if p not in unique:
            unique.append(p)
    return unique


def read_pending_marker() -> Optional[dict]:
    """读取安装器写的升级标记；不存在/损坏返回 None（损坏只告警）。"""
    for path in _marker_paths():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("升级标记无法解析，忽略：%s（%s）", path, exc)
            continue
        if not isinstance(data, dict) or not str(data.get("snapshot") or "").strip():
            logger.warning("升级标记缺少 snapshot 字段，忽略：%s", path)
            continue
        data["_marker_path"] = str(path)
        return data
    return None


def clear_pending_marker(marker: dict) -> None:
    raw = str(marker.get("_marker_path") or "")
    if not raw:
        return
    try:
        Path(raw).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("删除升级标记失败：%s（%s）", raw, exc)


# ---------------------------------------------------------------- 只读统计
@contextmanager
def _ro_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """只读打开 SQLite；WAL 库打不开时复制三件套到临时目录再读。"""
    uri = "file:%s?mode=ro" % db_path.as_posix()
    tmpdir = None
    try:
        try:
            con = sqlite3.connect(uri, uri=True, timeout=10)
            con.execute("select count(*) from sqlite_master").fetchone()
            yield con
            return
        except sqlite3.Error:
            tmpdir = Path(tempfile.mkdtemp(prefix="tq_db_ro_"))
            base = db_path.name
            for suffix in ("", "-wal", "-shm"):
                src = Path(str(db_path) + suffix)
                if src.is_file():
                    shutil.copy2(src, tmpdir / (base + suffix))
            target = tmpdir / base
            con = sqlite3.connect(
                "file:%s?mode=ro" % target.as_posix(), uri=True, timeout=10)
            try:
                yield con
            finally:
                con.close()
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)


def collect_counts(db_path: Path) -> dict:
    """统计用户表数与五张实盘表行数（表不存在按 0 计）。

    返回 ``{"table_count": int, "rows": {表名: 行数}}``。读取失败抛
    ``sqlite3.Error`` / ``OSError``，由调用方决定是拒绝还是降级。
    """
    db_path = Path(db_path)
    with _ro_connection(db_path) as con:
        names = {
            str(row[0])
            for row in con.execute(
                "select name from sqlite_master where type='table' "
                "and name not like 'sqlite_%'")
        }
        rows = {}
        for table in LIVE_TABLES:
            if table in names:
                rows[table] = int(
                    con.execute('select count(*) from "%s"' % table).fetchone()[0])
            else:
                rows[table] = 0
        return {"table_count": len(names), "rows": rows}


def baseline_from_marker(marker: dict) -> dict:
    """从安装器快照读基线；快照缺失/不可读 → 拒绝迁移（无法保证可回滚）。"""
    snapshot = Path(str(marker.get("snapshot") or ""))
    if not snapshot.is_file():
        raise UpgradeVerificationError(
            "升级前快照不存在或不可读：%s。为避免在无法回滚的情况下迁移，"
            "已拒绝启动；请重新运行安装包并在数据处置页勾选需要保留的数据组，"
            "或从 data\\backup 手工恢复。" % snapshot)
    try:
        return collect_counts(snapshot)
    except (sqlite3.Error, OSError) as exc:
        raise UpgradeVerificationError(
            "升级前快照无法读取：%s（%s: %s）。已拒绝启动，数据库未被迁移。"
            % (snapshot, type(exc).__name__, exc)) from exc


# ---------------------------------------------------------------- 校验 / 还原
def _compare(before: dict, after: dict, live_checked: bool) -> list:
    problems = []
    if int(after.get("table_count", 0)) < int(before.get("table_count", 0)):
        problems.append(
            "用户表数减少（%s → %s）"
            % (before.get("table_count"), after.get("table_count")))
    if not live_checked:
        return problems
    before_rows = before.get("rows") or {}
    after_rows = after.get("rows") or {}
    for table in LIVE_TABLES:
        b = int(before_rows.get(table, 0))
        a = int(after_rows.get(table, 0))
        if a != b:
            problems.append("%s 行数不一致（升级前 %d → 升级后 %d）" % (table, b, a))
    return problems


def restore_snapshot(db_path, snapshot) -> None:
    """原子还原：dispose 连接池 → 清 WAL/journal → 复制到临时文件 → replace。"""
    from core.db import engine

    db_path = Path(db_path)
    snapshot = Path(snapshot)
    engine.dispose()
    for suffix in ("-wal", "-shm", "-journal"):
        side = Path(str(db_path) + suffix)
        try:
            side.unlink()
        except FileNotFoundError:
            pass
    tmp = db_path.with_name(db_path.name + ".restore-%d.tmp" % os.getpid())
    try:
        shutil.copy2(snapshot, tmp)
        os.replace(tmp, db_path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def verify_and_restore(db_path, marker: dict, baseline: dict) -> dict:
    """迁移后复核；不通过则原子还原快照并抛 UpgradeVerificationError。

    只有勾选了「实盘交易数据」组时才比对五张实盘表行数（要求与安装前一致）；
    未勾选时该组本来就要被清空，不能拿快照行数做校验。
    """
    checked = set(str(x) for x in (marker.get("groups") or []))
    live_checked = "live" in checked
    after = collect_counts(Path(db_path))
    problems = _compare(baseline, after, live_checked)
    if problems:
        snapshot = str(marker.get("snapshot") or "")
        try:
            restore_snapshot(db_path, snapshot)
        except OSError as exc:
            raise UpgradeVerificationError(
                "升级后数据校验不通过（%s），且自动还原快照失败（%s）。"
                "请立即停止程序，用 %s 手工替换数据库。"
                % ("；".join(problems), exc, snapshot)) from exc
        raise UpgradeVerificationError(
            "升级后数据校验不通过：%s。已原子还原升级前快照（%s），"
            "数据库保持升级前状态，服务未启动。请保留现场并联系维护方。"
            % ("；".join(problems), snapshot))
    return after


# ---------------------------------------------------------------- 数据根接入
def _same_path(left: Path, right: Path) -> bool:
    try:
        return str(left.resolve()).lower() == str(right.resolve()).lower()
    except OSError:
        return str(left).lower() == str(right).lower()


def _database_is_empty(db_path: Path) -> bool:
    """目标库是否需要接入旧库：不存在/0 字节/没有任何用户表都算空。"""
    if not db_path.exists() or db_path.stat().st_size == 0:
        return True
    try:
        with _ro_connection(db_path) as con:
            names = [
                row[0] for row in con.execute(
                    "select name from sqlite_master where type='table' "
                    "and name not like 'sqlite_%'")
            ]
        return not names
    except (sqlite3.Error, OSError) as exc:
        raise UpgradeVerificationError(
            "目标数据库无法读取（%s: %s），为避免覆盖用户数据已拒绝启动：%s"
            % (type(exc).__name__, exc, db_path)) from exc


def prepare_target_database(db_path, marker: dict) -> None:
    """把安装器快照接入程序实际使用的数据根。

    安装器探测到的旧数据根可能与新版 ``app_root()`` 不同（安装目录 vs
    ``%LOCALAPPDATA%``）。只要目标库还是空的，就用升级前快照（一致的旧库）
    填充目标库，避免新版静默新建空库；目标库已有数据时以目标库为准，快照
    只用于校验/回滚，绝不覆盖用户正在用的库。
    """
    db_path = Path(db_path)
    source_db = Path(str(marker.get("db_path") or ""))
    if source_db and _same_path(source_db, db_path):
        return
    if not _database_is_empty(db_path):
        logger.warning(
            "安装器探测的旧库在 %s，程序数据根为 %s；目标库已有数据，"
            "按目标库启动（快照仅用于校验/回滚）", source_db, db_path)
        return
    snapshot = Path(str(marker.get("snapshot") or ""))
    if not snapshot.is_file():
        raise UpgradeVerificationError(
            "旧库位于 %s，程序数据根为 %s，但升级前快照不存在：%s。"
            "为避免静默新建空库，已拒绝启动；请重新运行安装包选择保留数据，"
            "或手工把旧库复制到目标数据根。" % (source_db, db_path, snapshot))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_name(db_path.name + ".adopt-%d.tmp" % os.getpid())
    try:
        shutil.copy2(snapshot, tmp)
        os.replace(tmp, db_path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    logger.warning(
        "安装器探测的旧库在 %s，程序数据根为 %s：已用升级前快照接入旧库"
        "（%s 原文件保持不动）", source_db, db_path, source_db)


def apply_group_selection(db_path, marker: dict) -> dict:
    """首启迁移完成后按勾选清理未保留的数据组，并做外键完整性检查。

    依赖组（组合策略/策略/公式/股票池）未保留会导致 live_* 外键悬空：
    ``PRAGMA foreign_key_check`` 一旦发现违规，原子还原升级前快照并报错，
    绝不清标记继续启动。
    """
    from core import data_groups

    summary = data_groups.apply_group_selection(db_path, marker)
    violations = data_groups.foreign_key_violations(db_path)
    if violations:
        snapshot = str(marker.get("snapshot") or "")
        tables = sorted({str(v[0]) for v in violations})
        try:
            restore_snapshot(db_path, snapshot)
        except OSError as exc:
            raise UpgradeVerificationError(
                "数据组依赖缺失（外键违规表：%s），且自动还原快照失败（%s）。"
                "请立即停止程序，用 %s 手工替换数据库。"
                % (", ".join(tables), exc, snapshot)) from exc
        raise UpgradeVerificationError(
            "数据组依赖缺失，请重新安装并勾选实盘依赖基础配置"
            "（PRAGMA foreign_key_check 违规表：%s；涉及 %d 行）。"
            "已原子还原升级前快照（%s），服务未启动。"
            % (", ".join(tables), len(violations), snapshot))
    return summary
