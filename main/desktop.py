"""桌面壳启动器（打包版入口）。

行为：
1. 解析可写根目录（安装目录不可写时回落 %LOCALAPPDATA%\\创懿基金量化投资平台），
   首次启动从 config.template.yaml 生成 config.yaml，并切换工作目录到该根目录
   （config.yaml 里的相对路径 data/dev.db、data/ths 都以此为准）。
2. 单实例：先按 ``data/runtime/server.json`` + ``/health`` 找已运行的后端（端口
   动态，8888~8898，不硬编码）；没有就持 ``data/runtime/server.lock`` 自起后端。
   已有实例在跑时本进程只开界面，关窗口不杀后端（后端可能是自愈子进程）。
3. 后台线程启动 uvicorn，等待 ``/health`` 就绪。
4. 优先用 pywebview + WebView2 开原生窗口；WebView2 缺失/CLR 加载失败时
   **自动回退默认浏览器**（验收底线：不允许因此启动失败）。
5. 窗口关闭 → 通知 uvicorn 退出；浏览器模式下由前端心跳/关闭探针负责退出
   （core.services.auto_shutdown），进程本身驻留等待。

命令行（打包版与源码版一致）：
- 默认（双击）：单进程，后端 + 界面；
- ``--supervise``：自愈父进程（``core/supervisor.py``），常驻探活并重启子进程；
- ``--serve``：仅后端子进程（由父进程拉起，自动加 ``TQ_SUPERVISED=1``）；
- ``--no-supervise``：显式保持默认单进程（调试用，行为与不带参数一致）。
"""
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

APP_TITLE = "创懿基金量化投资平台"

logger = logging.getLogger("desktop")


def _setup_basic_logging() -> None:
    """uvicorn 起来前先把启动信息落到 stderr（打包版无控制台时仅内存）。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _healthy(url: str, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(url + "/health", timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError):
        return False


def _start_server(port: int):
    """起 uvicorn 线程；``TQ_BOUND_PORT`` 供 lifespan 写 server.json / /health。"""
    os.environ["TQ_BOUND_PORT"] = str(port)
    import uvicorn

    from core.main import app

    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_config=None, access_log=False
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()
    return server, thread


def _wait_ready(url: str, timeout: float = 180.0) -> bool:
    # 首次安装可能先导入条件选股种子（约 1 分钟），等待窗口相应放宽。
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _healthy(url):
            return True
        time.sleep(0.25)
    return False


def _initial_window_size() -> tuple:
    """按屏幕工作区推算初始窗口尺寸，避免在小尺寸笔记本上超出可视区。

    返回 (宽, 高)。工作区读取失败时回退 1440×900（与原行为一致）。
    """
    try:
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        # SPI_GETWORKAREA：不含任务栏的桌面工作区（像素）
        ok = ctypes.windll.user32.SystemParametersInfoW(
            0x0030, 0, ctypes.byref(rect), 0
        )
        if ok:
            screen_w = rect.right - rect.left
            screen_h = rect.bottom - rect.top
        else:
            screen_w = ctypes.windll.user32.GetSystemMetrics(0)
            screen_h = ctypes.windll.user32.GetSystemMetrics(1)
    except Exception:  # noqa: BLE001 — 非 Windows/API 异常直接回退默认尺寸
        return 1440, 900
    if screen_w <= 0 or screen_h <= 0:
        return 1440, 900
    width = max(900, min(1440, int(screen_w * 0.96)))
    height = max(600, min(900, int(screen_h * 0.94)))
    return width, height


def _open_window(url: str) -> bool:
    """pywebview 原生窗口；任何失败都返回 False 交由浏览器回退。"""
    try:
        import webview
    except Exception:  # noqa: BLE001 — 依赖缺失/CLR 加载失败都走回退
        logger.exception("pywebview 导入失败，回退默认浏览器")
        return False
    try:
        width, height = _initial_window_size()
        # min_size 略小于初始尺寸：布局在 ≤1100px 宽已切抽屉+表格内滚动，
        # 窗口最小 900×600 不会小于布局最小可用宽度
        webview.create_window(
            APP_TITLE, url, width=width, height=height, min_size=(900, 600)
        )
        webview.start()
        return True
    except Exception:  # noqa: BLE001
        logger.exception("WebView2 窗口启动失败，回退默认浏览器")
        return False


def _run_ui(url: str, server) -> int:
    """打开界面并等待退出；``server is None`` 表示复用已有后端，不拥有其生命周期。"""
    force_browser = "--browser" in sys.argv or os.environ.get("TQ_BROWSER") == "1"
    no_open = "--no-open" in sys.argv  # 仅自检/冒烟用：只起后端，不开界面

    if no_open:
        if server is None:
            logger.info("（--no-open）复用的是已运行实例，本进程直接退出：%s", url)
            return 0
        logger.info("已跳过界面打开（--no-open），后端运行中：%s", url)
        while not server.should_exit:
            time.sleep(0.5)
        return 0

    opened = False if force_browser else _open_window(url)
    if not opened:
        webbrowser.open(url)
        logger.info("已用默认浏览器打开 %s（关闭窗口后进程自动退出）", url)
        if server is None:
            # 复用已有实例（可能是 --supervise 的子进程）：关窗口不杀它
            return 0
        while not server.should_exit:
            time.sleep(0.5)
        return 0

    # 原生窗口已关闭：只停自己起的后端，复用的实例交给其监督进程
    if server is not None:
        server.should_exit = True
        time.sleep(0.5)
    return 0


def _wait_for_instance(timeout: float):
    """另一个实例正在启动时，等它写出 server.json 并通过 /health。"""
    from core import runtime

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = runtime.find_running_instance(timeout=0.3)
        if found:
            return found
        time.sleep(1.0)
    return None


def _drop_shadow_packages() -> None:
    """清掉与 vendored 同名的顶层包，避免 vendored 代码被平台包抢占。

    2026-12-01 实机日志实证（``D:\\创懿基金量化投资平台\\logs\\startup_error.log``）：
    ``--py-subproc main.py reconcile`` 在**同一个进程**里 ``runpy.run_path``，而平台
    早已把 ``core`` 加载成平台包，vendored 的 ``from core.chan import week_trend``
    于是命中平台 ``core`` → ``ImportError: cannot import name 'week_trend' from
    'core.chan' (…\\core\\chan\\__init__.py)``；信号计算侧则是 ``ModuleNotFoundError:
    No module named 'core.indicators'``。两者同一根因：命名空间串包。
    ``--py-subproc`` 是一次性解释器进程（跑完即退出，不回到平台），故清理安全。
    注意：清 ``sys.modules`` 只解决「已被导入」的情形；封装态下 Nuitka 的内置模块
    表位于 ``sys.meta_path`` 且排在 ``PathFinder`` 之前，所以 vendored 入口还必须经
    ``core.chan.subproc.vendor_command`` 的引导脚本把同名顶层包重新指向 vendor。
    """
    shadowed = ("core", "data", "strategy", "backtest")
    for name in [n for n in list(sys.modules)
                 if n.split(".")[0] in shadowed]:
        sys.modules.pop(name, None)


def _run_python_subprocess(argv: list) -> int:
    """封装态下把本程序当 Python 解释器用（缠论等模块的子进程入口）。

    签名等价于 ``python <args...>``：支持 ``script.py``（推荐）、``-c CODE``、
    ``-m MODULE``。封装态下 ``-c``/``-m`` 会被 Nuitka 的 self-execution 保护在
    进入本函数之前拦下，所以生产路径一律走「临时脚本 + 脚本路径」。
    必须最先分派：否则子进程参数被桌面壳忽略，会像用户实测那样「再拉起一个
    平台主窗口」（点缠论复盘后主窗口里套出第二个实例）。源码态不会走到这里。
    """
    import runpy

    # 本进程就是安装目录里的 exe：把打包身份显式带进解释器状态。Nuitka 不设
    # sys.frozen，而下面会把 sys.argv[0] 改成脚本路径，is_frozen_app() 于是误判成
    # 源码态 → 子进程里再起 python 子进程时会用不存在的 <安装目录>\python.exe
    #（2026-12-01 实机验证：WinError 2 系统找不到指定的文件）。
    if (os.path.splitext(str(argv[0]))[1].lower() == ".exe"
            and not hasattr(sys, "frozen")):
        sys.frozen = True

    rest = argv[argv.index("--py-subproc") + 1:]
    if not rest:
        sys.stderr.write("--py-subproc 缺少参数\n")
        return 2
    head, tail = rest[0], rest[1:]
    saved = sys.argv
    try:
        if head == "-c":
            if not tail:
                sys.stderr.write("--py-subproc -c 缺少代码\n")
                return 2
            _drop_shadow_packages()
            sys.argv = ["-c", *tail[1:]]
            exec(compile(tail[0], "<string>", "exec"),
                 {"__name__": "__main__", "__file__": "<string>"})
        elif head == "-m":
            if not tail:
                sys.stderr.write("--py-subproc -m 缺少模块名\n")
                return 2
            _drop_shadow_packages()
            sys.argv = [tail[0], *tail[1:]]
            runpy.run_module(tail[0], run_name="__main__", alter_sys=True)
        else:
            script = os.path.abspath(head)
            if not os.path.isfile(script):
                sys.stderr.write(f"--py-subproc 脚本不存在：{script}\n")
                return 2
            _drop_shadow_packages()
            sys.argv = [script, *tail]
            sys.path.insert(0, os.path.dirname(script))
            runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        if exc.code is None:
            return 0
        return exc.code if isinstance(exc.code, int) else 1
    finally:
        sys.argv = saved
    return 0


def _looks_like_python_argv(argv: list) -> bool:
    """参数是否形如 python 命令行（``-c`` / ``-m`` / ``xxx.py``）。"""
    if not argv:
        return False
    head = argv[0]
    return head in ("-c", "-m") or head.lower().endswith(".py")


def main() -> int:
    # 封装态下本 exe 兼作 Python 解释器（缠论子进程），优先分派，绝不进桌面壳
    if "--py-subproc" in sys.argv:
        return _run_python_subprocess(sys.argv)

    from core.config import is_frozen_app

    # 兜底：任何遗留的「用 sys.executable 起 python 子进程」写法，在封装态都会
    # 被识别成 python 调用并就地分派，避免再套出一个平台主窗口。
    if is_frozen_app() and _looks_like_python_argv(sys.argv[1:]):
        logger.warning("检测到 python 式子进程参数，按解释器分派：%s", sys.argv[1:])
        return _run_python_subprocess([sys.argv[0], "--py-subproc", *sys.argv[1:]])

    # 自愈模式与后端子进程模式交给 supervisor（同一条源码/打包路径）
    if "--supervise" in sys.argv or "--serve" in sys.argv:
        from core.supervisor import main as supervisor_main

        return supervisor_main(sys.argv[1:])

    _setup_basic_logging()

    os.environ.setdefault("PYTHONUTF8", "1")
    from core import runtime
    from core.config import app_root, ensure_config

    root = app_root()
    (root / "data").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    cfg_path = ensure_config()
    os.chdir(root)  # config.yaml 内的相对路径（data/dev.db、data/ths）以此为准
    logger.info("数据目录：%s", root)
    logger.info("配置文件：%s", cfg_path)

    running = runtime.find_running_instance()
    if running:
        port = int(running["port"])
        url = f"http://127.0.0.1:{port}"
        logger.info(
            "检测到已在运行的后端：%s（pid=%s，版本=%s），直接复用",
            url, running.get("pid"), running.get("version"))
        return _run_ui(url, None)

    # 单实例：拿不到 server.lock 说明另一个后端正在启动/正在服务
    lock = runtime.InstanceLock(runtime.server_lock_path())
    server = None
    if not lock.acquire():
        logger.warning("另一个后端实例正在启动（server.lock 被占用），等待其就绪…")
        found = _wait_for_instance(60.0)
        if not found:
            logger.error("等待另一个实例就绪超时（60s），请查看 logs/core.log")
            return 3
        url = f"http://127.0.0.1:{int(found['port'])}"
        logger.info("已连接到就绪的实例：%s（pid=%s）", url, found.get("pid"))
        return _run_ui(url, None)

    try:
        # 首启前置门禁：数据库版本不兼容 / 升级快照校验失败时在这里直接报错退出，
        # 不用等 uvicorn 60 秒超时（打包版无控制台，back-end 失败只留日志）。
        code = _run_db_preflight()
        if code != 0:
            return code
        port = runtime.pick_port()
        url = f"http://127.0.0.1:{port}"
        server, _thread = _start_server(port)
        if not _wait_ready(url):
            logger.error("后端 60s 内未就绪，请查看 logs/core.log")
            server.should_exit = True
            return 2
        logger.info("后端就绪：%s", url)
        return _run_ui(url, server)
    finally:
        if server is not None:
            server.should_exit = True
        runtime.clear_server_info(os.getpid())
        lock.release()


def _run_db_preflight() -> int:
    """起 uvicorn 前先跑数据库门禁 + 迁移（失败立即报错，不白等 60 秒）。

    返回 0 表示可继续；``EXIT_DB_INCOMPATIBLE``（4）表示数据库版本/升级校验
    明确拒绝启动，其余异常照旧抛出（由顶层写 startup_error.log）。
    """
    from core.db import init_db
    from core.db_upgrade import (
        EXIT_DB_INCOMPATIBLE, DatabaseVersionError, UpgradeVerificationError,
    )

    try:
        init_db()
    except (DatabaseVersionError, UpgradeVerificationError) as exc:
        path = _write_startup_error(exc)
        sys.stderr.write(f"数据库版本/升级校验未通过：{exc}\n")
        if path:
            sys.stderr.write(f"详情见 {path}\n")
            logger.error("数据库版本/升级校验未通过，详情见 %s", path)
        return EXIT_DB_INCOMPATIBLE
    return 0


def _startup_error_paths() -> list:
    """启动异常日志的候选根目录：可写根目录 → exe 所在目录 → 系统临时目录。"""
    from pathlib import Path

    bases = []
    try:
        from core.config import app_root
        bases.append(app_root())
    except Exception:  # noqa: BLE001 — 配置层自身坏了就退到下一候选
        pass
    try:
        bases.append(Path(sys.argv[0]).resolve().parent)
    except Exception:  # noqa: BLE001
        pass
    import tempfile
    bases.append(Path(tempfile.gettempdir()))
    return bases


def _write_startup_error(exc: BaseException) -> str:
    """把未捕获的启动异常写进 ``<root>/logs/startup_error.log``。

    打包版是 ``--windows-console-mode=disable``，没有可写的 stderr：未捕获异常在
    输出阶段会崩在 CRT 里（WER 表现为 MSVCP140.dll 0xc0000005），用户只看到进程
    静默消失、什么都查不到。这里保证任何启动异常都留一份可读的落盘记录。
    返回写成功的路径（全部失败返回空串）。
    """
    import traceback

    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    body = (
        "\n===== 启动失败 %s =====\nargv: %s\ncwd: %s\n\n%s\n"
        % (time.strftime("%Y-%m-%d %H:%M:%S"), sys.argv, os.getcwd(), detail)
    )
    for base in _startup_error_paths():
        path = base / "logs" / "startup_error.log"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(body)
            return str(path)
        except OSError:
            continue
    return ""


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 — 兜底：绝不允许静默崩溃
        import traceback

        path = _write_startup_error(exc)
        # stderr 里也带上 traceback 末行：父进程只能看到退出码与 stderr，
        # 只写「详情见日志」会让上游报「退出码 1，启动失败」而查不到原因。
        last = "".join(traceback.format_exception_only(type(exc), exc)).strip().splitlines()
        sys.stderr.write(f"启动失败：{last[-1] if last else type(exc).__name__}\n")
        if path:
            sys.stderr.write(f"详情见 {path}\n")
            logger.error("启动失败，详情见 %s", path)
        sys.exit(1)
