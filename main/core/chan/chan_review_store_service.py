"""缠论复盘结果库服务（2026-12-19，阶段 1+2）。

职责边界：
* 只做「算过的结果」的持久化与命中，**不参与任何判定**；
* vendored 子进程读不到平台库，写库一律在父进程；
* 指纹由「稳定数据签名 + 代码版本 + 配置 + 档位 + 口径 + 报告模式」组成，
  任一变化即失效，保持 PIT / 可复现语义。

稳定数据签名只统计 A_*_day/week/min30 与 INDEX_* 输入文件，排除
``screener_*.json``（market_first 子进程每次会重写它，若计入会导致指纹
永远不匹配，重算完立刻失效）。这与旧 ``_cache_data_signature`` 的口径不同，
后者仍供旧磁盘信号缓存使用，两者互不影响。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from core.version import APP_VERSION

from ..models.chan_review_store import ChanReviewRun, ChanReviewSignal

_FINGERPRINT_SCHEMA = "chan-review-store-v1"
_INPUT_PREFIXES = ("A_", "INDEX_")
_INPUT_SUFFIXES = ("_day.json", "_week.json", "_min30.json")


def _vendor_root() -> Path:
    try:
        from .adapter import vendor_path
        return Path(vendor_path())
    except Exception:  # noqa: BLE001
        return Path(__file__).resolve().parents[2] / "vendor" / "chan_v12"


def _code_files() -> List[Path]:
    """指纹依赖的源码文件——**只能放随包明文分发的文件**。

    Nuitka 编译后 ``core/*.py`` 的 ``__file__`` 指向的源文件不在分发目录，
    读它会得到 ``<missing>``，导致封装版与源码库算出的版本不一致。因此这里
    只用 vendored（随包明文拷贝、路径固定可读）+ APP_VERSION（编译进 exe），
    两者在源码库和安装版完全一致，回灌结果才能命中。
    """
    vendor = _vendor_root()
    return [
        vendor / "strategy" / "three_step.py",
        vendor / "strategy" / "buy_points.py",
        vendor / "reports" / "report_builder.py",
    ]


def code_version() -> str:
    """代码版本 = APP_VERSION + vendored 判定/渲染源文件内容哈希（前 12 位）。

    改了随包判定代码或升了版本号就自动失效旧结果；只读明文文件，
    源码库与 Nuitka 封装版得到逐字节一致的值（回灌命中前提）。
    """
    digest = hashlib.sha256()
    for path in _code_files():
        try:
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
        except OSError:
            digest.update(b"<missing>")
    return f"{APP_VERSION}-{digest.hexdigest()[:12]}"


def stable_data_signature() -> str:
    """输入数据指纹：文件数 + 最新 mtime + mtime 求和（仅输入 K 线文件）。"""
    base = _vendor_root() / "state" / "data_cache"
    values: List[int] = []
    try:
        with os.scandir(base) as it:
            for entry in it:
                if not entry.is_file() or not entry.name.startswith(_INPUT_PREFIXES):
                    continue
                if not entry.name.endswith(_INPUT_SUFFIXES):
                    continue
                values.append(entry.stat().st_mtime_ns)
    except OSError:
        return "0:0:0"
    if not values:
        return "0:0:0"
    return f"{len(values)}:{max(values)}:{sum(values)}"


def _load_config_snapshot() -> Dict[str, Any]:
    try:
        from core.config import load_config
        raw = load_config() or {}
    except Exception:  # noqa: BLE001
        raw = {}
    chan = raw.get("chan") or {}
    try:
        from . import chan_entry_profile as profile_mod
        profile = profile_mod.profile()
        tag = profile_mod.cache_tag(profile)
    except Exception:  # noqa: BLE001
        profile, tag = "strict", "strict:"
    try:
        from . import chan_caliber_service as caliber
        caliber_mode = caliber.mode()
    except Exception:  # noqa: BLE001
        caliber_mode = "market_first"
    return {
        "entry_profile": profile,
        "profile_tag": tag,
        "caliber_mode": caliber_mode,
        "confirm_mode": str(chan.get("confirm_mode") or ""),
        "wyckoff_window": chan.get("wyckoff_window", 5),
    }


def build_context(day: str, review_mode: str = "replay") -> Dict[str, Any]:
    """构造一次读取/写入共用的指纹上下文。"""
    normalized = str(day or "").replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        raise ValueError("日期格式应为 YYYYMMDD")
    formatted = f"{normalized[:4]}-{normalized[4:6]}-{normalized[6:]}"
    cfg = _load_config_snapshot()
    data_sig = stable_data_signature()
    code_ver = code_version()
    ctx = {
        "day": formatted,
        "review_mode": review_mode,
        "entry_profile": cfg["entry_profile"],
        "caliber_mode": cfg["caliber_mode"],
        "profile_tag": cfg["profile_tag"],
        "data_signature": data_sig,
        "code_version": code_ver,
        "config_snapshot": json.dumps(cfg, ensure_ascii=False, sort_keys=True),
    }
    return rehash_context(ctx)


def rehash_context(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """按当前上下文字段重算指纹（历史缓存按原档位回灌时用）。"""
    raw = "|".join([
        _FINGERPRINT_SCHEMA, ctx["day"], ctx["data_signature"],
        ctx["code_version"], ctx["profile_tag"], ctx["caliber_mode"],
        str(ctx["review_mode"]),
    ])
    ctx["fingerprint"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return ctx


def find_run(db: Session, ctx: Dict[str, Any]) -> Optional[ChanReviewRun]:
    """按完整指纹精确命中；同档不同版本各行独立，不互相覆盖。"""
    return db.query(ChanReviewRun).filter(
        ChanReviewRun.trade_date == date.fromisoformat(ctx["day"]),
        ChanReviewRun.entry_profile == ctx["entry_profile"],
        ChanReviewRun.caliber_mode == ctx["caliber_mode"],
        ChanReviewRun.fingerprint == ctx["fingerprint"],
    ).first()


def latest_run(db: Session, day: str, entry_profile: Optional[str] = None
               ) -> Optional[ChanReviewRun]:
    """取该日最近一次结果（回灌/兼容读取用，不参与精确命中）。"""
    normalized = str(day or "").replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        return None
    formatted = f"{normalized[:4]}-{normalized[4:6]}-{normalized[6:]}"
    query = db.query(ChanReviewRun).filter(
        ChanReviewRun.trade_date == date.fromisoformat(formatted))
    if entry_profile:
        query = query.filter(ChanReviewRun.entry_profile == entry_profile)
    return query.order_by(ChanReviewRun.id.desc()).first()


def save_run(db: Session, ctx: Dict[str, Any], *,
             report_markdown: Optional[str] = None,
             context_json: Optional[str] = None,
             pools_json: Optional[str] = None,
             status: str = "ok", source: str = "rebuild",
             elapsed_ms: Optional[int] = None,
             stdout_tail: Optional[str] = None,
             generated_at: Optional[datetime] = None,
             ) -> ChanReviewRun:
    """写入/更新一条结果（唯一键冲突时更新原行，避免重复重算产生垃圾行）。"""
    run = find_run(db, ctx)
    if run is None:
        run = ChanReviewRun(
            trade_date=date.fromisoformat(ctx["day"]),
            entry_profile=ctx["entry_profile"],
            caliber_mode=ctx["caliber_mode"],
            review_mode=ctx["review_mode"],
            fingerprint=ctx["fingerprint"],
        )
        db.add(run)
    for key, value in (
        ("profile_tag", ctx.get("profile_tag")),
        ("data_signature", ctx.get("data_signature")),
        ("code_version", ctx.get("code_version")),
        ("config_snapshot", ctx.get("config_snapshot")),
        ("status", status),
        ("source", source),
    ):
        setattr(run, key, value)
    if report_markdown is not None:
        run.report_markdown = report_markdown
    if context_json is not None:
        run.context_json = context_json
    if pools_json is not None:
        run.pools_json = pools_json
    if elapsed_ms is not None:
        run.elapsed_ms = elapsed_ms
    if stdout_tail is not None:
        run.stdout_tail = stdout_tail
    run.generated_at = generated_at or datetime.now()
    db.commit()
    db.refresh(run)
    return run


def save_signal_rows(db: Session, run_id: int, rows: List[Dict[str, Any]]) -> int:
    """行级信号入库；同 run 先清后写，保证与本次结果一致。"""
    db.query(ChanReviewSignal).filter(ChanReviewSignal.run_id == run_id).delete(
        synchronize_session=False)
    for row in rows or []:
        try:
            raw = json.dumps(row, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raw = None
        db.add(ChanReviewSignal(
            run_id=run_id,
            code=str(row.get("code") or "")[:20],
            name=str(row.get("name") or "")[:80] or None,
            buy_type=str(row.get("buy_action") or row.get("buy_type") or "")[:40] or None,
            wyckoff_score=_int_or_none(row.get("wyckoff_score")),
            ma_score=_int_or_none(row.get("ma_score")),
            ma_level=str(row.get("ma_level") or "")[:20] or None,
            atr_pct=_float_or_none(row.get("atr_pct")),
            entry_price=_float_or_none(row.get("entry_price")),
            stop_price=_float_or_none(row.get("stop_loss")),
            target1=_float_or_none(row.get("target1")),
            target2=_float_or_none(row.get("target2")),
            r1=_float_or_none(row.get("r1")),
            r2=_float_or_none(row.get("r2")),
            raw_json=raw,
        ))
    db.commit()
    return len(rows or [])


def load_signal_rows(db: Session, run_id: int) -> List[Dict[str, Any]]:
    result = []
    for signal in db.query(ChanReviewSignal).filter(
            ChanReviewSignal.run_id == run_id).order_by(ChanReviewSignal.id).all():
        if signal.raw_json:
            try:
                result.append(json.loads(signal.raw_json))
                continue
            except (TypeError, ValueError):
                pass
        result.append({
            "code": signal.code, "name": signal.name,
            "wyckoff_score": signal.wyckoff_score, "ma_score": signal.ma_score,
            "ma_level": signal.ma_level, "atr_pct": signal.atr_pct,
            "entry_price": signal.entry_price, "stop_loss": signal.stop_price,
            "target1": signal.target1, "target2": signal.target2,
            "r1": signal.r1, "r2": signal.r2,
        })
    return result


def as_review(run: ChanReviewRun) -> Dict[str, Any]:
    """还原 get_review 的返回契约，附加来源标记便于前端自检。"""
    mode = run.review_mode or "replay"
    return {
        "date": run.trade_date.isoformat(),
        "markdown": run.report_markdown,
        "source": "db",
        "mode": "replay" if "历史回放" in (run.report_markdown or "") else mode,
        "entry_profile": run.entry_profile,
        "fingerprint": run.fingerprint,
        "generated_at": run.generated_at.isoformat() if run.generated_at else None,
    }


def as_signals(run: ChanReviewRun, rows: List[Dict[str, Any]],
               pool_source: str) -> Dict[str, Any]:
    """还原 get_signals 返回契约；coverage 动态取，不落库。"""
    try:
        from .chan_review_service import coverage
        cov = coverage()
    except Exception:  # noqa: BLE001
        cov = {}
    return {
        "date": run.trade_date.isoformat(),
        "rows": rows,
        "coverage": cov,
        "pool_source": pool_source,
        "cached": True,
        "elapsed_ms": 0,
        "source": "db",
        "entry_profile": run.entry_profile,
        "fingerprint": run.fingerprint,
    }


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return None if value is None else int(float(value))
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> Optional[float]:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None
