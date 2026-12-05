"""自定义控件：日志视图与状态标签。"""
from __future__ import annotations

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QPlainTextEdit

LEVEL_COLORS = {
    "DEBUG": "#8b949e",
    "INFO": "#2f6feb",
    "OK": "#1a7f37",
    "WARN": "#9a6700",
    "WARNING": "#9a6700",
    "ERROR": "#cf222e",
}


class LogBridge(QObject):
    """把任意线程的日志转成 Qt 信号，交给主线程去刷界面。

    为什么必须有这一层：日志的 sink 是全局的（``logger.set_sink``），任何线程
    打日志都会直接回调到界面。``CourseScanWorker`` 在 QThread 里跑
    ``scanner.scan_courses``，它里面的 ``logger.info`` 若直接调
    ``MainWindow.on_log``，就是**在子线程里操作 QWidget**——Windows 上表现为
    进程直接被 access violation 干掉（退出码 139），日志停在崩溃前最后一行。

    ``Signal.emit`` 可以从任意线程调用：接收者属于主线程时，Qt 自动排队，真正
    的槽函数会在主线程事件循环里执行。
    """

    message = Signal(str, str)


class LogView(QPlainTextEdit):
    """滚动日志区，超过上限时丢弃最早的行。"""

    def __init__(self, max_lines: int = 200, parent=None):
        """创建只读、不折行、行数有上限的日志视图。

        用 ``setMaximumBlockCount`` 而不是手动删行：Qt 内部按块裁剪，长跑时不会
        因为删除首行而触发整块重排，界面更稳。

        Args:
            max_lines: 最多保留的日志行数，超出后旧行自动丢弃。
            parent: 父控件。

        Returns:
            None
        """
        super().__init__(parent)
        self.setReadOnly(True)
        self.setMaximumBlockCount(max_lines)
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.setObjectName("log_view")

    def append_line(self, level: str, text: str) -> None:
        """按级别着色追加一行日志，并自动滚到底部。

        日志文本来自标准库 Formatter，形如 ``时间 - 级别 - 正文``；这里截出时分秒
        并重排成对齐格式，是因为时间戳完整写法在窄窗口里会把正文挤掉。

        Args:
            level: 级别名，用于选色。
            text: 已格式化的整行日志。

        Returns:
            None
        """
        color = LEVEL_COLORS.get(level.upper(), "#24292f")
        short = text
        prefix = " - "
        if prefix in text:
            time_part, _, message = text.partition(prefix)
            short = f"{time_part[-8:]} {level.upper():<5} {message}"
        self.appendHtml(
            f'<span style="color:{color}; font-family:Consolas,monospace;">'
            f"{self._escape(short)}</span>"
        )
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    @staticmethod
    def _escape(text: str) -> str:
        """转义 HTML 特殊字符，防止日志内容被当成标签解析。

        日志里常出现 `<div>`、`a & b` 这类页面片段，不转义会破坏富文本结构甚至
        吞掉后续内容。

        Args:
            text: 原始日志文本。

        Returns:
            str: 转义后的文本。
        """
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
