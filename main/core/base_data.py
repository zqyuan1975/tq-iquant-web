# -*- coding: utf-8 -*-
"""随包基础数据优先级（selection_seed 等）。

发布形态只有「带基础数据的完整包」一种，不另做瘦包。首启按覆盖区间决定用哪份：

- 旧安装覆盖日 ``>=`` 包内覆盖日 → 用旧的，跳过复制；
- 旧安装缺失或更旧 → 用包内的（更旧时只补 ``> 旧覆盖日`` 的缺口，不整份覆盖）；
- 用户未勾选该数据组 → 包内数据既不覆盖也不清空。

业务库 ``dev.db`` 不随包，永远取旧安装的（按勾选组由 data_groups 处置）。
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

#: 有日期口径、可按「缺口」增量补的表（其余表仅在目标为空时整表补）
DATE_TABLES = (
    ("selection_wh_daily", "trade_date"),
    ("board_industry_snapshots", "as_of"),
    ("board_stock_snapshots", "as_of"),
    ("corporate_actions", "ex_date"),
)

SUPPRESS_FILE = Path("data") / "upgrade" / "seed_import.disabled"


def seed_manifest_path(seed_gz: Path) -> Path:
    return Path(seed_gz).with_name("selection_seed.sqlite3.manifest.json")


def read_seed_manifest(seed_gz: Path) -> dict:
    path = seed_manifest_path(seed_gz)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def package_coverage(manifest: dict) -> dict:
    as_of = manifest.get("as_of") or {}
    return {
        "selection": str(as_of.get("selection_wh_daily") or ""),
        "chan": str(as_of.get("board_industry_snapshots") or ""),
    }


def old_seed_coverage(db_path) -> str:
    """旧库条件选股宽库覆盖到哪一天；读不到返回空串。"""
    try:
        con = sqlite3.connect("file:%s?mode=ro" % Path(db_path).as_posix(), uri=True, timeout=10)
    except sqlite3.Error:
        return ""
    try:
        row = con.execute("select max(trade_date) from selection_wh_daily").fetchone()
        return str(row[0] or "")[:10] if row else ""
    except sqlite3.Error:
        return ""
    finally:
        con.close()


def _target_schema(con: sqlite3.Connection) -> str:
    try:
        rows = con.execute("select version_num from alembic_version").fetchall()
    except sqlite3.Error:
        return ""
    return ",".join(sorted({str(r[0]) for r in rows if r[0]}))


def _columns(con: sqlite3.Connection, table: str, db: str = "main") -> list:
    return [str(r[1]) for r in con.execute('PRAGMA %s.table_info("%s")' % (db, table))]


def _count(con: sqlite3.Connection, table: str) -> int:
    try:
        return int(con.execute('select count(*) from "%s"' % table).fetchone()[0])
    except sqlite3.Error:
        return -1


def _copy_coverage(db_path: Path, seed_gz: Path) -> bool:
    from core.services.corporate_action_sync import COVERAGE_FILE_NAME

    src = Path(seed_gz).parent / COVERAGE_FILE_NAME
    dst = Path(db_path).parent / COVERAGE_FILE_NAME
    if not src.is_file() or dst.exists():
        return False
    shutil.copy2(src, dst)
    return True


def merge_seed_gap(db_path: Path, seed_gz: Path, old_as_of: str) -> dict:
    """把包内种子中 ``> old_as_of`` 的缺口补进目标库；已有的行一律保留。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="tq_seed_gap_"))
    raw = tmp_dir / "seed.sqlite3"
    try:
        with gzip.open(seed_gz, "rb") as fin, raw.open("wb") as fout:
            shutil.copyfileobj(fin, fout, length=1 << 20)
        con = sqlite3.connect(str(db_path), timeout=60)
        try:
            con.execute("PRAGMA foreign_keys=OFF")
            con.execute("PRAGMA synchronous=OFF")
            con.execute("ATTACH DATABASE ? AS seed", (str(raw),))
            # ATTACH 之后 seed schema 下才有种子表
            seed_tables = {
                str(r[0]) for r in con.execute(
                    "select name from seed.sqlite_master where type='table'")}
            target_tables = {
                str(r[0]) for r in con.execute(
                    "select name from main.sqlite_master where type='table'")}
            added = {}
            con.execute("BEGIN IMMEDIATE")
            for table, date_col in DATE_TABLES:
                if table not in seed_tables or table not in target_tables:
                    continue
                seed_cols = _columns(con, table, "seed")
                target_cols = _columns(con, table)
                if date_col not in seed_cols or date_col not in target_cols:
                    continue
                common = [c for c in seed_cols if c in target_cols and c != "id"]
                col_sql = ", ".join('"%s"' % c for c in common)
                before = _count(con, table)
                con.execute(
                    'INSERT OR IGNORE INTO main."%s" (%s) SELECT %s FROM seed."%s" '
                    "WHERE %s > ?" % (table, col_sql, col_sql, table, date_col),
                    (old_as_of,))
                after = _count(con, table)
                added[table] = max(after - before, 0)
            # 目标为空的分片表整表补齐（方案/快照等非日期表）
            for table in seed_tables & target_tables:
                if table in added or _count(con, table) != 0:
                    continue
                seed_cols = _columns(con, table, "seed")
                target_cols = _columns(con, table)
                common = [c for c in seed_cols if c in target_cols and c != "id"]
                if not common:
                    continue
                col_sql = ", ".join('"%s"' % c for c in common)
                con.execute(
                    'INSERT OR IGNORE INTO main."%s" (%s) SELECT %s FROM seed."%s"'
                    % (table, col_sql, col_sql, table))
                added[table] = _count(con, table)
            con.commit()
            con.execute("DETACH DATABASE seed")
            return {"added": added, "rows": sum(added.values())}
        except Exception:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def suppress_seed_import(data_root: Path) -> Path:
    """未勾选条件选股组时落一个持久标记，避免下次启动又从包内种子灌回来。"""
    path = Path(data_root) / SUPPRESS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("selection group not selected at install time\n", encoding="utf-8")
    return path


def seed_import_suppressed(db_path: Path) -> bool:
    return (Path(db_path).parent.parent / SUPPRESS_FILE).is_file()


def _manifest_candidates(db_path: Path) -> list[Path]:
    """install-manifest.json 候选路径：数据根 + 安装根（TQ_APP_ROOT / exe 同级）。

    安装器把清单写在安装根；数据根在「不可写回落 LOCALAPPDATA」场景下与安装根
    不同，仅按 db_path.parent.parent 推算会漏读（2026-12-21 残留 C）。
    """
    out: list[Path] = []

    def add(path: Path) -> None:
        if path not in out:
            out.append(path)

    add(Path(db_path).parent.parent / "install-manifest.json")
    env_root = os.environ.get("TQ_APP_ROOT")
    if env_root:
        add(Path(env_root) / "install-manifest.json")
    try:
        exe = Path(sys.executable).resolve()
        # 源码模式的解释器不是安装根；打包版 exe（tq-iquant.exe）同级才是。
        if not exe.name.lower().startswith("python"):
            add(exe.parent / "install-manifest.json")
    except OSError:
        pass
    return out


def data_group_checked(db_path: Path, group_id: str) -> bool:
    """安装时是否勾选了某数据组（读 install-manifest.json 的 groups[].checked）。

    业务种子（组合策略+回测）属于 backtest 组：用户不勾选该组时，首启不得把
    随包预置的 8 条策略/回测灌回刚被清空的库（2026-12-21 P2）。无清单（源码
    模式/老安装）或缺该组条目时返回 True——不阻断、保持向后兼容。
    """
    for manifest in _manifest_candidates(db_path):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for g in data.get("groups") or []:
            if isinstance(g, dict) and g.get("id") == group_id:
                return bool(g.get("checked", True))
    return True


def record_applied(data_root: Path, source: dict) -> None:
    """把首启实际采用的数据来源回写到 install-manifest.json（安装器已写基础字段）。"""
    path = Path(data_root) / "install-manifest.json"
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    data["applied_base_data"] = source
    data["applied_at"] = datetime.now().isoformat(timespec="seconds")
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("回写 install-manifest.json 失败：%s（%s）", path, exc)


def apply_seed_priority(db_path: Path, data_root: Path, selection_checked: bool) -> dict:
    """首启按勾选与覆盖区间应用随包基础数据，返回决策摘要。"""
    from core.selection.seed_import import (
        copy_packaged_sidecar_files, default_seed_path)

    seed_gz = default_seed_path()
    if seed_gz is None or not seed_gz.is_file():
        return {"source": "none", "reason": "no_package_seed"}
    if not selection_checked:
        suppress_seed_import(data_root)
        logger.warning("基础数据：未勾选「条件选股历史」，包内种子不覆盖也不清理")
        return {"source": "none", "reason": "group_unchecked"}

    # 用户重新勾选该组时解除上次安装留下的抑制标记
    suppressed = Path(data_root) / SUPPRESS_FILE
    if suppressed.is_file():
        try:
            suppressed.unlink()
        except OSError:
            pass

    manifest = read_seed_manifest(seed_gz)
    pkg = package_coverage(manifest).get("selection", "")
    old = old_seed_coverage(db_path)
    summary = {
        "source": "old",
        "old_as_of": old,
        "package_as_of": pkg,
        "seed": str(seed_gz),
    }
    if not pkg:
        summary["source"] = "package"
        summary["reason"] = "manifest_missing"
        return summary
    if old and old >= pkg:
        logger.info("基础数据：旧安装覆盖 %s 不早于包内 %s，使用旧数据并跳过复制", old, pkg)
        copy_packaged_sidecar_files(Path(db_path), seed_gz)
        return summary
    if not old:
        summary["source"] = "package"
        summary["reason"] = "old_missing"
        logger.warning("基础数据：旧安装无选股覆盖，条件选股数据为空时将由种子导入")
        return summary

    schema = str(manifest.get("schema_version") or "")
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        target_schema = _target_schema(con)
    finally:
        con.close()
    if schema and target_schema and schema != target_schema:
        logger.warning("基础数据：种子 schema %s 与目标 %s 不一致，跳过缺口补齐", schema, target_schema)
        summary.update({"source": "old", "reason": "schema_mismatch"})
        return summary

    result = merge_seed_gap(Path(db_path), seed_gz, old)
    copy_packaged_sidecar_files(Path(db_path), seed_gz)
    summary.update({
        "source": "package_gap",
        "added_rows": result.get("rows", 0),
        "added_tables": result.get("added", {}),
    })
    logger.warning(
        "基础数据：旧覆盖 %s 早于包内 %s，已按缺口补 %s 行（%s）",
        old, pkg, result.get("rows", 0), result.get("added", {}))
    return summary
