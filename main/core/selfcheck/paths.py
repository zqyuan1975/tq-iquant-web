"""自检用到的路径解析（只做推导，不创建任何目录/文件）。

所有路径都从 ``root``（工作区根）推导，测试可以用 ``overrides`` 指向临时目录，
因此任何检查逻辑都不允许再硬编码绝对路径。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Optional


@dataclass
class Paths:
    root: Path
    main_dir: Path
    web_dir: Path
    data_dir: Path
    logs_dir: Path
    reports_dir: Path
    config_path: Path
    template_path: Path
    database_path: Path
    minute_store_path: Path
    alembic_dir: Path
    api_source_dir: Path
    dist_dir: Path
    version_iss: Path
    web_dist_dir: Path

    @classmethod
    def resolve(cls, root: Path, **overrides: Path) -> "Paths":
        root = Path(root).resolve()
        main_dir = root / "main"
        env_db = os.environ.get("TQ_DB_PATH")
        env_minute = os.environ.get("TQ_MINUTE_STORE_PATH")
        base = {
            "root": root,
            "main_dir": main_dir,
            "web_dir": root / "web",
            "data_dir": main_dir / "data",
            "logs_dir": root / "logs",
            "reports_dir": root / "logs" / "selfcheck",
            "config_path": root / "config.yaml",
            "template_path": root / "packaging" / "config.template.yaml",
            "database_path": Path(env_db) if env_db else main_dir / "data" / "dev.db",
            "minute_store_path": (
                Path(env_minute) if env_minute
                else main_dir / "data" / "minute_store.sqlite3"
            ),
            "alembic_dir": main_dir / "alembic",
            "api_source_dir": root / "web" / "src" / "api",
            "dist_dir": root / "dist" / "tq-iquant",
            "version_iss": root / "packaging" / "app-version.iss",
            "web_dist_dir": root / "web" / "dist",
        }
        known = {f.name for f in fields(cls)}
        unknown = set(overrides) - known
        if unknown:
            raise TypeError(f"未知路径覆盖项：{sorted(unknown)}")
        base.update({k: Path(v) for k, v in overrides.items() if v is not None})
        return cls(**base)

    def rel(self, path: Optional[Path]) -> str:
        """转成相对工作区的展示路径；失败时返回绝对路径。"""
        if path is None:
            return ""
        try:
            return Path(path).resolve().relative_to(self.root).as_posix()
        except (ValueError, OSError):
            return str(path)
