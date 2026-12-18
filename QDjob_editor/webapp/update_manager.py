"""
WebUI 在线更新：检查 GitHub Release、镜像测速、下载、校验、解压、替换并重启。

更新源：
    https://github.com/qdjob/QDjob/releases  （公开仓库，私有仓库打包后发布到这里）
发布资产（由 .github/workflows/build_nuitka_web.yml 生成）：
    QDjob_windows.zip           QDjob.exe + QDjob_editor_web.exe
    QDjob_linux_amd64.zip       QDjob + QDjob_editor_web
    QDjob_linux_arm64.zip       QDjob + QDjob_editor_web

设计要点：
- 默认使用镜像（gh-proxy / ghfast 等），并发测速选延迟最低；允许切换为「系统代理/直连」
- 下载后做大小 + GitHub sha256（若提供）校验，再解压
- Windows 不能在运行中覆盖 exe：交给一个隐藏的 PowerShell 助手，等旧进程退出后替换并启动
- Linux / Docker 用同目录临时文件 + os.replace 原子替换，然后 os.execv（Docker 为 PID 1 也能原地更新）
- 更新任务在后台线程执行，页面轮询 /api/update/status
- 支持每天自动检查（可开关）、记录检查结果；正式版更新在打开 WebUI 时显示红点与一次性弹窗，
  预发布版本不主动提示，仅允许在更新页手动选择
"""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

import app_info
from core import web_config as wc
from runtime import instance, lifecycle, run_manager, webui_log

GITHUB_REPO = "qdjob/QDjob"
GITHUB_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=50"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
USER_AGENT = "QDjob-WebUI-Updater"

CONFIG_FILE = "update.json"
STATE_FILE = "update_state.json"
UPDATE_DIR = "updates"
ACTIVE_STATES = {"checking", "testing", "downloading", "extracting", "installing", "restarting"}

# 自动检查更新：正式版每天检查一次；失败后 1 小时重试
CHECK_INTERVAL = 24 * 60 * 60
RETRY_INTERVAL = 60 * 60
AUTO_CHECK_POLL = 60

DEFAULT_MIRRORS = [
    "https://gh-proxy.com/",
    "https://ghfast.top/",
    "https://ghproxy.net/",
    "https://ghproxy.cc/",
    "https://gh.llkk.cc/",
    "https://github.moeyy.xyz/",
    "https://ghproxy.cn/",
]

DEFAULT_CONFIG = {
    "mode": "mirror",          # mirror | direct
    "mirrors": list(DEFAULT_MIRRORS),
    "auto_check": True,        # 每天自动检查一次更新（用户可手动关闭）
    "auto_check_initialized": False,
}

DEFAULT_STATE = {
    "last_attempt": 0.0,
    "last_success": 0.0,
    "last_error": "",
    "stable": None,            # 最近一次检查到的正式版 Release 摘要
    "prerelease": None,        # 最近一次检查到的最新预发布版 Release 摘要
    "dismissed_version": "",   # 已关闭过更新弹窗的版本（该版本不再弹窗）
}

_log = None
_lock = threading.RLock()
_check_lock = threading.Lock()
_thread = None
_auto_thread = None
_auto_wake = threading.Event()
_task = {
    "state": "idle",
    "message": "",
    "percent": 0,
    "downloaded": 0,
    "total": 0,
    "speed": 0,
    "version": "",
    "mirror": "",
    "mirror_tests": [],
    "error": "",
    "started": 0,
    "finished": 0,
}
_release_cache = {"time": 0.0, "data": None}


class UpdateError(Exception):
    pass


def _logger():
    global _log
    if _log is None:
        _log = webui_log.get_logger()
    return _log


# ==================== 配置 ====================
def config_path():
    return wc.state_path(CONFIG_FILE, ".qdjob_update.json")


def _normalize_mirrors(items):
    result = []
    for item in items or []:
        value = str(item).strip()
        if not value:
            continue
        if not value.startswith(("http://", "https://")):
            value = "https://" + value
        if not value.endswith("/"):
            value += "/"
        if value not in result:
            result.append(value)
    return result or list(DEFAULT_MIRRORS)


def load_config():
    data = {}
    try:
        with open(config_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    mode = data.get("mode") if data.get("mode") in ("mirror", "direct") else "mirror"
    # 旧版本配置里的 auto_check 是内部占位默认值（当时页面还没有开关），不能视为用户主动关闭；
    # 只有用户在新版本更新页保存过设置后，才按用户保存的值生效。
    initialized = data.get("auto_check_initialized")
    if initialized is None:
        auto_check = True
    else:
        auto_check = bool(data.get("auto_check", True))
    return {
        "mode": mode,
        "mirrors": _normalize_mirrors(data.get("mirrors")),
        "auto_check": auto_check,
        "auto_check_initialized": bool(initialized),
    }


def save_config(payload):
    current = load_config()
    mode = payload.get("mode", current["mode"])
    if mode not in ("mirror", "direct"):
        raise UpdateError("更新模式无效")
    mirrors = _normalize_mirrors(payload.get("mirrors", current["mirrors"]))
    if not mirrors:
        raise UpdateError("至少需要保留一个镜像源")
    auto_check = bool(payload.get("auto_check", current["auto_check"]))
    data = {
        "mode": mode,
        "mirrors": mirrors,
        "auto_check": auto_check,
        "auto_check_initialized": True,
    }
    path = config_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    if auto_check and not current["auto_check"]:
        # 刚开启自动检查：立即安排一次检查，而不是等到 24 小时后
        with _lock:
            state = load_state()
            state["last_attempt"] = 0.0
            state["last_error"] = ""
            save_state(state)
        _auto_wake.set()
    return data


# ==================== 检查结果状态 ====================
def state_path():
    return wc.state_path(STATE_FILE, ".qdjob_update_state.json")


def load_state():
    with _lock:
        data = {}
        try:
            with open(state_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    state = dict(DEFAULT_STATE)
    for key in ("last_attempt", "last_success"):
        try:
            state[key] = float(data.get(key) or 0.0)
        except (TypeError, ValueError):
            state[key] = 0.0
    state["last_error"] = str(data.get("last_error") or "")
    state["dismissed_version"] = str(data.get("dismissed_version") or "")
    for key in ("stable", "prerelease"):
        value = data.get(key)
        state[key] = value if isinstance(value, dict) else None
    return state


def save_state(state):
    path = state_path()
    directory = os.path.dirname(path) or "."
    with _lock:
        os.makedirs(directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)


# ==================== 代理 / HTTP ====================
def _windows_system_proxy():
    try:
        import importlib

        winreg = importlib.import_module("winreg")
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        try:
            enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
            server = winreg.QueryValueEx(key, "ProxyServer")[0]
        finally:
            winreg.CloseKey(key)
        if not enabled or not server:
            return {}
        proxies = {}
        if "=" in server:
            for part in server.split(";"):
                if "=" not in part:
                    continue
                scheme, value = part.split("=", 1)
                scheme = scheme.strip().lower()
                if scheme in ("http", "https"):
                    if not value.startswith(("http://", "https://")):
                        value = "http://" + value
                    proxies[scheme] = value
        else:
            value = server if server.startswith(("http://", "https://")) else "http://" + server
            proxies = {"http": value, "https": value}
        return proxies
    except Exception:  # noqa: BLE001
        return {}


def system_proxies():
    """读取系统代理：Windows 注册表 / 其它平台环境变量。"""
    if platform.system() == "Windows":
        proxies = _windows_system_proxy()
        if proxies:
            return proxies
    try:
        return urllib.request.getproxies() or {}
    except Exception:  # noqa: BLE001
        return {}


def _open(url, method="GET", headers=None, timeout=20.0):
    merged = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
    }
    if headers:
        merged.update(headers)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(system_proxies() or {})
    )
    req = urllib.request.Request(url, method=method, headers=merged)
    return opener.open(req, timeout=timeout)


def _read_json(url, timeout=10.0):
    try:
        with _open(url, headers={"Accept": "application/vnd.github+json"}, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise UpdateError("GitHub API 访问受限（可能是请求频率限制），请稍后再试")
        if e.code == 404:
            raise UpdateError("未找到 Release（请确认公开仓库 qdjob/QDjob 存在发布）")
        raise UpdateError(f"GitHub API 请求失败：HTTP {e.code}") from e
    except Exception as e:  # noqa: BLE001
        raise UpdateError(f"无法连接 GitHub：{e}") from e
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as e:
        raise UpdateError("GitHub 返回内容不是有效 JSON") from e
    if not isinstance(data, (dict, list)):
        raise UpdateError("GitHub 返回内容格式异常")
    return data


def _api_candidates(endpoint=None):
    endpoint = endpoint or RELEASES_API
    yield endpoint
    # GitHub API 本身通常不适合走 release 镜像；只尝试前几个常见镜像作为兜底
    for prefix in load_config()["mirrors"][:3]:
        yield prefix + endpoint


# ==================== 版本 / 资产 ====================
def _version_key(text):
    """解析版本号，返回 (数字主体, 预发布标识列表)；无法解析返回 None。"""
    raw = str(text or "").strip()
    match = re.search(r"(\d+(?:\.\d+)*)", raw)
    if not match:
        return None
    core = tuple(int(part) for part in match.group(1).split("."))
    rest = raw[match.end():].strip()
    rest = rest.lstrip("-_.")
    rest = rest.split("+", 1)[0]
    prerelease = [part for part in re.split(r"[.\-_]", rest.lower()) if part]
    return core, prerelease


def _compare_prerelease(a, b):
    """SemVer 风格比较预发布标识：无预发布 > 有预发布；数字 < 字母。"""
    if not a and not b:
        return 0
    if not a:
        return 1
    if not b:
        return -1
    for left, right in zip(a, b):
        if left == right:
            continue
        left_num = left.isdigit()
        right_num = right.isdigit()
        if left_num and right_num:
            return (int(left) > int(right)) - (int(left) < int(right))
        if left_num != right_num:
            return -1 if left_num else 1
        return (left > right) - (left < right)
    return (len(a) > len(b)) - (len(a) < len(b))


def is_newer(latest, current):
    a = _version_key(latest)
    b = _version_key(current)
    if a is None or b is None:
        return str(latest or "").strip() != str(current or "").strip()
    core_a, pre_a = a
    core_b, pre_b = b
    length = max(len(core_a), len(core_b))
    core_a = core_a + (0,) * (length - len(core_a))
    core_b = core_b + (0,) * (length - len(core_b))
    if core_a != core_b:
        return core_a > core_b
    return _compare_prerelease(pre_a, pre_b) > 0


def _prerelease_available(stable_tag, prerelease_tag, current):
    """预发布版本是否值得展示（不主动提示，仅用于更新页手动选择）。

    仅当预发布版比当前版本新，且不落后于已有正式版更新时提供；
    避免正式版已发布后仍把同版本的旧预发布版列出来。
    """
    if not prerelease_tag or not is_newer(prerelease_tag, current):
        return False
    if stable_tag and is_newer(stable_tag, current) and not is_newer(prerelease_tag, stable_tag):
        return False
    return True


def platform_label():
    system = platform.system()
    machine = (platform.machine() or "").lower()
    if system == "Windows":
        return "Windows x64"
    if system == "Linux":
        if machine in ("aarch64", "arm64"):
            return "Linux ARM64"
        return "Linux x86_64"
    return f"{system} {machine}"


def platform_asset_name():
    system = platform.system()
    machine = (platform.machine() or "").lower()
    if system == "Windows":
        return "QDjob_windows.zip"
    if system == "Linux":
        if machine in ("aarch64", "arm64"):
            return "QDjob_linux_arm64.zip"
        return "QDjob_linux_amd64.zip"
    raise UpdateError(f"当前系统暂不支持自动更新：{system} {machine}")


def platform_files():
    """返回 {'web': 文件名, 'core': 文件名}。"""
    if platform.system() == "Windows":
        return {"web": "QDjob_editor_web.exe", "core": "QDjob.exe"}
    return {"web": "QDjob_editor_web", "core": "QDjob"}


def _find_asset(release, name):
    for asset in release.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        if asset.get("name") == name:
            return asset
    return None


def _release_summary(release, asset_name=None, include_asset=True):
    tag = str(release.get("tag_name") or "").strip()
    name = str(release.get("name") or tag)
    asset = None
    if include_asset and asset_name:
        asset = _find_asset(release, asset_name)
    return {
        "tag": tag,
        "name": name,
        "notes": str(release.get("body") or ""),
        "published_at": release.get("published_at") or "",
        "html_url": release.get("html_url") or RELEASES_PAGE,
        "prerelease": bool(release.get("prerelease")),
        "asset": {
            "name": asset.get("name"),
            "size": int(asset.get("size") or 0),
            "digest": asset.get("digest") or "",
            "download_url": asset.get("browser_download_url") or "",
        } if asset else None,
    }


def fetch_releases(force=False):
    """获取 Release 列表，分别返回最新正式版与最新预发布版。"""
    with _lock:
        if not force and _release_cache["data"] and time.time() - _release_cache["time"] < 120:
            return _release_cache["data"]
    last_error = None
    for url in _api_candidates(RELEASES_API):
        try:
            data = _read_json(url)
            if isinstance(data, dict):
                data = [data]
            if not isinstance(data, list):
                raise UpdateError("GitHub 返回内容格式异常")
            stable = None
            prerelease = None
            for item in data:
                if not isinstance(item, dict) or item.get("draft"):
                    continue
                if item.get("prerelease"):
                    if prerelease is None:
                        prerelease = item
                elif stable is None:
                    stable = item
            result = {"stable": stable, "prerelease": prerelease}
            with _lock:
                _release_cache["time"] = time.time()
                _release_cache["data"] = result
            return result
        except UpdateError as e:
            last_error = e
            continue
    raise last_error or UpdateError("无法获取 Release 信息")


def fetch_release(force=False):
    """兼容旧调用：返回最新正式版 Release（没有则返回空字典）。"""
    return fetch_releases(force=force).get("stable") or {}


def _install_note():
    supported = bool(run_manager.is_compiled())
    if not supported:
        return "源码运行不支持自动替换，请使用 git pull 更新"
    if lifecycle.is_docker():
        return (
            "Docker 环境将直接替换容器内 /usr/local/bin 下的程序并原地重启，"
            "无需重新拉取镜像；容器重建后会恢复为镜像内版本"
        )
    return "下载后会自动解压、替换程序文件并重启 WebUI"


def _record_check(info):
    with _lock:
        state = load_state()
        now = time.time()
        state["last_attempt"] = now
        state["last_success"] = now
        state["last_error"] = ""
        state["stable"] = info.get("release")
        state["prerelease"] = info.get("prerelease")
        save_state(state)


def _record_check_error(message):
    with _lock:
        state = load_state()
        state["last_attempt"] = time.time()
        state["last_error"] = str(message or "检查更新失败")
        save_state(state)


def check_for_update(force=False):
    """检查更新并记录结果（自动检查与手动检查共用）。"""
    with _check_lock:
        releases = fetch_releases(force=force)
        stable_release = releases.get("stable")
        prerelease_release = releases.get("prerelease")
        current = app_info.VERSION
        asset_name = None
        asset_error = ""
        try:
            asset_name = platform_asset_name()
        except UpdateError as e:
            asset_error = str(e)
        stable = _release_summary(stable_release, asset_name) if stable_release else None
        prerelease = _release_summary(prerelease_release, asset_name) if prerelease_release else None
        stable_tag = str((stable or {}).get("tag") or "").strip()
        prerelease_tag = str((prerelease or {}).get("tag") or "").strip()
        has_update = bool(stable_tag) and is_newer(stable_tag, current)
        has_prerelease = _prerelease_available(stable_tag, prerelease_tag, current)
        supported = bool(run_manager.is_compiled())
        info = {
            "current": current,
            "latest": stable_tag,
            "has_update": has_update,
            "release": stable,
            "prerelease": prerelease,
            "latest_prerelease": prerelease_tag,
            "has_prerelease": has_prerelease,
            "asset_name": asset_name,
            "asset_error": asset_error,
            "platform": platform_label(),
            "packaged": supported,
            "docker": lifecycle.is_docker(),
            "install_note": _install_note(),
        }
        _record_check(info)
        return info


def notification():
    """供页面展示的更新提示（只包含正式版提示，预发布版不主动提示）。"""
    state = load_state()
    current = app_info.VERSION
    stable = state.get("stable") or {}
    prerelease = state.get("prerelease") or {}
    stable_tag = str(stable.get("tag") or "").strip()
    prerelease_tag = str(prerelease.get("tag") or "").strip()
    has_update = bool(stable_tag) and is_newer(stable_tag, current)
    has_prerelease = _prerelease_available(stable_tag, prerelease_tag, current)
    dismissed = str(state.get("dismissed_version") or "")
    return {
        "available": has_update,
        "popup": bool(has_update and dismissed != stable_tag),
        "release": stable if has_update else None,
        "prerelease": prerelease if has_prerelease else None,
        "has_prerelease": has_prerelease,
        "last_check": state.get("last_success") or 0,
        "last_attempt": state.get("last_attempt") or 0,
        "last_error": state.get("last_error") or "",
    }


def dismiss_update(version=""):
    """关闭更新弹窗：同一版本不再弹窗，但红点仍保留。"""
    with _lock:
        state = load_state()
        stable = state.get("stable") or {}
        tag = str(stable.get("tag") or "").strip()
        if not tag:
            return notification()
        if version and str(version) != tag:
            raise UpdateError("更新版本已变化，请刷新页面")
        state["dismissed_version"] = tag
        save_state(state)
    return notification()


def _auto_check_due():
    state = load_state()
    last_attempt = float(state.get("last_attempt") or 0.0)
    if last_attempt <= 0:
        return True
    interval = RETRY_INTERVAL if state.get("last_error") else CHECK_INTERVAL
    return time.time() - last_attempt >= interval


def _auto_check_loop():
    log = _logger()
    while True:
        try:
            if load_config().get("auto_check") and _auto_check_due():
                log.info("自动检查更新开始（每日检查）")
                try:
                    info = check_for_update(force=True)
                    if info.get("has_update"):
                        log.info(
                            "自动检查更新发现新版本：%s（当前 %s）",
                            info.get("latest"), info.get("current"),
                        )
                    else:
                        log.info("自动检查更新：当前已是最新正式版（%s）", info.get("current"))
                except UpdateError as e:
                    _record_check_error(str(e))
                    log.warning("自动检查更新失败：%s", e)
        except Exception:  # noqa: BLE001
            log.exception("自动检查更新线程异常")
        _auto_wake.wait(AUTO_CHECK_POLL)
        _auto_wake.clear()


def start_auto_checker():
    """启动每日自动检查更新线程（幂等）。"""
    global _auto_thread
    with _lock:
        if _auto_thread is not None and _auto_thread.is_alive():
            return
        _auto_thread = threading.Thread(
            target=_auto_check_loop, name="qdjob-auto-update", daemon=True
        )
        _auto_thread.start()


# ==================== 镜像测速 / 下载 ====================
def _mirror_url(prefix, url):
    return prefix.rstrip("/") + "/" + url.lstrip("/")


def _measure_one(prefix, url, timeout=3.0):
    target = _mirror_url(prefix, url)
    start = time.perf_counter()
    head_error = None
    try:
        with _open(target, method="HEAD", timeout=timeout) as resp:
            resp.read(0)
        return prefix, (time.perf_counter() - start) * 1000.0, ""
    except urllib.error.HTTPError as e:
        # 仅对「不支持 HEAD」的 HTTP 错误再尝试 Range 请求；
        # 超时/连接失败直接判定为不可用，避免每个镜像等两轮超时。
        if e.code in (400, 403, 405, 501):
            head_error = e
    except Exception:  # noqa: BLE001
        return prefix, None, "HEAD 请求超时或连接失败"
    try:
        with _open(target, headers={"Range": "bytes=0-2047"}, timeout=timeout) as resp:
            resp.read(2048)
        return prefix, (time.perf_counter() - start) * 1000.0, ""
    except Exception as e:  # noqa: BLE001
        return prefix, None, str(e) if head_error is None else f"{head_error}; {e}"


def test_mirrors(url):
    """并发测试镜像，返回按延迟排序的成功列表与失败列表。"""
    mirrors = load_config()["mirrors"]
    results = []
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(mirrors)))) as pool:
        futures = [pool.submit(_measure_one, prefix, url) for prefix in mirrors]
        for future in as_completed(futures):
            results.append(future.result())
    ok = sorted([r for r in results if r[1] is not None], key=lambda item: item[1])
    failed = [r for r in results if r[1] is None]
    with _lock:
        _task["mirror_tests"] = [
            {"mirror": prefix, "ms": round(ms, 1), "error": ""} for prefix, ms, _ in ok
        ] + [
            {"mirror": prefix, "ms": None, "error": error} for prefix, _, error in failed
        ]
    return ok, failed


def _source_candidates(asset_url):
    config = load_config()
    if config["mode"] == "direct":
        return [("", asset_url)], []
    _set_task(state="testing", message="正在测试镜像延迟...", percent=2)
    ok, failed = test_mirrors(asset_url)
    candidates = [(_mirror_url(prefix, asset_url), prefix) for prefix, _, _ in ok]
    # 镜像全部失败时回退直连/系统代理，保证还有一次机会
    candidates.append((asset_url, ""))
    return candidates, failed


def _download(asset_url, target_path, asset, label):
    expected = int(asset.get("size") or 0)
    digest = str(asset.get("digest") or "")
    hasher = hashlib.sha256() if digest.startswith("sha256:") else None
    part_path = target_path + ".part"
    downloaded = 0
    start = time.time()
    last_update = 0.0
    try:
        with _open(asset_url, timeout=60.0) as resp, open(part_path, "wb") as f:
            header_total = int(resp.headers.get("Content-Length") or 0)
            total = expected or header_total
            _set_task(total=total, downloaded=0, percent=0, mirror=label or "直连/系统代理")
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if hasher is not None:
                    hasher.update(chunk)
                now = time.time()
                if now - last_update >= 0.25:
                    last_update = now
                    elapsed = max(0.001, now - start)
                    percent = int(downloaded * 100 / total) if total else 0
                    _set_task(
                        downloaded=downloaded,
                        total=total,
                        percent=min(99, percent),
                        speed=downloaded / elapsed,
                    )
        if expected and downloaded != expected:
            raise UpdateError(f"下载大小不符：期望 {expected} 字节，实际 {downloaded} 字节")
        if hasher is not None:
            actual = "sha256:" + hasher.hexdigest()
            if actual.lower() != digest.lower():
                raise UpdateError("下载文件 SHA256 校验失败")
        os.replace(part_path, target_path)
        _set_task(percent=100, downloaded=downloaded, total=downloaded)
        return downloaded
    except Exception:
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except OSError:
            pass
        raise


def _safe_extract(zip_path, dest):
    root = os.path.abspath(dest)
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or name.startswith("../") or "/../" in name:
                raise UpdateError(f"压缩包包含非法路径：{info.filename}")
            parts = [part for part in name.split("/") if part not in ("", ".")]
            if not parts:
                continue
            target = os.path.abspath(os.path.join(root, *parts))
            if target != root and not target.startswith(root + os.sep):
                raise UpdateError(f"压缩包包含非法路径：{info.filename}")
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def _find_file(root, name):
    direct = os.path.join(root, name)
    if os.path.isfile(direct):
        return direct
    matches = []
    for base, _dirs, files in os.walk(root):
        if name in files:
            matches.append(os.path.join(base, name))
    if not matches:
        return None
    matches.sort(key=len)
    return matches[0]


def _set_task(**kwargs):
    with _lock:
        _task.update(kwargs)
        if kwargs.get("state") in ("done", "error", "idle"):
            _task["finished"] = time.time()


def task_snapshot():
    with _lock:
        return dict(_task)


def status():
    config = load_config()
    return {
        "config": config,
        "current": app_info.VERSION,
        "platform": platform_label(),
        "packaged": run_manager.is_compiled(),
        "docker": lifecycle.is_docker(),
        "task": task_snapshot(),
        "mirrors_default": list(DEFAULT_MIRRORS),
        "releases_page": RELEASES_PAGE,
        "notification": notification(),
    }


def _busy():
    with _lock:
        return _task.get("state") in ACTIVE_STATES or (
            _thread is not None and _thread.is_alive()
        )


def _update_dir():
    return wc.state_subdir(UPDATE_DIR, ".updates")


def _cleanup_old_updates(keep=None):
    root = _update_dir()
    if not os.path.isdir(root):
        return
    now = time.time()
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if keep and os.path.abspath(path) == os.path.abspath(keep):
            continue
        try:
            if os.path.isdir(path) and now - os.path.getmtime(path) > 86400:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


# ==================== 安装 ====================
def _check_target_writable(path):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    if not os.path.isdir(directory):
        raise UpdateError(f"目标目录不存在：{directory}")
    if not os.access(directory, os.W_OK):
        raise UpdateError(f"没有写入权限：{directory}（Docker 请以 root 运行）")
    probe = os.path.join(directory, ".qdjob_write_test")
    try:
        with open(probe, "wb"):
            pass
        os.remove(probe)
    except OSError as e:
        raise UpdateError(f"没有写入权限：{directory}（{e}）") from e


def _qdjob_running():
    try:
        with open(run_manager.run_state_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        pid = int(data.get("pid") or 0)
    except (OSError, ValueError, TypeError):
        return False
    return bool(pid) and instance.pid_alive(pid)


def _current_executable():
    """尽量定位「用户启动的那个可执行文件」（单文件 exe / Docker 内路径）。"""
    candidates = [sys.argv[0] if sys.argv else "", sys.executable]
    # Docker 中若 argv[0] 指向临时解包路径，回退到镜像内的安装位置
    if lifecycle.is_docker():
        for candidate in candidates:
            if not candidate:
                continue
            installed = os.path.join("/usr/local/bin", os.path.basename(candidate))
            if os.path.isfile(installed):
                candidates.insert(0, installed)
                break
    for candidate in candidates:
        if not candidate:
            continue
        try:
            if os.path.isfile(candidate):
                return os.path.realpath(candidate)
        except OSError:
            continue
    return os.path.realpath(sys.executable)


def _install_targets():
    web_target = _current_executable() if run_manager.is_compiled() else None
    core_target = run_manager.find_qdjob_executable()
    if core_target:
        core_target = os.path.realpath(core_target)
    return web_target, core_target


def _install_files(extracted, web_target, core_target):
    names = platform_files()
    web_src = _find_file(extracted, names["web"])
    core_src = _find_file(extracted, names["core"])
    if not web_src:
        raise UpdateError(f"更新包中未找到 {names['web']}")
    files = [{"source": web_src, "target": web_target}]
    if core_target:
        if not core_src:
            raise UpdateError(f"更新包中未找到 {names['core']}")
        files.append({"source": core_src, "target": core_target})
    return files


_UPDATE_PS1 = r"""param(
    [Parameter(Mandatory=$true)][int]$WaitPid,
    [Parameter(Mandatory=$true)][string]$MapJson
)
$ErrorActionPreference = 'Stop'
function Write-Log([string]$message) {
    try {
        $line = "[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message
        Add-Content -LiteralPath $map.log -Value $line -Encoding UTF8
    } catch { }
}
try {
    $map = Get-Content -LiteralPath $MapJson -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
    exit 1
}
Write-Log "Waiting for old process $WaitPid to exit..."
while ($true) {
    $proc = Get-Process -Id $WaitPid -ErrorAction SilentlyContinue
    if (-not $proc) { break }
    Start-Sleep -Milliseconds 300
}
$replaced = @()
$backed = @{}
try {
    $done = $false
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        try {
            foreach ($item in $map.files) {
                $new = [string]$item.new
                $target = [string]$item.target
                if (-not (Test-Path -LiteralPath $new)) { throw "missing new file: $new" }
                if ((Test-Path -LiteralPath $target) -and (-not $backed.ContainsKey($target))) {
                    Copy-Item -LiteralPath $target -Destination ($target + '.old') -Force
                    $backed[$target] = $true
                }
                Copy-Item -LiteralPath $new -Destination $target -Force
                if ($replaced -notcontains $target) { $replaced += $target }
                Write-Log "Replaced $target"
            }
            $done = $true
            break
        } catch {
            Write-Log ("Replace attempt {0} failed: {1}" -f $attempt, $_.Exception.Message)
            Start-Sleep -Milliseconds 500
        }
    }
    if (-not $done) { throw "could not replace files (still locked)" }
    Write-Log "Starting new version..."
    if ([string]::IsNullOrEmpty([string]$map.args)) {
        Start-Process -FilePath ([string]$map.exe) `
            -WorkingDirectory ([string]$map.cwd) -WindowStyle Hidden
    } else {
        Start-Process -FilePath ([string]$map.exe) -ArgumentList ([string]$map.args) `
            -WorkingDirectory ([string]$map.cwd) -WindowStyle Hidden
    }
    Write-Log "Update completed."
} catch {
    Write-Log ("Update failed: " + $_.Exception.Message)
    foreach ($target in $replaced) {
        if (Test-Path -LiteralPath ($target + '.old')) {
            Copy-Item -LiteralPath ($target + '.old') -Destination $target -Force
        }
    }
    exit 1
} finally {
    foreach ($path in $map.cleanup) {
        try { Remove-Item -LiteralPath ([string]$path) -Recurse -Force -ErrorAction SilentlyContinue } catch { }
    }
    try { Remove-Item -LiteralPath $MapJson -Force -ErrorAction SilentlyContinue } catch { }
    try { Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue } catch { }
}
"""


def _install_windows(files, staging, version):
    if not files:
        raise UpdateError("没有可更新的文件")
    helper_dir = staging
    os.makedirs(helper_dir, exist_ok=True)
    script_path = os.path.join(helper_dir, "apply_update.ps1")
    map_path = os.path.join(helper_dir, "apply_update.json")
    log_path = os.path.join(wc.logs_dir(), "update.log")
    with open(script_path, "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write(_UPDATE_PS1)

    restart_args = lifecycle.get_restart_args()
    args = list(restart_args[1:]) if restart_args else []
    args_line = subprocess.list2cmdline(args)
    payload = {
        "log": log_path,
        "files": [{"new": item["source"], "target": item["target"]} for item in files],
        "exe": files[0]["target"],
        "args": args_line,
        "cwd": wc.get_workdir(),
        "version": version,
        "cleanup": [staging],
    }
    with open(map_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    powershell = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32", "WindowsPowerShell", "v1.0", "powershell.exe",
    )
    if not os.path.isfile(powershell):
        powershell = shutil.which("powershell") or "powershell"
    creationflags = 0
    if platform.system() == "Windows":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    try:
        subprocess.Popen(
            [
                powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-WindowStyle", "Hidden", "-File", script_path,
                "-WaitPid", str(os.getpid()), "-MapJson", map_path,
            ],
            cwd=wc.get_workdir(),
            close_fds=True,
            creationflags=creationflags,
        )
    except Exception as e:  # noqa: BLE001
        raise UpdateError(f"无法启动更新助手：{e}") from e


def _install_posix(files, staging, version):
    for item in files:
        target = item["target"]
        source = item["source"]
        mode = 0o755
        try:
            mode = os.stat(target).st_mode & 0o777
        except OSError:
            pass
        tmp = target + ".new"
        shutil.copy2(source, tmp)
        os.chmod(tmp, mode | 0o111)
        os.replace(tmp, target)
        _logger().info("已替换更新文件：%s", target)
    try:
        shutil.rmtree(staging, ignore_errors=True)
    except OSError:
        pass

    _set_task(state="restarting", message="更新完成，正在重启 WebUI...", percent=100)
    time.sleep(1.0)

    restart_args = lifecycle.get_restart_args()
    if not restart_args:
        restart_args = [files[0]["target"]]
    exe = files[0]["target"]
    args = list(restart_args)
    args[0] = exe
    try:
        os.execv(exe, args)
    except Exception as e:  # noqa: BLE001
        raise UpdateError(f"更新完成但重启失败：{e}，请手动重启程序") from e


def _install(extracted, staging, version):
    if not run_manager.is_compiled():
        raise UpdateError("源码运行不支持自动替换，请使用 git pull 更新")
    web_target, core_target = _install_targets()
    if not web_target:
        raise UpdateError("无法定位当前 WebUI 可执行文件")
    files = _install_files(extracted, web_target, core_target)
    if core_target and _qdjob_running():
        raise UpdateError("QDjob 正在执行任务，请等任务结束后再更新")
    for item in files:
        _check_target_writable(item["target"])

    _set_task(state="installing", message="正在替换程序文件...", percent=99)
    if platform.system() == "Windows":
        _install_windows(files, staging, version)
        _set_task(state="restarting", message="更新完成，正在重启 WebUI...", percent=100)
        time.sleep(1.2)
        # 交给 PowerShell 助手等待本进程退出后替换并启动新版本
        os._exit(0)
    else:
        _install_posix(files, staging, version)


# ==================== 任务入口 ====================
def _run_update(target="stable"):
    staging = None
    try:
        _set_task(
            state="checking", message="正在检查更新...", percent=0, error="",
            downloaded=0, total=0, speed=0, mirror="", mirror_tests=[], started=time.time(),
        )
        info = check_for_update(force=True)
        if target == "prerelease":
            release = info.get("prerelease")
            if not release or not info.get("has_prerelease"):
                _set_task(
                    state="done",
                    message=f"当前没有可用的预发布版本（当前 {app_info.VERSION}）",
                    percent=100,
                )
                return
        else:
            release = info.get("release")
            if not info.get("has_update") or not release:
                _set_task(
                    state="done",
                    message=f"当前已是最新正式版（{app_info.VERSION}）",
                    percent=100,
                )
                return
        asset = release.get("asset")
        if not asset:
            raise UpdateError(info.get("asset_error") or "当前平台的更新包不存在")
        version = str(release.get("tag") or "").strip()
        if not version:
            raise UpdateError("Release 版本号为空")
        asset_url = asset.get("download_url") or ""
        if not asset_url:
            raise UpdateError("Release 资源下载地址为空")

        staging = os.path.join(_update_dir(), re.sub(r"[^0-9A-Za-z._-]", "_", version or "latest"))
        if os.path.isdir(staging):
            shutil.rmtree(staging, ignore_errors=True)
        os.makedirs(staging, exist_ok=True)
        _cleanup_old_updates(keep=staging)

        candidates, failed = _source_candidates(asset_url)
        if not candidates:
            raise UpdateError("没有可用的下载源")
        zip_path = os.path.join(staging, asset.get("name") or "update.zip")
        last_error = None
        for url, prefix in candidates:
            try:
                _set_task(
                    state="downloading",
                    message=f"正在下载 {version} ...",
                    error="",
                    version=version,
                    mirror=prefix or "直连/系统代理",
                )
                _download(url, zip_path, asset, prefix)
                last_error = None
                break
            except Exception as e:  # noqa: BLE001
                last_error = e
                _logger().warning("下载源失败（%s）：%s", prefix or "direct", e)
                continue
        if last_error is not None:
            raise UpdateError(f"所有下载源均失败：{last_error}")

        _set_task(state="extracting", message="正在解压并校验更新包...", percent=99)
        extracted = os.path.join(staging, "extracted")
        if os.path.isdir(extracted):
            shutil.rmtree(extracted, ignore_errors=True)
        _safe_extract(zip_path, extracted)
        try:
            os.remove(zip_path)
        except OSError:
            pass
        _install(extracted, staging, version)
        _set_task(state="done", message="更新完成", percent=100)
    except UpdateError as e:
        _set_task(state="error", message=str(e), error=str(e))
        _logger().error("在线更新失败：%s", e)
    except Exception as e:  # noqa: BLE001
        _set_task(state="error", message=f"更新失败：{e}", error=str(e))
        _logger().exception("在线更新异常")
    finally:
        if staging and platform.system() != "Windows":
            if os.path.isdir(staging):
                shutil.rmtree(staging, ignore_errors=True)


def start_update(target="stable"):
    """启动后台更新任务；target 为 stable（正式版）或 prerelease（预发布版）。"""
    global _thread
    if target not in ("stable", "prerelease"):
        raise UpdateError("更新目标无效")
    with _lock:
        if _task.get("state") in ACTIVE_STATES or (_thread is not None and _thread.is_alive()):
            raise UpdateError("已有更新任务正在进行")
        if not run_manager.is_compiled():
            raise UpdateError("源码运行不支持自动更新")
        _thread = threading.Thread(
            target=_run_update, args=(target,), name="qdjob-updater", daemon=True
        )
        _thread.start()
    return True
