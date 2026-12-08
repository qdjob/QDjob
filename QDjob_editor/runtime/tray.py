"""
系统托盘图标（主要面向 Windows 打包版）。

设计要点：
- Windows 使用 tray_win 的原生实现：处理 TaskbarCreated 广播、定时自检图标，
  资源管理器重启或图标被系统清理后能自动恢复（这是「托盘图标消失但进程还在」的主因）。
- 其它平台保留 pystray 回退实现；容器 / 无桌面环境不启用。
- 由 supervisor 线程守护：托盘线程意外退出会自动重建，不再出现
  「托盘没了、进程还在、页面还能开但找不到入口」的隐形后台状态。
- 对外提供 start / stop / restore / is_active / notify。
"""

import threading
import time
import webbrowser

from runtime import webui_log

_lock = threading.RLock()
_stop = threading.Event()
_thread = None
_backend = None
_config = {}
_active = threading.Event()

_log = None


def _logger():
    global _log
    if _log is None:
        _log = webui_log.get_logger()
    return _log


# ==================== pystray 回退后端（非 Windows）====================
def _make_image(size=64):
    """运行时生成托盘图标，避免携带额外图标资源。"""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [2, 2, size - 2, size - 2], radius=int(size * 0.22), fill=(217, 58, 43, 255)
    )
    text = "QD"
    font = None
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            font = ImageFont.truetype(name, int(size * 0.42))
            break
        except Exception:  # noqa: BLE001
            font = None
    if font is not None:
        try:
            bbox = draw.textbbox((0, 0), text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw.text(
                ((size - tw) / 2 - bbox[0], (size - th) / 2 - bbox[1]),
                text, font=font, fill=(255, 255, 255, 255),
            )
            return img
        except Exception:  # noqa: BLE001
            pass
    r = size * 0.16
    draw.ellipse(
        [size / 2 - r, size / 2 - r, size / 2 + r, size / 2 + r],
        fill=(255, 255, 255, 255),
    )
    return img


class _PystrayBackend:
    def __init__(self, title, url, on_quit=None, on_restart=None):
        self.title = title
        self.url = url
        self.on_quit = on_quit
        self.on_restart = on_restart
        self._icon = None
        self._thread = None
        self._alive = threading.Event()

    def start(self):
        self._thread = threading.Thread(
            target=self._run, name="qdjob-tray-pystray", daemon=True
        )
        self._thread.start()

    def _run(self):
        try:
            import pystray
        except Exception as e:  # noqa: BLE001
            _logger().warning("pystray 不可用，无法显示托盘图标: %s", e)
            return
        try:
            image = _make_image()
        except Exception as e:  # noqa: BLE001
            _logger().warning("托盘图标生成失败: %s", e)
            return

        def _open(icon=None, item=None):
            threading.Thread(target=lambda: webbrowser.open(self.url), daemon=True).start()

        def _restart(icon, item):
            if self.on_restart:
                self.on_restart()

        def _quit(icon, item):
            if self.on_quit:
                try:
                    self.on_quit()
                except Exception:  # noqa: BLE001
                    pass
            try:
                icon.stop()
            except Exception:  # noqa: BLE001
                pass

        menu = pystray.Menu(
            pystray.MenuItem("打开界面", _open, default=True),
            pystray.MenuItem("重启程序", _restart),
            pystray.MenuItem("退出", _quit),
        )
        icon = pystray.Icon("QDjob", image, self.title, menu)
        self._icon = icon
        self._alive.set()
        _logger().info("系统托盘已启动（pystray）")
        try:
            icon.run()
        except Exception:  # noqa: BLE001
            _logger().exception("托盘图标运行失败")
        finally:
            self._alive.clear()
            _logger().info("系统托盘已退出（pystray）")

    def is_alive(self):
        return self._alive.is_set()

    def is_visible(self):
        return self._alive.is_set()

    def restore(self):
        # pystray 无可靠的重注册接口，由 supervisor 在图标线程退出时重建
        pass

    def stop(self):
        icon = self._icon
        if icon is not None:
            try:
                icon.stop()
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)


# ==================== Supervisor ====================
def _create_backend():
    title = _config.get("title", "QDjob 配置编辑器")
    url = _config.get("url", "")
    on_quit = _config.get("on_quit")
    on_restart = _config.get("on_restart")
    notify_on_start = _config.get("notify_on_start", False)

    try:
        import platform

        if platform.system() == "Windows":
            from runtime import tray_win

            return tray_win.WinTray(
                title, url, log=_logger(), on_quit=on_quit,
                on_restart=on_restart, notify_on_start=notify_on_start,
            )
    except Exception:  # noqa: BLE001
        _logger().exception("原生托盘初始化失败，尝试 pystray")

    try:
        return _PystrayBackend(
            title, url, on_quit=on_quit, on_restart=on_restart
        )
    except Exception:  # noqa: BLE001
        _logger().exception("托盘后端创建失败")
        return None


def _supervise():
    global _backend
    failures = 0
    while not _stop.is_set():
        backend = _create_backend()
        if backend is None:
            _stop.wait(10)
            continue

        backend.start()
        _backend = backend
        # 等待托盘线程真正就绪（最多 3 秒）
        deadline = time.time() + 3
        while time.time() < deadline and not _stop.is_set():
            if backend.is_alive():
                break
            if getattr(backend, "failed", False):
                break
            time.sleep(0.2)

        while not _stop.is_set():
            if not backend.is_alive():
                # 再给一次宽限，避免启动瞬间的误判
                time.sleep(0.8)
                if backend.is_alive():
                    continue
                _logger().warning("托盘图标线程已退出，准备自动重建")
                break
            _stop.wait(3.0)

        _backend = None
        try:
            backend.stop()
        except Exception:  # noqa: BLE001
            pass

        if _stop.is_set():
            break
        failures += 1
        delay = min(30, 3 * failures)
        _logger().info("%s 秒后尝试重建系统托盘（第 %s 次）", delay, failures)
        _stop.wait(delay)


# ==================== 对外接口 ====================
def start(title, url, on_quit=None, on_restart=None, notify_on_start=False):
    """启动托盘守护线程（非阻塞）。重复调用会复用已有线程。"""
    global _thread
    with _lock:
        _config.update({
            "title": title,
            "url": url,
            "on_quit": on_quit,
            "on_restart": on_restart,
            "notify_on_start": notify_on_start,
        })
        _stop.clear()
        if _thread is not None and _thread.is_alive():
            return True
        _thread = threading.Thread(
            target=_supervise, name="qdjob-tray-supervisor", daemon=True
        )
        _thread.start()
    return True


def stop(timeout=3.0):
    """停止托盘与守护线程。"""
    global _backend, _thread
    _stop.set()
    backend = _backend
    if backend is not None:
        try:
            backend.stop()
        except Exception:  # noqa: BLE001
            pass
    thread = _thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    _backend = None
    _thread = None


def is_active():
    """当前托盘图标是否处于可用状态（已注册到通知区域）。"""
    backend = _backend
    if backend is None:
        return False
    try:
        if not backend.is_alive():
            return False
        visible = getattr(backend, "is_visible", None)
        return bool(visible()) if callable(visible) else True
    except Exception:  # noqa: BLE001
        return False


def restore():
    """请求已有实例重新注册托盘图标（用于二次启动或图标丢失时找回）。"""
    backend = _backend
    if backend is None:
        return False
    try:
        backend.restore()
        return True
    except Exception:  # noqa: BLE001
        return False


def notify(text, error=False):
    """通过托盘气泡提示用户（服务异常等）。"""
    backend = _backend
    if backend is None:
        return
    try:
        if hasattr(backend, "notify"):
            backend.notify(text, error=error)
    except Exception:  # noqa: BLE001
        pass
