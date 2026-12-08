"""
WebUI 自身的运行日志。

与 QDjob 核心的 logs/login.log 分开，专门记录 WebUI 生命周期相关事件：
启动/退出、单实例判定、端口回退、托盘重建、HTTP 服务异常等。
排查「后台放置一段时间后托盘消失 / 页面异常」时先看 logs/webui.log。

日志文件位于工作目录 logs/webui.log，按天轮转，默认保留 7 天。
"""

import logging
import logging.handlers
import os
import sys
import threading

from core import web_config as wc

LOGGER_NAME = "qdjob.webui"
LOG_NAME = "webui.log"
RETENTION_DAYS = 7

_LOGGER = None
_LOCK = threading.RLock()


def _console_stream():
    """返回可用的控制台流；打包后无控制台时返回 None。"""
    for stream in (sys.stderr, sys.stdout):
        if stream is None:
            continue
        try:
            stream.write("")
            return stream
        except Exception:  # noqa: BLE001
            continue
    return None


def get_logger():
    """获取（并按需初始化）WebUI 日志器。"""
    global _LOGGER
    with _LOCK:
        if _LOGGER is not None:
            return _LOGGER

        logger = logging.getLogger(LOGGER_NAME)
        logger.setLevel(logging.INFO)
        # 不向 root 传播，避免与 QDjob 的 logger 互相影响
        logger.propagate = False
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001
                pass

        formatter = logging.Formatter(
            "%(asctime)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )

        stream = _console_stream()
        if stream is not None:
            console = logging.StreamHandler(stream)
            console.setFormatter(formatter)
            logger.addHandler(console)

        try:
            wc.ensure_dirs()
            file_handler = logging.handlers.TimedRotatingFileHandler(
                os.path.join(wc.logs_dir(), LOG_NAME),
                when="midnight",
                backupCount=RETENTION_DAYS,
                encoding="utf-8",
                delay=True,
            )
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except OSError:
            # 工作目录不可写时不阻断程序运行
            pass

        _LOGGER = logger
        return logger


def reset_for_tests():
    """仅测试使用：丢弃当前句柄，便于切换工作目录后重新初始化。"""
    global _LOGGER
    with _LOCK:
        if _LOGGER is not None:
            for handler in _LOGGER.handlers[:]:
                _LOGGER.removeHandler(handler)
                try:
                    handler.close()
                except Exception:  # noqa: BLE001
                    pass
        _LOGGER = None
