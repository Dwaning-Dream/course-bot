"""日志配置：按天文件日志 + 可选 GUI 信号槽输出。"""
from __future__ import annotations

import logging
import re
import sys
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Callable, Optional

LOG_FORMAT = "%(asctime)s [%(levelname)-5s] %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_SENSITIVE_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"(api[_-]?key\s*[=:]\s*)[^\s,;]+", re.IGNORECASE),
    re.compile(r"(Cookie\s*[=:]\s*)[^\s;]+", re.IGNORECASE),
]

_configured = False
_sink: Optional[Callable[[str, str], None]] = None


def sanitize(text: str) -> str:
    """脱敏日志中的密钥与 Cookie。

    日志会落盘并可能被用户贴到 issue 里，Authorization、api_key、Cookie 三类
    必须打码；只保留前缀、替换值部分，便于排查「是不是 key 用错了」。

    Args:
        text: 原始日志文本。

    Returns:
        str: 命中规则的敏感片段替换为 ``***`` 后的文本。
    """
    for pattern in _SENSITIVE_PATTERNS:
        text = pattern.sub(r"\1***", text)
    return text


class SignalHandler(logging.Handler):
    """把日志转发到 GUI 的回调（由 worker 注入，避免业务层依赖 PySide6）。"""

    def emit(self, record: logging.LogRecord) -> None:
        """把一条日志记录交给已注册的 sink。

        回调内异常必须吞掉：日志系统自身报错会递归触发新的日志，进而死循环。
        未注册 sink 时直接返回，使同一套日志配置在无 GUI 环境下也能用。

        Args:
            record: 标准库日志记录对象。

        Returns:
            None
        """
        if _sink is None:
            return
        try:
            _sink(record.levelname, self.format(record))
        except Exception:
            pass


def set_sink(sink: Optional[Callable[[str, str], None]]) -> None:
    """注册或注销 GUI 日志回调。

    Args:
        sink: 接收 ``(级别名, 格式化后文本)`` 的函数；传 None 表示注销。

    Returns:
        None
    """
    global _sink
    _sink = sink


def setup(log_dir: str = "logs", level: int = logging.INFO) -> None:
    """初始化根 logger：按天轮转文件 + 控制台 + GUI 三个输出。

    用模块级 ``_configured`` 做幂等保护，因为 GUI 与 worker 可能各调用一次，
    重复 addHandler 会让每条日志输出多份。

    Args:
        log_dir: 日志目录，不存在会自动创建。
        level: 根 logger 级别，默认 INFO。

    Returns:
        None
    """
    global _configured
    if _configured:
        return
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(LOG_FORMAT, DATE_FORMAT)

    file_handler = TimedRotatingFileHandler(
        str(Path(log_dir) / "coursebot.log"),
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.suffix = "%Y-%m-%d"

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)

    signal_handler = SignalHandler()
    signal_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    root.addHandler(signal_handler)

    # playwright 的 DEBUG 日志极其啰嗦，且含大量无用的 CDP 消息，统一压到 WARNING
    for noisy in ("urllib3", "playwright"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _configured = True


def get(name: str) -> logging.Logger:
    """按模块名取 logger。

    仅是一层薄封装，好处是调用处不必 import logging，且将来要换 logger 实现时
    只改这一处。

    Args:
        name: 通常传 ``__name__``。

    Returns:
        logging.Logger: 对应名称的 logger 实例。
    """
    return logging.getLogger(name)
