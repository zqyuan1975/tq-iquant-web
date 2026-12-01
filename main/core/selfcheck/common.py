"""自检检查项共用的小工具（只读）。

硬约束：这里所有 IO 都是只读的——SQLite 一律 ``mode=ro`` 打开（库不存在时报错
而不是新建空库），文件只读不写，网络请求只由 ``--probe`` 显式开启。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence, Tuple


class CheckSkipped(Exception):
    """检查项被跳过（环境缺失 / 需要 --probe），不算失败。"""


class CheckFailed(Exception):
    """检查项无法执行（工具或环境问题），计入报告 errors。"""


def open_readonly(path: Path) -> sqlite3.Connection:
    """只读打开 SQLite。

    用 ``mode=ro`` 的原因：任何检查都不得改库；同时保证路径不存在时 sqlite 抛
    ``OperationalError``，绝不会顺手创建空库（自检污染数据目录是最坏的结果）。
    """
    path = Path(path)
    if not path.exists():
        raise CheckSkipped(f"数据库不存在：{path}")
    uri = "file:" + path.as_posix() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:  # pragma: no cover - 受文件系统状态影响
        raise CheckFailed(f"无法只读打开 {path.name}：{exc}") from exc
    conn.row_factory = sqlite3.Row
    return conn


def table_names(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute(
        "select name from sqlite_master where type='table'").fetchall()
    return [r[0] for r in rows]


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "select 1 from sqlite_master where type='table' and name=?",
        (name,)).fetchone()
    return row is not None


def require_tables(conn: sqlite3.Connection, names: Sequence[str],
                   where: str) -> None:
    """缺表直接算检查项失败：自检依赖的表不存在时，任何结论都不可信。"""
    existing = set(table_names(conn))
    missing = [n for n in names if n not in existing]
    if missing:
        raise CheckFailed(f"{where} 缺少数据表：{', '.join(missing)}")


def query(conn: sqlite3.Connection, sql: str,
          params: Iterable[Any] = ()) -> List[sqlite3.Row]:
    try:
        return conn.execute(sql, tuple(params)).fetchall()
    except sqlite3.Error as exc:
        raise CheckFailed(f"查询失败：{exc}") from exc


def scalar(conn: sqlite3.Connection, sql: str,
           params: Iterable[Any] = (), default: Any = None) -> Any:
    rows = query(conn, sql, params)
    if not rows:
        return default
    value = rows[0][0]
    return default if value is None else value


def tail_lines(path: Path, max_bytes: int = 512 * 1024,
               limit: int = 4000) -> List[str]:
    """读文件尾部若干行（不整文件读入，日志可能有上百 MB）。"""
    path = Path(path)
    if not path.exists() or not path.is_file():
        return []
    size = path.stat().st_size
    start = max(0, size - max_bytes)
    with open(path, "rb") as fh:
        fh.seek(start)
        blob = fh.read()
    text = blob.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # 首行可能被截断，丢弃
    return lines[-limit:]


def read_json(path: Path) -> Optional[dict]:
    path = Path(path)
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_text(path: Path) -> Optional[str]:
    path = Path(path)
    if not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def truncate(items: Iterable[Any], limit: int = 8,
             label: Optional[str] = None) -> Tuple[str, ...]:
    """取前 ``limit`` 项做样例，尾部给出「其余 N 项」摘要。"""
    seq = [str(x) for x in items]
    head = seq[:limit]
    if len(seq) > limit:
        head.append(f"…其余 {len(seq) - limit} 项")
    return tuple(head)


def flatten(prefix: str, mapping: dict,
            out: Optional[dict] = None) -> dict:
    """点号扁平化嵌套 dict，用于三方（默认值/模板/用户配置）键集比较。"""
    if out is None:
        out = {}
    for key, value in mapping.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            if value:
                flatten(f"{path}.", value, out)
            else:
                out[path] = value
        else:
            out[path] = value
    return out
