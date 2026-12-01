"""数据层自检：分钟库台账、日线/1m 一致性、快照时间语义、对账与单据台账。

全部只读：分钟库与 dev.db 都通过 ``mode=ro`` 打开，绝不在缺失时新建文件；
不写任何表、不触发下载、不发行情探针。
"""
from __future__ import annotations

import datetime as dt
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
MINUTE_SCHEMA_VERSION = "2"
#: 分钟库陈旧阈值（自然日）
MINUTE_STALE_DAYS = 5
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
        return [_finding(
            code="minute_schema_version", severity=RISK,
            title="分钟库 schema_version 与代码口径不一致",
            detail=f"库内为 {version!r}，代码期望 {MINUTE_SCHEMA_VERSION!r}；"
                   "读写口径可能不同，缺口语义不可信。",
            subject="minute_meta.schema_version",
        )]
    return []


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
        actual = {
            row[0]: int(row[1]) for row in query(
                conn,
                "select source, count(distinct code) from minute_bars "
                "where period='1m' and substr(bar_time,1,10)=? group by source",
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


# ----------------------------------------------------------------------
# 日线收盘 vs 1m 当日汇总
# ----------------------------------------------------------------------

def _exchange_for(code: str) -> Optional[str]:
    text = str(code or "").strip()
    if not text:
        return None
    head = text[0]
    if head in "69":
        return "sh"
    if head in "03":
        return "sz"
    if head in "48":
        return "bj"
    return None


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


def run(paths, options) -> List[CheckResult]:
    return [
        _guard("minute_schema", lambda: check_minute_schema(paths)),
        _guard("minute_gap_ledger", lambda: check_minute_gap_ledger(paths)),
        _guard("minute_freshness", lambda: check_minute_freshness(paths)),
        _guard("daily_vs_minute", lambda: check_daily_vs_minute(paths)),
        _guard("snapshot_time_semantics",
               lambda: check_snapshot_time_semantics(paths)),
        _guard("reconciliation", lambda: check_reconciliation(paths)),
        _guard("external_signal_ledger",
               lambda: check_external_signal_ledger(paths)),
        _guard("order_sheet_ledger", lambda: check_order_sheet_ledger(paths)),
        _guard("deferred_orders", lambda: check_deferred_orders(paths)),
    ]
