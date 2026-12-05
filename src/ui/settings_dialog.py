"""设置窗口：对应原型图三个分区，含四个 LLM 降级控件。"""
from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
)

from config import Config


class SectionLabel(QLabel):
    """分区标题标签，用于在表单里分隔「浏览器与任务 / 答题查询 / 异常处理」。"""

    def __init__(self, text: str, parent=None):
        """创建带统一样式的分区标题。

        Args:
            text: 标题文字。
            parent: 父控件。

        Returns:
            None
        """
        super().__init__(text, parent)
        self.setStyleSheet("color:#2f6feb; font-weight:600; margin-top:8px;")


class SettingsDialog(QDialog):
    """设置窗口，对应原型图的三个分区。"""

    def __init__(self, cfg: Config, parent=None):
        """构建设置界面，并用当前配置填充初值。

        直接持有 cfg 对象并就地修改：调用方拿到的是同一个实例，保存时无需再做
        一次字段映射。

        Args:
            cfg: 当前配置对象。
            parent: 父窗口。

        Returns:
            None
        """
        super().__init__(parent)
        self.setWindowTitle("设置")
        self.setMinimumWidth(520)
        self.cfg = cfg
        self._build_ui()
        self.load_from_config()

    def _build_ui(self) -> None:
        """按三个分区构建表单控件。

        控件取值范围与 ``config._validate`` 的约束保持一致，从输入侧就挡住非法值，
        避免用户填完才被静默回退。

        Returns:
            None
        """
        root = QVBoxLayout(self)
        form = QFormLayout()
        root.addLayout(form)

        form.addRow(SectionLabel("浏览器与任务"))
        self.speed = QComboBox()
        self.speed.addItems(["1.0", "1.5", "2.0", "3.0"])
        form.addRow("播放倍速", self.speed)

        self.task_interval = QSpinBox()
        self.task_interval.setRange(0, 3600)
        form.addRow("任务间隔（秒）", self.task_interval)

        self.quiz_interval = QSpinBox()
        self.quiz_interval.setRange(0, 3600)
        form.addRow("答题间隔（秒）", self.quiz_interval)

        form.addRow(SectionLabel("答题查询"))
        self.llm_model = QLineEdit()
        form.addRow("LLM 主模型", self.llm_model)

        self.fallback_model = QLineEdit()
        form.addRow("LLM 备用模型", self.fallback_model)

        self.fallback_retries = QSpinBox()
        self.fallback_retries.setRange(0, 10)
        form.addRow("降级重试次数", self.fallback_retries)

        self.fallback_backoff = QSpinBox()
        self.fallback_backoff.setRange(0, 60)
        form.addRow("降级重试间隔（秒）", self.fallback_backoff)

        self.max_tokens = QSpinBox()
        self.max_tokens.setRange(100, 8000)
        form.addRow("LLM max_tokens", self.max_tokens)

        self.timeout = QSpinBox()
        self.timeout.setRange(5, 300)
        form.addRow("查询超时（秒）", self.timeout)

        self.parallel = QCheckBox("同时查询搜题接口与大模型")
        form.addRow("双路并行", self.parallel)

        self.match_mode = QComboBox()
        self.match_mode.addItems(["strict", "medium", "loose"])
        form.addRow("匹配宽松度", self.match_mode)

        self.synonyms_path = QLineEdit()
        self.synonyms_path.setReadOnly(True)
        form.addRow("同义词表", self.synonyms_path)

        form.addRow(SectionLabel("异常处理"))
        self.max_attempts = QSpinBox()
        self.max_attempts.setRange(1, 20)
        form.addRow("最大重试次数", self.max_attempts)

        self.backoff = QSpinBox()
        self.backoff.setRange(0, 60)
        form.addRow("重试间隔（秒）", self.backoff)

        buttons = QDialogButtonBox(QDialogButtonBox.Cancel | QDialogButtonBox.Save)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def load_from_config(self) -> None:
        """把配置对象的值回填到各控件。

        Returns:
            None
        """
        cfg = self.cfg
        self.speed.setCurrentText(f"{cfg.task.video_speed:.1f}")
        self.task_interval.setValue(cfg.task.task_interval_sec)
        self.quiz_interval.setValue(cfg.task.quiz_interval_sec)
        self.llm_model.setText(cfg.answer.llm_model)
        self.fallback_model.setText(cfg.answer.llm_fallback_model)
        self.fallback_retries.setValue(cfg.answer.llm_fallback_retries)
        self.fallback_backoff.setValue(cfg.answer.llm_fallback_backoff_sec)
        self.max_tokens.setValue(cfg.answer.llm_max_tokens)
        self.timeout.setValue(cfg.answer.query_timeout_sec)
        self.parallel.setChecked(cfg.answer.parallel_query)
        self.match_mode.setCurrentText(cfg.answer.match_mode)
        self.synonyms_path.setText(cfg.answer.synonyms_file)
        self.max_attempts.setValue(cfg.retry.max_attempts)
        self.backoff.setValue(cfg.retry.backoff_sec)

    def collect_to_config(self) -> None:
        """把控件值写回配置对象。

        模型名留空时回落到默认模型，因为空模型名会让 LLM 请求直接 400，且错误
        信息不直观，不如在入口处兜住。

        Returns:
            None
        """
        cfg = self.cfg
        cfg.task.video_speed = float(self.speed.currentText())
        cfg.task.task_interval_sec = self.task_interval.value()
        cfg.task.quiz_interval_sec = self.quiz_interval.value()
        cfg.answer.llm_model = self.llm_model.text().strip() or "qwen4-max"
        cfg.answer.llm_fallback_model = self.fallback_model.text().strip() or "kimi-k3.1-pro"
        cfg.answer.llm_fallback_retries = self.fallback_retries.value()
        cfg.answer.llm_fallback_backoff_sec = self.fallback_backoff.value()
        cfg.answer.llm_max_tokens = self.max_tokens.value()
        cfg.answer.query_timeout_sec = self.timeout.value()
        cfg.answer.parallel_query = self.parallel.isChecked()
        cfg.answer.match_mode = self.match_mode.currentText()
        cfg.retry.max_attempts = self.max_attempts.value()
        cfg.retry.backoff_sec = self.backoff.value()

    def accept(self) -> None:
        """保存前先把控件值同步进配置，再关闭窗口。

        覆盖父类 accept 而不是在按钮上另接槽函数，保证「点保存」和「回车确认」
        两条路径都会落盘。

        Returns:
            None
        """
        self.collect_to_config()
        super().accept()
