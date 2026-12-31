import copy
import datetime
import logging
import os
import sys
import threading
import time as _time
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlparse

import yaml

logger = logging.getLogger(__name__)

#: A 股交易日/交易时段/「今天」的口径时区。部署机（含 UTC 容器/云主机）本机时区
#: 不是它，naive 时间就会差 8 小时、跨日边界差一天，故启动期强制并打进启动日志。
SHANGHAI_TZ_NAME = "Asia/Shanghai"
#: Asia/Shanghai 现行恒为 UTC+8（无夏令时），用固定偏移即可判定本机是否已是上海时区。
SHANGHAI_OFFSET_MINUTES = 480

#: QMT 桥现网端口（股票账户）：config.yaml 与 packaging/config.template.yaml
#: 的 simulation / live 两条腿均指向 8790；8791 为信用账户腿（不使用）。
IQUANT_BRIDGE_EXPECTED_PORT = 8790

#: 连续竞价价格笼子比例表的**正确挂载点**：引擎侧只读这里的比例
#: （core/engine/live_engine.py + core/engine/tdx_tq_dispatcher.py）。
PRICE_CAGE_RATIOS_KEY = "tq_trade.price_cage_ratios"
#: 误挂到其它段落（最典型是 ``live.price_cage_ratios``）时的键前缀。
_MISPLACED_PRICE_CAGE_PREFIX = "price_cage"


def is_frozen_app() -> bool:
    """是否为打包后的独立程序（exe）。

    Nuitka 与 PyInstaller 不同：standalone 编译后**不会**设置 sys.frozen，
    必须额外用 argv[0] 是否为 .exe 判断；否则所有"包内资源定位"都会错误
    回退到 __file__ 推算路径（实测导致读到空配置、tdx_path 回退错误目录）。

    pytest 下 argv[0] 可能是 pytest.exe，需显式排除，避免测试误判为打包环境。
    """
    if os.environ.get("PYTEST_CURRENT_TEST") is not None or "pytest" in sys.modules:
        return False
    return hasattr(sys, "frozen") or Path(sys.argv[0]).suffix.lower() == ".exe"


def _install_dir() -> Path:
    return Path(sys.argv[0]).resolve().parent


def use_app_root() -> bool:
    """相对路径（data/dev.db、data/ths）是否锚定到 app_root()。

    打包版恒为 True；源码运行时默认锚 main/（历史行为），
    仅当显式设置 TQ_APP_ROOT（冒烟测试/便携）时改锚该目录。
    """
    return is_frozen_app() or bool(os.environ.get("TQ_APP_ROOT"))


def _is_writable_dir(path: Path) -> bool:
    """实际写探测（创建目录 + 写删临时文件），比 os.access 可靠。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


_APP_ROOT: Optional[Path] = None


def app_root() -> Path:
    """应用可写根目录：data/、logs/、config.yaml 都落在这里。

    优先级：
    1. 环境变量 TQ_APP_ROOT（冒烟测试/便携场景显式指定）
    2. 打包版：exe 同级目录（安装目录对当前用户可写时）
    3. 打包版回落：%LOCALAPPDATA%\\创懿基金量化投资平台
       （装到 Program Files 或 D:\\ 根目录且普通用户无写权限时，
       绝不把 SQLite/配置写到只读目录）
    4. 源码运行：仓库根目录（main/ 的上一级）
    """
    global _APP_ROOT
    if _APP_ROOT is not None:
        return _APP_ROOT

    env = os.environ.get("TQ_APP_ROOT")
    if env:
        _APP_ROOT = Path(env).expanduser().resolve()
    elif is_frozen_app():
        base = _install_dir()
        if _is_writable_dir(base / "data"):
            _APP_ROOT = base
        else:
            local = os.environ.get("LOCALAPPDATA") or str(Path.home())
            fallback = Path(local) / "创懿基金量化投资平台"
            _is_writable_dir(fallback / "data")
            _APP_ROOT = fallback
    else:
        _APP_ROOT = Path(__file__).resolve().parent.parent.parent
    return _APP_ROOT


def _default_config_path() -> Path:
    if use_app_root():
        return app_root() / "config.yaml"
    return Path(__file__).resolve().parent.parent.parent / "config.yaml"


def _template_candidates():
    """配置模板候选路径：打包版优先 exe 同级，其次是仓库根/打包目录。"""
    candidates = []
    if is_frozen_app():
        candidates.append(_install_dir() / "config.template.yaml")
    candidates.append(Path(__file__).resolve().parent.parent.parent / "config.template.yaml")
    candidates.append(
        Path(__file__).resolve().parent.parent.parent / "packaging" / "config.template.yaml"
    )
    return candidates


def _first_template() -> Optional[Path]:
    for c in _template_candidates():
        if c.exists():
            return c
    return None


def _fill_missing(target: dict, source: dict, prefix: str = "") -> list:
    """把 source 中存在、target 中缺失的键补进 target（只增不改，递归处理嵌套 dict）。"""
    added = []
    for key, value in source.items():
        path = f"{prefix}{key}"
        if key not in target:
            target[key] = copy.deepcopy(value)
            added.append(path)
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            added.extend(_fill_missing(target[key], value, f"{path}."))
    return added


def migrate_config_file(path: Path) -> list:
    """打包版启动时补齐既有 config.yaml 中模板新增的键。

    背景：封装版模板按「能力/入口全开」渲染，而旧版 config.yaml 缺这些键时，
    ``load_config`` 的 deep-merge 会回落到代码默认值（多为关闭）。这里在启动时
    只把「模板有、用户配置没有」的键补进去，用户已显式写入的值一律不动。
    写前把原文件备份到 ``data/backups/config.yaml.bak-<时间戳>``，便于回退。
    返回补齐的键路径列表；无变更返回空列表。
    """
    template_path = _first_template()
    if template_path is None or not path.exists():
        return []
    with open(template_path, "r", encoding="utf-8") as f:
        template = yaml.safe_load(f) or {}
    with open(path, "r", encoding="utf-8") as f:
        current = yaml.safe_load(f) or {}
    if not isinstance(template, dict) or not isinstance(current, dict):
        return []

    added = _fill_missing(current, template)
    if not added:
        return []

    backup_dir = app_root() / "data" / "backups"
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        backup = backup_dir / f"config.yaml.bak-{stamp}"
        backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        logger.info("配置迁移：原文件已备份到 %s", backup)
    except OSError:
        logger.warning("配置迁移：备份原 config.yaml 失败，仍继续补齐缺失键", exc_info=True)

    save_config(current, str(path))
    logger.info("配置迁移：已补齐 %d 个新增配置键（%s）", len(added), ", ".join(added[:20]))
    return added


def ensure_config() -> Path:
    """首次启动生成 config.yaml（从打包附带的模板复制，模板只读不覆盖用户配置）。

    打包版每次启动还会执行一次「只增不改」的配置迁移：把新版模板中新增的键
    补进既有 config.yaml（用户已写值不动），保证升级后新功能开关可用。
    """
    path = _default_config_path()
    if path.exists():
        if is_frozen_app():
            try:
                migrate_config_file(path)
            except Exception:  # noqa: BLE001 — 迁移失败不得阻断启动，仅记录
                logger.warning("配置迁移失败，按原配置继续启动", exc_info=True)
        return path
    template = _first_template()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _CONFIG_WRITE_LOCK:
        if template is not None:
            path.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            path.write_text(
                yaml.dump(_defaults(), default_flow_style=False, allow_unicode=True),
                encoding="utf-8",
            )
    return path



def get_config_path() -> Path:
    return _default_config_path()


def _defaults() -> dict:
    return {
        "tdx_path": "D:\\zd_zyb",
        # iquant_path 已删除（2026-11-28 审计）：QMT 桥由客户端自身加载、
        # 无需平台配置客户端路径（用户使用说明已注明），原键全仓无消费方。
        "max_concurrent_backtest": 1,
        # 诊断入口开关（默认关）：开启后才会注册 /debug-path 等会回显装机路径
        # 的路由，供源码排障；封装版保持关闭（不暴露 argv0/安装目录/dist 路径）。
        "debug": False,
        # 本机访问防护（2026-12-24，默认开启）：Host 只允许 127.0.0.1/localhost，
        # 写方法（POST/PUT/PATCH/DELETE）带非本机 Origin 直接 403。不加账号/token，
        # 只为挡住 DNS 重绑定与跨站写请求；置 false 时行为与改动前逐字一致。
        "server": {"local_only_guard": True},
        # P2-7：TQ 全局锁（_tdx_lock）获取超时（秒）。通达信卡住/长任务占用时，
        # 拿不到锁的调用方不再无限等待，超时抛 TDXLockTimeout 并跳过本轮 TQ 操作；
        # <=0 表示退回旧行为（无限阻塞）。改动需重启生效（进程内缓存）。
        "tq_lock_timeout_seconds": 30,
        # TQ 通道闸（core/tq/gate.py）：实盘(P0)/实盘辅助(P1)/后台重任务(P2) 分级 +
        # 交易时段策略。通达信单机只能一个实例，回测与实盘必须共用同一通道，故在
        # TQ 调用层统一排队：P0 任何时刻可抢占；P1 交易时段受每分钟配额；P2 交易
        # 时段直接拒绝、盘前/午休/收盘后/非交易日放开。改动需重启 Core。
        "tq_gate": {
            "enabled": True,
            "pre_market_p2": ["08:00", "09:10"],
            "lunch_p2": ["11:30", "13:00"],
            "after_close_p2": ["15:15", "24:00"],
            "trading": [["09:10", "11:30"], ["13:00", "15:10"]],
            "p0_only": ["14:55", "15:10"],
            "p1_max_per_minute": 600,
            "p2_max_per_minute": 600,
            "p2_chunk_size": 60,
            "override_max_minutes": 120,
            # 持闸时长看门狗（秒）：单次持闸超阈值只打一条 WARNING（线程名/线程号/
            # priority），不强制释放。用于定位「TQ DLL 调用卡死、后台任务独占总闸
            # 导致实盘 P0 全部等闸超时」；<=0 关闭。
            "hold_warn_seconds": 60,
            # P2/P3 重取数单次调用的 Python 侧总时限（秒）：DLL 调用不可中断，
            # 超时后放弃等待并释放闸，抛 TdxFetchTimeout；P0 等闸语义不变。
            "p2_fetch_timeout_seconds": 120,
        },
        # 通达信链路自愈（core/tq/utils.py + core/tq/link_watchdog.py，2026-12-14）：
        # 通达信交易日 08:50–09:15 会初始化/重启，盘中网络抖动也会断连；tqcenter
        # 断连时**不抛异常而是返回 None/空**，旧实现因此「看起来永远已连接」，
        # 前端表现为「通达信未登录」，只能重启平台。开启守护后：按 tdx_path 精确
        # 匹配 tdxw.exe + 校验探活返回值，连续 probe_fail_threshold 次失败即
        # close+initialize 重连；重连成功递增 generation，交易通道立即失效旧账户
        # 句柄。premarket_window 内探活间隔加密（早盘是重启高发时段）。
        # 改动需重启 Core（进程内缓存）。
        "tq_link": {
            "enabled": True,
            "watchdog_interval_seconds": 15,
            "premarket_interval_seconds": 5,
            "premarket_window": ["08:45", "09:15"],
            "probe_fail_threshold": 2,
            "reconnect_backoff_seconds": 5,
            "reconnect_backoff_max_seconds": 60,
            "event_max_per_hour": 20,
        },
        "database": {
            "sqlite_path": "data/dev.db",
            # 连接池（2026-11-30 开盘连接池被占满、实盘 tick 超时后外置可调）。
            # 缺键时 core/db.py 同样按下列值兜底，此处补齐只为让三列对照
            # （代码默认 / 源码 config.yaml / 封装模板）有真实第三列。
            "pool_size": 15,
            "max_overflow": 25,
            "pool_pre_ping": True,
            # 借出追踪：/api/system/db-pool 的 oldest 会给出线程名+调用栈
            "track_checkouts": True,
        },
        # 日志轮转：daily_rotate=false 走原 RotatingFileHandler（10MB×5），
        # true 按日切分（midnight）；backup_count 为保留份数。需重启生效。
        "logging": {
            "daily_rotate": False,
            "backup_count": 14,
        },
        # 平台自检（core/selfcheck，只读工具）：log_scan 的关键字命中按时间窗口
        # 判风险——窗口内命中才算风险，窗口外历史命中降为提示（保留计数与最近
        # 一次时间，不删日志）。<=0 或非法值回落 24。
        "selfcheck": {
            "log_scan_window_hours": 24,
        },
        # 升级校验（core/services/upgrade_service.py）：默认关闭；开启后启动校验
        # 数据库迁移版本，require_backup=true 时要求升级前有足够新的备份。
        "upgrade": {
            "enabled": False,
            "require_backup": True,
            "max_backup_age_hours": 24,
        },
        # 业务心跳探针（core/services/business_health.py）：默认关闭；开启后
        # /health 附加 business，supervisor 按业务心跳判活。
        "health": {
            "business_probe_enabled": False,
            "business_stall_seconds": 180,
            "business_grace_seconds": 120,
        },
        # 内嵌数据备份（core/services/backup_service.py，进程内 daemon 调度）。
        # 每日 daily_at（Asia/Shanghai，默认 15:10 收盘后）用 VACUUM INTO 生成
        # 一致性副本并执行一次 wal_checkpoint(TRUNCATE)；自动备份只保留最近 keep 份，
        # 手动备份不参与自动清理；剩余空间低于 min_free_mb 跳过（不写坏库）。
        "backup": {
            "enabled": True,
            "daily_at": "15:10",
            "keep": 10,
            "min_free_mb": 500,
            "dir": "data/backup",
            # 批次21 L2：从备份恢复当前库（破坏性操作）。默认关闭；开启后仍要求
            # 前端显式确认、无 running/stopping 实盘会话、备份校验通过，
            # 并在替换前自动备份当前库（备份失败即中止）。
            "restore_enabled": False,
        },
        # 内置宽库构建（阶段二）：默认关闭，避免升级后自动跑长任务；
        # enabled=true 后交易日 daily_at（默认 15:30）触发，P2 未放行按
        # retry_slots 退避；run_id=wide-YYYYMMDD 跨重启判重。
        "selection_wide_build": {
            "enabled": False,
            "daily_at": "15:30",
            "retry_slots": ["15:45", "16:15", "16:45"],
            "daily_start": "2023-12-01",
            # 估值/市值（PE/PB/Zsz/Ltsz/HqDate）是当日快照，默认每日全量刷新；
            # 关掉会退化成「只补新票」，PE/PB 停在首建日。
            "refresh_profiles_daily": True,
            # 财报按法定披露期限增量刷新（落后于应披露报告期才重拉，失败自动重试）；
            # fin_refresh_weekdays 只在调度触发时生效，0=周一。
            "fin_refresh_enabled": True,
            "fin_refresh_weekdays": [0, 3],
        },
        # 告警外发（core/services/notify_service.py）：默认关闭，未配置时行为与
        # 接入前逐字一致（不建线程、不发请求）。只做「既有事件旁路再发一条」，
        # 不参与任何交易闸门、不改落库。发送在独立 daemon 线程内、超时 ≤5 秒，
        # 失败只写日志（按 600 秒节流），绝不阻塞或回滚交易主链路。
        #   channel          feishu（既有飞书渠道；企微/邮件/提示音为可选附加渠道）
        #   webhook_url      飞书自定义机器人地址（**不要提交进 git**）
        #   secret           机器人开启「签名校验」时填写；无签名机器人留空
        #   min_level        info|warn|error|critical，低于该级别全部丢弃
        #   silence_seconds  同类事件静默期（秒），键=(闸门, 代码, 交易日)
        #   timeout_seconds  HTTP 超时（秒），强制夹在 1~5 秒
        #   wecom.webhook_url  企微群机器人地址（可选，留空＝不发）
        #   email.smtp_host/smtp_port/username/from/to/use_ssl  邮件（可选，
        #                     password 建议用环境变量 TQ_NOTIFY_EMAIL_PASSWORD）
        #   sound.enabled/path 本地提示音（可选，默认关闭；path 留空＝系统提示音）
        "notify": {
            "enabled": False,
            "channel": "feishu",
            "webhook_url": "",
            "secret": "",
            "min_level": "warn",
            "silence_seconds": 300,
            "timeout_seconds": 5,
            "wecom": {"webhook_url": ""},
            "email": {
                "smtp_host": "",
                "smtp_port": 465,
                "username": "",
                "password": "",
                "from": "",
                "to": [],
                "use_ssl": True,
            },
            "sound": {"enabled": False, "path": ""},
        },
        "iquant_bridge": {
            # QMT 桥（股票账户）现网端口 8790：simulation / live 两条腿共用同一
            # 本地桥服务。历史默认 live 指向 8791（信用账户腿），与 config.yaml /
            # packaging/config.template.yaml 不一致，实盘会连到不存在的服务。
            "simulation": {"base_url": "http://127.0.0.1:8790"},
            "live": {"base_url": "http://127.0.0.1:8790"},
            # 桥请求超时（秒，= 读/写/池超时）：桥内全局锁/GIL 排队下 /ping 也要
            # 5~8s，15s 留足余量；超时按在途处理，不判拒单。缺省/非法回退该值
            # （live_service.iquant_config）。建连超时见 live.bridge_connect_timeout_seconds。
            "request_timeout_seconds": 15.0,
            # 慢响应告警阈值（秒）：须明显小于请求超时；超阈值记 WARNING + risk/bridge_slow。
            "slow_response_seconds": 5.0,
            # 同一会话慢告警冷却窗（秒），避免轮询刷屏。
            "slow_warn_interval_seconds": 300.0,
            # 委托价格类型（下发给桥的 /order.price_type）：
            #   opponent（默认，桥侧 prType=14 对手价——与改动前逐字一致）
            #   limit    （prType=11，Core 审批价原样进 passorder，桥内不改写/不跟价）
            #   market_best5（prType=42 沪 / 47 深，五档即时成交剩余撤销）
            # 默认值刻意保持旧行为；切真实资金前改 limit 即可，无需改代码。
            "price_type": "opponent",
        },
        # 掘金量化桥（2026-11-04 替代 QMT 桥）：桥策略跑在掘金终端内
        # （live/bridge/goldminer_bridge.py），base_url 指向其本地 HTTP 服务。
        "goldminer": {
            "base_url": "http://127.0.0.1:7801",
            "token": "",
            "account_id": "",
            # 桥请求超时（秒）：桥内全局锁 + gm C SDK 持 GIL 串行，实测单发
            # 8~13s、多请求叠加可到 20s+；45s 既覆盖并发叠加又小于主循环 60s
            # （超时后按在途处理，不判拒单）。旧的 30s 贴着实测上界，易误超时
            # 导致客户端提前断连（桥侧 WinError 10054 刷屏）。
            "request_timeout_seconds": 45.0,
            # 慢响应告警阈值（秒）：须明显小于请求超时；超阈值记 WARNING +
            # risk/bridge_slow 事件（按 endpoint 冷却去重）。
            "slow_response_seconds": 15.0,
            # 同一 endpoint 慢告警冷却窗（秒），避免 5s 轮询刷屏。
            "slow_warn_interval_seconds": 300.0,
        },
        "ths_ui": {
            "enabled": False,
            "window_title": "网上股票交易系统5.0",
            "client_exe_path": "D:/同花顺远航版/transaction/xiadan.exe",
            "driver": "clipboard",
            # 验证码 OCR：默认开启，与 packaging/config.template.yaml 及现网
            # config.yaml 一致（历史代码默认 false 属默认值分叉）。
            "captcha_ocr": True,
            # 委托价模式：approval=键入审批价（信号价）限价，委托价≠审批价自动撤单；
            # latest=不键价格，让 THS 代码键入后自动跟出最新价（日线信号跨日跳空补救）。
            # 默认 latest，与模板/现网一致（历史代码默认 approval 属默认值分叉）。
            "price_mode": "latest",
            # 文件交接层：file_builtin=信号/风控/指令落 JSONL + 内置后台执行器按
            # 频率执行（place_order 秒回）；direct=同步 UI 自动化直呼（原行为）。
            "execute_mode": "file_builtin",
            "execute_interval_seconds": 5,
            # 交接目录（相对路径按服务进程 CWD=main/ 解析），实际文件在
            # {work_dir}/{session_id}/ 下。
            "work_dir": "data/ths",
        },
        # 实盘引擎存活监控（进程内 EngineWatchdog，单位秒；非法/非正回退默认）。
        # heartbeat_timeout_seconds：引擎 tick/账户快照双信号静默阈值；
        # execution_stall_seconds：ths 文件交接层积压/cursor 停滞阈值；
        # bridge_timeout_seconds：HTTP 桥持续离线阈值；
        # market_data_stall_seconds：tdx 最后一根 bar 停滞阈值。
        "live": {
            "heartbeat_timeout_seconds": 90,
            "execution_stall_seconds": 180,
            "bridge_timeout_seconds": 90,
            "market_data_stall_seconds": 180,
            # 方案 B（2026-12-25）：通道离线（行情停滞/客户端掉线/桥不可达，
            # 由 EngineWatchdog 判定）期间**停买不停卖**。block_buys 默认开：
            # 买入（开仓/加仓/信号/外部文件/14:50 提前轮）一律不提交，只落一条
            # offline_buy_blocked 决策事件；卖出（风控止损/止盈/移动止损/时间止损/
            # 公式卖出）不受影响照常报单。通道恢复后自动放行，无需人工干预。
            # 显式 false = 行为与改动前一致（只告警，照常下单）。
            # exempt_external_signals（XB-3，默认 True）：外部文件信号不依赖 TQ
            # 行情生成，watchdog 在「尚无已闭合 1m bar」时用启动时刻兜底算出的
            # market_data_stalled 不应把 external_file 买单全灭；客户端掉线 /
            # 桥不可达 / 执行停滞等真实离线仍照常停买。显式 false = 旧行为。
            "channel_offline": {"block_buys": True, "exempt_external_signals": True},
            # 掘金实盘单通道批量下单固化规则（2026-12-31 真机实证）：
            # gm SDK 无原生批量下单 API、桥内 _GM_LOCK 全局串行、柜台单笔吞吐
            # 约 14s（慢时 30–45s）；40+ 笔连续压上会把桥 RPC 队列打满并触发
            # ReadTimeout/桥假死。所有走掘金通道的批量入口（一键清仓、批量报单、
            # 外部信号批量注入）每提交 chunk 笔停顿 pause_seconds 让桥/柜台排空。
            # 非掘金通道（TDX/QMT）不受影响。
            "goldminer_batch_chunk_size": 15,
            "goldminer_batch_pause_seconds": 30.0,
            # 2026-11-26（方案 B）：盘后对账重锚。交易日收盘后把基准/昨收/末值对齐到
            # 当日真实总资产，峰值取 max(旧峰值, 当前净值) 不回撤，用于把人工干预或
            # 外部成交造成的真实-虚拟偏差每天归零。默认关闭；仅当当日账户快照存在且
            # 日期=今天才执行，同一交易日同一组合只成功执行一次。time 为
            # Asia/Shanghai 触发时刻，retry_offsets_minutes 为相对 time 的重试偏移。
            "baseline_auto_reset": {
                "enabled": False,
                "time": "15:05",
                "retry_offsets_minutes": [5, 15],
            },
            # 信号判定维度（规范 2026-11-23）：period_close（默认，周期末根确认）/
            # dynamic（周期内逐日滚动，仅 1w/1mon，仅预警不下单）。pre_close_1450
            # （14:50 提前收盘价，仅 1d）只由会话级 advance_close_enabled 显式开启，
            # 不能作为全局默认；此处填该值会被回退为 period_close。
            "period_signal_mode": "period_close",
            # P1-1（2026-12-24）：提前信号残量次日续做（默认关闭）。
            # 关闭（默认）＝与回测对齐的现有语义：14:50 提前轮委托当日尾盘未成交
            # 部分被 3 分钟超时撤单 / 15:05 收盘清扫撤成 canceled 后**当日作废**，
            # 不跨日补报；开启后只对提前轮提交的委托，把剩余量按
            # `_requeue_rejected_order` 同一路径回 deferred（行留足迹），次日
            # 09:15 集合竞价放行一次（最多一次，不会无限续做）。仅影响提前轮委托，
            # 分钟级/常规日线委托的撤单语义不变。
            "advance_close_residual_requeue": False,
            # P1-3（2026-12-24）：提前轮「量类公式」回退（默认关闭）。
            # 提前轮的 1d bar 只把 close 换成 14:50 价，volume/amount/high/low 仍是
            # 当日累计到 14:51 的残缺值；引用 VOL/AMOUNT/HHV/LLV 等量价列的公式
            # 在提前轮判定等于拿不完整的量做决定。关闭（默认）＝行为与改前逐字段
            # 一致（仍用残缺量出信号，不落新事件）；开启后对这类策略**本提前轮不
            # 出单**，落一条 advance_close_volume_untrusted 事件说明口径不可信，
            # 信号回退到 15:05 收盘落定轮次按完整日线判定（次日开盘执行）。
            "advance_close_volume_formula_fallback": False,
            # 2026-12-25：14:50 提前收盘价「影子对照」记录（**默认 true，纯记录**）。
            # 回测恒为「信号 bar 收盘定规模、次日开盘成交」，14:50 提前价在回测里没有
            # 等价物 → 提前轮相对回测口径的好坏只能用实盘影子对照验证。开启后每交易日
            # 每只被 14:50 判定过的标的写一行 live_advance_close_pairs（判定价/执行价/
            # 成交/收盘复核/次开价/机会成本），15:05 复核后统一写、次日回填次开价。
            # 不读该表的代码路径零变化；写失败只 WARNING，不阻断交易；false = 不写任何行。
            "advance_close_shadow_record": True,
            # 决策事件过期归档：open 事件超过该天数由后台每小时扫描自动归档
            # （ack_status=archived，移出「未处理」计数，记录仍可查询回看）。
            # 高危门类（cash_diff/equity_deviation/engine_owner_mismatch/
            # sell_scope/split_children_lost/out_of_pool_position）不自动归档。
            # <=0 关闭自动归档（事件只能人工逐条确认）。
            "decision_archive_days": 7,
            # HTTP 桥客户端超时（秒；通道未显式配 request_timeout_seconds 时生效）：
            # 读/写/池默认 15（掘金桥 /ping 实测 5~8s，10s 贴太近会误判断链）；
            # 建连默认 3（本机 loopback，无需等满读超时）。/order /orders /deals
            # /positions /account /price_limit /cancel /quote 共用同一 client。
            "bridge_read_timeout_seconds": 15.0,
            "bridge_connect_timeout_seconds": 3.0,
            # 成交价偏离监控：桥通道回填成交价相对审批价的绝对偏离超过该百分比（%）
            # 记 risk 事件（gate/rule=fill_price_deviation）；<=0 关闭监控。
            "fill_price_deviation_pct": 1.0,
            # T+1 可用量 fail-open 单票最大放行股数（2026-12-15）：桥 /positions
            # 刷新失败或某票缺 available 时无法确定可卖量，按「校验式放行」
            # （券商端 T+1 兜底）但单票最多放行该股数，避免可用表失效时多策略无限
            # 放行；<=0 表示不限（保持旧全量放行）。在 LiveEngine 创建时读取
            # （新建/重启实盘会话生效）。
            "t1_fail_open_max_qty": 100000,
            # 行情轮询窗口（Asia/Shanghai，左闭右开）：窗口外（交易日 15:05 之后 /
            # 次日 09:15 之前 / 非交易日）完全停 BarPoller 行情拉取，消除收盘后对
            # 掘金桥 /quote 与通达信 TQ 的无谓持续压力；账户快照/成交回填/收盘清扫
            # 不受影响。enabled=false 恢复旧行为（全天轮询）。缺该键 → 安全默认
            # （即下列值：收盘后停轮询）。
            "quote_polling": {
                "enabled": True,
                "resume_time": "09:15",
                "pause_time": "15:05",
            },
            # J5（2026-11-18）：行情取数降级链（默认关闭）。开启后 1m 轮询按 chain
            # 顺序尝试行情源，前一个源异常/返回空即切下一个，返回 bar 带 source 标记。
            # 取值：tq（通达信 K 线）/ iquant（QMT 桥）/ goldminer（掘金桥）。
            # 默认值刻意关闭，行为与接入前逐字一致；快照合成源（tdx/ths/alert）
            # 不参与降级（本地采样不存在"源不可用"语义）。
            "quote_fallback": {
                "enabled": False,
                "chain": ["tq", "iquant", "goldminer"],
            },
            # 原生分钟数据源（2026-11-20，**默认开启**，与生产 config.yaml 及
            # packaging/config.template.yaml 一致）：开启后实盘盘中 1m 读本地原生
            # .lc1、5m 读 .lc5，15m/30m/1h 走原生周期（与回测同源），只取标签
            # <= 当前墙钟的已闭合 bar（未完成桶丢弃）；判新只看 bar 标签前进。
            # 原生数据超过 stall_timeout_seconds 未前进（下载工具未开/被关）→
            # 自动回落快照合成并留痕（回落/恢复都有 WARNING 日志与 risk 事件）。
            # 关闭 → 行为与接入前逐字一致（快照合成）。只在实盘会话运行期间取数。
            "native_minute": {
                "enabled": True,
                "stall_timeout_seconds": 180,
            },
            # 内置分钟数据下载（2026-11-24，**默认开启**，与生产 config.yaml 及
            # packaging/config.template.yaml 一致）：通达信 7709 主站直连，只下
            # 「会话组合 + 备选股池」的标的，落平台自有 SQLite（不写 vipdoc）。
            # store_first 打开后作为实盘 1m 的优先读层包在 native/快照外层，
            # 落后/空/非 1m/异常一律原样委托内层。两个开关都置 false 即完全回到
            # 接入前行为。hosts 为空 → 用内置公开主站列表（可配置覆盖）。
            # **下载线程只在实盘会话运行时启动**（services/live_service.py 的
            # maybe_start_minute_download 以会话注册为前置条件）：默认开启不等于
            # 进程启动就联网拉数，纯净源码实例空跑不会写分钟库。
            "minute_download": {
                "enabled": True,
                "store_first": True,
                "store_path": "data/minute_store.sqlite3",
                "period": "1m",
                "lookback_trading_days": 15,
                "interval_seconds": 60,
                "page_size": 800,
                # 盘中轮次每票只取最新 N 根（0 = 关闭，退回整页 800 根）；历史缺口
                # 由每个交易日首轮的 lookback 回填（见 minute_download/downloader）。
                "intraday_count": 10,
                # 分层取数总开关（默认关闭 = 与接入前逐字一致）：关闭时只按
                # 组合策略的生效评估周期记录档位观测（t0/t1/t2 代码数与需求
                # rps），不改变任何请求量/周期；打开后按档位派发：t0（1m/5m
                # 策略覆盖 + 全部持仓）每轮、t1（15m/30m/1h）每 300 秒、
                # t2（1d/1w/1mon）只在 14:47 拉一根。
                "tiering_enabled": False,
                # 盘后补全（默认关闭，独立于 tiering）：15:00–15:10 对全池分批
                # 补当日 1m（每轮 post_close_fill_batch 只），复用盘中当日缺口
                # 补齐的数据面；失败 ≤2 轮重试，仍失败进 gap_scan_time 的缺口
                # 台账并由次日首轮回补。
                "post_close_fill_enabled": False,
                # 盘后补全每轮最多派发的票数（2000 只约 5 轮跑完）。
                "post_close_fill_batch": 400,
                # 缺根台账扫描时点（HH:MM；空串 = 默认 15:05，盘后补全开启时
                # 自动后移到补全结束 +1 分钟，避免把「还没补」记成真缺口）。
                "gap_scan_time": "",
                # 快照合成 bar 保守落库（2026-12-25，默认全关 = 零写入）：
                # 开启后只把快照合成 bar 补进缺口（only_when_gap），写入质量恒
                # quality=0，永不覆盖 native_lc1(1)/tdx7709(2) 真 bar；优先读层
                # 只认 quality>=1 → **不进信号判定链**，只做缺口填补/影子对照。
                # shadow_only 为影子对照标注（本版恒按影子写入）；flush_interval
                # _seconds 为攒批提交间隔。读取点：services/minute_download/
                # snapshot_persist.resolve_snapshot_persist_config（缺键有兜底）。
                "snapshot_persist": {
                    "enabled": False,
                    "shadow_only": True,
                    "only_when_gap": True,
                    "flush_interval_seconds": 60,
                },
                "adaptive_enabled": True,
                "connections_max": 12,
                "max_req_per_second_max": 36.0,
                "high_streak_threshold": 3,
                "max_raise_tiers": 1,
                # 利用率告警冷却（秒）与长期低负载回落档位的轮数（2026-12-01）：
                # 压力只看轮次耗时；rps 吃满只展示，不告警、不抬档。
                "alert_cooldown_seconds": 600,
                "relax_streak_threshold": 6,
                "protected_fallback_enabled": True,
                "protected_fallback_window_start": "14:55",
                "protected_fallback_window_end": "14:57",
                "store_lag_threshold_minutes": 2,
                "fallback_min_interval_seconds": 5,
                "fallback_max_per_minute": 12,
                "fallback_event_cooldown_seconds": 60,
                "fallback_lock_timeout_seconds": 0.5,
                # 拉取窗口（含两端）：窗口外不请求、不写库；结束 15:05 是为了
                # 让收盘后那一轮落在 15:00 之后（当日覆盖才登记）。
                "window_start": "09:15",
                "window_end": "15:05",
                # 盘前历史回填窗口起点（2026-11-26）：09:15 前先把昨日及更早的
                # 分钟缺口补齐（集合竞价前完成），该窗口内不做 intraday 轮询；
                # 历史已齐全的标的直接跳过请求与写库。空串 = 关闭（旧行为）。
                "pre_open_backfill_start": "09:05",
                "retry_times": 2,
                "retry_backoff_seconds": 1.5,
                "request_timeout_seconds": 5.0,
                "frontier_max_lag": 1,
                "failure_threshold": 3,
                "isolation_seconds": 60.0,
                "hosts": [],
                # 16:00 终审「日线 close/volume vs 当日 1m 汇总」对账阈值
                # （只告警不阻断；读取点见 live_engine._daily_1m_cross_check）。
                "cross_check": {
                    "max_close_dev_pct": 0.1,
                    "max_volume_dev_pct": 0.5,
                },
            },
            # F4（2026-11-18）：收盘后抽样交叉校验（默认关闭）。15:05 收盘清扫后
            # 抽样若干代码，比较两路日线收盘价，偏差超 max_dev_pct 记 risk 事件
            # （gate=data_cross_check）。只观测，不影响交易判定。
            "cross_check": {
                "enabled": False,
                "sample_size": 5,
                "max_dev_pct": 1.0,
            },
        },
        "tq_trade": {
            "account": "",
            "account_type": "stock",
            "price_mode": "my",
            "client_path": "",
            # A-6：新建实盘会话未显式选引擎时的默认交易引擎（用户主通道 tdx）。
            "default_engine": "tdx",
            # A-2：在途单超时未成交自动撤单（分钟）；<=0 = 禁用。
            "cancel_unfilled_minutes": 3,
            # 2026-11-26：TDX「已点击发送但委托表始终无此单」被判 expired/rejected
            # 后的补报次数上限（默认 1，0=关闭）。判废前 order_machine 已复核委托表
            # （查询成功且无踪迹），故补报不会与柜台在途单重复；补报价按最新价穿一档。
            "unclaimed_retry_max": 1,
            # 次日盘前（集合竞价）执行日线级信号单：**默认开启**。
            # 依据：集合竞价是单一价撮合，成交价就是开盘价 = 回测的 next open，
            # 因此「09:15–09:20 报进竞价、挂涨跌停内收 1 跳」与回测「次日开盘价
            # 成交」同价，只是把跳空漏单率压到最低；关闭则退回旧行为（等次一
            # 交易日首根完成 1m bar，约 09:31，用首根 bar 价格报单）。
            # 价位规则见 live_engine.pre_open_auction_price_bias_pct 注释。
            "pre_open_auction_enabled": True,
            "pre_open_auction_end_time": "09:20",
            # 通达信报单推送模式（2026-12-15，三档可选；改后重启会话/进程生效）：
            #   serial     = 现状保留：每笔 order_stock 推送后立即逐笔 OCR/点
            #                行尾『发送』/认领；
            #   batch_row  = 方案5：同批先全部推入窗口，一次截窗/一轮 OCR
            #                批量定位后连续逐行点各自行尾『发送』（不碰底栏
            #                『全部发送』，不连带窗口内残留待发送行）；单笔批次
            #                复用既有单笔 confirm 流程；
            #   batch_auto = 默认档：整批推入 + 预检通过后点一次底栏『全部发送』，
            #                以点击后队列清空判定整批发出（不要求本批每行都在一屏
            #                内唯一定位）。推送前残留行若能归属本引擎近期已推送/
            #                已报出单（指纹命中且账号一致），先点行尾『取消』去重
            #                再点『全部发送』；仅对无法归属的陌生行 fail-closed
            #                回退 batch_row。底栏按钮定位不到/队列未清空亦回退。
            "tdx_push_mode": "batch_auto",
            # 盘前委托价的**可选让价上限**（%，相对信号价；None/缺省 = 不设上限）。
            # 默认 None：委托价直接取「涨跌停内收 1 跳」（买=涨停−1 跳 / 卖=跌停
            # +1 跳），竞价单一价撮合不会买贵/卖低，只把漏单率压到最低。
            # 配置 0–10 时作为上限：买 min(涨停−1 跳, 信号价×(1+上限))，卖
            # max(跌停+1 跳, 信号价×(1−上限))；0 = 完全不让价。
            "pre_open_auction_price_bias_pct": None,
            # 日线风控两段式裁定时点（2026-11-25）：
            # - 15:05 预判：日线收盘落定轮次，判定只留档（preliminary），不生成
            #   可执行单；依据 = 当日已完成日线 bar 的 close（禁止 high/low）。
            # - 16:00 终审：通达信本地日线收盘已落盘，判据与回测日线同源；且避开
            #   15:05–15:30 盘后固定价格交易。终审结果落 live_daily_risk_judgements
            #   (phase='final')，次日 09:15–09:20 集合竞价只按它放行；缺失 = 未裁定
            #   → 当日不放行该持仓风控单并告警。
            # 非交易日不执行；半日市仍按收盘后这两个时点（数据落盘晚于 15:00）。
            # 看板自动刷新默认时点顺延到 16:10，避免与终审抢 TQ 配额/锁。
            "daily_risk_precheck_time": "15:05",
            "daily_risk_final_time": "16:00",
            # 日终调度（14:30 估值 → 15:05 日线轮次 → 16:00 终审 → 14:50/14:52
            # 提前轮）的单步预算（秒，2026-12-25）：每步超过该时长即收尾，剩余步骤
            # 留待下一轮 60s tick 续跑（各步骤自带幂等标记）。默认 90s；<=0 = 不限。
            "daily_schedule_step_budget_seconds": 90,
            # G3（2026-11-18）顺延单积压告警：待放行委托数量达到该值即告警，
            # 0=关闭（默认）。每交易日最多一条 risk 事件 + 一次外发通知。
            "deferred_backlog_warn_count": 0,
            # G3：最早一笔顺延单的「交易日年龄」超过该值即告警，0=关闭（默认）。
            # 与数量阈值相互独立，可同时开启（各自去重）。
            "deferred_backlog_warn_days": 0,
            # 卖出范围口径（止损/止盈/移动止损与 SELL/REDUCE/CLOSE 公式卖单）：
            #   platform_only（默认）只卖平台自己买入的股数（Position.platform_quantity）；
            #                 纯外部/手工仓（platform_quantity=0）不下单，只记一条
            #                 gate=sell_scope 决策事件。买入侧不受影响。
            #   full          按整仓卖出（含存量/外部仓），与旧版 full 行为一致。
            # 2026-11-19 起本键**只作新建会话的初始档位来源**：会话级
            # live_sessions.sell_scope 优先，运行中可在界面切换（不重启会话），
            # 且切换不会反向改写本配置。历史会话（列为 NULL）解析时回退本值。
            # 阈值判定（止损/止盈/回撤）仍按整仓成本，本项只收窄卖出数量。
            "live_sell_scope": "platform_only",
            # 错周期 bar 是否跑风控（历史全局默认，仅兼容保留）：
            # 自 2026-11-20 起该键不参与会话判定：会话 NULL（未显式设置）一律关闭，
            # 不因存在分钟策略自动开启；仅会话显式 true/false 生效。
            "intraday_mismatched_risk_enabled": False,
            # T+1 待平仓状态机（B，2026-12-25）：False（默认）= 保持旧行为——风控
            # 卖单被 T+1 可卖量闸整单拒掉后只留决策事件，不记忆「风控已触发」；
            # True = 落待平仓状态并在次一可卖时点无条件执行（不再重新评估阈值）。
            "pending_risk_close_enabled": False,
            # 09:31 deferred 兜底放行的「保证成交」开关：False（默认，可复现优先）
            # → 限价 = 当日首根 1m bar 开盘价（夹涨跌停、quantize 到分）；True →
            # 不按首根 open 定价，改用通道默认对手价，优先成交而非价格可复现。
            "deferred_release_ensure_fill": False,
            # 键鼠类通道（tdx/ths）互斥：True（默认，2026-11-30 起）＝硬拦，
            # 检测到冲突一律 409（ack 也不放行）——两个通道都要靠同一个鼠标键盘
            # 桌面下单，物理上不能并行；False 退回软拦，未带 ack_keyboard_risk 的
            # 启动请求 409 要求确认，带 ack 放行并留痕（仅供异常场景临时放行）。
            "keyboard_conflict_hard_block": True,
            # H2 参数绑定漂移：False（默认）＝绑定了回测记录的会话启动时若组合参数
            # 与 params_snapshot 不一致，只 WARNING + 决策事件（gate=params_drift）；
            # True ＝ 升级为 409 阻断启动（需先对齐参数）。
            "params_drift_block": False,
            # 对账差异台账（C1，默认 true）：关闭时只发既有告警/事件，不落差异行。
            # 代码侧 fallback 即 true（live_engine._ledger_enabled），此处补齐缺键。
            "reconciliation_ledger_enabled": True,
            # 审批队列：卖单默认豁免审批（仅 execution_mode=manual 有意义）
            "approval_exempt_sells": True,
            # 同代码 + 同日 + 同方向是否只认第一条外部信号预警（默认 true）
            "external_signal_daily_dedup": True,
            # 外部信号台账「按策略分槽」（默认 false = 会话级槽，既有语义）。
            # 台账已能落 strategy_id（列与唯一索引已就位），但去重/槽锁仍按
            # 「会话+代码+交易日+方向+公式/周期」判定；本键只在第三步启用后才
            # 让读键追加 strategy_id。**保持 false 期间行为与改动前逐字一致**。
            "external_slot_per_strategy": False,
            # 涨跌停「兜底幅度」表（2026-12-01）：主路径用行情直给的当日涨停价/
            # 跌停价（TQ more_info 的 ZTPrice/DTPrice），**不做百分比推导**；只有
            # 行情缺字段/未滚动到今日时才按本表兜底，并在事件里标注「使用了兜底
            # 幅度」。ST 规则随板块与监管调整，代码里不写死：需要兜底时由配置
            # 显式给出 st_<board>，未配置＝不猜（按区间不可得处理，不报单）。
            "price_limit_fallback_ratios": {
                "main": 0.10,
                "chinext": 0.20,
                "star": 0.20,
                "bse": 0.30,
            },
            # 连续竞价「有效申报价格范围」（价格笼子，2026-12-01）：09:25–14:57
            # 限价申报买价 ≤ 基准×(1+比例)、卖价 ≥ 基准×(1−比例)；基准取对手
            # 一档（买→卖一、卖→买一），无对手价用最新成交价。集合竞价不套。
            # 按板块可改；未配置的板块（含 ETF/转债）不套笼子（保持旧行为）。
            # **没有总开关**：本表非空即恒生效；要关只能把各板块比例显式置 0
            # （删键或写成空表会被本默认值重新填回；非法/非正值按忽略处理），
            # 注意关闭后挂价超有效申报范围会被交易所拒单。chan.live_fill.cage_enabled
            # 是缠论执行侧自己的开关，与引擎侧无关。
            # 2026-12-01 实证：002011/601100/002130/002422 挂价虽在涨跌停内，
            # 但较开盘价高 9–11%，超出 2% 有效申报范围被柜台拒单。
            "price_cage_ratios": {
                "main": 0.02,
                "chinext": 0.02,
                "star": 0.02,
            },
        },
        # 接缝续跑式增量回测：组合策略从接缝日（进入实盘那天）接着往后延，
        # 每天只跑新交易日，与实盘逐日对照；结果按特征级容差与全量重跑对齐。
        "incremental_backtest": {
            "enabled": True,
            # 每日续跑触发时刻（Asia/Shanghai）。默认 18:30：**挪出实盘时段**，
            # 避开 15:05 收盘收口与 14:55–15:10 保护窗（原 15:15 虽在 P2 放行窗，
            # 但单次 count=-1 全量取数曾卡死 >12 分钟并独占通道闸，拖垮 P0 实盘）。
            # 被闸拒绝时调度每分钟重试，不当作失败。
            "daily_at": "18:30",
            # 后端某天没开/续跑失败时，下次启动从最后 checkpoint 逐日补齐的上限
            # （交易日）。超过上限标「断档」并在对照表标红，同时从接缝日重建。
            "max_catchup_days": 5,
            # 接缝锚定（默认开）：回测用实盘该组合的起账状态重锚——现金=虚拟起账
            # 现金、存量仓按成本注入、highest_price 按成本种下，两边同起点同分母。
            # 关闭 → 用回测自身在接缝日的状态（空账户从接缝日起跑）。
            "anchor_on_live_start": True,
            # 每周双跑校验：0=周一 … 5=周六（默认）。到点后从接缝日全量重算对账。
            "validate_weekday": 5,
            "validate_at": "18:00",
            # 续跑复权口径（exact/front/back/dual），默认 exact（不复权真实价 +
            # 公司行为记账，2026-11-22 起）。该值参与参数快照哈希，变更即作废
            # checkpoint 并从接缝日重跑。
            "dividend_mode": "exact",
            # 双跑校验的特征级容差（判据依据见 incremental_backtest 服务注释）。
            "tolerances": {
                # 逐日净值相对偏差（%）上限：取整/费用/过户费/T+1 边界噪声远小于此
                "max_net_dev_pct": 0.5,
                "mean_net_dev_pct": 0.2,
                # 逐日成交笔数一致率 / 方向一致率下限（允许极少数边界单跨日漂移）
                "trade_count_match_ratio": 0.9,
                "direction_match_ratio": 0.9,
                # 最大回撤偏差（百分点）：回撤是路径极值，对单日噪声更敏感
                "max_drawdown_dev_pct": 1.0,
            },
        },
        # 投资看板自动刷新（进程内 daemon 调度，core/services/board_auto_refresh.py）：
        # 交易日按 times（日线）/ times_30m（30m 行业层）刷新看板快照（只写
        # board_* 表，不碰实盘取数/下单/风控/回测）。时点可配，enabled=false 即关闭。
        "investment_board": {
            "auto_refresh": {
                "enabled": True,
                # 日线：09:05 盘前、16:10 盘后（都在 P2 放行窗，避开 14:55–15:10；
                # 16:10 = 规避 16:00 日线风控终审的 TQ 配额/锁竞争）
                "times": ["09:05", "16:10"],
                "period": "1d",
                # 刷新口径：行业指数 + 成分股（与手动「行业 + 成分股」一致）
                "scope": "all",
                # 30m：11:35 午休（补 10:00–11:30 四根）、16:10 盘后（全天八根）。
                # 30m 标签 10:00–11:00 / 13:30–14:30 落在交易时段，P2 会被闸拒，
                # 因此只在放行窗一次性补齐；数据与手动刷新同源同精度。
                "times_30m": ["11:35", "16:10"],
                # 30m 只刷行业层；成分股 30m 仍按抽屉打开时 lazy 计算
                "scope_30m": "industries",
                # 被闸截断（partial/failed）后，下一个放行窗自动补跑一次
                "retry_partial": True,
                "retry_cooldown_minutes": 5,
            },
        },
        # J6（2026-11-18）：回测 K 线本地 parquet 缓存（默认关闭）。按
        # (code, period, 复权, 区间) 缓存原始行情；闭区间长期有效，含当日按
        # today_ttl_seconds 按 mtime 失效。开启后回测结果与不开缓存一致。
        "backtest": {
            "kline_cache": {
                "enabled": False,
                # 断点续跑检查点：取数每成功单元即增量落盘，通道中断后重跑只补
                # 缺失股票；不改变正常回测取数口径（读穿透仍由 enabled 控制）
                "resume_enabled": True,
                "dir": "data/kline_cache",
                "today_ttl_seconds": 300,
            },
            # P1-4（2026-11-23）：K 线数据覆盖台账。默认关闭；开启后只在
            # build_klines 取数成功后旁路登记覆盖段/停牌空日/来源文件指纹，
            # 不跳过取数、不改返回结构。关闭时既有补数行为逐字不变。
            "kline_ledger": {
                "enabled": False,
                "path": "data/kline_ledger.sqlite3",
            },
            # P1-1（2026-11-23）：分钟级公式输出与 K 线逐根日期对齐守卫。
            # off=不检查；diagnose=只写诊断/预检警告（默认，不阻断信号）；
            # block=对未对齐的 code 丢弃该批公式信号（需显式开启）。
            "formula_align": {
                "mode": "diagnose",
            },
            # B6 采纳验收（absolute 口径）门槛（2026-12-19）：
            # annual_return_min=年化收益门槛（默认 0.08）；
            # max_drawdown_multiple=回撤门槛相对年化门槛的倍数（默认 1.5）；
            # 回撤门槛 = annual_return_min × 倍数 = 0.12。年化调大→回撤等比放大，
            # 年化调小→回撤等比缩小。卡玛≥1.0、夏普≥1.0 硬编码不联动。
            "acceptance": {
                "annual_return_min": 0.08,
                "max_drawdown_multiple": 1.5,
            },
        },
        # 公司行为检测（只写诊断/日志，不参与交易或记账判定）。
        # 默认值与 core/services/corporate_action_audit.py::DEFAULT_CONFIG 一致。
        "corporate_action_audit": {
            "enabled": True,
            "lookback_days": 250,
            "min_drop_pct": 1.0,
            "match_tolerance_days": 5,
            "max_codes": 0,
        },
        # 公司行为自动同步（core/services/corporate_action_sync.py）。
        # 启动只做只读核对、不写库；真正补数在交易日 daily_at（默认 16:30，
        # 收盘后上游数据已落地）定时执行，非交易日不跑。on_startup 默认关闭：
        # 开启后延迟 startup_delay_minutes 再只补缺口，逐票限速
        # startup_throttle_ms，交易时段 09:15–15:05 禁止写库。
        "corporate_action_sync": {
            "enabled": True,
            "daily_at": "16:30",
            "retry_cooldown_minutes": 30,
            "on_startup": False,
            "startup_delay_minutes": 5,
            "startup_throttle_ms": 200,
        },
        # 资金池（docs/plans/0019 / 0020 / 0021）：四个开关默认全关。
        # 关闭时额度推导器不计算、不落库、不影响任何既有回测/实盘结果；
        # A 阶段只提供纯计算（A4 的只读接口与 UI 另行接入）。
        # 股票池成分变更定时探测（core/services/pool_change_detect.py）。
        # enabled=false 时 daemon 线程空转、零副作用。开启后按池源分两种语义：
        # 通达信池（用户主观调整）交易日 daily_at 后只读探源头差异，只写 pending
        # 告警不落地，等用户点「同步」确认；指数池（客观调样）index_enabled=true
        # 时每周 index_weekday 交易日（0=周一…4=周五，默认 4）16:30 后自动落地。
        # 指数调样是客观事件（每年 6/12 月生效），默认开启周度落地：同步同时写
        # stock_pool_memberships（新进开区间、调出闭区间），PIT 回测/实盘才不会
        # 因「成分表没更新」而 fail-open 回落到旧口径。仅成功时写本周判重标记，
        # TQ 不可用/守卫拒绝留冷却并在后续交易日补跑，不再一次失败跳过整周。
        "pool_change_detect": {
            "enabled": False,
            "daily_at": "16:30",
            "index_enabled": True,
            "index_weekday": 4,
            "index_retry_minutes": 30,
            "index_effective_day": "",
        },
        "capital_pool": {
            "enabled": False,
            "pairing_enabled": False,
            "loan_model_enabled": False,
            "cash_outlet_enabled": False,
        },
        # 指数池成分截面守卫（core/services/pool_member_guard.py，2026-12-25）：
        # 源端截面被截断时拒绝写库（保留旧成分），避免 PIT 回测/实盘按错误区间切
        # 成分且不报错。此前默认值只存在于 DEFAULT_GUARD_CONFIG（模板/此处均无键，
        # 用户看不到也改不了），这里按代码现值等价迁入：缺键与显式写同值行为逐字
        # 一致（guard_settings 的兜底常量仍是同一组数）。
        #   enabled        ：总开关，false = 回到改动前「只判空不判数量」的旧行为；
        #   min_ratio      ：本次截面积数 < 名义成分数 × 该比例 → 拒绝（保守）；
        #   max_drop_ratio ：本次截面积数比该池现有开放区间行数下降超过该比例 → 拒绝；
        #   csv_min/max_ratio：历史成分 CSV 导入的逐期行数上下限（越界整期拒绝）；
        #   period_gap_days：自检「最新一期已闭合且 N 天无新期次」的容忍天数
        #                   （selfcheck/checks/data.py::check_index_pool_coverage，
        #                   迁移前缺键时取同一常量 30，等价迁移）。
        "pool_member_guard": {
            "enabled": True,
            "min_ratio": 0.95,
            "max_drop_ratio": 0.05,
            "csv_min_ratio": 0.95,
            "csv_max_ratio": 1.05,
            "period_gap_days": 30,
        },
        # 缠论 v1.2 独立线（纯增量；纪律数值不在此处，唯一出口是
        # vendor/chan_v12/strategy/discipline_config.py::FROZEN_V12）
        "chan": {
            "enabled": True,
            "vendor_dir": "vendor/chan_v12",
            # 人工确认不设配置开关：draft→approved 只由人工/自动交易开关驱动，
            # 删掉原来的 require_manual_approval（代码从不读取，属假开关）。
            # 执行前 fail-closed 校验（2026-12-01）：实盘下单前先探活引擎，再核对
            # 账户持仓。代码侧 fallback 即 true（chan_engine_probe），此处补齐缺键。
            "preflight_enabled": True,
            "preflight_position_check": True,
            # 自动交易开关（默认关）：开启后调度器生成的 draft 单自动「批准→执行」，
            # 仍走完整纪律闸/交易互斥/买入时段/生命周期守护；关闭即回到人工确认。
            "auto_trade_enabled": False,
            # 威科夫背景验证窗口（交易日）：与回测 backtest_engine.wyckoff_window 同口径，
            # 窗口内出现过即计分；传 1 回严格同 bar。
            "wyckoff_window": 5,
            # 三步法闸阈值（2026-12-01 参数化，默认值与 vendored 手册定义完全一致，
            # 改动即改选股口径：调高=更严/出池更少，调低=放水，回测须同步同参）：
            #   wyckoff_min_score：威科夫四要素（Spring/二次测试/努力无结果/SOS）窗口内
            #                      计分下限，手册「四项 ≥2 分通过」
            #   ma_min_score     ：8 条斐波那契均线站上条数下限，手册「≥5 分可操作」
            "three_step": {
                "wyckoff_min_score": 2,
                "ma_min_score": 5,
            },
            # 入场口径档位：strict（默认，全闸生效）|
            # loose（关闭六道入场闸，复现 11 月上线版出票行为）|
            # doc（文档口径 2026-12-19：六道闸+减半沿用 strict，仅关闭威科夫≥2 与
            #      均线≥5 两道三步法前置闸，复现投资纪律 v1.0 文档选股口径）。与
            # caliber_mode（候选链路口径）互不相干；热读，切档不重启生效。
            # 三档都保留 ATR 止损夹取/四档仓位/单笔风险/组合约束/三类熔断/
            # 妖股闸/ATR 不可用 fail-closed（doc 只关威科夫与均线两闸）。
            "entry_profile": "strict",
            # 持仓期两个独立减半开关：None = 跟随档位默认（strict true / loose false），
            # true/false = 显式覆盖。每次判定热读，页面显示生效值。
            "holdings": {
                "time_stop_enabled": None,
                "fake_breakdown_reduce_enabled": None,
            },
            # 30 分钟量能影子统计（2026-12-01）：只留档、不参与判定、不改变出池与下单。
            # 判定时按日线端「上涨放量（量比 ≥1.0）」同一口径，另算一份「若加量能条件
            # 是否通过」，与 stale/底分型/金叉并列写进判定记录。
            #   min_ratio     ：确认根量比（成交量 / VOL5，含自身）下限，默认 1.0
            #                   （对齐 vendored holdings.check_hold 的「上涨放量」口径）
            #   require_up_bar：是否要求确认根为阳线（收盘 ≥ 前收），默认 true
            "intraday_volume_shadow": {
                "enabled": True,
                "min_ratio": 1.0,
                "require_up_bar": True,
            },
            # 30 分钟确认口径（实盘与回测**同一开关**，2026-12-01）：
            #   last_bar（默认，现状）：只有 14:30 那根（14:00–14:30 收线）成立才算；
            #   any_bar            ：次日 10:00…14:30 任一根成立即算数（首个成立的
            #                        根记在判定记录/成交记录的 first_hit_bar）。
            # 两种口径的成交窗口都不变（14:31–14:50 的 1 分钟根），15:00 根永不参与。
            # 回测的「判据只读 ≤14:30 的根」约束同样不变。
            "confirm_mode": "last_bar",
            # 持仓期止盈/止损判定价口径：True（默认）＝只用已闭合的 30 分钟根与日线，
            # 成型根一律丢弃（与盘中入场 include_forming=False 同口径，回测可复现）；
            # 成型根若穿越阈值只记「成型根告警」，不生成命令单、不下单。
            # False＝旧行为（判定价含当日成型日线/未收盘 30 分钟根）。
            "holdings_closed_bar_only": True,
            # 回测成交口径（2026-11-30）：与实盘三步法时序对齐——T 日盘后出池、
            # T+1 14:00–14:30 的 30 分钟根收线确认、14:31–14:50 的 1 分钟 VWAP 成交。
            # minute_root 留空 = 用顶层 tdx_path/vipdoc；缺 1 分钟先降级 30 分钟开盘，
            # 再缺回落日线收盘并打 fill_fallback 标（两层都可在 fill 段关闭）。
            "backtest": {
                "minute_root": "",
                "confirm_tail_bars": 0,       # 0 = 全历史（口径最严）
                "fill": {
                    "window_start": "14:31",
                    "window_end": "14:50",
                    "confirm_label": "14:30",
                    # 成交价口径：vwap（默认，窗口 1 分钟成交量加权均价，与实盘现状
                    # 对齐）| first_tick（14:31 首分钟开盘价 + 滑点，用于对照实盘
                    # 「基准价 +1 tick」能挂到的价与回测假设差多少）
                    "mode": "vwap",
                    "allow_30m_open_fallback": True,
                    "allow_daily_close_fallback": True,
                },
                "cost": {
                    "commission_rate": 0.00025,    # 佣金万 2.5
                    "commission_min": 5.0,         # 单笔最低 5 元
                    "stamp_duty_rate": 0.0005,     # 印花税千 0.5（仅卖出）
                    "transfer_fee_rate": 0.00001,  # 过户费十万分之一（双向）
                    "slippage_bps": 10.0,          # 滑点 10bp
                },
            },
            "default_engine": "tdx_tq",
            "execution_mode": "live",         # 缠论实盘初始默认：通达信 TQ 真实下单（人工确认队列前置）
            # 缠论专用账户（2026-12-01，用户口径：账户必须显式锁定，系统不猜）：
            # 四个引擎各一个配置项，填好即绑定；留空＝「未锁定」，实盘执行会被
            # preflight 拦下（规则 account_unlocked），不会静默默认用平台账户下单。
            # 确认要共用平台账户时置 allow_shared_platform: True 显式放行。
            "account": {
                "tdx": "",                    # 通达信资金账号
                "account_type": "",           # 空＝回退 tq_trade.account_type
                "ths_window_title": "",       # 同花顺窗口标题（不同窗口=不同登录账号）
                "iquant_live_url": "",        # 缠论专用 QMT 真实资金桥
                "iquant_simulation_url": "",
                "goldminer_url": "",          # 缠论专用掘金桥（账户由桥内终端登录决定）
                "allow_shared_platform": False,
            },
            "order_timeout_seconds": 180,     # submitted 超时撤单阈值（与主链同默认）
            "requote_max_attempts": 2,        # 撤单收敛后追价重下次数上限
            "order_poll_seconds": 5,          # 生命周期守护轮询间隔
            # 通达信「弹窗填单 + 队列完整后一次『全部发送』」（2026-12-30 与平台
            # 主链 batch_auto 同口径）：14:30 确认通过后推入「交易信号」翻页队列，
            # 推送前清窗 + 连续两帧稳定 → 点一次底栏『全部发送』二次确认；
            # auto_send=False 时退回「只填单、人点发送」。
            "tdx_popup": {
                "enabled": True,             # 走弹窗填单（False 退回平台自动确认口径）
                "auto_send": True,           # 默认开：与平台 batch_auto 单次『全部发送』一致
                "confirm_timeout": 30.0,     # 自动点发送/人工确认等待时限（秒）
            },
            # 14:31–14:50 自动成交价口径（2026-12-01 定稿，实盘唯一出口）：
            #   基准价 = 14:30 那根 30 分钟 bar 收盘（等价 14:31 首分钟开盘）
            #   买价 +1 最小价位、卖价 −1；未成交 ±1 tick 追价，最多 2 次；
            #   14:50 未成交撤单（只作放弃时点，不作定价依据）。
            # 参数改动会写进每张命令单 snapshot.fill_caliber，事后可核。
            "live_fill": {
                "basis": "bar_1430_close",   # 基准价来源
                "tick_offset": 1,            # 买 +N tick / 卖 −N tick
                "requote_max_attempts": 2,   # 追价次数上限（0=不追）
                "give_up_at": "14:50",       # 未成交撤单时点
                "limit_safety_ticks": 1,     # 涨跌停夹取余量（跳）
                "cage_enabled": True,        # 连续竞价价格笼子夹取
            },
            "scheduler_enabled": True,        # 30 分钟根收盘自动调度（默认开；只产 draft 草稿，不自动下单）
            "account_total_asset": 1_000_000,  # 调度器自动生成命令单的资金基准
            # 说明书 1.02 时间表（默认开；只读/复盘，不生成/执行委托）：
            # 09:15-09:30 盘前体检、每小时量能/K线、15:00-15:30 盘后复盘。
            "timetable": {
                "enabled": True,
                "premarket_at": "09:15",
                "premarket_end": "09:30",
                "hourly_watch": ["10:30", "11:30", "13:30", "14:30"],
                "hourly_grace_minutes": 10,
                "postmarket_at": "15:15",
                "postmarket_retry_at": "15:28",
                "postmarket_end": "15:30",
                "postmarket_refresh": True,
                "postmarket_rebuild": True,
            },
            # 候选票池来源（2026-12-01）：默认关闭——票池 = vendored 缓存里已有
            # A_*_day.json 的标的集合（冻结池），行为逐字不变。
            # 开启 source: tq_full_market 后，盘后复盘窗口按原包自有口径重建：
            # 总市值分档（主板200/创业板100/科创板150亿）+ 换手率 2%-15%（低换手
            # 蓝筹轨 0.5%-2%）+ 近20日真实日均成交额 30亿×量能系数 + 剔 ST/退市/
            # 妖股/暴雷，不设次新剔除；阈值唯一出口是 vendor/chan_v12/config.yaml
            # 的 screening 段。
            "universe": {
                "enabled": False,
                "source": "cache_files",   # cache_files=冻结缓存 | tq_full_market=盘后重建
                "max_codes": 0,            # 0 = 不限；>0 按「缓存池 + 重建池」顺序截断
                "fetch_kline": True,       # 重建后为新增标的补日K（补了才进缠论判定）
            },
            # reconcile 回放边界（2026-12-01）：true=当日盘后走实时模式（不传 --date），
            # 只有真正的历史日期才回放。false=恒回放（旧行为，后版「当日全市场选股」
            # 段不会出现）。
            "reconcile": {
                "realtime_today": True,
            },
            # 候选链路口径（2026-12-01）：market_first（默认主线）| legacy（仅历史回放）。
            # market_first = 当日全市场快照 → liquidity+risk → 补日K → 补30分钟K →
            # 三步法；legacy = 缓存票池 → 三步法，仅在查历史日期且当日无链路留档时使用，
            # 返回里带 chain=legacy + chain_note 明示「缓存池口径，非当日全市场筛选」。
            # 当日重建失败 fail-closed：沿用上一份成功留档并标注日期，绝不回落 legacy。
            "caliber_mode": "market_first",
            # 实盘出池容量（原包收敛）：默认 3 只，0=不限；只约束参与建单的
            # live_pool，报告核心池仍按 three_step.py 的 top_n=3。
            "pool": {"max_live_codes": 3},
        },
    }


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并：override 覆盖 base，嵌套 dict 逐层合并而非整体替换。"""
    merged = base.copy()
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def _tz_label(tz: str, offset_minutes: Optional[int]) -> str:
    """时区可读标签：``Asia/Shanghai(UTC+08:00)`` / ``local(UTC+00:00)``。"""
    if offset_minutes is None:
        return str(tz)
    sign = "+" if offset_minutes >= 0 else "-"
    hours, minutes = divmod(abs(int(offset_minutes)), 60)
    return "%s(UTC%s%02d:%02d)" % (tz, sign, hours, minutes)


def _local_tz_snapshot() -> dict:
    """进程**本机**时区快照（naive ``datetime.now()`` 实际所在时区）。

    Windows 无 ``time.tzset``，TZ 环境变量改不动进程时区，因此以本机当前 UTC
    偏移为准判定「是否已是上海时区」，TZ 变量只用于日志说明来源。
    """
    offset = None
    try:
        delta = datetime.datetime.now().astimezone().utcoffset()
        if delta is not None:
            offset = int(delta.total_seconds() // 60)
    except Exception:  # noqa: BLE001 — 取不到偏移不影响启动（按未知处理）
        offset = None
    tz = os.environ.get("TZ") or "local"
    return {
        "tz": tz,
        "offset_minutes": offset,
        "label": _tz_label(tz, offset),
        "tzname": tuple(getattr(_time, "tzname", ()) or ()),
    }


def ensure_shanghai_timezone(tz_name: str = SHANGHAI_TZ_NAME) -> dict:
    """启动期把进程时区钉到 Asia/Shanghai（tzset 可用时真正生效），返回诊断信息。

    目标：部署机系统时区不是上海时，**交易日边界、PIT 区间、覆盖率新鲜度、跨日
    判定**也不会差一天/差 8 小时。两道保险各管一段：

    1. 本函数：``time.tzset`` 可用（Linux/macOS）时写 ``TZ`` 并 tzset，让进程内
       所有 naive ``datetime.now()``（含第三方库）回到上海时间；
    2. ``core.engine.live.timing.now_shanghai()/today_shanghai()``：不依赖本机
       时区，显式按 UTC+8 换算——Windows（无 tzset）与容器（TZ 被镜像覆盖）场景
       靠它兜底，边界判定一律走它。

    ``tzset`` 不可用（Windows）时退化为 ZoneInfo 校验/取偏移，只写 ``TZ`` 供子进程
    使用，**绝不抛异常**（时区设置失败不得阻止启动）。返回：

    - ``applied``：``unchanged``（本机已是 +08:00，零改动）/ ``tzset`` /
      ``env_only``（无 tzset，仅写 TZ）/ ``failed``（tzset 抛异常）；
    - ``process``：进程 naive 时间实际所在时区快照；
    - ``effective``：边界判定口径（恒为 Asia/Shanghai，含偏移与标签）；
    - ``warning``：进程时区最终仍非上海时的告警文案（调用方记 WARNING 即可）。
    """
    process_before = _local_tz_snapshot()
    applied = "unchanged"
    if process_before["offset_minutes"] != SHANGHAI_OFFSET_MINUTES:
        os.environ["TZ"] = tz_name
        tzset = getattr(_time, "tzset", None)
        if tzset is None:
            applied = "env_only"
        else:
            try:
                tzset()
                applied = "tzset"
            except Exception:  # noqa: BLE001 — 切换失败按本机时区继续启动
                applied = "failed"
    process = _local_tz_snapshot()

    # 边界口径恒为上海：偏移以 ZoneInfo 为准（取不到则按现行固定 +8）。
    target_offset = SHANGHAI_OFFSET_MINUTES
    try:
        from zoneinfo import ZoneInfo
        delta = datetime.datetime.now(ZoneInfo(tz_name)).utcoffset()
        if delta is not None:
            target_offset = int(delta.total_seconds() // 60)
    except Exception:  # noqa: BLE001 — 无 tzdata 时按固定偏移兜底（现行即为 +8）
        pass

    warning = None
    if process["offset_minutes"] != SHANGHAI_OFFSET_MINUTES:
        warning = (
            "进程时区不是 %s（本机 %s，applied=%s）：naive datetime.now() 仍按本机时区"
            "取值；交易边界口径已统一走 now_shanghai()/today_shanghai()（UTC%+d 分钟），"
            "跨日/PIT/新鲜度不受影响，仅未收敛的第三方 naive 时间可能偏差"
            % (tz_name, process["label"], applied, target_offset))
    return {
        "ok": True,
        "applied": applied,
        "process": process,
        "effective": {
            "tz": tz_name,
            "offset_minutes": target_offset,
            "label": _tz_label(tz_name, target_offset),
        },
        "warning": warning,
    }


def load_config(config_path: Optional[str] = None) -> dict:
    path = Path(config_path) if config_path else _default_config_path()
    if not path.exists():
        return _defaults()
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    # 键名归属校验（2026-12-02）：价格笼子只读 tq_trade.price_cage_ratios。
    # 若写成 live.price_cage_ratios 之类会静默不生效，这里在加载时显式告警
    # （同键只告警一次），不自动迁移、不静默忽略。
    _warn_misplaced_price_cage(cfg, path)
    return _deep_merge(_defaults(), cfg)


def _url_port(raw) -> Optional[int]:
    """``http://host:port`` → 端口号；空值/非法 URL 返回 None。"""
    try:
        return urlparse(str(raw or "").strip()).port
    except (TypeError, ValueError):
        return None


def pending_risk_close_enabled(cfg: Optional[dict] = None) -> bool:
    """T+1 待平仓状态机开关（``config.tq_trade.pending_risk_close_enabled``）。

    B（2026-12-25）：风控触发的卖单被 T+1 可卖量闸整单挡下时，落一个「待平仓」
    状态（触发时间/价/原因/目标数量），次一可卖时点无条件执行、不再重新评估
    阈值。**默认 False**：关闭时回测/实盘行为与改动前逐字段一致。
    """
    try:
        cfg = load_config() if cfg is None else cfg
        tq = (cfg or {}).get("tq_trade") or {}
        value = tq.get("pending_risk_close_enabled")
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    except Exception:  # noqa: BLE001 — 配置坏了也不阻断（按关闭处理）
        return False


def channel_offline_block_buys(cfg: Optional[dict] = None) -> bool:
    """通道离线期间「停买不停卖」开关（``config.live.channel_offline.block_buys``）。

    方案 B（2026-12-25）：``EngineWatchdog`` 判定行情停滞/客户端掉线/桥不可达时，
    买入方向（开仓/加仓/信号/外部文件/14:50 提前轮）一律不提交，卖出照常报单。
    **默认 True，键缺失按开启处理**；显式 false 时行为与改动前一致（只告警）。
    """
    try:
        cfg = load_config() if cfg is None else cfg
        live = (cfg or {}).get("live") or {}
        section = live.get("channel_offline") if isinstance(live, dict) else None
        if not isinstance(section, dict):
            return True  # 整段缺失：默认开
        value = section.get("block_buys", True)
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "no", "off")
        return bool(value)
    except Exception:  # noqa: BLE001 — 配置坏了不阻断交易（按默认开处理）
        return True


def channel_offline_exempt_external_signals(cfg: Optional[dict] = None) -> bool:
    """外部文件信号买单是否豁免「行情停滞」误判（``live.channel_offline.exempt_external_signals``）。

    XB-3 口径：外部预警文件自带价格与触发时间，信号链路不依赖 TQ 行情；
    ``EngineWatchdog`` 用会话启动时刻兜底推导的 ``market_data_stalled`` 属于
    行情新鲜度假警，不能据此拦掉全部 ``external_file`` 买单。
    **默认 True，键缺失按豁免处理**；显式 false 恢复旧行为（全部停买）。
    真实通道故障（client_offline / bridge_unreachable / execution_stalled）
    不受豁免影响，仍由 ``block_buys`` 停买。
    """
    try:
        cfg = load_config() if cfg is None else cfg
        live = (cfg or {}).get("live") or {}
        section = live.get("channel_offline") if isinstance(live, dict) else None
        if not isinstance(section, dict):
            return True
        value = section.get("exempt_external_signals", True)
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "no", "off")
        return bool(value)
    except Exception:  # noqa: BLE001 — 配置坏了按默认豁免，避免误杀外部信号
        return True


def channel_offline_exempt_explicit_batch(cfg: Optional[dict] = None) -> bool:
    """显式给价批量测试单是否豁免「行情停滞」停买（``live.channel_offline.exempt_explicit_batch``）。

    2026-12-30 批量报单通道：显式给价的批量测试单自带权威委托价（如涨停保护价），
    定价不依赖 1m 行情推进；watchdog 以 ``snapshot_1m.last_completed_at`` 180s
    未推进判出的 ``market_data_stalled`` 属于行情新鲜度假警，不应把整批测试单
    全部拦截。只豁免「显式给价批量单 × market_data_stalled」且非 ``market_offline``
    （桥心跳断）的场景；客户端掉线、桥不可达、执行停滞等真实离线仍停买。
    **默认 True，键缺失按豁免处理**；显式 false 恢复严格全停买。
    """
    try:
        cfg = load_config() if cfg is None else cfg
        live = (cfg or {}).get("live") or {}
        section = live.get("channel_offline") if isinstance(live, dict) else None
        if not isinstance(section, dict):
            return True
        value = section.get("exempt_explicit_batch", True)
        if value is None:
            return True
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "no", "off")
        return bool(value)
    except Exception:  # noqa: BLE001 — 配置坏了按默认豁免，避免误杀批量单
        return True


def iquant_live_port_mismatch(cfg: Optional[dict] = None) -> Optional[str]:
    """启动校验：live 腿端口与配置声明的现网端口不一致时返回告警文案。

    现网端口以 ``iquant_bridge.simulation.base_url`` 的端口为准（simulation 与
    live 共用同一本地 QMT 桥），解析不到时回退 :data:`IQUANT_BRIDGE_EXPECTED_PORT`。
    只返回文案、不抛异常、**不阻断启动**；由 ``main.lifespan`` 记一条 WARNING。
    """
    try:
        cfg = load_config() if cfg is None else cfg
        section = (cfg or {}).get("iquant_bridge") or {}
        if not isinstance(section, dict):
            return None
        sim = section.get("simulation") if isinstance(section.get("simulation"), dict) else {}
        live = section.get("live") if isinstance(section.get("live"), dict) else {}
        expected = _url_port(sim.get("base_url")) or IQUANT_BRIDGE_EXPECTED_PORT
        live_url = str(live.get("base_url") or "").strip()
        actual = _url_port(live_url)
        if actual == expected:
            return None
        return (
            "iquant_bridge.live.base_url=%r 的端口为 %s，与配置声明的现网端口 %s 不一致："
            "实盘将通过该地址访问 QMT 桥，端口不符会持续连不上。请核对 config.yaml / "
            "packaging/config.template.yaml（simulation 与 live 均应为 "
            "http://127.0.0.1:%s）。"
            % (live_url or "—", "无法解析" if actual is None else actual,
               expected, expected)
        )
    except Exception:  # noqa: BLE001 — 校验自身异常不得影响启动
        return None


_CONFIG_WRITE_LOCK = threading.Lock()

#: 已告警过的「价格笼子键挂错位置」=(配置文件, 键路径)。同一进程内同键只告警一次，
#: 避免 load_config 被高频调用时刷屏；换配置文件/改键仍会重新告警。
_WARNED_MISPLACED_CAGE_KEYS: set = set()
_WARN_LOCK = threading.Lock()


def misplaced_price_cage_keys(cfg: Optional[dict]) -> List[str]:
    """找出挂错位置的价格笼子键（如 ``live.price_cage_ratios``）。

    引擎只读 :data:`PRICE_CAGE_RATIOS_KEY`（``tq_trade.price_cage_ratios``）；写在
    其它段落（最典型是 ``live.``）不会生效，也不允许静默忽略。返回完整键路径列表
    （正确位置与无关键不计）；只报告，不自动迁移、不改写配置。
    """
    found: List[str] = []

    def _walk(node, prefix: str) -> None:
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            path = f"{prefix}{key}"
            if (str(key).startswith(_MISPLACED_PRICE_CAGE_PREFIX)
                    and path != PRICE_CAGE_RATIOS_KEY):
                found.append(path)
            if isinstance(value, dict):
                _walk(value, path + ".")

    _walk(cfg, "")
    return sorted(found)


def _price_cage_misplacement_message(keys: List[str]) -> str:
    return (
        "配置键位置错误：%s 不会生效——价格笼子只读 %s（按板块给比例，如 "
        "main/chinext/star 各 0.02）。引擎侧没有总开关，交易日 09:25–14:57 "
        "恒生效（比例表非空即夹价）；确需关闭只能把各板块比例显式置 0，注意这会让"
        "超出有效申报范围的挂价被交易所拒单。"
        % ("、".join(keys), PRICE_CAGE_RATIOS_KEY)
    )


def _warn_misplaced_price_cage(cfg: dict, path: Path) -> None:
    """配置加载时对挂错位置的价格笼子键记一条启动告警（同键只告警一次）。"""
    keys = misplaced_price_cage_keys(cfg)
    if not keys:
        return
    fresh: List[str] = []
    with _WARN_LOCK:
        for key in keys:
            tag = (str(path), key)
            if tag in _WARNED_MISPLACED_CAGE_KEYS:
                continue
            _WARNED_MISPLACED_CAGE_KEYS.add(tag)
            fresh.append(key)
    if fresh:
        logger.warning("%s", _price_cage_misplacement_message(fresh))


#: 原子替换的重试间隔（秒）。Windows 上 ``os.replace`` 只在「目标/源文件没有任何
#: 别的句柄占用」时才成功；别的进程正在读 config.yaml、杀毒与索引服务扫描刚写好
#: 的 tmp，都会让它抛 ``PermissionError: [WinError 5] 拒绝访问``。这不是权限配置
#: 错误（ACL 正常、tmp 已完整落盘），等一个扫描周期就能替换成功，故短暂重试：
#: 首次失败后再试 2 次，间隔 ~200ms。
_SAVE_REPLACE_RETRY_DELAYS = (0.2, 0.2)
#: 值得重试的 Windows 错误码：5=ERROR_ACCESS_DENIED、32=ERROR_SHARING_VIOLATION。
_SAVE_RETRY_WINERRORS = (5, 32)


class ConfigSaveError(RuntimeError):
    """配置写盘失败（重试后仍失败）：调用方据此回 4xx + 可读原因，绝不允许 500。"""


def _save_error_retryable(exc: OSError) -> bool:
    """是否为 Windows 文件占用类错误（可重试）；磁盘满/路径不存在等不重试。"""
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) in _SAVE_RETRY_WINERRORS


def _save_error_message(path: Path, exc: OSError) -> str:
    return (
        "配置保存失败：写回 %s 失败（%s）。原配置未被修改。"
        "配置文件被占用，请关闭编辑器/杀毒/同步盘等占用该文件的程序后重试。"
        % (path.name, exc)
    )


def save_config(cfg: dict, config_path: Optional[str] = None) -> None:
    """原子写配置（临时文件 + os.replace）并串行化并发写。

    直接 open("w") 会先截断原文件：进程在写入中崩溃/被强杀，config.yaml
    变成空文件，下次加载静默回退全默认（tdx_path/iquant_path 等丢失）。
    保存路由跑在线程池，并发请求互相截断还会写出错乱内容 → 进程内写锁。

    2026-12-25 现场（PUT /api/system/configs 连打 8 次 500）：堆栈是 ``os.replace``
    抛 ``PermissionError: [WinError 5]``——目标文件被其它句柄短暂占用时 Windows
    拒绝替换（写入侧本身没事，tmp 已完整落盘）。这里改成短重试；仍失败则抛
    :class:`ConfigSaveError`（带可读原因），由路由层翻成 4xx，绝不裸抛成 500，
    且失败时清掉 tmp、原 config.yaml 一个字节都不动。
    """
    path = Path(config_path) if config_path else _default_config_path()
    text = yaml.dump(cfg, default_flow_style=False, allow_unicode=True)
    with _CONFIG_WRITE_LOCK:
        tmp = path.with_name(path.name + ".tmp")
        # 上次写盘被占用会残留同规则的 tmp（2026-12-25 现场：config.yaml.tmp 9493B
        # 留在仓库根）。写前先清掉它，避免再拿一个可能被扫描锁定的旧文件去替换；
        # 只删本函数命名规则下的临时文件，不碰别的 *.tmp。
        if tmp.exists():
            logger.warning("发现上次写盘残留的临时配置，写前清理：%s", tmp)
            _discard_config_tmp(tmp)
        attempts = 1 + len(_SAVE_REPLACE_RETRY_DELAYS)
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                _time.sleep(_SAVE_REPLACE_RETRY_DELAYS[attempt - 2])
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(text)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)
            except OSError as exc:
                if not _save_error_retryable(exc):
                    logger.warning("配置写盘失败（不可重试）：%s", exc, exc_info=True)
                    _discard_config_tmp(tmp)
                    raise ConfigSaveError(_save_error_message(path, exc)) from exc
                if attempt >= attempts:
                    logger.warning("配置写盘重试 %d 次仍失败：%s", attempts, exc)
                    _discard_config_tmp(tmp)
                    raise ConfigSaveError(_save_error_message(path, exc)) from exc
                logger.warning("配置写盘第 %d/%d 次被占用（%s），稍后重试",
                               attempt, attempts, exc)
                continue
            if attempt > 1:
                logger.warning("配置写盘第 %d 次尝试成功（前 %d 次目标文件被占用）",
                               attempt, attempt - 1)
            return


def _discard_config_tmp(tmp: Path) -> None:
    """删掉本次写盘的临时文件（失败时尽力清理；被占用删不掉也不影响原配置）。"""
    try:
        tmp.unlink()
    except OSError:
        logger.warning("临时配置文件清理失败（可忽略）：%s", tmp, exc_info=True)
