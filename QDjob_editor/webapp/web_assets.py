"""
WebUI 静态资源与模板的「内存优先」加载。

背景（重要）：
    Nuitka / PyInstaller 的单文件 exe 运行时会把 web_static、web_templates
    解压到系统临时目录。Windows 的存储感知 / 磁盘清理 / 安全软件可能在一段时间后
    清理这些「长期未使用」的临时文件。此时：
      - 已经渲染过的模板会命中 Jinja 的内存缓存，页面 HTML 仍能返回；
      - 但 Flask 默认的 static 路由每次请求都从磁盘读取，CSS/JS 直接 404；
    表现就是「页面只剩文字、样式全丢」。
    本项目在启动时把静态资源和模板读入内存，并优先从内存提供，
    即使解压目录被系统清理，页面仍能正常显示。

同时保留磁盘回退，方便开发时直接修改 web_static / web_templates。
"""

import mimetypes
import os

from flask import Response, abort, request

STATIC_ENDPOINT = "static"


def _read_static(static_dir):
    assets = {}
    if not static_dir or not os.path.isdir(static_dir):
        return assets
    for base, _dirs, files in os.walk(static_dir):
        for name in files:
            full = os.path.join(base, name)
            rel = os.path.relpath(full, static_dir).replace(os.sep, "/")
            try:
                with open(full, "rb") as f:
                    assets[rel] = f.read()
            except OSError:
                continue
    return assets


def _read_templates(template_dir):
    templates = {}
    if not template_dir or not os.path.isdir(template_dir):
        return templates
    for base, _dirs, files in os.walk(template_dir):
        for name in files:
            if not name.lower().endswith((".html", ".htm", ".txt")):
                continue
            full = os.path.join(base, name)
            rel = os.path.relpath(full, template_dir).replace(os.sep, "/")
            try:
                with open(full, "r", encoding="utf-8") as f:
                    templates[rel] = f.read()
            except OSError:
                continue
    return templates


def load(static_dir, template_dir):
    """读取资源到内存，返回 (static_assets, templates)。"""
    return _read_static(static_dir), _read_templates(template_dir)


def make_loader(template_dir, templates):
    """
    构造模板加载器：优先磁盘（开发时改动立即生效），磁盘缺失时回退到内存。
    打包后磁盘模板被清理也不会出现 TemplateNotFound。
    """
    from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader

    loaders = []
    if template_dir and os.path.isdir(template_dir):
        loaders.append(FileSystemLoader(template_dir))
    if templates:
        loaders.append(DictLoader(templates))
    return ChoiceLoader(loaders)


def _disk_static(static_dir, filename):
    """安全地从磁盘读取静态文件（防路径穿越）。"""
    if not static_dir:
        return None
    root = os.path.abspath(static_dir)
    candidate = os.path.abspath(os.path.join(root, filename))
    if candidate != root and not candidate.startswith(root + os.sep):
        return None
    if not os.path.isfile(candidate):
        return None
    try:
        with open(candidate, "rb") as f:
            return f.read()
    except OSError:
        return None


def register_static(app, assets, static_dir, version="", immutable=True):
    """
    注册 /static/<path:filename> 路由（覆盖 Flask 默认静态路由）。

    资源优先从内存返回；内存中没有时再回退磁盘（方便开发调试）。
    带版本查询串的资源允许长缓存；否则要求浏览器每次重新验证，避免升级后旧 CSS。
    """
    mimetypes.init()

    @app.route("/static/<path:filename>", endpoint=STATIC_ENDPOINT)
    def static_file(filename):
        data = None
        # 开发模式（immutable=False）磁盘优先，改完 CSS/JS 刷新即可看到；
        # 打包运行则内存优先，确保解包目录被清理后依然可用。
        if not immutable:
            data = _disk_static(static_dir, filename)
        if data is None:
            data = assets.get(filename)
        if data is None:
            data = _disk_static(static_dir, filename)
        if data is None:
            abort(404)

        guessed = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        response = Response(data, mimetype=guessed)
        # 页面里的资源链接带 ?v=<版本号>，可安全长缓存；其它情况每次重新验证
        versioned = bool(version) and request.args.get("v") == version
        if immutable and versioned:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response
