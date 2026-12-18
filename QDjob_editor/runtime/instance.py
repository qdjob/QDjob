"""
WebUI 单实例、运行状态与 HTTP 服务运行时。

解决的问题：
1. 重复启动：同一工作目录只允许一个 WebUI 实例。再次双击 exe 时不再静默开启
   新进程，而是检测已有实例、提示并打开已有界面（即使托盘图标丢失也能找回）。
2. 残留进程：如果状态文件指向的进程仍在但 HTTP 无响应，提供「结束旧进程并重启」。
3. 端口占用：默认端口被其它程序占用时，打包桌面版会自动顺延到备选端口并提示。
4. HTTP 服务看门狗：waitress/Flask 服务线程异常退出时自动重启，避免
   「托盘还在 / 进程还在，但页面打不开」。
5. 自动重启握手：修改访问口令后重启时，新进程会等待旧进程释放单实例锁，
   不会误报「已经在运行」。
"""

import ctypes
import hashlib
import json
import os
import platform
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from ctypes import wintypes as wt

from core import web_config as wc

SYSTEM = platform.system()

STATE_FILE = "webui_state.json"
LOCK_FILE = "webui.lock"
LEGACY_LOCK_FILE = ".qdjob_webui.lock"
HEALTH_PATH = "/api/health"
CONTROL_HEADER = "X-QDjob-Control"
APP_ID = "qdjob-webui"

MAX_STATE_WAIT = 6.0

_WORKDIR = None
_CONTROL_TOKEN = ""
_PID = os.getpid()
_MUTEX_HANDLE = None  # 保持引用，进程存活期间不释放
_ACTIVE_GUARD = None  # 当前进程持有的 InstanceGuard（重启交接时用）

_mutex_lock = threading.RLock()


# ==================== 基础信息 ====================
def init(workdir):
    """设置工作目录并生成本次运行的控制令牌。"""
    global _WORKDIR, _CONTROL_TOKEN
    with _mutex_lock:
        _WORKDIR = os.path.abspath(workdir)
        if not _CONTROL_TOKEN:
            _CONTROL_TOKEN = secrets.token_hex(16)
    return _CONTROL_TOKEN


def workdir():
    with _mutex_lock:
        if _WORKDIR:
            return _WORKDIR
    return os.path.abspath(os.getcwd())


def control_token():
    with _mutex_lock:
        return _CONTROL_TOKEN


def process_id():
    return _PID


def _p(name):
    return os.path.join(workdir(), name)


def state_path():
    return wc.state_path(STATE_FILE, ".qdjob_webui_state.json")


def lock_path():
    return wc.state_path(LOCK_FILE)



# ==================== 运行状态文件 ====================
def read_state():
    """读取运行状态；不存在或损坏返回 {}。"""
    try:
        with open(state_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(host, port, url, version, exe=None):
    """原子写入运行状态（含控制令牌，供二次启动的进程调用恢复接口）。"""
    data = {
        "pid": _PID,
        "exe": os.path.abspath(exe or (sys.executable if getattr(sys, "frozen", False)
                                       else sys.argv[0])),
        "host": host,
        "port": int(port),
        "url": url,
        "version": version,
        "token": control_token(),
        "started": time.time(),
        "handoff": False,
    }
    _atomic_write_json(state_path(), data)
    return data


def clear_state(pid=None):
    """删除状态文件；指定 pid 时仅在该状态确实属于它时删除。"""
    state = read_state()
    if pid is not None and state.get("pid") not in (None, pid):
        return
    try:
        os.remove(state_path())
    except OSError:
        pass


def mark_handoff():
    """
    标记「当前进程即将重启」。新进程看到 handoff 后会等待旧进程释放单实例锁，
    而不是弹出「已经在运行」。
    """
    state = read_state()
    if not state or state.get("pid") != _PID:
        state = {
            "pid": _PID,
            "exe": os.path.abspath(sys.executable if getattr(sys, "frozen", False)
                                   else sys.argv[0]),
            "host": "",
            "port": 0,
            "url": "",
            "version": "",
            "started": time.time(),
        }
    state["handoff"] = True
    state["handoff_at"] = time.time()
    state["token"] = control_token()
    _atomic_write_json(state_path(), state)


def _atomic_write_json(path, data):
    import tempfile

    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_instance_", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ==================== 单实例锁 ====================
def _mutex_name(path=None):
    target = path or workdir()
    digest = hashlib.sha1(
        os.path.normcase(os.path.abspath(target)).encode("utf-8", errors="replace")
    ).hexdigest()[:16]
    return f"Local\\QDjob-WebUI-{digest}"


class InstanceGuard:
    """跨平台单实例锁：Windows 用命名互斥体，其它平台用文件锁。"""

    def __init__(self, workdir_path=None):
        self._path = workdir_path or workdir()
        self._handle = None
        self._fd = None
        self._held = False
        self._lock = threading.RLock()

    # -- 内部实现 --
    def _try_windows(self):
        global _MUTEX_HANDLE
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CreateMutexW.argtypes = [
                ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p
            ]
            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, False, _mutex_name(self._path))
            if not handle:
                return False
            ERROR_ALREADY_EXISTS = 183
            if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
                return False
            self._handle = handle
            _MUTEX_HANDLE = handle
            return True
        except Exception:  # noqa: BLE001
            return False

    def _lock_file(self, path):
        import fcntl

        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        return fd

    def _new_lock_path(self):
        try:
            if os.path.abspath(self._path) == os.path.abspath(wc.get_workdir()):
                return wc.state_path(LOCK_FILE)
        except Exception:  # noqa: BLE001
            pass
        directory = os.path.join(self._path, wc.STATE_DIR)
        os.makedirs(directory, exist_ok=True)
        return os.path.join(directory, LOCK_FILE)

    def _try_posix(self):
        try:
            # 新锁文件位于 .qdjob/ 内
            fd = self._lock_file(self._new_lock_path())
            if fd is None:
                return False
            # 兼容旧版本仍使用根目录锁文件的情况：旧进程还在时不能启动新实例。
            legacy_path = os.path.join(self._path, LEGACY_LOCK_FILE)
            if os.path.exists(legacy_path):
                legacy_fd = self._lock_file(legacy_path)
                if legacy_fd is None:
                    os.close(fd)
                    return False
                # 旧进程已退出：删除旧锁文件，避免继续散落在根目录
                try:
                    os.remove(legacy_path)
                except OSError:
                    pass
                try:
                    os.close(legacy_fd)
                except OSError:
                    pass
            self._fd = fd
            return True
        except Exception:  # noqa: BLE001
            return False

    def _try_acquire(self):
        if SYSTEM == "Windows":
            return self._try_windows()
        return self._try_posix()

    # -- 对外接口 --
    def acquire(self, timeout=0.0):
        """
        尝试获取锁；timeout>0 时在超时前反复重试（用于自动重启握手）。
        返回是否成功。
        """
        with self._lock:
            if self._held:
                return True
            deadline = time.time() + max(0.0, timeout)
            while True:
                if self._try_acquire():
                    self._held = True
                    return True
                if time.time() >= deadline:
                    return False
                time.sleep(0.3)

    def release(self):
        """释放锁（正常退出或重启交接时调用）。"""
        global _MUTEX_HANDLE
        with self._lock:
            if not self._held:
                return
            try:
                if SYSTEM == "Windows" and self._handle:
                    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                    kernel32.CloseHandle(ctypes.c_void_p(self._handle))
                    _MUTEX_HANDLE = None
                elif self._fd is not None:
                    import fcntl

                    try:
                        fcntl.flock(self._fd, fcntl.LOCK_UN)
                    finally:
                        os.close(self._fd)
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._handle = None
                self._fd = None
                self._held = False

    @property
    def held(self):
        return self._held


def register_guard(guard):
    """记录当前进程持有的单实例锁，供重启流程释放。"""
    global _ACTIVE_GUARD
    with _mutex_lock:
        _ACTIVE_GUARD = guard


def release_current_guard():
    """重启/退出前释放单实例锁，避免新进程误判「已在运行」。"""
    global _ACTIVE_GUARD
    with _mutex_lock:
        guard = _ACTIVE_GUARD
        _ACTIVE_GUARD = None
    if guard is not None:
        try:
            guard.release()
        except Exception:  # noqa: BLE001
            pass


# ==================== 进程 / 端口 / HTTP 探测 ====================
def pid_alive(pid):
    """判断 PID 是否仍存活（含僵尸态判断）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if SYSTEM == "Windows":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]
            kernel32.WaitForSingleObject.restype = wt.DWORD
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.OpenProcess(
                SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                return False
            try:
                WAIT_TIMEOUT = 0x00000102
                return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _probe_host(host):
    if not host or host in ("0.0.0.0", "::", "[::]"):
        return "127.0.0.1"
    return host


def make_url(host, port):
    return f"http://{_probe_host(host)}:{int(port)}"


def probe_health(host, port, timeout=1.5):
    """请求 /api/health；返回 data（dict）表示是 QDjob WebUI，否则 None。"""
    if not port:
        return None
    url = f"http://{_probe_host(host)}:{int(port)}{HEALTH_PATH}"
    try:
        req = urllib.request.Request(
            url, headers={"Accept": "application/json", "User-Agent": "QDjob-WebUI-Probe"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict) and data.get("app") == APP_ID:
        return data
    return None


def call_control(host, port, action, token=None, timeout=3.0):
    """调用已有实例的控制接口（用于恢复托盘 / 健康检查）。"""
    token = token or control_token()
    if not token or not port:
        return None
    url = f"http://{_probe_host(host)}:{int(port)}/api/instance/{action}"
    try:
        req = urllib.request.Request(
            url,
            data=b"{}",
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "QDjob-WebUI-Probe",
                CONTROL_HEADER: token,
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _can_connect(host, port, timeout=0.4):
    try:
        with socket.create_connection((_probe_host(host), int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def port_free(host, port):
    """端口是否可绑定（先用 connect 排除监听中的服务，再尝试 bind）。"""
    if _can_connect(host, port):
        return False
    if not host or host in ("0.0.0.0",):
        bind_host = "0.0.0.0"
    elif host == "::":
        bind_host = "::"
    else:
        bind_host = host
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((bind_host, int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def choose_port(host, requested, allow_fallback):
    """
    选择监听端口。
    返回 (port, health)：
      - health 非 None 表示该端口上已经有一个 QDjob WebUI（可能是别的工作目录）。
      - 端口空闲时原样返回 requested。
      - 端口被其它程序占用且 allow_fallback=True 时，按备选列表顺延。
    """
    requested = int(requested)
    health = probe_health(host, requested)
    if health:
        return requested, health
    if port_free(host, requested):
        return requested, None
    if not allow_fallback:
        return requested, None

    candidates = [42062]
    candidates.extend(range(requested + 1, requested + 11))
    for candidate in candidates:
        if candidate == requested:
            continue
        health = probe_health(host, candidate)
        if health:
            # 该端口已有另一个 WebUI，继续找空闲端口
            continue
        if port_free(host, candidate):
            return candidate, None
    return requested, None


def terminate_stale(state):
    """
    结束状态文件中记录的残留 WebUI 进程。
    仅当进程可执行文件与状态记录一致时才操作，避免误杀。
    """
    from runtime import run_manager

    try:
        pid = int(state.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if not pid or not pid_alive(pid):
        return True
    expected = state.get("exe") or ""
    if expected and run_manager.process_path(pid):
        if not run_manager.same_path(run_manager.process_path(pid), expected):
            return False
    return run_manager.terminate_process(pid, expected or run_manager.process_path(pid))


def wait_for_exit(pid, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.2)
    return not pid_alive(pid)


def wait_for_state(timeout=MAX_STATE_WAIT):
    """等待另一个正在启动的实例写出状态文件。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = read_state()
        if state:
            return state
        time.sleep(0.2)
    return {}


# ==================== 交互提示 ====================
def _is_windows():
    return SYSTEM == "Windows"


def message_box(text, title="QDjob WebUI", yes_no=False, error=False):
    """Windows 下弹出置顶对话框；其它平台打印到控制台。"""
    if not _is_windows():
        print(text)
        return False
    try:
        MB_OK = 0x0
        MB_YESNO = 0x4
        MB_ICONERROR = 0x10
        MB_ICONINFORMATION = 0x40
        MB_SETFOREGROUND = 0x10000
        MB_TOPMOST = 0x40000
        flags = MB_TOPMOST | MB_SETFOREGROUND
        flags |= MB_YESNO if yes_no else MB_OK
        flags |= MB_ICONERROR if error else MB_ICONINFORMATION
        result = ctypes.windll.user32.MessageBoxW(None, str(text), str(title), flags)
        return result == 6  # IDYES
    except Exception:  # noqa: BLE001
        print(text)
        return False


def fatal(message, log=None):
    """致命错误：写日志 + 控制台 + 置顶对话框。"""
    if log is not None:
        log.error(message)
    else:
        print(message)
    message_box(message, title="QDjob WebUI 启动失败", error=True)


def prompt_open_existing(url, state, log=None):
    """询问是否打开已在运行的界面。返回是否打开。"""
    pid = state.get("pid") if state else "未知"
    text = (
        "QDjob WebUI 已经在后台运行。\n\n"
        f"访问地址：{url}\n"
        f"进程 PID：{pid}\n\n"
        "是否现在打开浏览器？\n\n"
        "提示：如果任务栏/托盘中已经看不到图标，选择「是」会打开界面并尝试恢复托盘图标。"
    )
    if log is not None:
        log.info("检测到已有实例在运行：%s（PID %s）", url, pid)
    if not _is_windows():
        # 非 Windows 无法弹窗，默认直接打开已有界面
        print(text)
        return True
    return message_box(text, yes_no=True)


def prompt_restart_stale(state, log=None):
    """询问是否结束无响应的残留进程并重新启动。"""
    pid = state.get("pid") if state else "未知"
    text = (
        "检测到上一次的 QDjob WebUI 进程仍在运行（PID：{0}），"
        "但页面服务无响应。\n\n"
        "是否结束该进程并重新启动？\n\n"
        "若选择「否」，可稍后手动在任务管理器中结束该进程再启动。"
    ).format(pid)
    if log is not None:
        log.warning("检测到无响应的残留进程：PID %s", pid)
    return message_box(text, yes_no=True)


# ==================== HTTP 服务运行时（看门狗）====================
class ServerRuntime:
    """
    在后台线程运行 WSGI 服务，并在服务线程意外退出时自动重启。
    - 打包版使用 waitress.serve；未安装 waitress 时回退 Flask 内置服务器
    - 就绪状态通过 /api/health（PID 匹配）判断，避免端口被其它程序占用时误判
    """

    def __init__(self, app, host, port, debug=False, log=None, threads=8):
        self.app = app
        self.host = host
        self.port = int(port)
        self.debug = bool(debug)
        self.log = log
        self.threads = threads

        self._thread = None
        self._stopping = threading.Event()
        self._ready = threading.Event()
        self._failed = threading.Event()
        self._lock = threading.RLock()
        self._restarts = 0
        self._error = None
        self._max_restarts = 3

    # -- 属性 --
    @property
    def error(self):
        return self._error

    @property
    def failed(self):
        return self._failed.is_set()

    @property
    def restarts(self):
        return self._restarts

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    # -- 生命周期 --
    def start(self):
        with self._lock:
            if self.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run, name="qdjob-webui-http", daemon=True
            )
            self._thread.start()

    def wait_ready(self, timeout=30.0):
        """等待本进程的 HTTP 服务真正可访问（以 /api/health 的 pid 为准）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            health = probe_health(self.host, self.port, timeout=0.6)
            if health and str(health.get("pid")) == str(_PID):
                return True
            if self._failed.is_set():
                return False
            if self._thread is not None and not self._thread.is_alive():
                return False
            time.sleep(0.2)
        return False

    def _serve_once(self):
        if self.debug:
            self._ready.set()
            self.app.run(
                host=self.host,
                port=self.port,
                debug=False,
                use_reloader=False,
                threaded=True,
            )
            return

        try:
            from waitress import serve
        except ImportError:
            self._ready.set()
            self.app.run(
                host=self.host, port=self.port, debug=False, use_reloader=False, threaded=True
            )
            return

        # 使用 serve() 而不是 create_server()：不同 waitress 版本的 create_server
        # 默认是否阻塞行为不一致；这里统一用 serve()，就绪状态由端口探测判断。
        self._ready.set()
        serve(self.app, host=self.host, port=self.port, threads=self.threads)

    def _run(self):
        while not self._stopping.is_set():
            try:
                self._serve_once()
            except Exception as e:  # noqa: BLE001
                self._error = e
                if self.log is not None:
                    self.log.exception("HTTP 服务线程异常退出")
            if self._stopping.is_set():
                return
            self._restarts += 1
            if self._restarts > self._max_restarts:
                self._failed.set()
                if self.log is not None:
                    self.log.error("HTTP 服务连续 %s 次异常退出，停止自动重启", self._restarts)
                return
            if self.log is not None:
                self.log.warning("HTTP 服务已退出，2 秒后尝试第 %s 次重启", self._restarts)
            time.sleep(2.0)

    def stop(self, timeout=2.0):
        self._stopping.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
