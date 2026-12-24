#!/usr/bin/env python
"""Nuitka standalone(onedir) 构建 + 产物整理。

三种模式（避免每次小改动都走完整 Nuitka 构建）：
- 默认：保留并复用 Nuitka 的导入分析缓存（省依赖扫描几分钟）；注意 Nuitka 4.2.2
  **没有真正的增量 C 编译**，改后端仍需完整构建，后端出包集中在稳定节点/夜间。
- --clean：清空模块缓存与上次编译中间目录后全量重编；正式出包/缓存可疑时用。
- --web-only：不跑 Nuitka，只把 web/dist 刷新进已有 dist/tq-iquant；只改前端用这条（秒级）。

产物：<仓库根>/dist/tq-iquant/（含 exe、_internal/、web/dist、alembic、config 模板）
安装器：packaging/installer.iss（全量包）/ packaging/installer_web.iss（前端补丁包，约 3 MB）

注意：
- 旧版打包产物 main/dist/tq-iquant 已废弃并删除，不再维护。
- 桥脚本（live/bridge/*.py）**不编译进 exe**，由安装器以明文放到 <安装目录>\\bridge\\。
- 版本号单一来源：packaging/app-version.iss（本脚本与两个 Inno 脚本共用）。
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent            # main/
REPO = ROOT.parent                                # 仓库根
WEB_DIST = REPO / "web" / "dist"
WEB_SRC = REPO / "web" / "src"
DIST_OUT = REPO / "dist" / "tq-iquant"            # 最终分发目录
BUILD_OUT = REPO / "dist" / "build"               # Nuitka 输出中转
NIGHT_BUILD_DIR = REPO / "dist" / "build" / "nuitka-build"
ENTRY = ROOT / "desktop.py"
ICON = REPO / "packaging" / "icon" / "app.ico"
CONFIG_TEMPLATE = REPO / "packaging" / "config.template.yaml"
VERSION_FILE = REPO / "packaging" / "app-version.iss"
CORE_VERSION_FILE = ROOT / "core" / "version.py"

#: 拷贝阶段统一排除的运行期/测试残留：测试临时库（core/tests/unit/_tmp_chan_worker/
#: worker.db 这类）、运行期 sqlite（dev.db / minute_store.sqlite3）、字节码缓存。
#: 唯一允许随包的数据库副本是条件选股种子（*.sqlite3.gz，首次启动导入）。
PACKAGE_IGNORE_PATTERNS = (
    "__pycache__", "*.pyc", "*.pyo",
    "_tmp_*",
    "*.db", "*.db-wal", "*.db-shm",
    "*.sqlite3", "*.sqlite3-wal", "*.sqlite3-shm",
)

#: 包内明令禁止出现的运行期产物（相对路径末段匹配）+ 任何目录名以 _tmp_ 开头的残留。
FORBIDDEN_BASENAMES = {
    "dev.db", "dev.db-wal", "dev.db-shm",
    "minute_store.sqlite3", "minute_store.sqlite3-wal", "minute_store.sqlite3-shm",
    "server.lock", "startup_error.log",
}
FORBIDDEN_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm")


def read_version() -> str:
    """从 packaging/app-version.iss 读取版本号（唯一来源，避免两处写死不一致）。"""
    if not VERSION_FILE.exists():
        sys.exit(f"缺少版本号文件：{VERSION_FILE}")
    text = VERSION_FILE.read_text(encoding="utf-8-sig")
    match = re.search(r'#define\s+AppVersion\s+"([^"]+)"', text)
    if not match:
        sys.exit(f"无法从 {VERSION_FILE} 解析 AppVersion（期望格式：#define AppVersion \"1.0.7\"）")
    return match.group(1)


VERSION = read_version()

#: 配置一致性校验脚本（出包断言阶段调用；对 dist 真产物再跑一次）。
#: 封装口径（2026-12-02 定稿）：模板与源码 config.yaml 逐项一致，出包原样复制、
#: 不做任何开关覆盖；7 项故意留关 + 6 项凭据留空由脚本内白名单断言。
CONFIG_PARITY_SCRIPT = ROOT / "tools" / "check_config_parity.py"


def run_config_parity(template_path: Path) -> None:
    """校验「封装模板生效值 == 源码运行值」，不一致直接中止出包。"""
    cmd = [sys.executable, str(CONFIG_PARITY_SCRIPT),
           "--template", str(template_path)]
    print(f"\n>>> {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=str(REPO))
    if result.returncode != 0:
        sys.exit("出包断言失败：配置一致性校验未通过（%s）" % template_path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _forbidden_artifacts(dist_dir: Path) -> list[str]:
    """扫描分发目录里的运行期/测试残留（拷贝排除兜不住时的最后一道闸）。"""
    hits = []
    for path in dist_dir.rglob("*"):
        rel = path.relative_to(dist_dir)
        if "__pycache__" in rel.parts or any(p.startswith("_tmp_") for p in rel.parts):
            hits.append(str(rel))
            continue
        if path.is_file() and (
                path.name in FORBIDDEN_BASENAMES or path.name.endswith(FORBIDDEN_SUFFIXES)):
            hits.append(str(rel))
    return hits


def assert_distribution(dist_dir: Path):
    """出包断言：前端入口一致、无用户数据、版本档案一致、配置与源码逐项一致。"""
    print("\n=== 出包断言 ===")

    # 第一道闸：运行期产物 / 测试临时库一律不许进包（dev.db、minute_store.sqlite3、
    # _tmp_chan_worker/worker.db、server.lock、__pycache__ 等）。
    bad = _forbidden_artifacts(dist_dir)
    if bad:
        sys.exit(
            "出包断言失败：分发目录含运行期产物/测试残留（%s…共 %d 个）——"
            "先清理源目录，或检查拷贝排除规则 PACKAGE_IGNORE_PATTERNS"
            % ("、".join(sorted(bad)[:3]), len(bad)))

    index = dist_dir / "_internal" / "web" / "dist" / "index.html"
    if not index.exists():
        sys.exit("出包断言失败：包内缺少前端入口 _internal/web/dist/index.html")
    src_hash = sha256_file(WEB_DIST / "index.html")
    dist_hash = sha256_file(index)
    if src_hash != dist_hash:
        sys.exit(
            "出包断言失败：包内 index.html 与 web/dist 不一致（dist=%s，web=%s）"
            % (dist_hash, src_hash)
        )
    print(f"  前端入口 index.html sha256={dist_hash}（与 web/dist 一致）")

    # data/、logs/ 只允许为空占位目录（data/runtime/ 等空目录由安装器创建）：构建机上
    # 跑过程序时残留的 minute_store.sqlite3、dev.db、server.lock、日志若被
    # recursesubdirs 打进安装包，既膨胀体积又会把本机运行数据带到目标机。
    runtime_files = []
    for sub in ("data", "logs"):
        sub_dir = dist_dir / sub
        if sub_dir.exists():
            runtime_files.extend(
                str(f.relative_to(dist_dir)) for f in sub_dir.rglob("*") if f.is_file())
    if runtime_files:
        sys.exit(
            "出包断言失败：data/、logs/ 只允许空目录占位，不得含文件"
            "（%s…共 %d 个文件），不得打进安装包"
            % ("、".join(sorted(runtime_files)[:3]), len(runtime_files)))
    # config.yaml 为封装版预填模板（含 tdx_path），随包分发；不得缺失
    if not (dist_dir / "config.yaml").exists():
        sys.exit("出包断言失败：缺少封装版预填 config.yaml")
    print("  用户数据检查通过（data/、logs/ 无运行数据；config.yaml 为预填模板）")

    # 缠论 vendored 源码是运行期 sys.path 依赖（core/chan/adapter.py 把
    # <app>/vendor/chan_v12 插进 sys.path 后再 import），不是编译进 exe 的模块：
    # 缺了会在 import core.api.chan 时 ModuleNotFoundError，整个后端起不来
    # （2026-11-29 1.0.8 实机事故）。必须随包且必须校验。
    discipline = dist_dir / "vendor" / "chan_v12" / "strategy" / "discipline_config.py"
    if not discipline.exists():
        sys.exit(
            "出包断言失败：缺少 vendor/chan_v12/strategy/discipline_config.py"
            "（缠论运行期依赖，缺失会导致后端 import 失败、桌面壳静默退出）")
    vendor_files = sum(1 for _ in (dist_dir / "vendor").rglob("*") if _.is_file())
    print(f"  缠论 vendored 源码随包：vendor/chan_v12（{vendor_files} 个文件）")
    # 纪律数值的权威源 config.yaml 必须随包：安装器对根 config.yaml 用了
    # Excludes（按文件名匹配、对子目录同样生效），这份要单独部署，缺了这里就发现不了。
    vendor_cfg = dist_dir / "vendor" / "chan_v12" / "config.yaml"
    if not vendor_cfg.exists():
        sys.exit("出包断言失败：缺少 vendor/chan_v12/config.yaml（缠论纪律数值权威源）")

    seed_src = REPO / "dist" / "selection_seed" / "selection_seed.sqlite3.gz"
    seed_dst = dist_dir / "_internal" / "selection_seed" / seed_src.name
    if seed_src.exists():
        if not seed_dst.exists() or seed_dst.stat().st_size != seed_src.stat().st_size:
            sys.exit("出包断言失败：条件选股种子未随包或体积不一致")
        manifest_dst = dist_dir / "_internal" / "selection_seed" / "selection_seed.sqlite3.manifest.json"
        if not manifest_dst.exists():
            sys.exit("出包断言失败：缺少 selection_seed 覆盖区间清单（安装器/首启优先级依赖）")
        print(f"  条件选股种子随包：{seed_dst.stat().st_size / 1048576:.1f} MB")

    # 业务种子（组合策略 + 回测结果）：随包则校验体积一致，缺清单则中止。
    biz_seed_src = REPO / "dist" / "business_seed" / "business_seed.sqlite3.gz"
    if biz_seed_src.exists():
        biz_dst = dist_dir / "_internal" / "business_seed" / biz_seed_src.name
        if not biz_dst.exists() or biz_dst.stat().st_size != biz_seed_src.stat().st_size:
            sys.exit("出包断言失败：业务种子未随包或体积不一致")
        biz_manifest = dist_dir / "_internal" / "business_seed" / "business_seed.sqlite3.manifest.json"
        if not biz_manifest.exists():
            sys.exit("出包断言失败：缺少业务种子清单（预置组合策略/回测明细）")
        print(f"  业务种子随包：{biz_dst.stat().st_size / 1048576:.1f} MB")

    info_path = dist_dir / "build-info.json"
    if not info_path.exists():
        sys.exit("出包断言失败：缺少 build-info.json")
    info = json.loads(info_path.read_text(encoding="utf-8"))
    if info.get("app_version") != VERSION:
        sys.exit(
            "出包断言失败：build-info app_version=%s，期望 %s"
            % (info.get("app_version"), VERSION)
        )
    if info.get("git_dirty") is not False:
        sys.exit("出包断言失败：build-info 记录 git_dirty=%s，产物来自脏工作区"
                 % info.get("git_dirty"))
    print(f"  build-info：{info.get('app_version')} / {info.get('git_commit')} / dirty=False")

    template_path = dist_dir / "config.template.yaml"
    if not template_path.exists():
        sys.exit("出包断言失败：缺少 config.template.yaml")
    # 对 dist 真产物复跑一致性校验：比的是「装到目标机的模板」，不是内存里的渲染结果。
    run_config_parity(template_path)
    switches_doc = dist_dir / "switches.md"
    if not switches_doc.exists():
        sys.exit("出包断言失败：缺少开关对照表 switches.md（随包给用户看哪几项故意留关）")
    print(f"  开关对照表随包：switches.md（{switches_doc.stat().st_size / 1024:.1f} KB）")



def run(cmd, cwd=None, env=None):
    print(f"\n>>> {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=cwd, env=env)
    if result.returncode != 0:
        print(f"FAILED: {cmd}", flush=True)
        sys.exit(1)


def prepare_cache_dir():
    """缓存重定向到项目内：本机 %LOCALAPPDATA%\\Nuitka 写入不稳定（PermissionError）。

    只做重定向，不清理——清理会让模块缓存归零，下一次必然全量重编。
    """
    NIGHT_BUILD_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["NUITKA_CACHE_DIR"] = str(NIGHT_BUILD_DIR)


def purge_nuitka_cache():
    """--clean 模式：清空模块缓存 + 上次编译中间目录，恢复全量重编。"""
    prepare_cache_dir()
    module_cache = NIGHT_BUILD_DIR / "module-cache"
    if module_cache.exists():
        shutil.rmtree(module_cache, ignore_errors=True)
        print(f"已清空 Nuitka 模块缓存：{module_cache}")
    build_dir = BUILD_OUT / "desktop.build"
    if build_dir.exists():
        shutil.rmtree(build_dir, ignore_errors=True)
        print(f"已清空 Nuitka 中间目录：{build_dir}")


def cache_stats() -> str:
    module_cache = NIGHT_BUILD_DIR / "module-cache"
    if not module_cache.exists():
        return "模块缓存为空（本次为全量编译）"
    files = [f for f in module_cache.rglob("*") if f.is_file()]
    size_mb = sum(f.stat().st_size for f in files) / 1024 / 1024
    return f"Nuitka 模块缓存：{len(files)} 个文件 / {size_mb:.1f} MB（命中即跳过重编）"


def nuitka_cmd(python_exe: str):
    cmd = [
        python_exe, "-m", "nuitka",
        "--standalone",
        "--low-memory",
        # C 后端固定 MSVC：正式包统一用 MSVC 编译（cl.exe），不再回落到 MinGW64/zig。
        # 同机 16GB 内存下 zig 后端在 LLVM 生成阶段反复 OOM（2026-12-03），MSVC 稳定。
        "--msvc=latest",
        # 关闭 Nuitka 内置 clcache：它用 mbcs 解码 cl 输出（clcache CL_DEFAULT_CODEC），
        # 本机 2026-12-03 全量构建在 module.asyncpg.exceptions.obj 触发
        # UnicodeDecodeError: 'mbcs' codec can't decode ...，导致 scons 直接失败。
        "--disable-ccache",
        "--enable-plugin=anti-bloat",
        "--include-package=core",
        "--include-package-data=core",   # tdx_formula 等包内数据
        "--include-package=tq_iquant_shared",
        "--include-package=sqlalchemy",
        "--include-package=fastapi",
        "--include-package=uvicorn",
        "--include-package=pandas",
        "--include-package=polars",
        "--include-package=pydantic",
        "--include-package=httpx",
        "--include-package=pytdx",
        "--include-package=openpyxl",
        "--include-package=yaml",
        "--include-package=alembic",
        # 同花顺 UI 下单通道：pywinauto 窗口自动化 + 剪贴板 + 截图
        "--include-package=pywinauto",
        "--include-package=pyperclip",
        "--include-package=PIL",
        # 验证码 OCR：ddddocr（onnxruntime 推理 + 内置 onnx 模型）
        "--include-package=ddddocr",
        "--include-package-data=ddddocr",
        "--include-package=onnxruntime",
        "--include-package=cv2",
        # Windows 内置 OCR 兜底（WinRT）
        "--include-package=winrt",
        "--include-package-data=winrt",
        # 桌面壳：pywebview + WebView2（pythonnet/clr）；加载失败时启动器自动回退浏览器
        # 注意：webview 交给 Nuitka 内置 pywebview 插件处理平台分支，
        # 显式 --include-package=webview 会与插件的平台模块决策冲突（FATAL）。
        "--include-package=pythonnet",
        "--include-package-data=pythonnet",
        "--include-package=clr_loader",
        "--include-package-data=clr_loader",
        "--include-module=clr",
        # 排除第三方包自带测试代码（--include-package 会连测试一起编译，极慢且无用）
        "--nofollow-import-to=*.tests",
        "--nofollow-import-to=*.testing",
        "--nofollow-import-to=alembic.testing",
        # 运行期不使用的巨型依赖：asyncpg 仅被 sqlalchemy 的 postgresql 方言静态引用
        # （本项目用 SQLite，无 postgres 引擎），pygments 仅被 httpx/mako/pytest 路径引用。
        # 二者各自生成 6MB+ 的单 C 文件（module.asyncpg.exceptions.c 等），cl.exe 编译时
        # 触发 C1002 编译器堆溢出（16GB 机器在 --clean 全量重编下必现）。已用屏蔽导入
        # 验证 core.main 可正常加载，剔除不影响运行时，同时显著降低编译内存峰值。
        "--nofollow-import-to=asyncpg",
        "--nofollow-import-to=pygments",
        "--update-check=never",
        "--assume-yes-for-downloads",
        "--windows-console-mode=disable",
        f"--windows-icon-from-ico={ICON}",
        "--company-name=创懿私募基金",
        "--product-name=创懿基金量化投资平台",
        f"--file-version={VERSION}",
        f"--product-version={VERSION}",
        "--output-filename=tq-iquant",
        f"--output-dir={BUILD_OUT}",
        str(ENTRY),
    ]
    return cmd


def copy_web(dist_dir: Path):
    """把最新 web/dist 刷进分发目录（先清旧目录，避免旧 hash chunk 残留）。"""
    if not WEB_DIST.exists():
        sys.exit(f"缺少前端构建产物：{WEB_DIST}（先在 web/ 下执行 npm run build）")

    # 前端产物必须比源码新：web/src 里存在比 web/dist/index.html 更新的文件，
    # 说明 dist 是旧构建（只改了源码没重建），打进包里就是「后端新契约 + 旧前端」。
    # --web-only 与全量打包都会走这里，故断言放在复制动作之前。
    index = WEB_DIST / "index.html"
    if WEB_SRC.exists():
        newest_src = max(
            (f.stat().st_mtime for f in WEB_SRC.rglob("*") if f.is_file()),
            default=0.0)
        if newest_src > index.stat().st_mtime:
            sys.exit(
                "出包中止：web/src 有比 web/dist/index.html 更新的源文件"
                "（src 最新 %s，dist 构建 %s），请先在 web/ 下执行 npm run build "
                "重建前端，避免把旧前端打进包。"
                % (datetime.datetime.fromtimestamp(newest_src).strftime("%Y-%m-%d %H:%M:%S"),
                   datetime.datetime.fromtimestamp(
                       index.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")))

    dest_web = dist_dir / "_internal" / "web" / "dist"
    if dest_web.exists():
        shutil.rmtree(dest_web)
    dest_web.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(WEB_DIST, dest_web)

    # 证据：前端产物时间 + 文件数，确认打进包的是最新构建
    web_mtime = datetime.datetime.fromtimestamp((WEB_DIST / "index.html").stat().st_mtime)
    web_count = sum(1 for _ in WEB_DIST.rglob("*") if _.is_file())
    print(f"  web/dist -> {dest_web}")
    print(f"  web/dist 构建时间：{web_mtime:%Y-%m-%d %H:%M:%S}（{web_count} 个文件）")


def copy_assets(dist_dir: Path):
    print("\n=== 复制运行期资源 ===")
    copy_web(dist_dir)

    # core/main.py 打包版按 <exe>/_internal/web/dist 定位静态资源，此处不再额外复制。

    echarts = REPO / "web" / "node_modules" / "echarts" / "dist" / "echarts.min.js"
    if echarts.exists():
        shutil.copy2(echarts, dist_dir / "echarts.min.js")
        print("  echarts.min.js（离线报告内联运行时）")
    else:
        print("  WARNING: 未找到 echarts.min.js，离线报告导出将失败")

    if CONFIG_TEMPLATE.exists():
        # 模板与源码运行配置逐项一致（2026-12-02 定稿）：**原样复制**，不渲染、不注入。
        # 凭据/路径（tdx_path、ths_ui.client_exe_path、goldminer.token/account_id、
        # notify.webhook_url/secret）必须留空，由 check_config_parity 断言；装机后
        # 在「系统设置」里选择通达信路径，否则 TQ 通道不可用。
        text = CONFIG_TEMPLATE.read_text(encoding="utf-8")
        (dist_dir / "config.template.yaml").write_text(text, encoding="utf-8")
        # 同步写一份 config.yaml（安装器 onlyifdoesntexist 部署，升级不覆盖用户改动）
        (dist_dir / "config.yaml").write_text(text, encoding="utf-8")
        print("  config.template.yaml / config.yaml（与源码口径一致，凭据与路径留空）")

    switches_src = REPO / "packaging" / "switches.md"
    if not switches_src.exists():
        sys.exit(f"缺少开关对照表：{switches_src}")
    shutil.copy2(switches_src, dist_dir / "switches.md")
    print("  switches.md（开关对照表：全开项 / 7 项故意留关 / 开启方法与后果）")

    alembic_src = ROOT / "alembic"
    if not alembic_src.exists():
        sys.exit("缺少 main/alembic，无法在目标机自动建库/升级")
    # 排除 __pycache__/*.pyc：构建机的字节码缓存与目标机解释器/时间戳无关，
    # 打进包只会残留过期副本（曾是 alembic\versions\__pycache__\*.cpython-313.pyc）；
    # 统一按 PACKAGE_IGNORE_PATTERNS 排除测试临时库与运行期 sqlite。
    shutil.copytree(
        alembic_src,
        dist_dir / "alembic",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(*PACKAGE_IGNORE_PATTERNS),
    )
    print("  alembic/（首次启动自动迁移，已排除 __pycache__/*.pyc）")

    # 缠论 v1.2 vendored 目录：core/chan/adapter.py 在运行期把
    # <app>/vendor/chan_v12 插入 sys.path 后再 import，属于「源码数据」而非编译模块，
    # 必须以文件形式随包；否则封装版 import core.api.chan 直接 ModuleNotFoundError。
    vendor_src = ROOT / "vendor"
    if not vendor_src.exists():
        sys.exit(f"缺少 vendored 缠论目录：{vendor_src}")
    shutil.copytree(
        vendor_src,
        dist_dir / "vendor",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(*PACKAGE_IGNORE_PATTERNS),
    )
    print("  vendor/（缠论 v1.2 vendored 源码，运行期 sys.path 导入）")

    (dist_dir / "data").mkdir(parents=True, exist_ok=True)
    (dist_dir / "logs").mkdir(parents=True, exist_ok=True)
    # 数据目录只占位，安装器不覆盖用户已有 data/

    # 桥脚本明文随包：QMT(8790 股票账户) + 掘金(7801) 两个生产桥 + 部署说明。
    # 信用账户腿 iquant_bridge_live.py（8791）不进安装包。
    bridge_dir = dist_dir / "bridge"
    bridge_dir.mkdir(parents=True, exist_ok=True)
    for name in ("iquant_bridge.py", "goldminer_bridge.py"):
        src = REPO / "live" / "bridge" / name
        if not src.exists():
            sys.exit(f"缺少桥脚本：{src}")
        shutil.copy2(src, bridge_dir / name)
    deploy = REPO / "packaging" / "bridge-deploy.txt"
    if deploy.exists():
        shutil.copy2(deploy, bridge_dir / "bridge-deploy.txt")
    print("  bridge/（两个生产桥明文 + 部署说明）")

    # 随包基础数据种子：仅当构建前已导出才随包（dist/selection_seed/*.gz）。
    # 范围：全量股票池 + PIT 历史成员 / 条件选股 / 公司行为 / 缠论与行业指数；
    # 不含实盘账户、持仓、订单、成交、回测结果与分钟数据。
    seed_src = REPO / "dist" / "selection_seed" / "selection_seed.sqlite3.gz"
    if seed_src.exists():
        seed_dir = dist_dir / "_internal" / "selection_seed"
        seed_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed_src, seed_dir / seed_src.name)
        # 覆盖区间清单：安装器数据处置页与首启优先级都要读（旧/包内 as_of 对比），
        # 必须随包；缺了它只能退化为「包内覆盖未知」。
        manifest = seed_src.with_name("selection_seed.sqlite3.manifest.json")
        if manifest.exists():
            shutil.copy2(manifest, seed_dir / manifest.name)
        # 公司行为覆盖清单与种子同批：seed_import 在导入成功后复制到 <数据根>/data/
        # （目标不存在时）。缺了它，exact 档会把「已同步但无事件」误判为未回填。
        coverage = ROOT / "data" / "corporate_actions_coverage.json"
        if coverage.exists():
            shutil.copy2(coverage, seed_dir / coverage.name)
        # 缠论文件型资源：data/chan、data/chan_reports（运行结果/回测报告）随种子目录
        # 打包，首启由 seed_import.copy_packaged_sidecar_files 复制到 <数据根>/data/。
        for chan_sub in ("chan", "chan_reports"):
            src = ROOT / "data" / chan_sub
            if not src.exists():
                continue
            dst = seed_dir / chan_sub
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        print(f"  selection_seed/（条件选股种子 {seed_src.stat().st_size / 1048576:.1f} MB，"
              f"首次启动空库导入；含缠论文件资源）")
    else:
        print("  WARNING: 未找到 dist/selection_seed/selection_seed.sqlite3.gz，"
              "本次安装包不带选股历史种子")

    # 业务种子（组合策略 + 已完成回测）：独立于条件选股种子，首启在选股种子导入
    # 之后、按池 code 重映射 id 导入；已有组合策略或回测数据时整体跳过，不覆盖。
    biz_seed_src = REPO / "dist" / "business_seed" / "business_seed.sqlite3.gz"
    if biz_seed_src.exists():
        biz_dst = dist_dir / "_internal" / "business_seed"
        biz_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(biz_seed_src, biz_dst / biz_seed_src.name)
        biz_manifest = biz_seed_src.with_suffix(".manifest.json")
        if biz_manifest.exists():
            shutil.copy2(biz_manifest, biz_dst / biz_manifest.name)
        print(f"  business_seed/（业务种子 {biz_seed_src.stat().st_size / 1048576:.1f} MB，"
              "组合策略+已完成回测随包）")
    else:
        print("  WARNING: 未找到 dist/business_seed/business_seed.sqlite3.gz，"
              "本次安装包不带预置组合策略/回测结果")

    # VC++ 运行库：一律以构建机 System32 的当前版本强制覆盖分发目录根。
    # 两个已实证的坑：
    # 1) Nuitka 只搬它找到的几个，msvcp140_1.dll 常在构建机被漏掉，目标机若无
    #    VC++ 2015-2022 Redistributable 会直接启动失败 → 必须补齐；
    # 2) winrt 包的包数据里带了一份 14.29.30157 的 msvcp140.dll，被 Nuitka 当包数据
    #    搬进分发目录根，运行期按「exe 同目录优先」压掉系统的 14.5 系列，与
    #    msvcp140_1.dll(14.5) / vcruntime140.dll(14.4+) 版本错配（1.0.8 实机 WER：
    #    MSVCP140.dll 0xc0000005）→ 所以不再「缺失才补」，一律覆盖成 System32 版本。
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    for dll in ("msvcp140.dll", "msvcp140_1.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        src = system32 / dll
        if not src.exists():
            print(f"  WARNING: 构建机 System32 缺少 {dll}，无法校正版本")
            continue
        existed = (dist_dir / dll).exists()
        shutil.copy2(src, dist_dir / dll)
        print(f"  {dll}（{'已用 System32 版本覆盖' if existed else 'VC++ 运行库补齐'}）")


def _git_info():
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(REPO), capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        dirty = bool(subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(REPO), capture_output=True, text=True, timeout=30,
        ).stdout.strip())
        return commit, dirty
    except Exception:
        return "", False


def read_core_version() -> str:
    """读取 main/core/version.py 的 APP_VERSION（文本解析，不 import core 依赖）。"""
    if not CORE_VERSION_FILE.exists():
        sys.exit(f"缺少版本号文件：{CORE_VERSION_FILE}")
    text = CORE_VERSION_FILE.read_text(encoding="utf-8")
    match = re.search(r'APP_VERSION\s*=\s*"([^"]+)"', text)
    if not match:
        sys.exit(f"无法从 {CORE_VERSION_FILE} 解析 APP_VERSION")
    return match.group(1)


def preflight_release_check(require_dist_info: bool):
    """出包前强校验：版本单一来源一致 + 工作区干净（+ 复用已有产物时校验 build-info）。

    防「新版本号 + 旧代码」：
    - 全量构建会重建 dist，只校验源码侧（app-version.iss == core.version.APP_VERSION、git 干净）；
    - --web-only 复用已有二进制，额外要求 dist/tq-iquant/build-info.json 的
      app_version 等于当前代码版本、且 git_dirty=false，不符直接中止。
    """
    core_version = read_core_version()
    if core_version != VERSION:
        sys.exit(
            "出包中止：版本号两处不一致——packaging/app-version.iss=%s，"
            "main/core/version.py APP_VERSION=%s。请同步两处后再出包。"
            % (VERSION, core_version)
        )
    commit, dirty = _git_info()
    if dirty:
        sys.exit(
            "出包中止：工作区有未提交改动（git_dirty=true，HEAD=%s）。"
            "只允许从干净工作区出包，请先提交或还原。" % (commit or "no-git")
        )
    if not require_dist_info:
        print(f"出包前校验通过：版本 {core_version}，工作区干净")
        return
    info_path = DIST_OUT / "build-info.json"
    if not info_path.exists():
        sys.exit(
            "出包中止：缺少 %s。请先跑一次完整构建（python main\\build_package.py）。" % info_path
        )
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        sys.exit("出包中止：无法解析 %s：%s" % (info_path, exc))
    dist_version = str(info.get("app_version") or "")
    if dist_version != core_version:
        sys.exit(
            "出包中止：dist/tq-iquant 的 build-info.json 记录 app_version=%s，"
            "当前代码版本=%s——典型「新版本号 + 旧代码」。请先完整构建再出补丁包。"
            % (dist_version or "<缺失>", core_version)
        )
    if info.get("git_dirty") is not False:
        sys.exit(
            "出包中止：build-info.json 记录 git_dirty=%s，现有产物来自脏工作区，"
            "请重新完整构建。" % info.get("git_dirty")
        )
    print(f"出包前校验通过：版本 {core_version}，工作区干净，dist build-info 匹配")


def write_build_info(dist_dir: Path, mode: str):
    """分发目录内留一份构建档案：装到目标机后可直接看版本/来源，便于核对与回滚。

    --web-only 复用已有二进制：app_version / build_time / git 来源必须保留原值
    （否则旧版 exe 会配上一份写着当前版本号的档案），只追加 frontend_patch_time，
    并刷新 frontend_dist_mtime 指向本次前端产物。
    """
    index = WEB_DIST / "index.html"
    commit, dirty = _git_info()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    info = {
        "app_version": VERSION,
        "build_mode": mode,
        "build_time": now,
        "git_commit": commit,
        "git_dirty": dirty,
        "frontend_dist_mtime": (
            datetime.datetime.fromtimestamp(index.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            if index.exists() else ""
        ),
    }
    if mode == "web-only":
        info_path = dist_dir / "build-info.json"
        prev = {}
        if info_path.exists():
            try:
                prev = json.loads(info_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prev = {}
        for key in ("app_version", "build_time", "git_commit", "git_dirty"):
            if prev.get(key) is not None:
                info[key] = prev[key]
        info["frontend_patch_time"] = now
    (dist_dir / "build-info.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"  build-info.json（{info['build_mode']} / {info['app_version']} / {commit or 'no-git'}）")


def web_only():
    """只刷新前端产物：不跑 Nuitka，几秒完成；随后用 installer_web.iss 出几 MB 补丁包。"""
    preflight_release_check(require_dist_info=True)
    if not (DIST_OUT / "tq-iquant.exe").exists():
        sys.exit(f"未找到已有分发目录：{DIST_OUT}（先跑一次完整构建：python main\\build_package.py）")
    print("=== 仅刷新前端（--web-only） ===")
    copy_web(DIST_OUT)
    write_build_info(DIST_OUT, "web-only")
    print(f"\n=== 完成：{DIST_OUT}（仅前端已更新） ===")


def main():
    parser = argparse.ArgumentParser(description="Nuitka onedir 构建（默认保留导入分析缓存）")
    parser.add_argument(
        "--clean", action="store_true",
        help="清空 Nuitka 模块缓存与中间目录后全量重编（正式出包/缓存可疑时用）",
    )
    parser.add_argument(
        "--web-only", action="store_true",
        help="不跑 Nuitka，只把 web/dist 刷新进已有 dist/tq-iquant（只改前端时用）",
    )
    args = parser.parse_args()

    if args.web_only:
        web_only()
        return

    preflight_release_check(require_dist_info=False)
    # 先校验源码模板与运行配置一致，再花半小时编译；出包后还会对 dist 真产物复跑一次。
    run_config_parity(CONFIG_TEMPLATE)

    if not ENTRY.exists():
        sys.exit(f"缺少桌面入口：{ENTRY}")
    if not ICON.exists():
        sys.exit(f"缺少图标：{ICON}（先运行 packaging/icon/build_icon.py）")

    if args.clean:
        purge_nuitka_cache()
        mode = "full-clean"
    else:
        prepare_cache_dir()
        mode = "full-incremental"

    print(f"版本：{VERSION}　模式：{mode}")
    print(f"缓存：{cache_stats()}")

    venv_python = ROOT / ".venv" / "Scripts" / "python.exe"
    python_exe = str(venv_python) if venv_python.exists() else sys.executable
    print(f"Python: {python_exe}")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO / "shared") + os.pathsep + env.get("PYTHONPATH", "")
    run(nuitka_cmd(python_exe), cwd=str(ROOT), env=env)

    built = BUILD_OUT / "tq-iquant.dist"
    if not built.exists():
        candidates = list(BUILD_OUT.glob("*.dist"))
        if not candidates:
            sys.exit(f"未找到 Nuitka 产物目录：{BUILD_OUT}")
        built = candidates[0]

    if DIST_OUT.exists():
        shutil.rmtree(DIST_OUT)
    shutil.move(str(built), str(DIST_OUT))
    print(f"\n=== Nuitka 产物 -> {DIST_OUT} ===")

    copy_assets(DIST_OUT)
    write_build_info(DIST_OUT, mode)
    assert_distribution(DIST_OUT)

    size_mb = sum(f.stat().st_size for f in DIST_OUT.rglob("*") if f.is_file()) / 1024 / 1024
    print(f"\n=== 完成：{DIST_OUT}（{size_mb:.1f} MB） ===")


if __name__ == "__main__":
    main()
