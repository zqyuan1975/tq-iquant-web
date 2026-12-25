"""数据层自检：分钟库台账、日线/1m 一致性、快照时间语义、对账与单据台账。

全部只读：分钟库与 dev.db 都通过 ``mode=ro`` 打开，绝不在缺失时新建文件；
不写任何表、不触发下载、不发行情探针。
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import struct
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import yaml

from ..common import (
    CheckFailed,
    CheckSkipped,
    open_readonly,
    query,
    read_text,
    require_tables,
    scalar,
    truncate,
)
from ..model import (
    CHECK_ERROR,
    CHECK_FINDINGS,
    CHECK_OK,
    CHECK_SKIPPED,
    HINT,
    RISK,
    CheckResult,
    Finding,
)

LAYER = "data"

#: 分钟库 schema 版本（core/services/minute_download/store.py 的 SCHEMA_VERSION）
MINUTE_SCHEMA_VERSION = "3"
#: 分钟库陈旧阈值（自然日）
MINUTE_STALE_DAYS = 5
#: 本地 .lc1 分钟文件 mtime 落后阈值（与 native_minute.LOCAL_MINUTE_STALE_DAYS 一致）
LOCAL_MINUTE_STALE_DAYS = 3
#: 本地 .lc1 抽样文件数（目录下动辄上千个，逐个 stat 没必要）
LOCAL_MINUTE_SAMPLE_LIMIT = 60
#: 日线收盘与 1m 末日收盘允许的相对偏离
DAILY_CLOSE_TOLERANCE = 0.005
#: 抽样只数（稳定抽样：间隔取样，避免只覆盖代码段一隅）
DAILY_SAMPLE_LIMIT = 120
#: 有效比较样本少于此数时不下结论（避免抽样率过低误报）
DAILY_MIN_SAMPLE = 20
#: 快照两时间字段允许的偏差（秒）
SNAPSHOT_TIME_TOLERANCE_S = 60
#: 单据滞留阈值
DEFERRED_ORDER_MINUTES = 30
CHAN_SUBMITTED_MINUTES = 60
SLOT_PENDING_HOURS = 4
#: 对账报告陈旧阈值（自然日）
RECON_REPORT_STALE_DAYS = 7
#: 选股宽库（外部产物）陈旧阈值（自然日）：超过即视为停更
WAREHOUSE_STALE_DAYS = 7
#: 字段级完整性抽查的关键列（整列为空时选股照跑，但该因子实际已失效）
WAREHOUSE_NULL_COLUMNS = ("name", "sector_name", "close", "volatility_pct",
                          "max_drawdown_pct")


def _finding(code: str, severity: str, title: str, detail: str = "",
             subject: str = "", count: int = 1,
             samples: Iterable[str] = ()) -> Finding:
    return Finding(layer=LAYER, code=code, severity=severity, title=title,
                   detail=detail, subject=subject, count=count,
                   samples=tuple(samples))


def _guard(name: str, fn) -> CheckResult:
    """把单个检查项包成 CheckResult：跳过 / 失败 / 结果都落到同一种结构上。"""
    started = dt.datetime.now()
    try:
        findings = fn()
        elapsed = int((dt.datetime.now() - started).total_seconds() * 1000)
        return CheckResult(
            layer=LAYER, name=name,
            status=CHECK_FINDINGS if findings else CHECK_OK,
            findings=list(findings), elapsed_ms=elapsed,
        )
    except CheckSkipped as exc:
        return CheckResult(layer=LAYER, name=name, status=CHECK_SKIPPED,
                           message=str(exc))
    except CheckFailed as exc:
        elapsed = int((dt.datetime.now() - started).total_seconds() * 1000)
        return CheckResult(
            layer=LAYER, name=name, status=CHECK_ERROR, message=str(exc),
            elapsed_ms=elapsed,
            findings=[_finding(
                code=f"{name}_failed", severity=HINT,
                title=f"检查项无法执行：{name}", detail=str(exc),
                subject=name,
            )],
        )
    except Exception as exc:  # noqa: BLE001 — 单个检查项异常不得中断整轮自检
        elapsed = int((dt.datetime.now() - started).total_seconds() * 1000)
        return CheckResult(
            layer=LAYER, name=name, status=CHECK_ERROR,
            message=f"{type(exc).__name__}: {exc}", elapsed_ms=elapsed,
            findings=[_finding(
                code=f"{name}_error", severity=HINT,
                title=f"检查项异常：{name}",
                detail=f"{type(exc).__name__}: {exc}", subject=name,
            )],
        )


# ----------------------------------------------------------------------
# 分钟库
# ----------------------------------------------------------------------

def check_minute_schema(paths) -> List[Finding]:
    conn = open_readonly(paths.minute_store_path)
    try:
        require_tables(conn, ["minute_bars", "minute_meta",
                              "minute_label_gaps"], "分钟库")
        version = scalar(conn, "select v from minute_meta where k='schema_version'")
    finally:
        conn.close()
    if str(version) != MINUTE_SCHEMA_VERSION:
        # 2 → 3 只新增派生表 minute_day_stats（行/票日统计），bar 读写口径不变；
        # 旧库在第一次分钟内写入时自动升级，这里降为 hint，避免升级前误报风险。
        if str(version) == "2":
            return [_finding(
                code="minute_schema_version",
                severity=HINT,
                title="分钟库待升级到 schema 3（仅新增日统计表）",
                detail="库内为 '2'，代码期望 '3'；1m 读写口径不变，"
                       "首次分钟写入会自动升级并聚合一次日统计。",
                subject="minute_meta.schema_version",
            )]
        return [_finding(
            code="minute_schema_version", severity=RISK,
            title="分钟库 schema_version 与代码口径不一致",
            detail=f"库内为 {version!r}，代码期望 {MINUTE_SCHEMA_VERSION!r}；"
                   "读写口径可能不同，缺口语义不可信。",
            subject="minute_meta.schema_version",
        )]
    return []


#: ``minute_bars.quality`` 列探测缓存（key: 路径 + mtime + 大小）
_QUALITY_COLUMN_CACHE: Dict[Tuple[str, int, int], bool] = {}


def _minute_has_quality(conn, path) -> bool:
    """``minute_bars`` 是否已有 ``quality`` 列（老库未迁移 → False）。

    探测等价于 ``minute_download.store.MinuteStore._has_column``：这里刻意只走
    sqlite，不为一次列探测 import 下载器整包（会连带载入引擎与通道闸）。
    结果按「路径 + mtime + 大小」缓存，同一份库一轮自检只打一次 pragma；库被
    迁移/替换后元信息变化会自动重新探测。
    """
    try:
        stat = Path(path).stat()
    except OSError:
        stat = None
    key = (str(path), stat.st_mtime_ns, stat.st_size) if stat else None
    if key is not None and key in _QUALITY_COLUMN_CACHE:
        return _QUALITY_COLUMN_CACHE[key]
    try:
        has = any(str(row[1]) == "quality"
                  for row in conn.execute("pragma table_info(minute_bars)"))
    except sqlite3.Error:
        has = False
    if key is not None:
        _QUALITY_COLUMN_CACHE[key] = has
    return has


def check_minute_gap_ledger(paths) -> List[Finding]:
    conn = open_readonly(paths.minute_store_path)
    try:
        require_tables(conn, ["minute_bars", "minute_label_gaps"], "分钟库")
        latest_ledger = scalar(
            conn, "select max(trade_date) from minute_label_gaps")
        latest_bar_day = scalar(
            conn,
            "select max(substr(bar_time,1,10)) from minute_bars where period='1m'")
        findings: List[Finding] = []
        if latest_bar_day is None:
            return [_finding(
                code="minute_empty", severity=RISK,
                title="分钟库没有任何 1m 数据",
                subject="minute_bars",
            )]

        if latest_ledger is None:
            findings.append(_finding(
                code="minute_ledger_missing", severity=HINT,
                title="分钟缺口台账为空",
                detail="无法判断缺口是否已被登记；缺口审计功能可能未运行。",
                subject="minute_label_gaps",
            ))
            return findings

        rows = query(
            conn,
            "select source, count(*) as codes, "
            "coalesce(sum(affects_judgment),0) as affected, "
            "coalesce(sum(expected_total),0), coalesce(sum(actual_total),0) "
            "from minute_label_gaps where trade_date=? group by source "
            "order by source", (latest_ledger,))
        # 已迁移库（schema 4 起有 quality）：quality=0 是快照合成行，不是真 bar，
        # 既不计入覆盖统计，也不该报「库内有数据但台账无记录」；老库无该列时沿用
        # 旧口径，绝不因缺列抛 no such column。
        quality_clause = (
            " and quality >= 1"
            if _minute_has_quality(conn, paths.minute_store_path) else "")
        actual = {
            row[0]: int(row[1]) for row in query(
                conn,
                "select source, count(distinct code) from minute_bars "
                "where period='1m' and substr(bar_time,1,10)=?" +
                quality_clause + " group by source",
                (latest_ledger,))
        }
        affected_total = 0
        ledger_sources = set()
        for source, codes, affected, expected, actual_total in rows:
            ledger_sources.add(source)
            affected_total += int(affected or 0)
            real_codes = actual.get(source, 0)
            if int(codes) and real_codes and int(codes) < real_codes:
                findings.append(_finding(
                    code="minute_ledger_incomplete", severity=HINT,
                    title="缺口台账未覆盖该源全部代码",
                    detail=f"{latest_ledger} 源 {source}：台账 {int(codes)} 只，"
                           f"库内 {real_codes} 只；未登记代码的缺口不可见。",
                    subject=f"{latest_ledger}:{source}",
                    count=real_codes - int(codes),
                ))
        for source in sorted(set(actual) - ledger_sources):
            findings.append(_finding(
                code="minute_ledger_missing_source", severity=HINT,
                title="库内存在未登记缺口的源",
                detail=f"{latest_ledger} 源 {source} 有分钟数据但台账无记录。",
                subject=f"{latest_ledger}:{source}",
            ))
        if affected_total:
            findings.append(_finding(
                code="minute_gap_affects_judgment", severity=HINT,
                title="缺口台账中仍有影响判定的条目",
                detail=f"{latest_ledger} 共 {affected_total} 条代码级缺口记录"
                       "（跨源合计）被标记为影响判定；这些代码的信号口径需谨慎。",
                subject=str(latest_ledger), count=affected_total,
            ))
        if str(latest_ledger) < str(latest_bar_day):
            findings.append(_finding(
                code="minute_ledger_stale", severity=HINT,
                title="缺口台账落后于分钟库最新交易日",
                detail=f"台账最新 {latest_ledger}，库内最新 {latest_bar_day}；"
                       "最新交易日的缺口尚未审计。",
                subject=str(latest_bar_day),
            ))
        return findings
    finally:
        conn.close()


def check_minute_freshness(paths) -> List[Finding]:
    conn = open_readonly(paths.minute_store_path)
    try:
        require_tables(conn, ["minute_bars"], "分钟库")
        latest = scalar(
            conn,
            "select max(substr(bar_time,1,10)) from minute_bars where period='1m'")
    finally:
        conn.close()
    if not latest:
        return []
    try:
        latest_day = dt.date.fromisoformat(str(latest))
    except ValueError:
        return []
    age = (dt.date.today() - latest_day).days
    if age > MINUTE_STALE_DAYS:
        return [_finding(
            code="minute_store_stale", severity=HINT,
            title="分钟库长时间未更新",
            detail=f"最新 1m 数据为 {latest}（{age} 天前），下载器可能未运行。",
            subject=str(latest), count=age,
        )]
    return []


def check_local_minute_files(paths) -> List[Finding]:
    """本地 ``.lc1`` 最后写入时刻（只 stat，不解析二进制）。

    末级本地分钟源（通达信本地原生）是否有当日数据，完全取决于外部「数据下载
    工具」是否在跑；平台此前只能等 180s 停滞才发现。这里用文件 mtime 给出
    「工具疑似未开启」的提前信号——它是外部约束，不是本平台能自愈的故障。
    """
    tdx_root = _tdx_root(paths)
    if tdx_root is None:
        raise CheckSkipped("未找到通达信目录（config.tdx_path / D:\\zd_zyb）")
    files: List[Path] = []
    for exchange in ("sh", "sz", "bj"):
        folder = tdx_root / "vipdoc" / exchange / "minline"
        if folder.is_dir():
            files.extend(folder.glob("*.lc1"))
    if not files:
        raise CheckSkipped("未找到本地 .lc1 分钟文件（vipdoc/*/minline）")
    step = max(1, len(files) // LOCAL_MINUTE_SAMPLE_LIMIT)
    sample = files[::step][:LOCAL_MINUTE_SAMPLE_LIMIT]
    newest: Optional[Tuple[float, str]] = None
    for path in sample:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if newest is None or mtime > newest[0]:
            newest = (mtime, path.name)
    if newest is None:
        raise CheckSkipped("本地 .lc1 文件全部无法读取")
    newest_dt = dt.datetime.fromtimestamp(newest[0])
    age = (dt.date.today() - newest_dt.date()).days
    if age <= LOCAL_MINUTE_STALE_DAYS:
        return []
    return [_finding(
        code="local_minute_stale", severity=RISK,
        title="本地分钟文件长时间未写入（数据下载工具疑似未开启）",
        detail=f"抽样 {len(sample)} 个 .lc1，最新写入 {newest_dt:%Y-%m-%d %H:%M}"
               f"（{newest[1]}，{age} 天前）。末级本地分钟源没有当日数据时，"
               "实盘 1m 只能靠自有库与快照合成兜底。",
        subject=str(tdx_root), count=age,
    )]


# ----------------------------------------------------------------------
# 日线收盘 vs 1m 当日汇总
# ----------------------------------------------------------------------

def _exchange_for(code: str) -> Optional[str]:
    from core.engine.market_rules import exchange_dir_for_code

    return exchange_dir_for_code(code)


def _read_last_daily_bar(path: Path) -> Optional[Tuple[int, float]]:
    """读 TDX ``.day`` 最后一条记录 → (YYYYMMDD, close)。"""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size < 32 or size % 32:
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(size - 32)
            raw = fh.read(32)
    except OSError:
        return None
    if len(raw) < 32:
        return None
    fields = struct.unpack("<IIIIIfII", raw)
    day, close_raw = int(fields[0]), float(fields[4]) / 100.0
    if day < 19900101 or close_raw <= 0:
        return None
    return day, close_raw


def _tdx_root(paths) -> Optional[Path]:
    text = read_text(paths.config_path)
    if text:
        try:
            cfg = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            cfg = {}
        value = str((cfg or {}).get("tdx_path") or "").strip()
        if value:
            candidate = Path(value)
            if candidate.exists():
                return candidate
    default = Path("D:\\zd_zyb")
    return default if default.exists() else None


def _wide_build_enabled(paths) -> bool:
    """盘后自动构建宽库是否开启（``selection_wide_build.enabled``，仅供文案）。"""
    text = read_text(paths.config_path)
    if not text:
        return False
    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return False
    section = (cfg or {}).get("selection_wide_build") or {}
    return bool(section.get("enabled", False)) if isinstance(section, dict) else False


def check_daily_vs_minute(paths) -> List[Finding]:
    tdx_root = _tdx_root(paths)
    if tdx_root is None:
        raise CheckSkipped("未找到通达信目录（config.tdx_path / D:\\zd_zyb）")
    conn = open_readonly(paths.minute_store_path)
    try:
        require_tables(conn, ["minute_bars"], "分钟库")
        codes = [str(row[0]) for row in query(
            conn,
            "select distinct code from minute_bars where period='1m' "
            "order by code")]
        if not codes:
            raise CheckSkipped("分钟库无 1m 代码")
        step = max(1, len(codes) // DAILY_SAMPLE_LIMIT)
        sample = codes[::step][:DAILY_SAMPLE_LIMIT]

        compared = 0
        mismatches: List[Tuple[str, str, float, float]] = []
        days: Dict[int, int] = {}
        for code in sample:
            exchange = _exchange_for(code)
            if exchange is None:
                continue
            letter = {"sh": "sh", "sz": "sz", "bj": "bj"}[exchange]
            file_path = tdx_root / "vipdoc" / letter / "lday" / f"{letter}{code}.day"
            if not file_path.exists():
                continue
            parsed = _read_last_daily_bar(file_path)
            if parsed is None:
                continue
            day_int, day_close = parsed
            days[day_int] = days.get(day_int, 0) + 1
            day_text = f"{day_int // 10000:04d}-{day_int // 100 % 100:02d}-{day_int % 100:02d}"
            row = query(
                conn,
                "select close from minute_bars where code=? and period='1m' "
                "and substr(bar_time,1,10)=? order by bar_time desc limit 1",
                (code, day_text))
            if not row:
                continue
            minute_close = float(row[0][0] or 0)
            if minute_close <= 0:
                continue
            compared += 1
            if abs(minute_close - day_close) / day_close > DAILY_CLOSE_TOLERANCE:
                mismatches.append((code, day_text, day_close, minute_close))

        if compared < DAILY_MIN_SAMPLE:
            raise CheckSkipped(
                f"可比较样本不足（{compared} 只），日线/1m 一致性不下结论")

        latest_day = max(days) if days else 0
        latest_text = (
            f"{latest_day // 10000:04d}-{latest_day // 100 % 100:02d}-{latest_day % 100:02d}"
            if latest_day else "未知")
        findings: List[Finding] = []
        ratio = len(mismatches) / compared
        if mismatches:
            severity = RISK if ratio > 0.2 else HINT
            findings.append(_finding(
                code="daily_minute_close_diff", severity=severity,
                title="日线收盘与 1m 当日末根收盘不一致",
                detail=f"抽样 {compared} 只、交易日 {latest_text}，"
                       f"{len(mismatches)} 只偏离超 {DAILY_CLOSE_TOLERANCE:.1%}"
                       f"（{ratio:.1%}）。日线与 1m 若不同源，回测接缝会跳变。",
                subject=latest_text, count=len(mismatches),
                samples=truncate(
                    f"{code} 日线{day_close:.2f} / 1m{minute_close:.2f}"
                    for code, _, day_close, minute_close in mismatches),
            ))
        return findings
    finally:
        conn.close()


# ----------------------------------------------------------------------
# dev.db：快照时间语义 / 对账 / 单据台账
# ----------------------------------------------------------------------

def _open_devdb(paths):
    return open_readonly(paths.database_path)


def check_snapshot_time_semantics(paths) -> List[Finding]:
    conn = _open_devdb(paths)
    try:
        require_tables(conn, ["live_account_snapshots"], "dev.db")
        now = dt.datetime.now()
        since = (now - dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        row = query(
            conn,
            "select count(*), "
            "coalesce(sum(case when created_at is not null and "
            "abs(strftime('%s',created_at)-strftime('%s',captured_at))>? "
            "then 1 else 0 end),0) "
            "from live_account_snapshots where captured_at>=?",
            (SNAPSHOT_TIME_TOLERANCE_S, since))
        total, bad = (int(row[0][0]), int(row[0][1])) if row else (0, 0)
        findings: List[Finding] = []
        if bad:
            findings.append(_finding(
                code="snapshot_time_semantics", severity=RISK,
                title="账户快照 created_at 与 captured_at 语义不一致",
                detail=f"近 7 天 {bad}/{total} 行两字段相差超过 "
                       f"{SNAPSHOT_TIME_TOLERANCE_S}s（历史上是 UTC 与本地混用）；"
                       "新鲜度判断与按日聚合会偏移。",
                subject="live_account_snapshots", count=bad,
            ))
        future = scalar(
            conn,
            "select count(*) from live_account_snapshots "
            "where captured_at > ?",
            ((now + dt.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),), 0)
        if int(future or 0):
            findings.append(_finding(
                code="snapshot_future_time", severity=RISK,
                title="账户快照时间戳位于未来",
                detail=f"{int(future)} 行 captured_at 超过当前时间 10 分钟，"
                       "疑似写入端时区错误。",
                subject="live_account_snapshots", count=int(future),
            ))
        return findings
    finally:
        conn.close()


def check_reconciliation(paths) -> List[Finding]:
    conn = _open_devdb(paths)
    try:
        require_tables(conn, ["live_reconciliation_diffs",
                              "live_reconciliation_reports"], "dev.db")
        rows = query(
            conn,
            "select diff_type, count(*) from live_reconciliation_diffs "
            "where status='pending' group by diff_type order by diff_type")
        findings: List[Finding] = []
        pending = {str(row[0]): int(row[1]) for row in rows}
        total = sum(pending.values())
        if total:
            findings.append(_finding(
                code="recon_pending", severity=RISK,
                title="对账差异仍处于 pending（风控/资金口径可能与真实账户不符）",
                detail="pending 差异未处置前，虚拟账本的现金/持仓/权益与柜台不一致。",
                subject="live_reconciliation_diffs", count=total,
                samples=truncate(f"{k}: {v} 条" for k, v in pending.items()),
            ))
        latest = scalar(
            conn, "select max(report_date) from live_reconciliation_reports")
        if latest is None:
            findings.append(_finding(
                code="recon_report_missing", severity=HINT,
                title="没有任何对账报告",
                detail="对账功能可能未启用，账户与虚拟账本缺少周期性校验。",
                subject="live_reconciliation_reports",
            ))
        else:
            try:
                latest_day = dt.date.fromisoformat(str(latest)[:10])
                age = (dt.date.today() - latest_day).days
            except ValueError:
                age = 0
            if age > RECON_REPORT_STALE_DAYS:
                findings.append(_finding(
                    code="recon_report_stale", severity=HINT,
                    title="对账报告长时间未更新",
                    detail=f"最近一份对账报告为 {latest}（{age} 天前）。",
                    subject=str(latest), count=age,
                ))
        return findings
    finally:
        conn.close()


def check_external_signal_ledger(paths) -> List[Finding]:
    conn = _open_devdb(paths)
    try:
        require_tables(conn, ["live_external_signals",
                              "live_external_signal_slots"], "dev.db")
        findings: List[Finding] = []
        orphan = scalar(
            conn,
            "select count(*) from live_external_signals "
            "where status='injected' and (order_ids is null or trim(order_ids) "
            "in ('', '[]', 'null'))", (), 0)
        if int(orphan or 0):
            findings.append(_finding(
                code="external_signal_no_order", severity=HINT,
                title="外部信号标记已注入但未关联委托",
                detail="台账缺失 order_ids，事后无法从信号单追溯实际下单。",
                subject="live_external_signals", count=int(orphan),
            ))
        pending = scalar(
            conn,
            "select count(*) from live_external_signal_slots where status='pending'",
            (), 0)
        if int(pending or 0):
            findings.append(_finding(
                code="external_slot_pending", severity=HINT,
                title="外部信号槽位仍处 pending",
                detail="槽位未被消费，若已过有效期会影响信号注入的及时性。",
                subject="live_external_signal_slots", count=int(pending),
            ))
        injected_no_time = scalar(
            conn,
            "select count(*) from live_external_signal_slots "
            "where status='injected' and injected_at is null", (), 0)
        if int(injected_no_time or 0):
            findings.append(_finding(
                code="external_slot_missing_time", severity=RISK,
                title="槽位标记已注入但缺少注入时间",
                detail="无法判断注入时点，漂移告警与超时判定都会失效。",
                subject="live_external_signal_slots",
                count=int(injected_no_time),
            ))
        return findings
    finally:
        conn.close()


def check_order_sheet_ledger(paths) -> List[Finding]:
    conn = _open_devdb(paths)
    try:
        require_tables(conn, ["chan_order_sheet"], "dev.db")
        findings: List[Finding] = []
        # chan_order_sheet.submitted_at 为 UTC，用 SQLite 的 datetime('now') 比较
        stale_submitted = query(
            conn,
            "select id, code, submitted_at from chan_order_sheet "
            "where status='submitted' and submitted_at is not null "
            "and datetime(submitted_at) < datetime('now', ?) "
            "order by submitted_at limit 20",
            (f"-{CHAN_SUBMITTED_MINUTES} minutes",))
        if stale_submitted:
            findings.append(_finding(
                code="chan_order_submitted_stale", severity=RISK,
                title="命令单已提交但长时间未回报",
                detail=f"超过 {CHAN_SUBMITTED_MINUTES} 分钟仍为 submitted，"
                       "柜台状态未知，资金/持仓口径可能已偏离。",
                subject="chan_order_sheet", count=len(stale_submitted),
                samples=truncate(
                    f"#{row[0]} {row[1]} submitted_at={row[2]}"
                    for row in stale_submitted),
            ))
        stale_approved = query(
            conn,
            "select id, code, created_at from chan_order_sheet "
            "where status='approved' and datetime(created_at) < datetime('now','-1 day') "
            "order by created_at limit 20")
        if stale_approved:
            findings.append(_finding(
                code="chan_order_approved_stale", severity=HINT,
                title="命令单审批后长时间未提交",
                detail="超过 1 天仍为 approved，可能已过期或漏点提交。",
                subject="chan_order_sheet", count=len(stale_approved),
                samples=truncate(
                    f"#{row[0]} {row[1]} created_at={row[2]}"
                    for row in stale_approved),
            ))
        rejected = query(
            conn,
            "select id, code, note from chan_order_sheet "
            "where status='rejected' order by id desc limit 5")
        if rejected:
            findings.append(_finding(
                code="chan_order_rejected", severity=HINT,
                title="命令单存在被拒记录",
                detail="被拒单通常是风控拦截，确认是否预期。",
                subject="chan_order_sheet", count=len(rejected),
                samples=truncate(
                    f"#{row[0]} {row[1]} {row[2] or ''}" for row in rejected),
            ))
        return findings
    finally:
        conn.close()


def check_deferred_orders(paths) -> List[Finding]:
    conn = _open_devdb(paths)
    try:
        require_tables(conn, ["live_orders"], "dev.db")
        rows = query(
            conn,
            "select id, stock_code, trade_type, created_at from live_orders "
            "where status='deferred' "
            "and datetime(created_at) < datetime('now', ?) "
            "order by created_at limit 20",
            (f"-{DEFERRED_ORDER_MINUTES} minutes",))
        if not rows:
            return []
        return [_finding(
            code="live_order_deferred_stale", severity=HINT,
            title="延迟委托长时间未推进",
            detail=f"超过 {DEFERRED_ORDER_MINUTES} 分钟仍为 deferred"
                   "（多为闸门/资金不足导致），确认是否符合预期。",
            subject="live_orders", count=len(rows),
            samples=truncate(
                f"#{row[0]} {row[1]} {row[2]} created_at={row[3]}"
                for row in rows),
        )]
    finally:
        conn.close()


def check_selection_warehouse(paths) -> List[Finding]:
    """条件选股宽库（外部产物）：陈旧 / 待重算 / 字段级完整性。

    宽库由外部工具导入，平台只能判断「导没导入」。此前陈旧天数只在
    ``/selection/data-status`` 上展示，不进自检也不告警——停更一个月照样
    「就绪」；字段级完整性更是零校验，某关键列整列为空也能跑出一版选股。

    这里全部只读（``mode=ro``），列名走常量、表名走白名单，不做任何写操作。
    """
    conn = _open_devdb(paths)
    try:
        tables = {str(row[0]) for row in query(
            conn, "select name from sqlite_master where type='table'")}
        if "selection_wh_meta" not in tables:
            raise CheckSkipped("未找到选股导入仓（selection_wh_meta）")
        rows = query(
            conn, "select as_of, counts_json, stock_count from selection_wh_meta "
                  "limit 1")
        if not rows:
            return [_finding(
                code="selection_warehouse_absent", severity=HINT,
                title="选股宽库尚未导入",
                detail="条件选股入口会直接拒绝运行（不会静默少选）；如需选股请先导入宽库。",
                subject="selection_wh_meta",
            )]
        as_of_text, counts_json, stock_count = rows[0]
        findings: List[Finding] = []
        try:
            counts = json.loads(counts_json) if counts_json else {}
        except (TypeError, ValueError):
            counts = {}
        counts = counts if isinstance(counts, dict) else {}

        as_of: Optional[dt.date] = None
        try:
            as_of = dt.date.fromisoformat(str(as_of_text)[:10])
        except (TypeError, ValueError):
            findings.append(_finding(
                code="selection_warehouse_bad_as_of", severity=HINT,
                title="选股宽库快照日无法解析",
                detail=f"selection_wh_meta.as_of={as_of_text!r}，陈旧天数无法判断。",
                subject="selection_wh_meta.as_of",
            ))
        if as_of is not None:
            stale = (dt.date.today() - as_of).days
            if stale > WAREHOUSE_STALE_DAYS:
                auto_build = _wide_build_enabled(paths)
                findings.append(_finding(
                    code="selection_warehouse_stale", severity=RISK,
                    title="选股宽库长时间未更新（外部产物停更）",
                    detail=f"快照日 {as_of.isoformat()}（{stale} 天前，阈值 "
                           f"{WAREHOUSE_STALE_DAYS} 天）。宽库停更后选股仍会「正常」"
                           "跑完，但用的是旧快照，选出的票与当前市场脱节。"
                           + ("盘后自动构建已开启，检查 15:30 那轮为何没成功。"
                              if auto_build else
                              "盘后自动构建未开启（selection_wide_build.enabled=false），"
                              "只能人工点「构建宽库」。"),
                    subject=as_of.isoformat(), count=stale,
                ))
        if counts.get("needs_recalc"):
            findings.append(_finding(
                code="selection_warehouse_needs_recalc", severity=HINT,
                title="选股宽库标记为待重算",
                detail="导入时检测到派生指标（波动率/回撤等）缺失，建议重新构建宽库。",
                subject="selection_wh_meta.counts_json",
            ))
        if not counts.get("fin_max_tag"):
            findings.append(_finding(
                code="selection_warehouse_no_fin_tag", severity=HINT,
                title="选股宽库缺少财报期次标签",
                detail="无法判断财报是否已更新到最新披露期，财务因子可能停在旧报告期。",
                subject="selection_wh_meta.counts_json",
            ))

        total = int(stock_count or 0)
        if total <= 0:
            total = int(scalar(conn, "select count(*) from selection_wh_stocks",
                               (), 0) or 0)
        if total <= 0:
            findings.append(_finding(
                code="selection_warehouse_empty", severity=RISK,
                title="选股宽库成分表为空",
                detail="元数据认为已导入，但 selection_wh_stocks 没有任何行。",
                subject="selection_wh_stocks",
            ))
            return findings

        columns = {str(row[1]) for row in query(
            conn, "pragma table_info(selection_wh_stocks)")}
        for col in WAREHOUSE_NULL_COLUMNS:
            if col not in columns:
                continue
            nulls = int(scalar(
                conn, f"select count(*) from selection_wh_stocks where {col} is null",
                (), 0) or 0)
            if not nulls:
                continue
            rate = nulls / total
            if nulls >= total:
                findings.append(_finding(
                    code="selection_warehouse_column_empty", severity=RISK,
                    title=f"选股宽库关键列整列为空：{col}",
                    detail=f"{col} 全表 {total} 行为空，依赖该列的因子实际已失效，"
                           "但选股会照常跑完（结果无区分度）。",
                    subject=f"selection_wh_stocks.{col}", count=total,
                ))
            elif rate > 0.2:
                findings.append(_finding(
                    code="selection_warehouse_column_sparse", severity=HINT,
                    title=f"选股宽库关键列缺失较多：{col}",
                    detail=f"{col} 空值 {nulls}/{total}（{rate:.1%}），"
                           "该因子在多数标的上不可用。",
                    subject=f"selection_wh_stocks.{col}", count=nulls,
                ))

        for table, col, label in (
            ("selection_wh_fin", "last_tag_time", "财报期次"),
            ("selection_wh_dividend", "last_ex_date", "分红除权日"),
        ):
            if table not in tables:
                continue
            all_rows = int(scalar(conn, f"select count(*) from {table}", (), 0) or 0)
            if not all_rows:
                findings.append(_finding(
                    code=f"selection_warehouse_{table}_empty", severity=HINT,
                    title=f"选股宽库 {table} 为空",
                    detail=f"{label}维度整表缺失，相关因子无法计算。",
                    subject=table,
                ))
                continue
            nulls = int(scalar(
                conn, f"select count(*) from {table} where {col} is null", (), 0) or 0)
            if nulls >= all_rows:
                findings.append(_finding(
                    code=f"selection_warehouse_{table}_column_empty",
                    severity=RISK,
                    title=f"选股宽库 {label}整列为空",
                    detail=f"{table}.{col} 全表 {all_rows} 行为空，{label}维度不可用。",
                    subject=f"{table}.{col}", count=all_rows,
                ))
        return findings
    finally:
        conn.close()


def _index_stale_days(paths) -> int:
    """指数池陈旧阈值（``pool_change_detect.index_stale_days``，默认 10 天）。"""
    text = read_text(paths.config_path)
    if not text:
        return 10
    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return 10
    section = (cfg or {}).get("pool_change_detect") or {}
    try:
        return max(1, int(section.get("index_stale_days", 10)))
    except (AttributeError, TypeError, ValueError):
        return 10


def check_index_pool_sync(paths) -> List[Finding]:
    """指数成分池同步新鲜度：``synced_at`` 超阈值 / 从未同步。

    指数调样是客观事件（每年 6/12 月生效），成分若停在旧快照，PIT 回测与实盘
    都按旧成分切区间且**不会报错**。这里只看 ``stock_pools.synced_at``，零联网。
    """
    conn = _open_devdb(paths)
    try:
        tables = {str(row[0]) for row in query(
            conn, "select name from sqlite_master where type='table'")}
        if "stock_pools" not in tables:
            raise CheckSkipped("未找到 stock_pools 表")
        rows = query(
            conn,
            "select code, name, synced_at from stock_pools "
            "where source='tq_index' order by code")
        if not rows:
            return [_finding(
                code="index_pool_missing", severity=HINT,
                title="没有指数成分池",
                detail="stock_pools 中没有 source='tq_index' 的池；运行时首访会补种，"
                       "未同步时成分数为 0。",
                subject="stock_pools",
            )]
        threshold = _index_stale_days(paths)
        today = dt.date.today()
        never: List[str] = []
        aged: List[Tuple[int, str, str]] = []
        for code, name, synced_at in rows:
            if not synced_at:
                never.append(str(code))
                continue
            try:
                day = dt.date.fromisoformat(str(synced_at)[:10])
            except ValueError:
                never.append(str(code))
                continue
            aged.append(((today - day).days, str(code), str(name or "")))
        aged.sort(reverse=True)
        findings: List[Finding] = []
        if never and len(never) == len(rows):
            findings.append(_finding(
                code="index_pool_never_synced", severity=RISK,
                title="指数成分池从未同步",
                detail=f"{len(rows)} 个指数池 synced_at 全为空：成分表为空/未更新，"
                       "按指数池选股的组合与 PIT 区间都不可用。",
                subject="stock_pools", count=len(rows),
                samples=truncate(never),
            ))
            return findings
        if never:
            findings.append(_finding(
                code="index_pool_partially_unsynced", severity=HINT,
                title="部分指数池从未同步",
                detail=f"{len(never)}/{len(rows)} 个指数池没有同步记录。",
                subject="stock_pools", count=len(never),
                samples=truncate(never),
            ))
        stale = [item for item in aged if item[0] > threshold]
        if stale:
            findings.append(_finding(
                code="index_pool_stale", severity=RISK,
                title="指数成分池长时间未同步",
                detail=f"最久 {stale[0][0]} 天未同步（阈值 {threshold} 天），"
                       f"共 {len(stale)} 个池超期。指数调样后成分未更新时，"
                       "PIT 回测/实盘仍按旧成分切区间且不会报错。",
                subject="stock_pools", count=len(stale),
                samples=truncate(f"{code} {name} {days}天" for days, code, name in stale),
            ))
        return findings
    finally:
        conn.close()


#: 成分期次完整性（2026-12-25）：在池行数低于「名义成分数 × 该比例」即算缺期；
#: 与 ``pool_member_guard.min_ratio`` 同键，配置段 ``pool_member_guard`` 可覆盖。
_DEFAULT_PERIOD_MIN_RATIO = 0.95
#: 「上一期已闭合、之后没有任何新期次」的容忍天数（配置 ``period_gap_days``）
_DEFAULT_PERIOD_GAP_DAYS = 30


def _member_guard_settings(paths) -> dict:
    """读 ``pool_member_guard`` 段（守卫/期次完整性共用口径，缺省开启）。"""
    section = {}
    text = read_text(paths.config_path)
    if text:
        try:
            cfg = yaml.safe_load(text) or {}
            section = (cfg or {}).get("pool_member_guard") or {}
        except yaml.YAMLError:
            section = {}
    if not isinstance(section, dict):
        section = {}
    try:
        min_ratio = float(section.get("min_ratio", _DEFAULT_PERIOD_MIN_RATIO))
    except (TypeError, ValueError):
        min_ratio = _DEFAULT_PERIOD_MIN_RATIO
    if not 0.01 <= min_ratio <= 1.0:
        min_ratio = _DEFAULT_PERIOD_MIN_RATIO
    try:
        gap_days = int(section.get("period_gap_days", _DEFAULT_PERIOD_GAP_DAYS))
    except (TypeError, ValueError):
        gap_days = _DEFAULT_PERIOD_GAP_DAYS
    return {
        "enabled": bool(section.get("enabled", True)),
        "min_ratio": min_ratio,
        "gap_days": max(1, gap_days),
    }


def _nominal_member_count(index_code: Optional[str], column_value) -> Optional[int]:
    """名义成分数：池表列优先，空则回退源码元数据（老库未回填时仍可判定）。"""
    try:
        if column_value:
            return int(column_value)
    except (TypeError, ValueError):
        pass
    if not index_code:
        return None
    try:
        from core.services.pool_member_guard import metadata_member_count
    except Exception:  # noqa: BLE001 — 元数据不可用则只按池表列判定
        return None
    return metadata_member_count(index_code)


def _period_shortfalls(conn, pid: int, nominal: int,
                       min_ratio: float) -> Tuple[List[str], List[Tuple[str, int]]]:
    """逐期统计在池行数，返回 (全部期次, 缺期明细[(期次, 行数)] 按行数升序)。"""
    periods = [str(r[0]) for r in query(
        conn,
        "select distinct effective_from from stock_pool_memberships "
        "where pool_id=? order by effective_from", (pid,))]
    low = nominal * min_ratio
    short: List[Tuple[str, int]] = []
    for day in periods:
        count = int(scalar(
            conn,
            "select count(*) from stock_pool_memberships where pool_id=? "
            "and effective_from<=? and (effective_to is null or effective_to>=?)",
            (pid, day, day), 0) or 0)
        if count < low:
            short.append((day, count))
    short.sort(key=lambda item: item[1])
    return periods, short


def check_index_pool_coverage(paths) -> List[Finding]:
    """指数成分池「逐期完整性」：期次在池行数 vs 名义成分数 + 中段空洞。

    原缺口检测只看「该日是否存在任意区间」——某期只剩 25/166 也算已覆盖。
    这里按期次（``effective_from``）统计**当日仍在池内**的行数，低于名义成分数
    ×95%（默认，``pool_member_guard.min_ratio``）即报「期次/行数/偏离」清单；
    另报「上一期已闭合、此后没有任何新期次」的尾部空洞（``period_gap_days``
    默认 30 天）。只读 dev.db，零联网。
    """
    conn = _open_devdb(paths)
    try:
        tables = {str(row[0]) for row in query(
            conn, "select name from sqlite_master where type='table'")}
        if "stock_pool_memberships" not in tables:
            raise CheckSkipped("未找到 stock_pool_memberships 表")
        settings = _member_guard_settings(paths)
        if not settings["enabled"]:
            return []
        columns = {str(row[1]) for row in query(
            conn, "pragma table_info(stock_pools)")}
        has_nominal = "member_count" in columns
        sql = ("select id, code, name, index_code"
               + (", member_count" if has_nominal else "")
               + " from stock_pools where source='tq_index' order by code")
        rows = query(conn, sql)
        today = dt.date.today()
        findings: List[Finding] = []
        for row in rows:
            pid, code, name, index_code = (
                row[0], str(row[1]), str(row[2] or ""), row[3])
            nominal = _nominal_member_count(
                index_code, row[4] if has_nominal else None)
            if not nominal:
                continue
            periods, short = _period_shortfalls(
                conn, pid, nominal, settings["min_ratio"])
            if not periods:
                continue
            if short:
                samples = [f"{day} {count}/{nominal}（{count / nominal - 1:+.0%}）"
                           for day, count in short]
                latest_short = any(day == periods[-1] for day, _ in short)
                findings.append(_finding(
                    code="index_pool_period_short",
                    severity=RISK if latest_short else HINT,
                    title=f"指数池成分期次不完整：{code}",
                    detail=(f"{len(short)}/{len(periods)} 个期次的在池成分少于名义 "
                            f"{nominal}（下限 {nominal * settings['min_ratio']:.0f}）；"
                            f"最差 {samples[0]}，这些期次之后的 PIT 成分按残缺截面判定。"),
                    subject=f"{code}({name})", count=len(short),
                    samples=truncate(samples),
                ))
            # 中段/尾部空洞：最新一期的区间已全部闭合，且此后没有新期次
            last_day = periods[-1]
            opens = int(scalar(
                conn,
                "select count(*) from stock_pool_memberships where pool_id=? "
                "and effective_to is null", (pid,), 0) or 0)
            if opens:
                continue
            try:
                last = dt.date.fromisoformat(str(last_day)[:10])
            except ValueError:
                last = None
            days = (today - last).days if last else 0
            if last is None or days >= settings["gap_days"]:
                findings.append(_finding(
                    code="index_pool_period_gap", severity=RISK,
                    title=f"指数池成分缺期次（上一期已闭合后再无新期）：{code}",
                    detail=(f"最后一期 {last_day} 的区间已全部闭合（当前 0 条开放"
                            f"区间），此后 {max(days, 0)} 天没有新期次：该日之后 "
                            "PIT 取不到成分，回测/实盘会按空池判定。"),
                    subject=f"{code}({name})", count=1,
                    samples=(f"最后一期 {last_day}", "开放区间 0 条",
                             f"距今天数 {max(days, 0)}"),
                ))
        return findings
    finally:
        conn.close()


def run(paths, options) -> List[CheckResult]:
    return [
        _guard("minute_schema", lambda: check_minute_schema(paths)),
        _guard("minute_gap_ledger", lambda: check_minute_gap_ledger(paths)),
        _guard("minute_freshness", lambda: check_minute_freshness(paths)),
        _guard("local_minute_files", lambda: check_local_minute_files(paths)),
        _guard("daily_vs_minute", lambda: check_daily_vs_minute(paths)),
        _guard("snapshot_time_semantics",
               lambda: check_snapshot_time_semantics(paths)),
        _guard("reconciliation", lambda: check_reconciliation(paths)),
        _guard("external_signal_ledger",
               lambda: check_external_signal_ledger(paths)),
        _guard("order_sheet_ledger", lambda: check_order_sheet_ledger(paths)),
        _guard("deferred_orders", lambda: check_deferred_orders(paths)),
        _guard("selection_warehouse", lambda: check_selection_warehouse(paths)),
        _guard("index_pool_sync", lambda: check_index_pool_sync(paths)),
        _guard("index_pool_coverage",
               lambda: check_index_pool_coverage(paths)),
    ]
