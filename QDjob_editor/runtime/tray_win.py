"""
Windows 原生系统托盘实现（ctypes，无第三方依赖）。

为什么不用 pystray：
    pystray 在资源管理器（explorer.exe）重启后不会重新注册图标，
    运行一段时间后图标就可能从通知区域消失（进程仍在）。
    本实现自行处理 TaskbarCreated 广播，并定时用 NIM_MODIFY 自检，
    丢失时自动 NIM_ADD，能在 explorer 重启、通知区域刷新后恢复图标。

功能：
    - 双击图标：打开界面
    - 右键菜单：打开界面 / 重启程序 / 打开日志目录 / 退出
    - 启动气泡提示（可选）
    - 服务异常时显示错误气泡
"""

import ctypes
import os
import subprocess
import sys
import threading
import time
import webbrowser
from ctypes import wintypes as wt

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_TIMER = 0x0113
# TrackPopupMenu 需要先收到 WM_RBUTTONUP
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
WM_LBUTTONDBLCLK = 0x0203
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_TRAY_RESTORE = WM_APP + 2

NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

NIIF_INFO = 0x00000001
NIIF_WARNING = 0x00000002
NIIF_ERROR = 0x00000003

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
MF_GRAYED = 0x00000001

TPM_RETURNCMD = 0x0100
TPM_RIGHTBUTTON = 0x0002

IDI_APPLICATION = 32512

ID_OPEN = 1001
ID_RESTART = 1002
ID_LOGS = 1003
ID_EXIT = 1004

TIMER_ID = 1
TIMER_INTERVAL_MS = 60_000  # 每分钟自检一次图标是否还在

WS_OVERLAPPED = 0x00000000
CW_USEDEFAULT = -2147483648

_class_registered = False
_class_name = "QDjobWebUITrayWindow"


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hWnd", wt.HWND),
        ("uID", wt.UINT),
        ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT),
        ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128),
        ("dwState", wt.DWORD),
        ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256),
        ("uTimeoutOrVersion", wt.UINT),
        ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wt.HICON),
    ]


WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM
)

# 窗口类只注册一次，窗口过程是模块级函数，按 hwnd 分发给当前实例。
# 这样托盘重建时不会因为旧回调被回收而崩溃。
_TRAY_INSTANCES = {}


def _dispatch_wndproc(hwnd, msg, wparam, lparam):
    try:
        instance = _TRAY_INSTANCES.get(int(hwnd or 0))
    except (TypeError, ValueError):
        instance = None
    if instance is not None:
        return instance._wndproc_impl(hwnd, msg, wparam, lparam)
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


_GLOBAL_WNDPROC = WNDPROC(_dispatch_wndproc)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wt.BOOL),
        ("xHotspot", wt.DWORD),
        ("yHotspot", wt.DWORD),
        ("hbmMask", wt.HBITMAP),
        ("hbmColor", wt.HBITMAP),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


user32.CreateWindowExW.restype = wt.HWND
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.RegisterClassW.restype = ctypes.c_ushort
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterWindowMessageW.restype = wt.UINT
user32.RegisterWindowMessageW.argtypes = [wt.LPCWSTR]
user32.DestroyWindow.restype = wt.BOOL
user32.DestroyWindow.argtypes = [wt.HWND]
user32.GetMessageW.restype = wt.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.TranslateMessage.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.PostQuitMessage.restype = None
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostMessageW.restype = wt.BOOL
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SetTimer.restype = ctypes.c_size_t
user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]
user32.KillTimer.restype = wt.BOOL
user32.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
user32.SetForegroundWindow.restype = wt.BOOL
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.GetCursorPos.restype = wt.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.CreatePopupMenu.restype = wt.HMENU
user32.CreatePopupMenu.argtypes = []
user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.SetMenuDefaultItem.restype = wt.BOOL
user32.SetMenuDefaultItem.argtypes = [wt.HMENU, wt.UINT, wt.UINT]
user32.TrackPopupMenu.restype = ctypes.c_int
user32.TrackPopupMenu.argtypes = [
    wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, ctypes.c_void_p,
]
user32.DestroyMenu.restype = wt.BOOL
user32.DestroyMenu.argtypes = [wt.HMENU]
user32.LoadIconW.restype = wt.HICON
user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
user32.CopyIcon.restype = wt.HICON
user32.CopyIcon.argtypes = [wt.HICON]
user32.DestroyIcon.restype = wt.BOOL
user32.DestroyIcon.argtypes = [wt.HICON]
user32.GetDC.restype = wt.HDC
user32.GetDC.argtypes = [wt.HWND]
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.CreateIconIndirect.restype = wt.HICON
user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]

shell32.Shell_NotifyIconW.restype = wt.BOOL
shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]

gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.CreateDIBSection.argtypes = [
    wt.HDC, ctypes.POINTER(BITMAPINFO), wt.UINT,
    ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD,
]
gdi32.CreateBitmap.restype = wt.HBITMAP
gdi32.CreateBitmap.argtypes = [
    ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_void_p,
]
gdi32.DeleteObject.argtypes = [wt.HANDLE]

kernel32.GetModuleHandleW.restype = wt.HMODULE
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]


def _pil_image(size=64):
    """运行时绘制托盘图标，避免依赖外部 ico 文件（单文件 exe 临时目录可能被清理）。"""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        [2, 2, size - 3, size - 3], radius=int(size * 0.22), fill=(217, 58, 43, 255)
    )
    font = None
    for name in ("arialbd.ttf", "arial.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"):
        try:
            font = ImageFont.truetype(name, int(size * 0.44))
            break
        except Exception:  # noqa: BLE001
            font = None
    if font is not None:
        try:
            draw.text((size / 2, size / 2 - 1), "QD", font=font,
                      fill=(255, 255, 255, 255), anchor="mm")
        except Exception:  # noqa: BLE001
            pass
    return img


def _hicon_from_rgba(img):
    """把 PIL RGBA 图片转成 HICON（32bpp DIB + 全零掩码）。"""
    size = img.size[0]
    rgba = img.tobytes("raw", "RGBA")
    bgra = bytearray(len(rgba))
    bgra[0::4] = rgba[2::4]
    bgra[1::4] = rgba[1::4]
    bgra[2::4] = rgba[0::4]
    bgra[3::4] = rgba[3::4]

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = size
    bmi.bmiHeader.biHeight = -size  # 自上而下
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0  # BI_RGB

    bits = ctypes.c_void_p()
    hdc = user32.GetDC(None)
    try:
        hbm_color = gdi32.CreateDIBSection(
            hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0
        )
    finally:
        if hdc:
            user32.ReleaseDC(None, hdc)
    if not hbm_color:
        raise OSError("CreateDIBSection failed")

    try:
        ctypes.memmove(bits, bytes(bgra), len(bgra))
        stride = ((size + 15) // 16) * 2
        mask_bits = ctypes.create_string_buffer(stride * size)
        hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, mask_bits)
        if not hbm_mask:
            raise OSError("CreateBitmap failed")
        try:
            info = ICONINFO()
            info.fIcon = True
            info.hbmMask = hbm_mask
            info.hbmColor = hbm_color
            icon = user32.CreateIconIndirect(ctypes.byref(info))
            if not icon:
                raise OSError("CreateIconIndirect failed")
            return icon
        finally:
            gdi32.DeleteObject(hbm_mask)
    finally:
        gdi32.DeleteObject(hbm_color)


def _fallback_icon():
    icon = user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION))
    if not icon:
        return None
    # LoadIcon 返回共享图标，复制一份以便退出时安全 DestroyIcon
    try:
        copied = user32.CopyIcon(icon)
        return copied or icon
    except Exception:  # noqa: BLE001
        return icon


def create_icon():
    try:
        return _hicon_from_rgba(_pil_image())
    except Exception:  # noqa: BLE001
        return _fallback_icon()


class WinTray:
    """一个原生托盘图标 + 隐藏消息窗口。run() 在调用线程阻塞。"""

    def __init__(self, title, url, log=None, on_quit=None, on_restart=None,
                 notify_on_start=False):
        self.title = title
        self.url = url
        self.log = log
        self.on_quit = on_quit
        self.on_restart = on_restart
        self.notify_on_start = notify_on_start

        self.hwnd = None
        self.hicon = None
        self._thread = None
        self._wndproc = None
        self._alive = threading.Event()
        self._stopping = threading.Event()
        self._add_failures = 0
        self._taskbar_created_msg = 0
        self.icon_installed = False

    # ---------- 对外接口 ----------
    def start(self):
        self._thread = threading.Thread(target=self.run, name="qdjob-tray", daemon=True)
        self._thread.start()

    def is_alive(self):
        return self._alive.is_set()

    def is_visible(self):
        """图标是否已成功注册到通知区域。"""
        return self._alive.is_set() and self.icon_installed

    def restore(self):
        """请求重新注册图标（从其它线程调用安全）。"""
        if self.hwnd:
            try:
                user32.PostMessageW(self.hwnd, WM_TRAY_RESTORE, 0, 0)
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        self._stopping.set()
        if self.hwnd:
            try:
                user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            except Exception:  # noqa: BLE001
                pass

    def notify(self, text, title=None, error=False):
        """显示气泡通知（从任意线程调用）。"""
        if not self.hwnd:
            return
        self._notify(text, title or self.title, error)

    # ---------- 内部 ----------
    def _register_class(self):
        global _class_registered
        if _class_registered:
            return True
        wc = WNDCLASSW()
        wc.style = 0
        wc.lpfnWndProc = _GLOBAL_WNDPROC
        wc.hInstance = kernel32.GetModuleHandleW(None)
        wc.lpszClassName = _class_name
        if not user32.RegisterClassW(ctypes.byref(wc)):
            err = ctypes.get_last_error()
            ERROR_CLASS_ALREADY_EXISTS = 1410
            if err != ERROR_CLASS_ALREADY_EXISTS:
                raise OSError(f"RegisterClassW failed: {err}")
        _class_registered = True
        return True

    def run(self):
        try:
            self._taskbar_created_msg = user32.RegisterWindowMessageW("TaskbarCreated")
        except Exception:  # noqa: BLE001
            self._taskbar_created_msg = 0
        self._register_class()
        hinstance = kernel32.GetModuleHandleW(None)
        self.hwnd = user32.CreateWindowExW(
            0, _class_name, "QDjob WebUI", WS_OVERLAPPED,
            CW_USEDEFAULT, CW_USEDEFAULT, 0, 0,
            None, None, hinstance, None,
        )
        if not self.hwnd:
            raise OSError(f"CreateWindowExW failed: {ctypes.get_last_error()}")
        try:
            _TRAY_INSTANCES[int(self.hwnd)] = self
        except (TypeError, ValueError):
            pass

        self.hicon = create_icon()
        self._add_icon(initial=True)
        user32.SetTimer(self.hwnd, TIMER_ID, TIMER_INTERVAL_MS, None)
        self._alive.set()
        if self.log is not None:
            self.log.info("系统托盘已启动")

        if self.notify_on_start:
            self._notify(
                "程序已在后台运行，双击托盘图标可打开配置界面。", self.title, error=False
            )

        msg = wt.MSG()
        try:
            while not self._stopping.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret == 0 or ret == -1:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._alive.clear()
            self._delete_icon()
            try:
                _TRAY_INSTANCES.pop(int(self.hwnd or 0), None)
            except (TypeError, ValueError):
                pass
            if self.hicon:
                try:
                    user32.DestroyIcon(self.hicon)
                except Exception:  # noqa: BLE001
                    pass
                self.hicon = None
            self.hwnd = None
            if self.log is not None:
                self.log.info("系统托盘已退出")

    def _nid(self):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        return nid

    def _add_icon(self, initial=False):
        nid = self._nid()
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self.hicon
        tip = f"{self.title}\n{self.url}"
        nid.szTip = tip[:127]
        ok = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        if not ok:
            self._add_failures += 1
            err = ctypes.get_last_error()
            if self.log is not None and self._add_failures in (1, 10, 60):
                self.log.warning(
                    "托盘图标注册失败（第 %s 次，GetLastError=%s），稍后重试",
                    self._add_failures, err,
                )
            # 资源管理器可能尚未就绪：2 秒后由定时器重试
            if self.hwnd:
                user32.SetTimer(self.hwnd, TIMER_ID, 2000, None)
        else:
            self._add_failures = 0
            self.icon_installed = True
            if self.hwnd:
                user32.SetTimer(self.hwnd, TIMER_ID, TIMER_INTERVAL_MS, None)
        return ok

    def _refresh_icon(self):
        """图标自检：存在则更新，丢失则重新注册。"""
        if not self.hwnd or not self.hicon:
            return
        nid = self._nid()
        nid.uFlags = NIF_ICON | NIF_TIP
        nid.hIcon = self.hicon
        tip = f"{self.title}\n{self.url}"
        nid.szTip = tip[:127]
        if not shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)):
            if self.log is not None:
                self.log.info("检测到托盘图标丢失，正在重新注册")
            self._add_icon()

    def _delete_icon(self):
        if not self.hwnd:
            return
        nid = self._nid()
        try:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        except Exception:  # noqa: BLE001
            pass

    def _notify(self, text, title, error=False):
        nid = self._nid()
        nid.uFlags = NIF_INFO
        nid.szInfo = str(text)[:255]
        nid.szInfoTitle = str(title)[:63]
        nid.dwInfoFlags = NIIF_ERROR if error else NIIF_INFO
        try:
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))
        except Exception:  # noqa: BLE001
            pass

    # ---------- 动作 ----------
    def _open(self):
        url = self.url
        threading.Thread(target=lambda: webbrowser.open(url), daemon=True).start()

    def _open_logs(self):
        try:
            from core import web_config as wc

            path = wc.logs_dir()
            os.makedirs(path, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(path)  # noqa: S606
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception:  # noqa: BLE001
            pass

    def _show_menu(self):
        try:
            menu = user32.CreatePopupMenu()
            if not menu:
                return
            try:
                user32.AppendMenuW(menu, MF_STRING, ID_OPEN, "打开界面")
                user32.AppendMenuW(menu, MF_STRING, ID_RESTART, "重启程序")
                user32.AppendMenuW(menu, MF_STRING, ID_LOGS, "打开日志目录")
                user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                user32.AppendMenuW(menu, MF_STRING, ID_EXIT, "退出")
                user32.SetMenuDefaultItem(menu, ID_OPEN, 0)

                pt = wt.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(self.hwnd)
                cmd = user32.TrackPopupMenu(
                    menu,
                    TPM_RETURNCMD | TPM_RIGHTBUTTON,
                    pt.x, pt.y, 0, self.hwnd, None,
                )
                # 菜单关闭后补一条空消息，避免菜单残留
                user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
            finally:
                user32.DestroyMenu(menu)

            if cmd == ID_OPEN:
                self._open()
            elif cmd == ID_RESTART:
                if self.on_restart:
                    self.on_restart()
            elif cmd == ID_LOGS:
                self._open_logs()
            elif cmd == ID_EXIT:
                self._quit()
        except Exception as e:  # noqa: BLE001
            if self.log is not None:
                self.log.exception("托盘菜单操作失败: %s", e)

    def _quit(self):
        if self.on_quit:
            try:
                self.on_quit()
            except Exception:  # noqa: BLE001
                pass
        self._stopping.set()
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)

    # ---------- 窗口过程 ----------
    def _wndproc_impl(self, hwnd, msg, wparam, lparam):
        taskbar_created = getattr(self, "_taskbar_created_msg", 0)
        if taskbar_created and msg == taskbar_created:
            # 资源管理器重启：重新注册图标
            self._add_icon()
            return 0
        if msg == WM_TRAYICON:
            event = int(lparam) & 0xFFFF
            if event == WM_LBUTTONDBLCLK:
                self._open()
            elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                self._show_menu()
            return 0
        if msg == WM_TRAY_RESTORE:
            self._add_icon()
            return 0
        if msg == WM_TIMER:
            self._refresh_icon()
            return 0
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            self._delete_icon()
            user32.KillTimer(hwnd, TIMER_ID)
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
