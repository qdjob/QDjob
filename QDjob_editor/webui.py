"""
QDjob 配置编辑器 WebUI 启动入口。

用法（开发直跑 / 打包后均可）：
    python webui.py --host 0.0.0.0 --port 33989 --workdir /app --password xxxx

参数优先级：命令行 > 环境变量 > 默认值
环境变量：
    QDJOB_WORKDIR          工作目录（config.json / cookies / logs 所在目录）
    QDJOB_WEBUI_PASSWORD   访问口令
    QDJOB_HOST / QDJOB_PORT
    QDJOB_NO_PROMPT=1      重复启动时不弹对话框（脚本/测试用）
    QDJOB_RESOURCE_DIR     覆盖 web_static / web_templates 所在目录

特性：
    - 单实例：重复启动会检测并打开已有实例，不会静默多开
    - 启动后自动打开默认浏览器（容器/无桌面环境自动跳过）
    - 打包版在桌面环境显示系统托盘图标；托盘丢失/资源管理器重启后自动恢复
    - HTTP 服务看门狗：服务线程异常退出会自动重启
    - 静态资源内存化：长时间运行后解包目录被系统清理也不会丢 CSS
"""

import argparse
import os
import signal
import sys
import threading
import time

from core import web_config as wc

# 兼容非 UTF-8 控制台（如英文 Windows 的 cp1252）：保留原编码，仅避免编码异常
for _stream in (sys.stdout, sys.stderr):
    try:
        if _stream is not None:
            _stream.reconfigure(errors="replace", line_buffering=True)
    except Exception:  # noqa: BLE001
        pass

DEFAULT_PORT = 33989


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="QDjob 配置编辑器 WebUI")
    parser.add_argument("--host", default=os.environ.get("QDJOB_HOST", "127.0.0.1"),
                        help="监听地址（容器内建议 0.0.0.0）")
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("QDJOB_PORT", str(DEFAULT_PORT))),
                        help=f"监听端口（默认 {DEFAULT_PORT}）")
    parser.add_argument("--workdir", default=os.environ.get("QDJOB_WORKDIR", ""),
                        help="工作目录（config.json / cookies / logs 所在目录）")
    parser.add_argument("--password", default=os.environ.get("QDJOB_WEBUI_PASSWORD", ""),
                        help="访问口令（为空则使用已保存口令或不校验）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--no-tray", action="store_true", help="不启用系统托盘图标")
    parser.add_argument("--tray", action="store_true", help="强制启用系统托盘（源码调试用）")
    parser.add_argument("--no-prompt", action="store_true",
                        help="重复启动时不弹出提示对话框（直接退出）")
    parser.add_argument("--debug", action="store_true", help="使用 Flask 调试服务器（开发用）")
    return parser.parse_args(argv)


def _handle_existing(url, state, prompt, log, lifecycle, instance, open_browser=True):
    """处理「已有实例」：提示并打开界面，必要时请求恢复托盘图标。"""
    opened = False
    if prompt:
        try:
            opened = instance.prompt_open_existing(url, state, log)
        except Exception:  # noqa: BLE001
            log.exception("弹出「已在运行」提示失败")
    else:
        print(f"QDjob WebUI 已在运行：{url}")
        log.info("QDjob WebUI 已在运行：%s（--no-prompt，直接退出）", url)

    if opened and open_browser:
        token = (state or {}).get("token") or ""
        port = (state or {}).get("port")
        host = (state or {}).get("host") or "127.0.0.1"
        if token and port:
            # 让已有实例重新注册托盘图标：即使图标已经被系统清掉也能找回来
            try:
                instance.call_control(host, port, "restore", token)
            except Exception:  # noqa: BLE001
                log.exception("请求已有实例恢复托盘失败")
        # 本进程马上退出，必须同步打开浏览器，否则守护线程会被提前终止
        lifecycle.open_browser_now(url)
    return 0


def _acquire_instance(args, prompt, log, lifecycle, instance, workdir):
    """
    获取单实例锁；若已有实例在运行则处理提示并返回 (None, 退出码)。
    返回 (guard, 0) 表示可以继续启动。
    """
    last_state = {}
    for attempt in range(1, 4):
        prior = instance.read_state()
        if prior:
            last_state = prior
        handoff = bool(prior.get("handoff")) and prior.get("pid") != os.getpid()
        if handoff and not instance.pid_alive(prior.get("pid")):
            # 上一次重启交接没有完成（旧进程已退出），清理状态后正常启动
            instance.clear_state(prior.get("pid"))
            handoff = False
        guard = instance.InstanceGuard(workdir)
        if guard.acquire(timeout=25.0 if handoff else 0.8):
            instance.register_guard(guard)
            return guard, 0

        log.info("单实例锁已被占用（第 %s 次检测），尝试连接已有实例", attempt)
        if not last_state:
            last_state = instance.wait_for_state(instance.MAX_STATE_WAIT)

        # 优先使用状态文件中的地址探测
        health = None
        if last_state:
            health = instance.probe_health(
                last_state.get("host") or args.host, last_state.get("port")
            )
        if health is None:
            health = instance.probe_health(args.host, args.port)

        if health is not None:
            port = (last_state or {}).get("port") or args.port
            url = (last_state or {}).get("url") or instance.make_url(args.host, port)
            return None, _handle_existing(
                url, last_state, prompt, log, lifecycle, instance
            )

        # 有状态文件且进程还在，但页面无响应：询问是否结束残留进程
        pid = (last_state or {}).get("pid")
        if pid and instance.pid_alive(pid):
            if prompt and instance.prompt_restart_stale(last_state, log):
                if instance.terminate_stale(last_state):
                    log.info("已结束无响应的残留进程 PID %s", pid)
                    instance.wait_for_exit(pid, 8.0)
                    instance.clear_state(pid)
                    continue
                instance.fatal(
                    f"无法结束残留进程（PID {pid}），请手动在任务管理器中结束后再启动。",
                    log,
                )
                return None, 1
            log.warning("已有进程（PID %s）但服务无响应，未自动结束", pid)
            return None, 1

        # 状态文件已失效，清掉后重试获取锁（可能是另一个实例启动失败后退出）
        if last_state:
            instance.clear_state(last_state.get("pid"))
            last_state = {}
        log.warning("未获取到单实例锁，但已有实例无响应，稍后重试")
        time.sleep(0.5)
        continue

    instance.fatal("检测到已有实例但无法接管，请查看 logs/webui.log 后重试。", log)
    return None, 1


def _restart_args_for(workdir):
    """生成重启参数：把 --workdir 规范为绝对路径，确保重启后仍使用同一工作目录。"""
    raw = list(sys.argv[1:])
    result = []
    has_workdir = False
    index = 0
    while index < len(raw):
        item = raw[index]
        if item == "--workdir" and index + 1 < len(raw):
            result.extend(["--workdir", workdir])
            has_workdir = True
            index += 2
            continue
        if item.startswith("--workdir="):
            result.append("--workdir=" + workdir)
            has_workdir = True
            index += 1
            continue
        result.append(item)
        index += 1
    if not has_workdir:
        result.extend(["--workdir", workdir])
    return result


def main(argv=None):
    args = parse_args(argv)

    import app_info
    from runtime import instance, lifecycle, run_manager, tray, webui_log

    launch_cwd = os.getcwd()
    lifecycle.set_launch_cwd(launch_cwd)
    workdir = os.path.abspath(args.workdir) if args.workdir else launch_cwd

    # 记录重启参数与程序路径（必须在 chdir 之前，否则相对路径会跟着工作目录变化）
    restart_args = _restart_args_for(workdir)
    if run_manager.is_compiled():
        # 单文件 exe 下优先使用用户实际启动的路径（sys.argv[0]），
        # 避免某些打包方式下 sys.executable 指向临时解包路径。
        launcher = os.path.abspath(sys.argv[0]) if sys.argv and os.path.isfile(sys.argv[0]) else os.path.abspath(sys.executable)
        program_path = launcher
        lifecycle.set_restart_args([launcher] + restart_args)
    else:
        program_path = os.path.abspath(sys.argv[0])
        lifecycle.set_restart_args([sys.executable, program_path] + restart_args)

    os.makedirs(workdir, exist_ok=True)
    os.chdir(workdir)
    wc.set_workdir(workdir)
    wc.ensure_dirs()
    wc.migrate_state()
    instance.init(workdir)

    # 工作目录确定之后再初始化日志，确保 logs/webui.log 落在工作目录里
    log = webui_log.get_logger()

    log.info("=" * 56)
    log.info("QDjob WebUI %s 启动，工作目录：%s", app_info.VERSION, workdir)

    prompt = (not args.no_prompt) and os.environ.get("QDJOB_NO_PROMPT") != "1"
    guard, code = _acquire_instance(args, prompt, log, lifecycle, instance, workdir)
    if guard is None:
        return code

    # 清理不属于当前进程的陈旧状态（例如旧版本没有单实例锁时留下的文件）
    prior = instance.read_state()
    old_pid = (prior or {}).get("pid")
    if old_pid and old_pid != os.getpid() and not instance.pid_alive(old_pid):
        instance.clear_state(old_pid)

    compiled = run_manager.is_compiled()
    desktop = lifecycle.is_desktop_capable()
    host = args.host

    try:
        port, existing = instance.choose_port(
            host, args.port, allow_fallback=(compiled and desktop)
        )
    except Exception as e:  # noqa: BLE001
        log.exception("端口检测失败")
        instance.fatal(f"端口检测失败：{e}", log)
        guard.release()
        return 1

    if existing is not None:
        # 端口上已经有一个 QDjob WebUI（可能来自另一个工作目录）
        url = instance.make_url(host, port)
        instance.release_current_guard()
        return _handle_existing(url, prior, prompt, log, lifecycle, instance)

    if not instance.port_free(host, port):
        instance.fatal(
            f"端口 {port} 已被其它程序占用，且没有可用的备选端口。\n"
            "请关闭占用该端口的程序，或使用 --port 指定其它端口。",
            log,
        )
        guard.release()
        return 1
    if int(port) != int(args.port):
        log.warning("端口 %s 已被占用，已自动改用备选端口 %s", args.port, port)

    # 在切换工作目录之后再导入应用，确保日志/配置路径基于 workdir
    try:
        from webapp.web_editor import create_app

        app = create_app(workdir=workdir, password=args.password)
        log.info(
            "已加载静态资源 %s 个、页面模板 %s 个（内存副本，解包目录被清理也不影响页面）",
            app.config.get("STATIC_ASSET_COUNT", 0),
            app.config.get("TEMPLATE_COUNT", 0),
        )
    except Exception as e:  # noqa: BLE001
        log.exception("WebUI 初始化失败")
        instance.fatal(
            f"WebUI 初始化失败：{e}\n\n详细日志：{os.path.join(wc.logs_dir(), 'webui.log')}",
            log,
        )
        guard.release()
        return 1

    runtime = instance.ServerRuntime(app, host, port, debug=args.debug, log=log)
    runtime.start()
    if not runtime.wait_ready(30.0):
        detail = f"：{runtime.error}" if runtime.error else ""
        instance.fatal(
            f"WebUI 服务启动失败{detail}\n\n"
            f"详细日志：{os.path.join(wc.logs_dir(), 'webui.log')}",
            log,
        )
        runtime.stop()
        guard.release()
        return 1

    url = instance.make_url(host, port)
    instance.write_state(
        host=host, port=port, url=url, version=app_info.VERSION, exe=program_path
    )

    auth_source = app.config.get("AUTH_SOURCE", "none")
    qdjob_cmd = run_manager.describe_qdjob_command()
    banner = "\n".join([
        "=" * 56,
        f" QDjob 配置编辑器 WebUI  {app_info.VERSION}",
        f" 作者: {app_info.AUTHOR}    项目: {app_info.PROJECT}",
        f" 工作目录: {workdir}",
        f" 访问地址: {url}",
        f" 访问口令: {'已启用' if auth_source != 'none' else '未设置'}",
        f" QDjob: {qdjob_cmd or '未找到（手动执行功能不可用）'}",
        "=" * 56,
    ])
    print(banner)
    for line in banner.splitlines():
        log.info(line)

    use_tray = desktop and not args.no_tray and (compiled or args.tray)
    quit_event = threading.Event()

    if use_tray:
        tray.start(
            f"{app_info.PROJECT} 配置编辑器",
            url,
            on_quit=quit_event.set,
            on_restart=lifecycle.restart_process,
            notify_on_start=compiled,
        )
    else:
        log.info("未启用系统托盘（--no-tray / 非桌面环境 / 源码模式且未加 --tray）")

    if desktop and not args.no_browser:
        lifecycle.open_browser(url)

    def _on_signal(signum, _frame):
        log.info("收到退出信号 %s，准备关闭 WebUI", signum)
        quit_event.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    exit_code = 0
    try:
        while not quit_event.wait(0.5):
            if runtime.failed:
                message = (
                    "WebUI 的 HTTP 服务连续异常退出，已停止自动重启。\n\n"
                    f"请查看日志：{os.path.join(wc.logs_dir(), 'webui.log')}\n"
                    "然后重新启动程序。"
                )
                log.error("WebUI HTTP 服务已停止，准备退出")
                tray.notify("WebUI 服务已停止，请查看 logs/webui.log", error=True)
                instance.fatal(message, log)
                exit_code = 1
                break
    except KeyboardInterrupt:
        log.info("收到 Ctrl+C，准备退出")
    finally:
        log.info("正在关闭 WebUI ...")
        try:
            tray.stop()
        except Exception:  # noqa: BLE001
            log.exception("关闭托盘失败")
        try:
            runtime.stop()
        except Exception:  # noqa: BLE001
            log.exception("关闭 HTTP 服务失败")
        instance.clear_state(os.getpid())
        guard.release()
        log.info("WebUI 已退出")

    return exit_code


if __name__ == "__main__":
    exit_code = main()
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    # 避免非守护线程/第三方库让进程「退而不出」，在任务管理器中残留
    os._exit(exit_code or 0)
