"""
生命周期控制：打开浏览器、进程重启、桌面环境判定。

这些能力与运行环境相关（Docker / 无桌面 Linux 不适用），集中在此便于复用。
"""

import os
import platform
import subprocess
import sys
import threading
import time
import webbrowser

_RESTART_ARGS = None
_LAUNCH_CWD = None


def set_restart_args(args):
    """由入口程序在切换工作目录前设置，用于后续重启进程。"""
    global _RESTART_ARGS
    _RESTART_ARGS = list(args)


def set_launch_cwd(path):
    """记录程序启动时的目录；重启时以此作为新进程的 cwd。"""
    global _LAUNCH_CWD
    _LAUNCH_CWD = os.path.abspath(path)


def is_docker():
    if os.environ.get("QDJOB_CRON_FILE"):
        return True
    if os.path.exists("/.dockerenv"):
        return True
    try:
        with open("/proc/1/cgroup", "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        return ("docker" in content) or ("kubepods" in content)
    except OSError:
        return False


def has_display():
    """是否存在可用于图形界面的桌面会话。"""
    if platform.system() != "Linux":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def is_desktop_capable():
    """是否适合打开浏览器 / 显示托盘（容器与无桌面环境返回 False）。"""
    return (not is_docker()) and has_display()


def open_browser(url, delay=1.2):
    """延迟打开默认浏览器（非阻塞）。"""
    def _open():
        time.sleep(delay)
        open_browser_now(url)
    threading.Thread(target=_open, daemon=True).start()


def open_browser_now(url):
    """立即打开默认浏览器（用于即将退出的进程，避免守护线程被提前终止）。"""
    try:
        webbrowser.open(url)
        return True
    except Exception:  # noqa: BLE001
        return False


def _restart_command():
    if _RESTART_ARGS:
        return list(_RESTART_ARGS)
    # 兜底：源码 sys.argv[0] 为脚本；打包 sys.executable 为可执行文件
    if getattr(sys, "frozen", False):
        return [sys.executable] + sys.argv[1:]
    return [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]


def get_restart_args():
    """返回重启命令（列表），供在线更新等场景复用。"""
    return _restart_command()


def restart_process(delay=0.8):
    """
    延迟重启当前进程（非阻塞）。

    与旧的 os.execv 不同，这里显式启动新进程并做「交接」：
      - 先把运行状态标记为 handoff，让新进程知道是正常重启，不要弹「已在运行」；
      - 再启动新进程，随后释放单实例锁并退出。
    这样修改访问口令后的自动重启在单实例机制下也能正常工作。
    """
    def _restart():
        time.sleep(delay)
        args = _restart_command()
        try:
            from runtime import instance

            instance.mark_handoff()
        except Exception:  # noqa: BLE001
            pass

        try:
            creationflags = 0
            if platform.system() == "Windows":
                # 源码运行时若带控制台，让新进程独立于旧控制台
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            child = subprocess.Popen(
                args,
                cwd=_LAUNCH_CWD or os.getcwd(),
                close_fds=True,
                creationflags=creationflags,
            )
        except Exception:  # noqa: BLE001
            _revert_handoff()
            return

        # 新进程若立刻退出（例如参数错误），说明重启失败，继续提供旧服务
        try:
            code = child.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            code = None
        if code is not None:
            _revert_handoff()
            return

        # 释放锁并退出；新进程会短暂重试获取锁
        try:
            from runtime import instance

            instance.release_current_guard()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)

    threading.Thread(target=_restart, name="qdjob-restart", daemon=True).start()


def _revert_handoff():
    """重启失败时撤销 handoff 标记，让旧进程继续正常服务。"""
    try:
        from runtime import instance

        state = instance.read_state()
        if state.get("handoff"):
            state["handoff"] = False
            instance._atomic_write_json(instance.state_path(), state)
    except Exception:  # noqa: BLE001
        pass
