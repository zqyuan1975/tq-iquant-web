"""封装版配置一致性校验（出包断言 + 手工可跑）。

口径（2026-12-02 定稿）：
- 源码运行值 = ``_defaults() ⊕ config.yaml``（这台机器实际生效值）；
- 封装版值   = ``_defaults() ⊕ packaging/config.template.yaml``（装到目标机的生效值）；
- 两者**逐项一致**：全部布尔开关 + ENUM_PATHS 里的短枚举；
- 例外只有三类：
  1) ``REQUIRED_OFF``：6 项故意留关，两侧都必须为 false（红线 1 项 + 执行语义 5 项）；
  2) ``MUST_BE_EMPTY``：6 项凭据/路径，封装侧必须为空（不得把构建机账号带进安装包）；
  3) ``RELEASE_DEFAULT_ONLY``：运行时热切换键，模板必须等于代码默认值，
     不跟随 config.yaml 里的临时对比值（如 entry_profile）。
其余任何差异一律失败，并打印三列（键 / 源码 / 封装）。
另含键名归属校验：价格笼子只读 ``tq_trade.price_cage_ratios``，任一侧写出
``live.price_cage_*`` 之类挂错位置的键即失败（该键不会生效，属于静默失效）。

用法（仓库根）：
  main\\.venv\\Scripts\\python.exe main\\tools\\check_config_parity.py
  main\\.venv\\Scripts\\python.exe main\\tools\\check_config_parity.py \\
      --template dist\\tq-iquant\\config.template.yaml   # 校验真产物
退出码：一致 0；有差异 1；文件/解析失败 2。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Dict, List, Tuple

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "main"))

DEFAULT_SOURCE = REPO / "config.yaml"
DEFAULT_TEMPLATE = REPO / "packaging" / "config.template.yaml"

#: 故意留关（两侧都必须 false）。第 1 项是红线，后 5 项是执行语义保护。
#: 注：chan.tdx_popup.auto_send 于 2026-12-30 移出本集合——TDX 已升级为
#: batch_auto（推送前清窗 → 连续两帧稳定 → 一次『全部发送』+ fail-closed），
#: 与平台主链同口径，源码与封装模板统一为 true/30s，见 packaging/switches.md。
REQUIRED_OFF: Dict[str, str] = {
    "chan.auto_trade_enabled":
        "红线：开机自动批准并执行命令单，装到别人机器上不可接受",
    "backup.restore_enabled":
        "破坏性入口：用备份覆盖当前库，误触即丢当日数据",
    "chan.universe.enabled":
        "票池来源切换：打开后票池口径与冻结缓存不一致，回测不可复现",
    "live.quote_fallback.enabled":
        "取数降级链：切源会改变实盘行情来源，需按装机环境逐台确认",
    "live.baseline_auto_reset.enabled":
        "盘后重锚：自动改写实盘基准/昨收，属资金口径动作",
    "chan.account.allow_shared_platform":
        "账户隔离闸：未锁定专用账户时静默共用平台账户下单",
}

#: 凭据/路径：封装侧必须为空（装机后在界面填），不参与一致性比对。
MUST_BE_EMPTY: Tuple[str, ...] = (
    "notify.webhook_url",
    "notify.secret",
    "goldminer.token",
    "goldminer.account_id",
    "tdx_path",
    "ths_ui.client_exe_path",
)

#: 发布口径固定为代码默认值的键（运行时热切换键）。
#: config.yaml 里的值可能是操作员为「对比数据」临时切的（2026-12-07 14:26
#: entry_profile strict→loose，审计 operator=yzq），不能作为发布口径随包；
#: 模板必须等于 ``_defaults()`` 的默认值，但仍校验模板取值合法。
RELEASE_DEFAULT_ONLY: Tuple[str, ...] = (
    "chan.entry_profile",
)

#: 参与比对的短枚举（值短、语义敏感；时间/URL/路径/列表不在此列）。
ENUM_PATHS: Tuple[str, ...] = (
    "notify.channel",
    "notify.min_level",
    "iquant_bridge.price_type",
    "ths_ui.driver",
    "ths_ui.execute_mode",
    "ths_ui.price_mode",
    "live.period_signal_mode",
    "live.minute_download.period",
    "tq_trade.account_type",
    "tq_trade.price_mode",
    "tq_trade.default_engine",
    "tq_trade.live_sell_scope",
    "incremental_backtest.dividend_mode",
    "investment_board.auto_refresh.period",
    "investment_board.auto_refresh.scope",
    "investment_board.auto_refresh.scope_30m",
    "backtest.formula_align.mode",
    "chan.default_engine",
    "chan.execution_mode",
    "chan.confirm_mode",
    "chan.entry_profile",
    "chan.caliber_mode",
    "chan.universe.source",
    "chan.live_fill.basis",
    "chan.backtest.fill.mode",
)

_MISSING = object()


def _flatten(data: dict, prefix: str = "") -> Dict[str, object]:
    """嵌套 dict 拍平成 ``a.b.c``；list 视为叶子值。"""
    out: Dict[str, object] = {}
    for key, value in (data or {}).items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            out.update(_flatten(value, path + "."))
        else:
            out[path] = value
    return out


def _effective(file_cfg: dict) -> Dict[str, object]:
    from core.config import _defaults, _deep_merge

    return _flatten(_deep_merge(_defaults(), file_cfg or {}))


def _load_yaml(path: Path) -> dict:
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def check_parity(template_path: Path, source_path: Path = DEFAULT_SOURCE) -> List[str]:
    """返回差异描述列表（空 = 一致）。"""
    if not source_path.exists():
        raise FileNotFoundError(f"缺少源码运行配置：{source_path}")
    if not template_path.exists():
        raise FileNotFoundError(f"缺少封装模板：{template_path}")
    src = _effective(_load_yaml(source_path))
    tmpl = _effective(_load_yaml(template_path))

    problems: List[str] = []
    compared = 0

    # 键名归属校验：价格笼子只读 tq_trade.price_cage_ratios，挂到别处会静默不生效。
    from core.config import misplaced_price_cage_keys

    for label, path in (("源码", source_path), ("封装", template_path)):
        for key in misplaced_price_cage_keys(_load_yaml(path)):
            problems.append(
                "价格笼子键挂错位置（%s）：%s（正确键：tq_trade.price_cage_ratios）"
                % (label, key))

    for key, reason in REQUIRED_OFF.items():
        a, b = src.get(key, _MISSING), tmpl.get(key, _MISSING)
        if a is not False or b is not False:
            problems.append(
                "REQUIRED_OFF 不满足：%s 源码=%r 封装=%r（%s）"
                % (key, "缺失" if a is _MISSING else a,
                   "缺失" if b is _MISSING else b, reason))
        compared += 1

    for key in MUST_BE_EMPTY:
        b = tmpl.get(key, _MISSING)
        if b is not _MISSING and str(b).strip():
            problems.append("MUST_BE_EMPTY 不满足：%s 封装=%r（凭据/路径不得随包）"
                            % (key, b))
        compared += 1

    skip = set(REQUIRED_OFF) | set(MUST_BE_EMPTY)
    from core.config import _defaults as _code_defaults

    release_defaults = _flatten(_code_defaults())
    for path in sorted(set(src) | set(tmpl)):
        if path in skip:
            continue
        if path in RELEASE_DEFAULT_ONLY:
            expected = release_defaults.get(path, _MISSING)
            b = tmpl.get(path, _MISSING)
            compared += 1
            if b is _MISSING or (expected is not _MISSING and b != expected):
                problems.append(
                    "发布口径不符：%s 封装=%r 代码默认=%r（运行时热切换值不作为发布口径）"
                    % (path,
                       "缺失" if b is _MISSING else b,
                       "缺失" if expected is _MISSING else expected))
            continue
        a, b = src.get(path, _MISSING), tmpl.get(path, _MISSING)
        is_bool = isinstance(a, bool) or isinstance(b, bool)
        is_enum = path in ENUM_PATHS
        if not (is_bool or is_enum):
            continue
        if a is _MISSING or b is _MISSING:
            problems.append("仅一侧存在：%s 源码=%r 封装=%r"
                            % (path,
                               "缺失" if a is _MISSING else a,
                               "缺失" if b is _MISSING else b))
            continue
        compared += 1
        if a != b:
            problems.append("取值不一致：%s 源码=%r 封装=%r" % (path, a, b))

    for key in ENUM_PATHS:
        if key not in src and key not in tmpl:
            problems.append("枚举键不存在：%s（ENUM_PATHS 拼写错误？）" % key)

    if not problems:
        print("配置一致性通过：源码运行值 == 封装模板生效值（%d 项，含 %d 项故意留关、"
              "%d 项凭据必须为空）"
              % (compared, len(REQUIRED_OFF), len(MUST_BE_EMPTY)))
    return problems


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="封装版配置一致性校验")
    parser.add_argument("--template", default=str(DEFAULT_TEMPLATE),
                        help="封装模板（出包后传 dist/tq-iquant/config.template.yaml）")
    parser.add_argument("--source", default=str(DEFAULT_SOURCE),
                        help="源码运行配置（默认仓库根 config.yaml）")
    args = parser.parse_args(argv)

    template = Path(args.template)
    try:
        problems = check_parity(template, Path(args.source))
    except (OSError, ValueError) as exc:
        print("配置一致性校验失败：%s" % exc, file=sys.stderr)
        return 2
    if not problems:
        return 0
    print("\n配置一致性校验失败：%d 处差异" % len(problems), file=sys.stderr)
    print("  源码 = %s" % args.source, file=sys.stderr)
    print("  模板 = %s" % args.template, file=sys.stderr)
    for item in problems:
        print("  - %s" % item, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
