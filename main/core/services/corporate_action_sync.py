"""公司行为自动同步（F 组，2026-11-22 口径切换）。

从通达信 TQ ``get_divid_factors`` 抽「现金分红 / 送转 / 配股」写入
``corporate_actions``，供 ``exact`` 档（不复权真实价 + 公司行为入账）使用。

设计约束（对应用户批准的四条）：

1. **逐票独立成败**：单只票取数/解析失败只记录进 ``failed``，绝不中断整批
   ——同步不阻塞上线，失败清单留待下次补。
2. **配股不处理但不得静默**：配股落一条 ``event_type="rights"`` 且 ``note``
   带 ``rights_unhandled``；内核 ``apply_day`` 对 rights 只发 notice（放弃认配），
   不改账、不下单。
3. **回填覆盖要可辨识**：返回 ``covered`` / ``failed`` / ``no_events``，调用方
   据此给缺失股票打 ``corporate_actions_missing``，不得把「没取到」当「无事件」。
4. **口径换算**：TDX ``Bonus`` / ``ShareBonus`` / ``Allotment`` 均为**每 10 股**
   口径，落库统一换算成每股（÷10）；``AllotPrice`` 为配股价（元/股）。

不做的事：不写 ``live_corporate_actions`` 台账（由实盘 apply_day 写），
不触发任何下单，不改持仓。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set

from sqlalchemy.orm import Session

from core.engine.live.timing import now_shanghai

logger = logging.getLogger(__name__)

#: 配股标记：出现即代表「该事件存在但本批不接入账」，供报表/核对检索。
RIGHTS_UNHANDLED = "rights_unhandled"

#: 自动来源行 note 前缀（手工录入的行不带该前缀，自动同步不得覆盖）。
AUTO_NOTE_PREFIX = "auto:"

#: 系统写入行的 note 前缀（不区分「自动同步」与「配股标记」）：
#: 这些行不是人工核定，既允许被重同步覆盖，也不构成覆盖豁免。
SYSTEM_NOTE_PREFIXES = (AUTO_NOTE_PREFIX, RIGHTS_UNHANDLED)

#: 覆盖清单文件名（与 dev.db 同目录）。记录每只票最近一次同步结果：
#: covered（已取到并落库）/ no_events（取数成功但无除权事件）/ failed（取数失败）。
#: 回测 exact 档据此区分「确实没事件」与「没回填」，缺的标 corporate_actions_missing。
COVERAGE_FILE_NAME = "corporate_actions_coverage.json"

_Q6 = Decimal("0.000001")


def _dec(value) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if d != d:  # NaN
        return None
    return d.quantize(_Q6)


def _as_date(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8:
        try:
            return date(int(digits[:4]), int(digits[4:6]), int(digits[6:8]))
        except ValueError:
            return None
    return None


def _iter_factor_rows(frame) -> Iterable[dict]:
    """TQ divid_factors DataFrame → [{ex_date, bonus, share_bonus, allotment, allot_price}]。

    TQ 返回 Date 索引 + 列 ``Type/Bonus/AllotPrice/ShareBonus/Allotment``（实测），
    也兼容 Date 作为列、列名大小写不一的变体。
    """
    if frame is None or getattr(frame, "empty", True):
        return []
    columns = {str(c).strip().lower(): c for c in frame.columns}
    date_col = columns.get("date")
    bonus_col = columns.get("bonus")
    share_col = columns.get("sharebonus")
    allot_qty_col = columns.get("allotment")
    allot_price_col = columns.get("allotprice")
    out: List[dict] = []
    for idx, row in frame.iterrows():
        ex = _as_date(row[date_col] if date_col is not None else idx)
        if ex is None:
            continue
        out.append({
            "ex_date": ex,
            "bonus": _dec(row[bonus_col]) if bonus_col is not None else None,
            "share_bonus": _dec(row[share_col]) if share_col is not None else None,
            "allotment": _dec(row[allot_qty_col]) if allot_qty_col is not None else None,
            "allot_price": _dec(row[allot_price_col]) if allot_price_col is not None else None,
        })
    return out


def _is_auto_note(note) -> bool:
    """该事件行是否由系统写入（自动同步的 ``auto:*`` 或配股标记行）。

    决定两件事：重同步能否覆盖它；以及它是否构成「手工已覆盖」豁免。
    2026-12-02 修复：配股标记行原先不在判定内，被 ``missing_coverage_codes``
    误当人工录入（实测 571 只票因此永久免检）。
    """
    text = str(note or "")
    return any(text.startswith(prefix) for prefix in SYSTEM_NOTE_PREFIXES)


def _upsert(db: Session, fields: dict) -> str:
    """按 (code, event_type, ex_date) 幂等写入；返回 added/updated/unchanged。"""
    from core.models import CorporateAction

    row = (db.query(CorporateAction)
           .filter(CorporateAction.code == fields["code"],
                   CorporateAction.event_type == fields["event_type"],
                   CorporateAction.ex_date == fields["ex_date"])
           .first())
    if row is None:
        db.add(CorporateAction(**fields))
        return "added"
    # 手工行优先：自动同步只更新自己写过的行（note=auto:* 或配股标记行），
    # 不覆盖人工录入/修正。2026-12-01 起覆盖清单按新鲜度重同步，若不设此闸，
    # 人工修正会被每日同步改回。
    if not _is_auto_note(row.note):
        return "unchanged"
    changed = False
    for key in ("cash_per_share", "share_ratio", "rights_price", "note"):
        value = fields.get(key)
        if value is not None and getattr(row, key) != value:
            setattr(row, key, value)
            changed = True
    return "updated" if changed else "unchanged"


def sync_corporate_actions(db: Session, codes: Iterable[str],
                           start: str = "", end: str = "",
                           throttle_ms: int = 0) -> dict:
    """批量回填公司行为（只读 TQ、写 ``corporate_actions``）。

    ``throttle_ms`` > 0 时逐票之间休眠（启动补数用，限制对 TQ 的瞬时压力）；
    定时/手工补数保持 0，行为与接入前一致。

    返回::

        {"requested": n, "covered": [..], "failed": [..], "no_events": [..],
         "added": x, "updated": y, "rights": r}

    ``failed`` = 取数/解析抛错的票（留待下次补）；``no_events`` = 取数成功但
    无除权事件（空表）；两者语义不同，调用方不得混用。
    """
    from core.tq.data import TQData

    tq = TQData()
    requested = 0
    covered: List[str] = []
    failed: List[str] = []
    no_events: List[str] = []
    added = updated = rights = 0
    gap_ms = max(int(throttle_ms or 0), 0)

    for raw_code in codes or []:
        code = str(raw_code or "").strip()
        if not code:
            continue
        requested += 1
        try:
            frame = tq.get_divid_factors(code, start=start, end=end)
            rows = list(_iter_factor_rows(frame))
        except Exception as exc:  # noqa: BLE001 — 单票失败不阻断整批
            failed.append(code)
            logger.warning("公司行为取数失败 %s：%s", code, exc)
            _mark_coverage(code, "failed", window=(start, end))
            continue
        if not rows:
            no_events.append(code)
            _mark_coverage(code, "no_events", window=(start, end))
            continue
        # 逐票写库段并入 try（2026-11-28 审计修复）：原实现 _upsert/查询段在
        # try 外——单票事件级写库异常（如 sqlite busy）会中断整批、本轮状态
        # 不落、已 add 未 commit 的票丢失，违背「逐票独立成败」自述
        wrote = 0
        try:
            for item in rows:
                ex = item["ex_date"]
                bonus = item["bonus"] or Decimal("0")
                share_bonus = item["share_bonus"] or Decimal("0")
                allotment = item["allotment"] or Decimal("0")
                allot_price = item["allot_price"]
                if bonus > 0:
                    status = _upsert(db, {
                        "code": code, "event_type": "dividend", "ex_date": ex,
                        "cash_per_share": (bonus / Decimal("10")).quantize(_Q6),
                        "note": "auto:tdx_divid_factors",
                    })
                    added += status == "added"
                    updated += status == "updated"
                    wrote += 1
                if share_bonus > 0:
                    status = _upsert(db, {
                        "code": code, "event_type": "split", "ex_date": ex,
                        "share_ratio": (share_bonus / Decimal("10")).quantize(_Q6),
                        "note": "auto:tdx_divid_factors",
                    })
                    added += status == "added"
                    updated += status == "updated"
                    wrote += 1
                if allotment > 0 or (allot_price or Decimal("0")) > 0:
                    status = _upsert(db, {
                        "code": code, "event_type": "rights", "ex_date": ex,
                        "share_ratio": ((allotment or Decimal("0")) / Decimal("10")).quantize(_Q6)
                        if allotment > 0 else None,
                        "rights_price": allot_price,
                        "note": RIGHTS_UNHANDLED + "（配股本批不接入账，仅标记）",
                    })
                    added += status == "added"
                    updated += status == "updated"
                    rights += 1
                    wrote += 1
            db.commit()
        except Exception as exc:  # noqa: BLE001 — 单票写库失败只影响该票
            db.rollback()
            failed.append(code)
            logger.warning("公司行为写库失败 %s：%s", code, exc)
            _mark_coverage(code, "failed", window=(start, end))
            continue
        covered.append(code)
        _mark_coverage(code, "covered" if wrote else "no_events", window=(start, end))
        if not wrote:
            no_events.append(code)
        if gap_ms:
            time.sleep(gap_ms / 1000.0)

    return {"requested": requested, "covered": covered, "failed": failed,
            "no_events": no_events, "added": added, "updated": updated,
            "rights": rights}


def fetch_ex_date_codes(codes: Iterable[str], day: date,
                        window_days: int = 30) -> dict:
    """直查 TQ 判定「当日除权除息」的股票（不写库，供盘前核对/补数用）。

    .. deprecated:: 2026-11-28
        全仓零生产调用（审计确认）——除权闸当前完全依赖 corporate_actions 表
        数据。保留此函数作为盘前兜底的候选接入点；接入或删除由后续决策。
        依赖前必须先修「covered 冻结」问题（missing_coverage_codes 现按
        checked_at 过期重同步），否则闸与账同源失效。
        2026-12-24 复核：全仓仍零调用（含测试）——按「未来接线候选」保留并
        标注，不删除。

    返回 ``{"ok": bool, "codes": {code: [event_type, ...]}, "failed": [code]}``。
    ``ok=False`` 表示整批取数不可用（调用方 fail-open 放行 + 记一条
    ``ex_dividend_data_unavailable``）。
    """
    from datetime import timedelta

    from core.tq.data import TQData

    tq = TQData()
    start = (day - timedelta(days=max(int(window_days), 1))).strftime("%Y%m%d")
    end = day.strftime("%Y%m%d")
    codes_out: Dict[str, List[str]] = {}
    failed: List[str] = []
    attempted = 0
    for raw_code in codes or []:
        code = str(raw_code or "").strip()
        if not code:
            continue
        attempted += 1
        try:
            rows = list(_iter_factor_rows(tq.get_divid_factors(code, start=start, end=end)))
        except Exception:  # noqa: BLE001 — 单票失败计入 failed
            failed.append(code)
            continue
        for item in rows:
            if item["ex_date"] != day:
                continue
            kinds = codes_out.setdefault(code, [])
            if (item["bonus"] or Decimal("0")) > 0:
                kinds.append("dividend")
            if (item["share_bonus"] or Decimal("0")) > 0:
                kinds.append("split")
            if (item["allotment"] or Decimal("0")) > 0:
                kinds.append("rights")
    return {"ok": attempted > 0 and len(failed) < attempted,
            "codes": codes_out, "failed": failed}


def load_ex_date_codes(db: Session, day: date) -> dict:
    """从 ``corporate_actions`` 读当日除权事件（实盘闸用，零 TDX 调用）。

    返回 ``{"ok": bool, "codes": {code: [event_type, ...]}}``。
    ``ok=False`` = 事件表为空/读取失败 → 调用方 fail-open 并记一条
    ``ex_dividend_data_unavailable``（每日至多一条）。
    """
    from core.models import CorporateAction

    try:
        rows = (db.query(CorporateAction)
                .filter(CorporateAction.ex_date == day).all())
        total = db.query(CorporateAction.id).first() is not None
    except Exception:  # noqa: BLE001 — 读库失败不能阻断交易
        logger.warning("除权事件表读取失败（fail-open）", exc_info=True)
        return {"ok": False, "codes": {}}
    codes: Dict[str, List[str]] = {}
    for row in rows:
        if row.event_type in ("dividend", "split", "rights"):
            codes.setdefault(row.code, []).append(row.event_type)
    # 表整体为空 = 尚未回填，不能把「没数据」当「无除权」
    return {"ok": bool(total), "codes": codes}


# ---------------------------------------------------------------- 覆盖清单
# 「取数成功但无事件」与「没回填」在表里长得一样（都是没有行），必须靠清单区分，
# 否则 exact 档会把未回填的票当成无除权静默放行。清单与 dev.db 同目录、纯 JSON，
# 不新增表/迁移；每票一条，记录最近一次同步的状态与窗口。

def coverage_path() -> Path:
    from core.db import _db_path
    return _db_path().parent / COVERAGE_FILE_NAME


def _read_coverage(path: Optional[Path] = None) -> dict:
    target = Path(path) if path else coverage_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_coverage(data: dict, path: Optional[Path] = None) -> None:
    target = Path(path) if path else coverage_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True),
                   encoding="utf-8")
    os.replace(tmp, target)


def _mark_coverage(code: str, status: str, window=("", ""),
                   path: Optional[Path] = None) -> None:
    try:
        data = _read_coverage(path)
        data[code] = {
            "status": status,
            "window": list(window or ("", "")),
            "checked_at": now_shanghai().isoformat(timespec="seconds"),
        }
        _write_coverage(data, path)
    except OSError:
        # 清单写不进去不影响已落库的事件，但必须留 WARNING（下次回填会重写）
        logger.warning("公司行为覆盖清单写入失败 %s", code, exc_info=True)


#: 上游能力（2026-12-01 实测固化）：通达信 ``get_divid_factors`` 逐票返回**全历史**
#: 除权除息表，含现金分红/送转/配股；不含停复牌、退市、增发。无分页、无条数上限。
#: 页面把这段原样展示，避免把「上游没有这类事件」误读成「我们漏数」。
UPSTREAM_CAPABILITY: dict = {
    "provider": "tdx:get_divid_factors",
    "event_types": ["dividend", "split", "rights"],
    "not_provided": ["suspend", "delist", "seasoned_issue"],
    "not_provided_note": "停复牌/退市/增发不在上游数据契约内，平台不做推断入账，需手工登记或另接数据源",
    "rights_policy": "配股按弃配处理：只落 rights 事件并标记 rights_unhandled，不入账、不推断认配损益",
    "paged": False,
    "per_code_call": True,
    "per_10_share": "Bonus/ShareBonus/Allotment 为每 10 股，落库时 ÷10 换算成每股",
}


def _coverage_expired(item) -> bool:
    """清单条目是否过期（早于最近一个已收盘交易日 = 需要重同步）。"""
    checked = str((item or {}).get("checked_at") or "")
    if not checked:
        return True                          # 无核对时间 = 无法证明新鲜
    try:
        checked_day = datetime.fromisoformat(checked).date()
    except ValueError:
        return True
    return checked_day < _last_settled_trade_day()


def coverage_boundary(db: Session, scope_codes: Iterable[str]) -> dict:
    """覆盖边界（只读、零 TQ 调用）：库内事件真实区间 + 上游能力 + 同步新鲜度。

    回答「补不齐」的三类边界：
    1. **上游边界**：TQ 能给的类型与历史深度（``upstream``，实测固化）；
    2. **库内边界**：已落库事件的最早/最晚 ex_date、按年/按类型分布（``events``）；
    3. **同步边界**：范围内多少票从未同步、多少票清单已过期（``sync``）。
    """
    from sqlalchemy import func

    from core.models import CorporateAction

    out: dict = {"upstream": dict(UPSTREAM_CAPABILITY)}
    try:
        total, first, last = db.query(
            func.count(CorporateAction.id),
            func.min(CorporateAction.ex_date),
            func.max(CorporateAction.ex_date)).one()
        by_type = {str(k): int(v) for k, v in db.query(
            CorporateAction.event_type, func.count(CorporateAction.id)
        ).group_by(CorporateAction.event_type).all()}
        first_by_type = {str(k): (v.isoformat() if v else None) for k, v in db.query(
            CorporateAction.event_type, func.min(CorporateAction.ex_date)
        ).group_by(CorporateAction.event_type).all()}
        by_year = [
            {"year": str(year), "count": int(count)}
            for year, count in db.query(
                func.substr(CorporateAction.ex_date, 1, 4), func.count(CorporateAction.id)
            ).group_by(func.substr(CorporateAction.ex_date, 1, 4)).order_by(
                func.substr(CorporateAction.ex_date, 1, 4)).all()
        ]
        codes = db.query(CorporateAction.code).distinct().count()
        out["events"] = {
            "total": int(total or 0),
            "codes": int(codes or 0),
            "first_ex_date": first.isoformat() if hasattr(first, "isoformat") else None,
            "last_ex_date": last.isoformat() if hasattr(last, "isoformat") else None,
            "by_type": by_type,
            "first_by_type": first_by_type,
            "by_year": by_year,
        }
    except Exception:  # noqa: BLE001 — 边界统计失败不影响其它只读视图
        logger.warning("公司行为覆盖边界统计失败（返回空）", exc_info=True)
        out["events"] = None

    coverage = _read_coverage()
    window = ["", ""]
    newer = ""
    for item in coverage.values():
        if not isinstance(item, dict):
            continue
        w = item.get("window") or ["", ""]
        if len(w) >= 2 and (w[0] or w[1]):
            window = [str(w[0] or ""), str(w[1] or "")]   # 任一条带窗口即视为按窗同步
        checked = str(item.get("checked_at") or "")
        if checked > newer:
            newer = checked
    scope = [str(c) for c in scope_codes or ()]
    never = sum(1 for c in scope if c not in coverage)
    stale = sum(1 for c in scope
                if isinstance(coverage.get(c), dict) and _coverage_expired(coverage[c]))
    out["sync"] = {
        "scope": len(scope),
        "entries": len(coverage),
        "never_synced": never,
        "stale": stale,
        "fresh": len(scope) - never - stale,
        "window": window,
        "window_note": ("全历史（未限定 window）" if not any(window)
                        else "按窗口 %s~%s" % (window[0] or "…", window[1] or "…")),
        "last_checked_at": newer or None,
    }
    return out


def _manual_row_clause():
    """SQL 条件：该行属于「人工录入/修正」，即非系统写入行。

    与 :func:`_is_auto_note` 同源（共用 ``SYSTEM_NOTE_PREFIXES``），避免 SQL
    与内存两套口径再次分叉。``note`` 为空同样视为人工录入（早期手工补录与
    手工 API 建单都可能不带备注）。
    """
    from sqlalchemy import and_, or_

    from core.models import CorporateAction

    column = CorporateAction.note
    return or_(
        column.is_(None),
        and_(*[~column.startswith(prefix, autoescape=True)
               for prefix in SYSTEM_NOTE_PREFIXES]),
    )


def missing_coverage_codes(db: Session, codes: Iterable[str]) -> List[str]:
    """返回「未回填/已过期」的代码（定时补数 + 回测 exact 档标记共用）。

    已覆盖 = 清单里 covered/no_events **且核对时间未过期**，或事件表里有
    **手工**录入的行。2026-11-28 审计修复：原实现只看 status——首次同步后
    新公告的分红/送转永不进 corporate_actions（covered 永久冻结）。现按
    ``checked_at`` 判过期（早于最近一个已收盘交易日即视为缺失，重同步走
    upsert 幂等，代价可控）。

    2026-12-01 修复：上一版把「事件表里有任意行」也算已覆盖，而自动同步写入
    的行本就来自同步——于是任何取到过事件的票永远免检，首次同步之后就再也不
    会重同步（实测 4420 只票的核对时间停在 11-24/11-25），新公告的 2026 年度
    分红/送转永远补不进来。现在只有**手工行**（note 非 auto:*/配股标记）才
    无条件算已覆盖，自动行一律按新鲜度要求重同步。

    2026-12-02 修复：上一版只排除了 ``auto:`` 前缀，而配股标记行 note 是
    ``rights_unhandled…``（不以 ``auto:`` 开头），于是有配股历史的票被当成
    人工录入永久免检（实测 571 只、清单核对时间停在 11-25/12-01）。现在
    系统写入行统一按 ``SYSTEM_NOTE_PREFIXES`` 排除，仅真正的人工行豁免。
    """
    from core.models import CorporateAction

    wanted = [str(c or "").strip() for c in codes or []]
    wanted = list(dict.fromkeys(c for c in wanted if c))
    if not wanted:
        return []

    covered: Set[str] = {
        code for code, item in _read_coverage().items()
        if isinstance(item, dict) and item.get("status") in ("covered", "no_events")
        and not _coverage_expired(item)
    }
    try:
        manual = (db.query(CorporateAction.code)
                  .filter(CorporateAction.code.in_(wanted),
                          _manual_row_clause())
                  .distinct().all())
        covered.update(row[0] for row in manual)
    except Exception:  # noqa: BLE001 — 读事件表失败按未覆盖处理（显式标记）
        logger.warning("公司行为覆盖核对失败（按未覆盖处理）", exc_info=True)
    return sorted(code for code in wanted if code not in covered)


#: 时钟（测试可 monkeypatch）：_last_settled_trade_day 的「当下」
_CLOCK = now_shanghai


def _last_settled_trade_day(now_fn=None) -> date:
    """最近一个已收盘的交易日（15:05 后含今天，否则回退上一交易日）。

    与定时调度同源复用 ``core.tq.gate.is_trading_day``（内置官方休市表），
    避免法定节假日只按周末回退导致的新鲜度假阳性。最多回退 30 天，
    以防交易日判定异常（如单测全返回 False）时无限循环。

    ``now_fn`` 可注入（测试时钟）；缺省用模块级 ``_CLOCK``（可 monkeypatch）。
    """
    from core.tq.gate import is_trading_day

    now = (now_fn or _CLOCK)()
    day = now.date()
    if (now.hour, now.minute) < (15, 5):
        day -= timedelta(days=1)
    for _ in range(30):
        if is_trading_day(day):
            return day
        day -= timedelta(days=1)
    return day


def resolve_backfill_codes(db: Session, pool_ids: Iterable[int] = (1,)) -> dict:
    """回填范围 = 指定池（默认池 1）∪ 回测记录涉及的池 ∪ 各会话最新快照持仓。

    返回 ``{"codes": [...], "by_pool": {id: [...]}, "holdings": [...],
    "pool_ids": [...]}``，``codes`` 为去重排序后的并集。
    """
    from sqlalchemy import func

    from core.models import (
        BacktestRecord, LiveAccountPositionSnapshot, LiveAccountSnapshot,
        StockPoolStock,
    )

    pools = {int(p) for p in pool_ids or () if p is not None}
    for (snapshot,) in db.query(BacktestRecord.params_snapshot).all():
        try:
            payload = json.loads(snapshot or "{}")
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        pid = payload.get("stock_pool_id")
        if pid is not None:
            try:
                pools.add(int(pid))
            except (TypeError, ValueError):
                pass
        for key in (payload.get("stock_pool_codes") or {}):
            try:
                pools.add(int(key))
            except (TypeError, ValueError):
                pass

    by_pool: Dict[int, List[str]] = {}
    if pools:
        rows = (db.query(StockPoolStock.pool_id, StockPoolStock.stock_code)
                .filter(StockPoolStock.pool_id.in_(sorted(pools)))
                .order_by(StockPoolStock.pool_id, StockPoolStock.stock_code).all())
        for pool_id, code in rows:
            by_pool.setdefault(int(pool_id), []).append(code)

    latest_ids = [
        sid for (_, sid) in
        db.query(LiveAccountSnapshot.live_session_id,
                 func.max(LiveAccountSnapshot.id))
        .group_by(LiveAccountSnapshot.live_session_id).all()
    ]
    holdings: List[str] = []
    if latest_ids:
        rows = (db.query(LiveAccountPositionSnapshot.stock_code)
                .filter(LiveAccountPositionSnapshot.snapshot_id.in_(latest_ids),
                        LiveAccountPositionSnapshot.quantity > 0)
                .distinct().all())
        holdings = sorted(row[0] for row in rows)

    codes = sorted({code for bucket in by_pool.values() for code in bucket}
                   | set(holdings))
    return {"codes": codes, "by_pool": by_pool, "holdings": holdings,
            "pool_ids": sorted(pools)}


# ---------------------------------------------------------------- 启动只读核对
# 2026-12-02：后端重启不再隐式触发全量补数写库。启动只做零 TQ、零业务写库的
# 缺口统计（写日志 + 独立状态文件，供页面展示）；真正的补数在交易日 daily_at
# （默认 16:30）定时执行，或由默认关闭的 on_startup 开关延迟补缺口。

#: 启动核对结果（只读状态，不是业务数据表）
STARTUP_CHECK_FILE_NAME = "corporate_actions_startup_check.json"
#: 写入审计（最近若干次触发：启动/定时/手工）
HISTORY_FILE_NAME = "corporate_actions_sync_history.json"
#: 跨进程同步互斥（进程内还有 SYNC_LOCK；两个后端实例并发启动时靠它让路）
LOCK_FILE_NAME = "corporate_actions_sync.lock"
LOCK_STALE_SECONDS = 3600
HISTORY_LIMIT = 100

#: 交易时段禁止写库：09:15–15:05（左闭右闭，按分钟判定）
TRADING_BLACKOUT_START_MIN = 9 * 60 + 15
TRADING_BLACKOUT_END_MIN = 15 * 60 + 5


def startup_check_path() -> Path:
    return sync_state_path().parent / STARTUP_CHECK_FILE_NAME


def history_path() -> Path:
    return sync_state_path().parent / HISTORY_FILE_NAME


def _sync_lock_path() -> Path:
    return sync_state_path().parent / LOCK_FILE_NAME


def _write_json_atomic(target: Path, data) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True),
                   encoding="utf-8")
    os.replace(tmp, target)


def read_startup_check(path: Optional[Path] = None) -> dict:
    target = Path(path) if path else startup_check_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_sync_history(path: Optional[Path] = None, limit: Optional[int] = None) -> list:
    """读取写入审计（最新在前）。坏文件按空处理，不影响同步与页面。"""
    target = Path(path) if path else history_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data if isinstance(data, list) else []
    items = [x for x in items if isinstance(x, dict)]
    if limit is not None:
        items = items[-max(int(limit), 0):]
    return list(reversed(items))


def append_sync_history(entry: dict, path: Optional[Path] = None) -> None:
    """追加一条写入审计（保留最近 HISTORY_LIMIT 条）；失败只告警。"""
    target = Path(path) if path else history_path()
    try:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = []
        items = data if isinstance(data, list) else []
        items.append(dict(entry))
        _write_json_atomic(target, items[-HISTORY_LIMIT:])
    except OSError:
        logger.warning("公司行为同步审计写入失败（忽略，不影响同步结果）",
                       exc_info=True)


def in_trading_blackout(now: Optional[datetime] = None) -> bool:
    """当前是否处于「交易时段禁止写库」窗口（09:15–15:05 且为交易日）。

    非交易日没有实盘交易，允许补数；交易日判定失败时按交易时段处理（保守）。
    """
    now = now or now_shanghai()
    cur = now.hour * 60 + now.minute
    if not (TRADING_BLACKOUT_START_MIN <= cur <= TRADING_BLACKOUT_END_MIN):
        return False
    try:
        from core.tq.gate import is_trading_day
        return bool(is_trading_day(now.date()))
    except Exception:  # noqa: BLE001 — 判定不了就不写，避免打扰实盘
        logger.warning("交易日判定失败，按交易时段处理（禁止写库）", exc_info=True)
        return True


def startup_readonly_check(session_factory=None,
                           now: Optional[datetime] = None) -> dict:
    """启动只读核对：统计缺口 / 新鲜度，零 TQ 调用、零业务写库。

    只读 ``corporate_actions`` / 覆盖清单，结果写 ``corporate_actions_startup_check.json``
    并打一条 INFO 日志；失败也只写状态文件，绝不阻断启动。
    """
    now = now or now_shanghai()
    factory = session_factory
    if factory is None:
        from core.db import SessionLocal
        factory = SessionLocal
    payload: dict
    try:
        with factory() as db:
            scope = resolve_backfill_codes(db, pool_ids=all_pool_ids(db))
            missing = missing_coverage_codes(db, scope["codes"])
            boundary = coverage_boundary(db, scope["codes"])
        last_sync = read_sync_state()
        sync_view = (boundary or {}).get("sync") or {}
        failed_last = (last_sync.get("result") or {}).get("failed") or []
        payload = {
            "checked_at": now.isoformat(timespec="seconds"),
            "status": "ok",
            "scope": {
                "codes": len(scope["codes"]),
                "pools": len(scope["pool_ids"]),
                "holdings": len(scope["holdings"]),
            },
            "gap": {
                "missing": len(missing),
                "never_synced": int(sync_view.get("never_synced") or 0),
                "stale": int(sync_view.get("stale") or 0),
                "failed_last_run": len(failed_last),
            },
            "pending": {"codes": len(missing)},
            "freshness": {
                "scope": int(sync_view.get("scope") or 0),
                "entries": int(sync_view.get("entries") or 0),
                "fresh": int(sync_view.get("fresh") or 0),
                "last_checked_at": sync_view.get("last_checked_at"),
                "last_sync_at": last_sync.get("last_run_at"),
                "last_success_date": last_sync.get("last_success_date"),
            },
            "error": None,
        }
        logger.info(
            "公司行为启动只读核对：范围 %d 只（池 %d / 持仓 %d），未核对 %d "
            "（从未同步 %d / 过期 %d / 上次失败 %d），上次同步 %s，最近核对 %s；"
            "本次不写库",
            payload["scope"]["codes"], payload["scope"]["pools"],
            payload["scope"]["holdings"], payload["gap"]["missing"],
            payload["gap"]["never_synced"], payload["gap"]["stale"],
            payload["gap"]["failed_last_run"],
            payload["freshness"]["last_sync_at"] or "—",
            payload["freshness"]["last_checked_at"] or "—")
    except Exception as exc:  # noqa: BLE001 — 核对失败不得阻断启动
        payload = {
            "checked_at": now.isoformat(timespec="seconds"),
            "status": "failed",
            "error": str(exc),
        }
        logger.warning("公司行为启动只读核对失败（不影响启动）：%s", exc, exc_info=True)
    try:
        _write_json_atomic(startup_check_path(), payload)
    except OSError:
        logger.warning("公司行为启动核对状态写入失败（忽略）", exc_info=True)
    return payload


# ---------------------------------------------------------------- 同步状态与互斥
# 定时/手工/CLI 共用一份「最近一次同步」状态，供运维页展示与跨重启当日判重。
# 与覆盖清单同目录、同样纯 JSON 原子写：不新增表/迁移，避免多进程写库风险。
STATE_FILE_NAME = "corporate_actions_sync_state.json"
DEFAULT_SYNC_ENABLED = True
DEFAULT_SYNC_DAILY_AT = "16:30"
DEFAULT_SYNC_RETRY_MINUTES = 30
#: 启动补数（默认关闭）：开启后延迟若干分钟，只补缺口；交易时段禁止写库。
DEFAULT_SYNC_ON_STARTUP = False
DEFAULT_STARTUP_DELAY_MINUTES = 5
DEFAULT_STARTUP_THROTTLE_MS = 200
#: 被 TQ 闸（P0/交易窗口）拒绝时的短退避：不记失败，几分钟后自动再试。
GATE_RETRY_MINUTES = 5

#: 进程内同步互斥：定时/启动/手工同时触发时后来者直接让路（不排队、不重复打 TQ）。
SYNC_LOCK = threading.Lock()
#: 跨进程锁文件句柄与令牌（两个后端实例并发启动时只允许一个真正补数）。
_file_lock_fd: Optional[int] = None
_file_lock_token: Optional[str] = None


def _try_file_lock(owner: str) -> bool:
    """抢跨进程锁（O_EXCL 原子创建）；陈旧锁（>1 小时）回收一次后重试。"""
    global _file_lock_fd, _file_lock_token
    path = _sync_lock_path()
    token = "%d-%d" % (os.getpid(), int(time.time() * 1000))
    body = json.dumps({
        "pid": os.getpid(), "token": token, "owner": owner,
        "at": now_shanghai().isoformat(timespec="seconds"),
    }, ensure_ascii=False)
    for attempt in range(2):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                age = 0
            if age >= LOCK_STALE_SECONDS and attempt == 0:
                logger.warning("公司行为同步锁已陈旧（%.0f 分钟），强制回收",
                               age / 60.0)
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            return False
        try:
            os.write(fd, body.encode("utf-8"))
        finally:
            _file_lock_fd = fd
        _file_lock_token = token
        return True
    return False


def _release_file_lock() -> None:
    global _file_lock_fd, _file_lock_token
    fd, token = _file_lock_fd, _file_lock_token
    _file_lock_fd = _file_lock_token = None
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    if not token:
        return
    path = _sync_lock_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("token") == token:
            path.unlink()
    except (OSError, ValueError):
        pass


def try_acquire_sync(owner: str = "sync") -> bool:
    """非阻塞抢同步锁（进程内 + 跨进程）；False 表示已有同步在跑。"""
    if not SYNC_LOCK.acquire(blocking=False):
        return False
    if not _try_file_lock(owner):
        SYNC_LOCK.release()
        return False
    return True


def release_sync() -> None:
    _release_file_lock()
    try:
        SYNC_LOCK.release()
    except RuntimeError:
        pass


def sync_state_path() -> Path:
    from core.db import _db_path
    return _db_path().parent / STATE_FILE_NAME


def read_sync_state(path: Optional[Path] = None) -> dict:
    target = Path(path) if path else sync_state_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_sync_state(data: dict, path: Optional[Path] = None) -> None:
    target = Path(path) if path else sync_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True),
                   encoding="utf-8")
    os.replace(tmp, target)


def record_sync_state(trigger: str, status: str, result: Optional[dict] = None,
                      scope: Optional[dict] = None,
                      message: Optional[str] = None,
                      path: Optional[Path] = None,
                      now: Optional[datetime] = None,
                      duration_seconds: Optional[float] = None,
                      reason: Optional[str] = None) -> dict:
    """记录一次同步结果（失败只告警，不影响同步本身），并追加审计历史。

    ``last_success_date`` 仅在「无 failed」的成功/跳过时推进，定时调度据此
    做当日判重；部分失败留待下一轮只补失败票。

    ``trigger``：startup（启动补数）/ scheduled（定时）/ manual（手工）；
    ``duration_seconds`` 与 ``reason`` 一并落状态与历史，满足「写入动作留审计」。
    """
    now = now or now_shanghai()
    prev = read_sync_state(path)
    result = result or {}
    failed = list(result.get("failed") or [])
    payload = {
        "last_run_at": now.isoformat(timespec="seconds"),
        "last_success_date": prev.get("last_success_date"),
        "trigger": trigger,
        "status": status,
        "result": {
            "requested": int(result.get("requested") or 0),
            "covered": len(result.get("covered") or []),
            "no_events": len(result.get("no_events") or []),
            "failed": failed,
            "added": int(result.get("added") or 0),
            "updated": int(result.get("updated") or 0),
            "rights": int(result.get("rights") or 0),
        },
        "scope": scope or {},
        # 当日成功判重不能只看日期：同日之后新增池/成分要能触发补数。
        # 显式传 codes 的手工同步没有 scope digest，保留上一次的范围摘要。
        "scope_digest": ((scope or {}).get("digest")
                         or prev.get("scope_digest")),
        "message": message,
        "reason": reason,
        "duration_seconds": (round(float(duration_seconds), 2)
                             if duration_seconds is not None else None),
    }
    if status in ("success", "skipped") and not failed:
        payload["last_success_date"] = now.date().isoformat()
    try:
        _write_sync_state(payload, path)
    except OSError:
        logger.warning("公司行为同步状态写入失败（忽略，不影响同步结果）",
                       exc_info=True)
    append_sync_history({
        "at": payload["last_run_at"],
        "trigger": trigger,
        "status": status,
        "requested": payload["result"]["requested"],
        "added": payload["result"]["added"],
        "updated": payload["result"]["updated"],
        "failed": len(failed),
        "duration_seconds": payload["duration_seconds"],
        "reason": reason or message,
    })
    return payload


DEFAULT_SYNC_CONFIG: dict = {
    "enabled": DEFAULT_SYNC_ENABLED,
    "daily_at": DEFAULT_SYNC_DAILY_AT,
    "retry_cooldown_minutes": DEFAULT_SYNC_RETRY_MINUTES,
    "on_startup": DEFAULT_SYNC_ON_STARTUP,
    "startup_delay_minutes": DEFAULT_STARTUP_DELAY_MINUTES,
    "startup_throttle_ms": DEFAULT_STARTUP_THROTTLE_MS,
}


def _parse_hm(raw, default: str) -> tuple:
    try:
        hh, mm = str(raw or "").strip().split(":")
        hh, mm = int(hh), int(mm)
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh, mm
    except (TypeError, ValueError):
        pass
    hh, mm = default.split(":")
    return int(hh), int(mm)


def sync_settings(overrides: Optional[dict] = None) -> dict:
    """读取 ``corporate_action_sync`` 配置；缺省/非法回退默认（同 audit_config）。"""
    cfg = dict(DEFAULT_SYNC_CONFIG)
    if overrides is None:
        try:
            from core.config import load_config
            section = (load_config() or {}).get("corporate_action_sync")
        except Exception:  # noqa: BLE001 — 配置读不到就按默认值
            logger.debug("公司行为同步配置读取失败，使用默认值", exc_info=True)
            section = None
        overrides = section if isinstance(section, dict) else {}
    cfg["enabled"] = bool(overrides.get("enabled", DEFAULT_SYNC_ENABLED))
    cfg["daily_at"] = str(overrides.get("daily_at") or DEFAULT_SYNC_DAILY_AT)
    cfg["daily_at_hm"] = _parse_hm(cfg["daily_at"], DEFAULT_SYNC_DAILY_AT)
    try:
        cooldown = int(overrides.get(
            "retry_cooldown_minutes", DEFAULT_SYNC_RETRY_MINUTES))
    except (TypeError, ValueError):
        cooldown = DEFAULT_SYNC_RETRY_MINUTES
    cfg["retry_cooldown_minutes"] = cooldown if cooldown > 0 else DEFAULT_SYNC_RETRY_MINUTES
    cfg["on_startup"] = bool(overrides.get("on_startup", DEFAULT_SYNC_ON_STARTUP))
    try:
        delay = int(overrides.get(
            "startup_delay_minutes", DEFAULT_STARTUP_DELAY_MINUTES))
    except (TypeError, ValueError):
        delay = DEFAULT_STARTUP_DELAY_MINUTES
    cfg["startup_delay_minutes"] = max(delay, 0)
    try:
        throttle = int(overrides.get(
            "startup_throttle_ms", DEFAULT_STARTUP_THROTTLE_MS))
    except (TypeError, ValueError):
        throttle = DEFAULT_STARTUP_THROTTLE_MS
    cfg["startup_throttle_ms"] = max(throttle, 0)
    return cfg


def sync_freshness(now_fn=None) -> dict:
    """只读同步新鲜度（零 TQ、零业务写库）：供健康总览/系统页展示。

    ``stale`` 与 ``missing_coverage_codes`` 同口径：上次成功日早于最近一个
    已收盘交易日即视为需要重同步；从未成功同样算 stale，但单独给
    ``never_synced``，避免把「从未跑过」误读成「跑过但过期」。
    """
    settings = sync_settings()
    state = read_sync_state()
    result = state.get("result") or {}
    last_success = state.get("last_success_date") or None
    settled = _last_settled_trade_day(now_fn).isoformat()
    return {
        "enabled": bool(settings["enabled"]),
        "daily_at": settings["daily_at"],
        "on_startup": bool(settings["on_startup"]),
        "last_run_at": state.get("last_run_at"),
        "last_success_date": last_success,
        "trigger": state.get("trigger"),
        "status": state.get("status"),
        "requested": int(result.get("requested") or 0),
        "failed": len(result.get("failed") or []),
        "never_synced": not bool(last_success),
        "stale": (not last_success) or last_success < settled,
        "last_settled_trade_day": settled,
    }


def all_pool_ids(db: Session) -> List[int]:
    from core.models import StockPool

    return [int(pid) for (pid,) in db.query(StockPool.id).order_by(StockPool.id).all()]


def _coverage_buckets(db: Session) -> tuple:
    """返回 (status_by_code, codes_with_events)，供覆盖统计一次算完。"""
    from core.models import CorporateAction

    status_by_code = {
        code: str(item.get("status") or "")
        for code, item in _read_coverage().items() if isinstance(item, dict)
    }
    try:
        rows = db.query(CorporateAction.code).distinct().all()
        codes_with_events = {row[0] for row in rows}
    except Exception:  # noqa: BLE001 — 读事件表失败按未覆盖处理
        logger.warning("公司行为覆盖统计读取事件表失败（按未覆盖处理）",
                       exc_info=True)
        codes_with_events = set()
    return status_by_code, codes_with_events


def _bucket_counts(codes: Iterable[str], status_by_code: dict,
                   codes_with_events: Set[str]) -> dict:
    out = {"total": 0, "covered": 0, "no_events": 0, "failed": 0, "missing": 0}
    for code in codes:
        out["total"] += 1
        status = status_by_code.get(code) or ""
        if status == "covered" or code in codes_with_events:
            out["covered"] += 1
        elif status == "no_events":
            out["no_events"] += 1
        elif status == "failed":
            out["failed"] += 1
        else:
            out["missing"] += 1
    return out


def coverage_summary(db: Session, pool_ids: Optional[Iterable[int]] = None) -> dict:
    """覆盖统计（只读、零 TQ 调用）：分池 + 持仓 + 最近同步 + 调度状态。

    四类严格分割：有事件行 / status=covered → covered；status=no_events →
    no_events；status=failed → failed；其余 → missing（与
    ``missing_coverage_codes`` 的判定保持一致）。
    """
    from core.models import StockPool, StockPoolStock

    wanted = sorted({int(p) for p in (pool_ids or all_pool_ids(db))})
    status_by_code, codes_with_events = _coverage_buckets(db)

    names = dict(db.query(StockPool.id, StockPool.name).all())
    by_pool: Dict[int, List[str]] = {}
    if wanted:
        rows = (db.query(StockPoolStock.pool_id, StockPoolStock.stock_code)
                .filter(StockPoolStock.pool_id.in_(wanted))
                .order_by(StockPoolStock.pool_id, StockPoolStock.stock_code).all())
        for pool_id, code in rows:
            by_pool.setdefault(int(pool_id), []).append(str(code))

    pools = []
    for pid in wanted:
        counts = _bucket_counts(by_pool.get(pid, []), status_by_code,
                                codes_with_events)
        counts.update({"pool_id": pid, "pool_name": names.get(pid) or "池 %s" % pid})
        pools.append(counts)

    # 持仓（各会话最新快照 quantity>0）：不在池内时单列，避免漏看真实持仓缺口。
    from sqlalchemy import func

    from core.models import LiveAccountPositionSnapshot, LiveAccountSnapshot

    latest_ids = [
        sid for (_, sid) in
        db.query(LiveAccountSnapshot.live_session_id,
                 func.max(LiveAccountSnapshot.id))
        .group_by(LiveAccountSnapshot.live_session_id).all()
    ]
    holdings: List[str] = []
    if latest_ids:
        rows = (db.query(LiveAccountPositionSnapshot.stock_code)
                .filter(LiveAccountPositionSnapshot.snapshot_id.in_(latest_ids),
                        LiveAccountPositionSnapshot.quantity > 0)
                .distinct().all())
        holdings = sorted(str(row[0]) for row in rows)
    in_pools = {code for bucket in by_pool.values() for code in bucket}
    holdings_only = [code for code in holdings if code not in in_pools]
    scope_codes = sorted(in_pools | set(holdings))

    totals = {"total": 0, "covered": 0, "no_events": 0, "failed": 0, "missing": 0}
    for item in pools:
        for key in totals:
            totals[key] += int(item[key])
    holdings_counts = _bucket_counts(holdings_only, status_by_code,
                                     codes_with_events)
    for key in totals:
        totals[key] += int(holdings_counts[key])

    scheduler = sync_settings()
    try:
        from core.tq import gate as tq_gate
        policy = tq_gate.evaluate_policy()
        next_open = policy.get("next_p2_open_at")
        scheduler_view = {
            "enabled": bool(scheduler["enabled"]),
            "daily_at": scheduler["daily_at"],
            "on_startup": bool(scheduler["on_startup"]),
            "startup_delay_minutes": int(scheduler["startup_delay_minutes"]),
            "startup_throttle_ms": int(scheduler["startup_throttle_ms"]),
            "p2_allowed": bool(policy.get("p2_allowed")),
            "next_p2_open_at": (next_open.isoformat()
                                if hasattr(next_open, "isoformat") else None),
        }
    except Exception:  # noqa: BLE001 — 闸状态读不到不影响只读统计
        logger.debug("TQ 闸状态读取失败（覆盖统计降级）", exc_info=True)
        scheduler_view = {
            "enabled": bool(scheduler["enabled"]),
            "daily_at": scheduler["daily_at"],
            "on_startup": bool(scheduler["on_startup"]),
            "startup_delay_minutes": int(scheduler["startup_delay_minutes"]),
            "startup_throttle_ms": int(scheduler["startup_throttle_ms"]),
            "p2_allowed": None,
            "next_p2_open_at": None,
        }

    return {
        "pools": pools,
        "holdings": dict(holdings_counts, codes=holdings_only),
        "totals": totals,
        "boundary": coverage_boundary(db, scope_codes),
        "last_sync": read_sync_state(),
        "startup_check": read_startup_check(),
        "history": read_sync_history(limit=10),
        "scheduler": scheduler_view,
        "generated_at": now_shanghai().isoformat(timespec="seconds"),
    }


class CorporateActionSyncScheduler:
    """进程内每交易日定时补公司行为（daemon 线程，60s 轮询）。

    2026-12-02 起职责拆分：

    * **启动**：只做只读核对（``startup_readonly_check``，由 lifespan 调用），
      不写业务表；但**不会吞掉当日定时任务**——启动晚于 ``daily_at`` 且当日
      尚未成功时，定时线程下一轮仍补跑（只补缺失/过期票）。
    * **定时**：交易日 ``daily_at``（默认 16:30，收盘后上游数据已落地）只补
      ``missing_coverage_codes``，完成（或确认无缺失）后异步派发一轮自动漏记
      检测（覆盖无回测、无实盘会话的交易日）；非交易日不跑；任何失败（单票
      失败或范围解析/DB 等异常）都按 ``retry_cooldown_minutes`` 冷却重试并留痕。
    * **启动补数**（默认关闭）：``on_startup=true`` 时延迟
      ``startup_delay_minutes`` 后只补缺口，逐票按 ``startup_throttle_ms``
      限速；交易时段（09:15–15:05）禁止写库。

    三种触发共用 ``try_acquire_sync``（进程内锁 + 跨进程锁文件），并发触发时
    只有一个实例真正跑，其余让路。
    """

    def __init__(self, *, cfg_provider: Optional[Callable[[], dict]] = None,
                 session_factory=None,
                 now_fn: Optional[Callable[[], datetime]] = None,
                 interval_seconds: float = 60.0):
        self._cfg = cfg_provider or _load_sync_section
        if session_factory is None:
            from core.db import SessionLocal
            session_factory = SessionLocal
        self._session_factory = session_factory
        if now_fn is None:
            from core.engine.live.timing import now_shanghai
            now_fn = now_shanghai
        self._now = now_fn
        self._interval = max(float(interval_seconds), 5.0)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._startup_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._last_attempt_at: Optional[datetime] = None
        self._last_attempt_ok = False
        self._next_attempt_at: Optional[datetime] = None

    # ------------------------------------------------------------ 生命周期
    def note_process_start(self) -> None:
        """记录进程启动时点（只留日志，**不吞**当日定时任务）。

        2026-12-02 口径修订：启动只读核对不写库，但启动晚于 ``daily_at`` 时，
        只要当日还没有成功记录，定时线程下一轮仍要补跑当日缺口——否则「16:30
        后重启一次」就会把当天该做的定时任务整体吞掉，数据要等次日才补。
        同日判重仍由 ``last_success_date`` 保证（成功过就不重复执行）。
        """
        settings = sync_settings(self._cfg())
        started = self._now()
        if (started.hour, started.minute) < settings["daily_at_hm"]:
            logger.info("公司行为定时补数：进程在 %s 前启动，将在交易日到点执行",
                        settings["daily_at"])
            return
        if read_sync_state().get("last_success_date") == started.date().isoformat():
            logger.info("公司行为定时补数：当日（%s）已成功同步，启动后不重复执行",
                        started.date().isoformat())
            return
        logger.info("公司行为定时补数：启动时已过当日 %s 且当日尚未成功，"
                    "定时线程下一轮只补缺失/过期票（不会因重启吞掉当日任务）",
                    settings["daily_at"])

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self.note_process_start()
            self._thread = threading.Thread(
                target=self._loop, name="corporate-action-sync-scheduler",
                daemon=True)
            self._thread.start()
            settings = sync_settings(self._cfg())
            if settings["on_startup"]:
                self._startup_thread = threading.Thread(
                    target=self._startup_backfill_loop,
                    name="corporate-action-startup-backfill", daemon=True)
                self._startup_thread.start()
                logger.info(
                    "公司行为启动补数已排队：启动后 %d 分钟执行（只补缺口，"
                    "逐票限速 %d ms，交易时段 09:15–15:05 不写库）",
                    settings["startup_delay_minutes"],
                    settings["startup_throttle_ms"])
            else:
                logger.info(
                    "公司行为启动补数关闭（corporate_action_sync.on_startup=false）："
                    "启动只做只读核对，不写库")

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        for thread in (self._thread, self._startup_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=timeout)
        self._thread = None
        self._startup_thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.maybe_run()
            except Exception:  # noqa: BLE001 — 调度失败不得拖垮进程
                logger.exception("公司行为自动同步调度异常（下轮重试）")
            if self._stop.wait(self._interval):
                break

    def _startup_backfill_loop(self) -> None:
        settings = sync_settings(self._cfg())
        delay_s = max(int(settings["startup_delay_minutes"]), 0) * 60
        if delay_s and self._stop.wait(delay_s):
            return
        try:
            self.run_startup_backfill()
        except Exception:  # noqa: BLE001 — 启动补数失败不得拖垮进程
            logger.exception("公司行为启动补数异常（不影响主服务）")

    def _scope_changed(self, stored_digest: Optional[str]) -> bool:
        """同日成功后的范围变更检查：新增池/成分→digest 变化→允许再跑一轮。

        只查本地池成员（零 TQ），失败按「未变更」处理，避免异常时反复取数。
        旧状态没有 digest 时返回 True，让升级后的首轮补上历史遗漏。
        """
        if not stored_digest:
            return True
        try:
            with self._session_factory() as db:
                scope = resolve_backfill_codes(db, pool_ids=all_pool_ids(db))
            return _scope_digest(scope.get("codes") or ()) != stored_digest
        except Exception:  # noqa: BLE001 — 判重失败不得阻断定时链路
            logger.warning("公司行为范围变更检查失败（按未变更处理）",
                           exc_info=True)
            return False

    # ------------------------------------------------------------ 定时补数
    def maybe_run(self) -> Optional[dict]:
        """单次检查（测试直接调用）：未启用/未到点/非交易日/已完成 → None。

        同日判重不能只看 ``last_success_date``：当天手工/启动补数成功后又导入
        新池成员时，必须允许再补一轮，否则新增成分要等下一交易日才有覆盖。
        """
        settings = sync_settings(self._cfg())
        if not settings["enabled"]:
            return None
        now = self._now()
        if (now.hour, now.minute) < settings["daily_at_hm"]:
            return None
        from core.tq.gate import is_trading_day

        if not is_trading_day(now.date()):
            return None
        today = now.date().isoformat()
        state = read_sync_state()
        # 当日早些时候成功过、随后手工同步出现单票失败（状态文件 status=failed）
        # 时不能短路，须让调度器在同日冷却后只补失败票；record_sync_state 的
        # last_success_date 语义不变（仅无 failed 时推进）。
        same_day_success = (state.get("last_success_date") == today
                            and state.get("status") != "failed")
        same_day_attempt_ok = (self._last_attempt_ok
                               and self._last_attempt_at is not None
                               and self._last_attempt_at.date() == now.date())
        if (same_day_success or same_day_attempt_ok) and state.get("status") != "failed":
            if not self._scope_changed(state.get("scope_digest")):
                return None
        if self._next_attempt_at is not None and now < self._next_attempt_at:
            return None
        if in_trading_blackout(now):
            self._next_attempt_at = now + timedelta(minutes=GATE_RETRY_MINUTES)
            logger.info("公司行为定时补数：当前处于交易时段（09:15–15:05），"
                        "禁止写库，%d 分钟后重试", GATE_RETRY_MINUTES)
            return {"status": "deferred", "reason": "trading_blackout"}

        from core.tq import gate as tq_gate

        if not tq_gate.evaluate_policy().get("p2_allowed"):
            self._next_attempt_at = now + timedelta(minutes=GATE_RETRY_MINUTES)
            logger.info("公司行为自动同步等待 P2 放行（%s），%d 分钟后重试",
                        now.strftime("%Y-%m-%d %H:%M"), GATE_RETRY_MINUTES)
            return {"status": "deferred", "reason": "p2_blocked"}

        if not try_acquire_sync("scheduled"):
            self._next_attempt_at = now + timedelta(minutes=GATE_RETRY_MINUTES)
            logger.info("公司行为同步正在进行中，本轮让路，%d 分钟后重试",
                        GATE_RETRY_MINUTES)
            return {"status": "deferred", "reason": "busy"}

        from core.tq.gate import P2, TdxTaskBlocked, tdx_priority

        started_mono = time.monotonic()
        outcome: Optional[dict] = None
        audit_codes = None
        try:
            with self._session_factory() as db:
                scope = resolve_backfill_codes(db, pool_ids=all_pool_ids(db))
                missing = missing_coverage_codes(db, scope["codes"])
                scope_view = _scope_view(scope, len(missing))
                if not missing:
                    record_sync_state(
                        "scheduled", "skipped", scope=scope_view,
                        message="无缺失代码", now=now,
                        duration_seconds=time.monotonic() - started_mono)
                    self._last_attempt_at = now
                    self._last_attempt_ok = True
                    audit_codes = scope.get("codes") or ()
                    outcome = {"status": "skipped", "missing": 0}
                    return outcome
                logger.info("开始公司行为自动同步：缺失 %d 只（%s）",
                            len(missing), now.strftime("%Y-%m-%d %H:%M"))
                try:
                    with tdx_priority(P2):
                        result = sync_corporate_actions(db, missing)
                except TdxTaskBlocked:
                    self._next_attempt_at = now + timedelta(
                        minutes=GATE_RETRY_MINUTES)
                    logger.info("公司行为自动同步被 TQ 闸拒绝（交易时段），"
                                "%d 分钟后重试", GATE_RETRY_MINUTES)
                    return {"status": "deferred", "reason": "gate_blocked"}
                status = "failed" if result["failed"] else "success"
                record_sync_state(
                    "scheduled", status, result=result, scope=scope_view,
                    now=now, duration_seconds=time.monotonic() - started_mono,
                    reason=("failed_codes=%d" % len(result["failed"])
                            if result["failed"] else None))
                self._last_attempt_at = now
                self._last_attempt_ok = status == "success"
                if status == "failed":
                    self._next_attempt_at = now + timedelta(
                        minutes=settings["retry_cooldown_minutes"])
                else:
                    audit_codes = scope.get("codes") or ()
                logger.info("公司行为自动同步完成：requested=%d added=%d "
                            "updated=%d failed=%d", result["requested"],
                            result["added"], result["updated"],
                            len(result["failed"]))
                outcome = dict(result, status=status)
                return outcome
        except Exception as exc:  # noqa: BLE001 — 基础设施类失败也必须走冷却
            # 旧实现只有 sync_corporate_actions 内部的单票失败才写状态/冷却；
            # 范围解析、DB 读写等异常会直接冒到 _loop，下一轮 60s 后又重撞（等于
            # 没有冷却）。这里统一按 retry_cooldown_minutes 退避并留失败状态。
            self._next_attempt_at = now + timedelta(
                minutes=settings["retry_cooldown_minutes"])
            self._last_attempt_at = now
            self._last_attempt_ok = False
            logger.exception("公司行为定时补数异常，%d 分钟后重试：%s",
                             settings["retry_cooldown_minutes"], exc)
            try:
                record_sync_state(
                    "scheduled", "failed", message=str(exc), now=now,
                    duration_seconds=time.monotonic() - started_mono,
                    reason="exception")
            except Exception:  # noqa: BLE001 — 留痕失败不得再抛
                logger.warning("公司行为定时补数失败留痕异常（忽略）",
                               exc_info=True)
            return {"status": "failed", "reason": str(exc)}
        finally:
            release_sync()
            # 定时补数成功/无缺失后顺带跑一轮漏记检测；无回测且无实盘会话的
            # 交易日也能覆盖。必须在 release_sync() 与 P2 上下文退出后派发。
            if (outcome is not None
                    and outcome.get("status") in ("success", "skipped")
                    and audit_codes):
                self._dispatch_auto_audit(outcome["status"], audit_codes)

    @staticmethod
    def _dispatch_auto_audit(status: str, codes) -> None:
        """异步派发自动漏记检测（内部有 _AUDIT_LOCK 防重，失败只告警）。"""
        try:
            from core.services.data_observability import trigger_auto_audit
            trigger_auto_audit(codes, reason="scheduled_sync:%s" % status)
        except Exception:  # noqa: BLE001 — 审计派发绝不影响定时补数链路
            logger.warning("公司行为定时审计派发失败（忽略）", exc_info=True)

    # ------------------------------------------------------------ 启动补数
    def run_startup_backfill(self) -> Optional[dict]:
        """开关开启时的启动补数：只补缺口、限速、交易时段不写库。

        与定时/手工共用同一把锁；抢不到锁直接让路（不排队）。
        """
        settings = sync_settings(self._cfg())
        if not settings["enabled"] or not settings["on_startup"]:
            return None
        now = self._now()
        if in_trading_blackout(now):
            logger.info("公司行为启动补数：当前处于交易时段（09:15–15:05），"
                        "本轮不写库，由交易日 %s 定时补数接管",
                        settings["daily_at"])
            return {"status": "skipped", "reason": "trading_blackout"}
        if not try_acquire_sync("startup"):
            logger.info("公司行为启动补数：已有同步在跑，本轮让路")
            return {"status": "skipped", "reason": "busy"}

        from core.tq.gate import P2, TdxTaskBlocked, tdx_priority

        started_mono = time.monotonic()
        try:
            with self._session_factory() as db:
                scope = resolve_backfill_codes(db, pool_ids=all_pool_ids(db))
                missing = missing_coverage_codes(db, scope["codes"])
                scope_view = _scope_view(scope, len(missing))
                if not missing:
                    record_sync_state(
                        "startup", "skipped", scope=scope_view,
                        message="无缺失代码", now=now,
                        duration_seconds=time.monotonic() - started_mono)
                    logger.info("公司行为启动补数：无缺失代码，不写库")
                    return {"status": "skipped", "missing": 0}
                logger.info("开始公司行为启动补数：缺失 %d 只（限速 %d ms/票）",
                            len(missing), settings["startup_throttle_ms"])
                try:
                    with tdx_priority(P2):
                        result = sync_corporate_actions(
                            db, missing,
                            throttle_ms=settings["startup_throttle_ms"])
                except TdxTaskBlocked:
                    logger.info("公司行为启动补数被 TQ 闸拒绝（交易时段），"
                                "本轮放弃；等交易日 %s 定时补数",
                                settings["daily_at"])
                    return {"status": "deferred", "reason": "gate_blocked"}
                status = "failed" if result["failed"] else "success"
                duration = time.monotonic() - started_mono
                record_sync_state(
                    "startup", status, result=result, scope=scope_view,
                    now=now, duration_seconds=duration,
                    reason=("failed_codes=%d" % len(result["failed"])
                            if result["failed"] else None))
                logger.info(
                    "公司行为启动补数完成：requested=%d added=%d updated=%d "
                    "failed=%d 耗时 %.1fs", result["requested"],
                    result["added"], result["updated"],
                    len(result["failed"]), duration)
                return dict(result, status=status)
        finally:
            release_sync()


def _scope_digest(codes: Iterable[str]) -> str:
    """范围摘要：代码集合（已排序去重）→ sha1，用于同日范围变更判重。"""
    return hashlib.sha1(
        "\n".join(sorted({str(c) for c in codes or () if c})).encode("utf-8")
    ).hexdigest()


def _scope_view(scope: dict, missing: int) -> dict:
    return {
        "pool_ids": scope["pool_ids"],
        "pool_counts": {str(k): len(v) for k, v in scope["by_pool"].items()},
        "holdings": len(scope["holdings"]),
        "missing": int(missing),
        "digest": _scope_digest(scope.get("codes") or ()),
    }



def _load_config() -> dict:
    from core.config import load_config
    return load_config()


def _load_sync_section() -> dict:
    """调度默认配置来源：只取 ``corporate_action_sync`` 段（缺省回退默认值）。"""
    try:
        cfg = _load_config()
    except Exception:  # noqa: BLE001 — 配置读不到按默认值跑
        return {}
    section = cfg.get("corporate_action_sync") if isinstance(cfg, dict) else None
    return section if isinstance(section, dict) else {}

