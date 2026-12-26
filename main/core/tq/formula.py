import logging
import time
from typing import Dict, List, Optional
from .formula_cache import FormulaCache
from .utils import get_tdx_lock, get_tq

logger = logging.getLogger(__name__)

# TQ formula_process_mul 在单次请求股票过多时返回 ErrorId=19（数据过多无法
# 完全加载），且每次返回的股票子集可能不同，导致回测不可复现。按 50 只分批
# 执行；若单批仍返回 19 则继续二分，直到成功或单只股票仍失败。
_FORMULA_STOCK_CHUNK = 50
# 二分深度护栏：50 → 25 → 12 → 6 → 3 → 1 需 6 层，8 层不影响任何合法批次，
# 只防 SDK 异常返回导致无限递归。
_MAX_SPLIT_DEPTH = 8
_FORMULA_META_KEYS = ("ErrorId", "Error", "Date", "Time")


def _chunks(items: List[str], size: int):
    return [items[i:i + size] for i in range(0, len(items), size)]


class TQFormula:
    def __init__(self, cache=None):
        # cache=None → 按配置构造；cache=False/None 显式禁用（测试或排障）。
        if cache is None:
            self._cache = self._default_cache()
        else:
            self._cache = cache or None

    @staticmethod
    def _default_cache() -> Optional[FormulaCache]:
        try:
            return FormulaCache.from_config()
        except Exception:  # noqa: BLE001 — 缓存构造失败不影响公式计算
            logger.warning("formula cache: 初始化失败，按未启用处理", exc_info=True)
            return None

    def compute(
        self, formula_name: str, formula_arg: str,
        stocks: List[str], period: str = "1d",
        count: int = 10, dividend_type: int = 0,
        start_time: str = "", end_time: str = "",
        return_count: int = -1, return_date: bool = True,
    ) -> Optional[dict]:
        t0 = time.perf_counter()
        stocks = list(stocks)
        cache_args = (formula_name, formula_arg, stocks, period, count,
                      dividend_type, start_time, end_time,
                      return_count, return_date)
        # 仅显式时间区间启用磁盘缓存：实盘/API 试算不传时间，绝不读旧行情。
        cache_state = "off"
        if self._cache is not None and start_time and end_time:
            try:
                cached = self._cache.load(*cache_args)
            except Exception:  # noqa: BLE001 — 缓存故障不影响公式计算
                logger.warning("formula cache: load 异常，按未命中处理", exc_info=True)
                cached = None
            if cached is not None:
                logger.info(
                    "TQFormula.compute formula=%s period=%s stocks=%d "
                    "calls=0 empty_retry=0 err19_retry=0 max_depth=0 "
                    "cache=hit elapsed=%.3fs",
                    formula_name, period, len(stocks), time.perf_counter() - t0)
                return cached
            cache_state = "miss"
        stats = {"calls": 0, "empty_retry": 0, "err19_retry": 0, "max_depth": 0}
        raw = self._run_chunked(
            *cache_args, stats=stats,
        )
        if cache_state == "miss":
            try:
                stored = self._cache.store(raw, *cache_args)
            except Exception:  # noqa: BLE001 — 缓存故障不影响公式计算
                logger.warning("formula cache: store 异常，忽略", exc_info=True)
                stored = False
            cache_state = "store" if stored else "miss(write-failed)"
        logger.info(
            "TQFormula.compute formula=%s period=%s stocks=%d batches=%d "
            "calls=%d empty_retry=%d err19_retry=%d max_depth=%d "
            "cache=%s elapsed=%.3fs",
            formula_name, period, len(stocks),
            len(_chunks(stocks, _FORMULA_STOCK_CHUNK)),
            stats["calls"], stats["empty_retry"], stats["err19_retry"],
            stats["max_depth"], cache_state, time.perf_counter() - t0,
        )
        return raw

    def _run_chunked(
        self, formula_name, formula_arg, stocks, period,
        count, dividend_type, start_time, end_time,
        return_count, return_date, stats=None,
    ) -> dict:
        if not stocks:
            return {"ErrorId": "0"}
        stats = stats if stats is not None else {
            "calls": 0, "empty_retry": 0, "err19_retry": 0, "max_depth": 0}
        merged: dict = {}
        errors: List[str] = []
        for chunk in _chunks(stocks, _FORMULA_STOCK_CHUNK):
            # 分片加锁：每 50 只一批独立获取 TQ 通道，批间让出。回测（P2）常以
            # 数百只并集调 compute，若整段持锁会把通道一次性占住数十秒，实盘
            # （P0）等待时也无法插队；按批取锁后单次占用被压到「一批」。
            with get_tdx_lock():
                data, err = self._run_split(
                    formula_name, formula_arg, chunk, period,
                    count, dividend_type, start_time, end_time,
                    return_count, return_date, stats,
                )
            merged.update(data)
            if err:
                errors.append(err)
        if errors:
            return {
                "ErrorId": "19",
                "Error": "；".join(errors),
                **merged,
            }
        return {"ErrorId": "0", **merged}

    def _run_split(
        self, formula_name, formula_arg, chunk, period,
        count, dividend_type, start_time, end_time,
        return_count, return_date, stats=None, depth=0,
    ):
        stats = stats if stats is not None else {
            "calls": 0, "empty_retry": 0, "err19_retry": 0, "max_depth": 0}
        stats["calls"] += 1
        stats["max_depth"] = max(stats["max_depth"], depth)
        raw = self._run_formula(
            formula_name, formula_arg, chunk, period,
            count, dividend_type, start_time, end_time,
            return_count, return_date,
        )
        # TQ SDK「批量执行异常」会整批返回空 dict/{ErrorId:...} 无股票数据：
        # 实测 50 只一批偶发空返回，同批拆 25+25 全部正常。与 ErrorId=19
        # 一样二分重试，避免个别坏批吞掉整池信号（回测全现金零成交）。
        has_stock_data = isinstance(raw, dict) and any(
            k not in _FORMULA_META_KEYS for k in raw)
        err = raw.get("ErrorId") if isinstance(raw, dict) else None
        err19 = str(err) == "19"
        if not has_stock_data or err19:
            if err19:
                stats["err19_retry"] += 1
            else:
                stats["empty_retry"] += 1
            if len(chunk) > 1 and depth < _MAX_SPLIT_DEPTH:
                mid = len(chunk) // 2
                left, left_err = self._run_split(
                    formula_name, formula_arg, chunk[:mid], period,
                    count, dividend_type, start_time, end_time,
                    return_count, return_date, stats, depth + 1,
                )
                right, right_err = self._run_split(
                    formula_name, formula_arg, chunk[mid:], period,
                    count, dividend_type, start_time, end_time,
                    return_count, return_date, stats, depth + 1,
                )
                errs = [e for e in (left_err, right_err) if e]
                return {**left, **right}, "；".join(errs) or None
            if err19:
                return {}, f"公式数据过多无法完全加载：{chunk[0]}"
            if err is not None and str(err) != "0":
                return {}, f"ErrorId={err} Error={raw.get('Error')}"
            return {}, f"股票 {chunk[0]} 公式执行无返回"
        if err is not None and str(err) != "0":
            return {}, f"ErrorId={err} Error={raw.get('Error')}"
        return {
            code: value for code, value in raw.items()
            if code not in _FORMULA_META_KEYS
        }, None

    def compute_by_src(
        self, formula_src: str, stocks: List[str], period: str = "1d",
        count: int = -1, dividend_type: int = 0,
        formula_type: int = 0, return_count: int = -1, return_date: bool = True,
    ) -> dict:
        """临时公式源码试算（tqcenter 1.3.1 formula_by_src，不保存公式）。

        formula_type：0=指标 / 1=选股；dividend_type：0=不复权 / 1=前复权 / 2=后复权。
        SDK 内部自动分批合并，无需平台再分批。输出与 compute 同构：
        成功 {"ErrorId": "0", code: value}（经 _FORMULA_META_KEYS 清洗），
        失败 {"ErrorId": 非0, "Error": ...}；空股票池短路不触 SDK。
        """
        if not stocks:
            return {"ErrorId": "0"}
        with get_tdx_lock():
            tq = get_tq()
            raw = tq.formula_by_src(
                formula_src=formula_src,
                stock_list=list(stocks),
                stock_period=period,
                start_time="",
                end_time="",
                count=count,
                return_count=return_count,
                return_date=return_date,
                xsflag=-1,
                dividend_type=dividend_type,
                formula_type=formula_type,
            )
        if not isinstance(raw, dict) or not raw:
            return {"ErrorId": "1", "Error": "公式试算无返回"}
        err = raw.get("ErrorId")
        if err is not None and str(err) != "0":
            return {"ErrorId": str(err), "Error": raw.get("Error")}
        return {
            "ErrorId": "0",
            **{code: value for code, value in raw.items()
               if code not in _FORMULA_META_KEYS},
        }

    def compute_xg(
        self, formula_name: str, formula_arg: str,
        stocks: Optional[List[str]] = None,
        period: str = "1d",
        start_time: str = "",
        end_time: str = "",
    ) -> Optional[dict]:
        with get_tdx_lock():
            return self._run_xg(formula_name, formula_arg, stocks, period, start_time, end_time)

    def compute_injected(
        self, formula_name: str, ohlcv_df: dict,
        stocks: List[str], period: str = "1m",
        dividend_type: int = 0, formula_arg: str = "",
    ) -> Optional[dict]:
        """内存注入算公式（实盘逐 bar 链路，0010）。

        ohlcv_df: {Amount/Volume/Close/Open/High/Low: pandas.DataFrame}（列=股票代码，
            行=DatetimeIndex），由 _bars_to_formula_df 从桥 bar 构造。
        链路：formula_format_data → 逐股票 formula_set_data(dividend_type=0 内存注入)
            → formula_process_mul_zb(count=-1，不传时间范围，让公式用注入的全部数据)。
        逐只注入后一次 formula_process_mul_zb(count=-1，不传时间范围，让公式用
        注入的全部数据)。个别股票 format/set_data 失败 → 跳过该只并告警继续，
        全部失败才返回 None（与 compute_injected_batch 同口径；原实现任一只失败
        即返回 None，会让一只坏股票吞掉整池当周期信号且无日志）。
        get_tdx_lock() 串行化，与回测互不并发（同进程共用 get_tq() 单例）。
        返回 formula_process_mul_zb 的 raw（同 compute）。
        """
        with get_tdx_lock():
            t0 = time.perf_counter()
            tq = get_tq()
            formatted = tq.formula_format_data(ohlcv_df)
            t_fmt = time.perf_counter() - t0
            if not formatted:
                return None
            # 分段计时：set_data（内存注入）随会话累积可能变慢，process count=-1 每次
            # 全量重算注入数据——两者是午后节拍变慢的嫌疑点，DEBUG 日志供下钻定位。
            t_set = 0.0
            n_bars = 0
            ok_codes = []
            for code in stocks:
                stock_data = formatted.get(code)
                if stock_data is None or len(stock_data) == 0:
                    # 单只失败不吞掉整池：跳过该只并告警（与 compute_injected_batch
                    # 的 continue 口径一致），否则一只坏股票会让全池当周期无信号。
                    logger.warning(
                        "compute_injected 跳过 %s：format 数据缺失(formula=%s period=%s)",
                        code, formula_name, period)
                    continue
                ts = time.perf_counter()
                sd = tq.formula_set_data(
                    stock_code=code, stock_period=period,
                    stock_data=stock_data, count=len(stock_data),
                    dividend_type=0,
                )
                t_set += time.perf_counter() - ts
                n_bars = len(stock_data)
                if not sd or str(sd.get("ErrorId", "1")) != "0":
                    logger.warning(
                        "compute_injected 跳过 %s：set_data 失败 %s(formula=%s period=%s)",
                        code, sd, formula_name, period)
                    continue
                ok_codes.append(code)
            if not ok_codes:
                logger.warning(
                    "compute_injected 全部股票注入失败(formula=%s period=%s n=%d)",
                    formula_name, period, len(stocks))
                return None
            tp = time.perf_counter()
            raw = tq.formula_process_mul_zb(
                formula_name=formula_name,
                formula_arg=formula_arg,
                return_count=-1,
                return_date=True,
                xsflag=-1,
                stock_list=ok_codes,
                stock_period=period,
                start_time="",
                end_time="",
                count=-1,
                dividend_type=dividend_type,
            )
            t_proc = time.perf_counter() - tp
            logger.debug(
                "compute_injected formula=%s period=%s n=%d bars=%d "
                "fmt=%.3fs set=%.3fs proc=%.3fs total=%.3fs",
                formula_name, period, len(ok_codes), n_bars,
                t_fmt, t_set, t_proc, time.perf_counter() - t0,
            )
            return raw

    def compute_injected_batch(
        self, formula_name: str, ohlcv_by_code: Dict[str, dict],
        period: str = "1m", dividend_type: int = 0, formula_arg: str = "",
    ) -> Optional[dict]:
        """批量内存注入算公式（实盘逐 bar 链路，1m 全池 N 只/分钟的性能路径）。

        ohlcv_by_code: {code: 单列 ohlcv_df}，每个 ohlcv_df 是
            {Amount/Volume/Close/Open/High/Low: 单列 DataFrame（列=该 code）}，
            由 _bars_to_formula_df 逐只构造。
        链路：**逐只** formula_format_data → **逐只** formula_set_data(dividend_type=0
            内存注入，各喂自己的 bars，长度/时间戳独立，**不做跨股票时间轴对齐、
            无矩形 NaN 风险**）→ **一次** formula_process_mul_zb(stock_list=全部成功
            code, count=-1)。
        相比逐只 compute_injected（N 次 set + N 次 process = 2N 次 DLL 往返），本方法
            N 次 set + 1 次 process = N+1 次往返——process 是 tqcenter 主要固定开销，
            合并后 1m 全池 111 只从 ~222 次往返/分钟降到 ~112 次，把每轮 ~83s 压回
            60s 节拍内。喂入每只的数据与逐只路径完全一致（同窗口、同 format），
            process 对 stock_list 批量求值与逐只 process 结果等价。
        某只 format/set 失败 → 剔除出 stock_list（该只本轮无信号，与逐只返回 None
            等价），不阻断其余；空输入 / 全部失败 → None。
        """
        codes = [c for c, df in ohlcv_by_code.items() if df]
        if not codes:
            return None
        with get_tdx_lock():
            t0 = time.perf_counter()
            tq = get_tq()
            t_fmt = 0.0
            t_set = 0.0
            n_bars_max = 0
            stock_list: List[str] = []
            for code in codes:
                tf = time.perf_counter()
                formatted = tq.formula_format_data(ohlcv_by_code[code])
                t_fmt += time.perf_counter() - tf
                stock_data = formatted.get(code) if formatted else None
                if stock_data is None or len(stock_data) == 0:
                    continue
                ts = time.perf_counter()
                sd = tq.formula_set_data(
                    stock_code=code, stock_period=period,
                    stock_data=stock_data, count=len(stock_data),
                    dividend_type=0,
                )
                t_set += time.perf_counter() - ts
                if not sd or str(sd.get("ErrorId", "1")) != "0":
                    continue
                stock_list.append(code)
                n_bars_max = max(n_bars_max, len(stock_data))
            if not stock_list:
                return None
            tp = time.perf_counter()
            raw = tq.formula_process_mul_zb(
                formula_name=formula_name,
                formula_arg=formula_arg,
                return_count=-1,
                return_date=True,
                xsflag=-1,
                stock_list=stock_list,
                stock_period=period,
                start_time="",
                end_time="",
                count=-1,
                dividend_type=dividend_type,
            )
            t_proc = time.perf_counter() - tp
            logger.debug(
                "compute_injected_batch formula=%s period=%s ok=%d/%d bars~%d "
                "fmt=%.3fs set=%.3fs proc=%.3fs total=%.3fs",
                formula_name, period, len(stock_list), len(codes), n_bars_max,
                t_fmt, t_set, t_proc, time.perf_counter() - t0,
            )
            return raw

    def get_formula_list(self, formula_type: int = 0) -> List[dict]:
        tq = get_tq()
        with get_tdx_lock():
            return tq.formula_get_all(formula_type=formula_type) or []

    def get_formula_info(self, formula_type: int = 0, formula_code: str = "") -> dict:
        """单公式元数据（参数表 Para + 输出线名 Line，信号预填用）。"""
        tq = get_tq()
        with get_tdx_lock():
            return tq.formula_get_info(
                formula_type=formula_type, formula_code=formula_code) or {}

    def _run_formula(self, formula_name, formula_arg, stocks, period, count, dividend_type,
                     start_time="", end_time="", return_count=-1, return_date=True):
        tq = get_tq()
        return tq.formula_process_mul_zb(
            formula_name=formula_name,
            formula_arg=formula_arg,
            return_count=return_count,
            return_date=return_date,
            xsflag=-1,
            stock_list=stocks,
            stock_period=period,
            start_time=start_time,
            end_time=end_time,
            count=count,
            dividend_type=dividend_type,
        )

    def _run_xg(self, formula_name, formula_arg, stocks, period, start_time, end_time):
        tq = get_tq()
        return tq.formula_process_mul_xg(
            formula_name=formula_name,
            formula_arg=formula_arg,
            stock_list=stocks or [],
            stock_period=period,
            start_time=start_time,
            end_time=end_time,
        )
