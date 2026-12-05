"""待确认报告窗口：冲突题目列表与导出。"""
from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from logger import get
from reporter import REASON_LABELS, export_csv, generate

logger = get(__name__)

COLUMNS = ["#", "题目", "搜题接口答案", "LLM 答案", "原因"]


class ReportDialog(QDialog):
    """待确认题目列表窗口，支持导出 Markdown 与 CSV。"""

    def __init__(self, rows: list[dict[str, Any]], paths: dict[str, str], parent=None):
        """构建报告窗口并立即填充表格。

        数据由调用方一次传入而不在窗口内查库：报告是「某一时刻的快照」，重新查库
        会让导出的内容与用户眼前看到的不一致。

        Args:
            rows: 待确认题目列表。
            paths: 导出路径字典，键为 report_file（Markdown）与 report_csv。
            parent: 父窗口。

        Returns:
            None
        """
        super().__init__(parent)
        self.rows = rows
        self.paths = paths
        self.setWindowTitle("待确认报告")
        self.setMinimumSize(980, 520)
        self._build_ui()
        self.load_rows()

    def _build_ui(self) -> None:
        """构建表头、表格与底部说明。

        只让题目与两路答案三列拉伸，序号和原因保持窄列，方便一眼扫过答案差异。

        Returns:
            None
        """
        root = QVBoxLayout(self)
        head = QHBoxLayout()
        self.chapter_label = QLabel("章节：（无）")
        self.chapter_label.setObjectName("lbl_chapter")
        self.count_label = QLabel("共 0 题需人工确认")
        self.count_label.setObjectName("lbl_count")
        head.addWidget(self.chapter_label)
        head.addWidget(self.count_label)
        head.addStretch(1)

        self.btn_md = QPushButton("导出 Markdown")
        self.btn_md.setObjectName("btn_export_md")
        self.btn_md.clicked.connect(self.export_markdown)
        self.btn_csv = QPushButton("导出 CSV")
        self.btn_csv.setObjectName("btn_export_csv")
        self.btn_csv.clicked.connect(self.do_export_csv)
        head.addWidget(self.btn_md)
        head.addWidget(self.btn_csv)
        root.addLayout(head)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setObjectName("tbl_pending")
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        root.addWidget(self.table)

        note = QLabel("以上题目已自动跳过，未提交答案。请人工核对后在学习通页面手动作答。")
        note.setObjectName("lbl_note")
        note.setStyleSheet("background:#eaf1fe; color:#57606a; padding:12px; border-radius:8px;")
        root.addWidget(note)

    def load_rows(self) -> None:
        """把数据行填入表格，并刷新题数与章节概览。

        空答案显示为「（查询失败）」而非空白，让用户能区分「这路没查到」和
        「确实是空答案」。每格都设 tooltip，长题目被列宽截断时可悬停看全文。

        Returns:
            None
        """
        self.table.setRowCount(len(self.rows))
        for index, row in enumerate(self.rows):
            values = [
                str(index + 1),
                str(row.get("question") or ""),
                str(row.get("search_answer") or "（查询失败）"),
                str(row.get("llm_answer") or "（查询失败）"),
                REASON_LABELS.get(str(row.get("reason")), str(row.get("reason") or "")),
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(index, col, item)
        self.count_label.setText(f"共 {len(self.rows)} 题需人工确认")
        if self.rows:
            first = self.rows[0]
            course = first.get("course_name") or "（无）"
            chapter = first.get("chapter_title") or "（无）"
            self.chapter_label.setText(f"章节：{course} / {chapter}")

    def export_markdown(self) -> None:
        """导出 Markdown 报告，并在标题栏位置显示落地路径。

        用计数标签兼作结果提示，省掉一个额外的弹窗。

        Returns:
            None
        """
        path = generate(self.rows, self.paths.get("report_file", "data/pending_report.md"))
        logger.info("已导出报告：%s", path)
        self.count_label.setText(f"已导出：{path}")

    def do_export_csv(self) -> None:
        """导出 CSV 报告。

        方法名带 do_ 前缀是为了与 ``reporter.export_csv`` 区分，避免与导入的
        同名函数混淆。

        Returns:
            None
        """
        path = export_csv(self.rows, self.paths.get("report_csv", "data/pending_report.csv"))
        logger.info("已导出 CSV：%s", path)
        self.count_label.setText(f"已导出：{path}")
