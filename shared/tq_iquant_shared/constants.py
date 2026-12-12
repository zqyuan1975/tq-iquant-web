from enum import Enum


class SignalType(str, Enum):
    OPEN = "OPEN"
    ADD = "ADD"
    REDUCE = "REDUCE"
    CLOSE = "CLOSE"
    STOP_LOSS = "STOP_LOSS"
    TAKE_PROFIT = "TAKE_PROFIT"
    TRAILING_STOP = "TRAILING_STOP"


class TradeType(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    # 送转/转增所得股票：零成本批次（只在回测成交明细里登记股数，不产生现金流）。
    # 用于把「触发成本=摊薄后均价」与「盈亏=调整后股数」两套口径并成一套。
    SPLIT = "SPLIT"


class OrderStatus(str, Enum):
    PENDING = "pending"
    FILLED = "filled"
    PARTIAL = "partial"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"


class StrategyRole(str, Enum):
    INDEPENDENT = "independent"
    MASTER = "master"
    SLAVE = "slave"


class LiveMode(str, Enum):
    SIMULATION = "simulation"
    LIVE = "live"


class SessionStatus(str, Enum):
    RUNNING = "running"
    STOPPED = "stopped"


class BacktestStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
