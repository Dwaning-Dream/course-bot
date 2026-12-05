"""选课窗口：扫码登录 → 扫描课程列表 → 用户选择一门课。

窗口只负责「选出课程」，不负责跑课。扫课程是网络+浏览器操作，放在
``CourseScanWorker`` 里跑，界面期间保持可响应，状态栏能一直提示「正在等待扫码」。

登录态以 ``data/browser/state.json`` 里的真实 Cookie 为准。
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

import course_picker
import progress
from logger import get
from worker import CourseScanWorker

logger = get(__name__)

STATUS_STYLES = {
    "idle": "background:#fafbfc; color:#57606a; padding:8px; border-radius:6px;",
    "busy": "background:#fff8e5; color:#9a6700; padding:8px; border-radius:6px;",
    "ok": "background:#e6f4ea; color:#1a7f37; padding:8px; border-radius:6px;",
    "error": "background:#ffeaea; color:#cf222e; padding:8px; border-radius:6px;",
}


class CourseDialog(QDialog):
    """课程选择窗口。

    扫描完成前「开始学习」保持禁用：没有课程可选时点下去只会得到一个空动作。
    表格只展示课程名与库内进度，节数与完成数来自进度库，没同步过的课显示
    「未同步」，选中后主窗口会自动补扫。
    """

    COL_NAME = 0
    COL_PROGRESS = 1

    def __init__(
        self,
        conn,
        parent=None,
        *,
        worker_factory: Optional[Callable[[], Any]] = None,
        login_timeout: int = 180,
    ):
        """搭建界面并绑定后台扫描任务工厂。

        Args:
            conn: SQLite 连接，用于查课程已记录的节数。
            parent: 父窗口。
            worker_factory: 返回扫描任务对象的工厂，供测试注入假实现；为空时用
                真实的 ``CourseScanWorker``。
            login_timeout: 等待扫码的最长秒数。

        Returns:
            None
        """
        super().__init__(parent)
        self.conn = conn
        self.login_timeout = login_timeout
        self._worker_factory = worker_factory or (
            lambda: CourseScanWorker(self, login_timeout=self.login_timeout)
        )
        self._worker: Any = None
        self._rows: list[dict[str, Any]] = []
        self._visible: list[dict[str, Any]] = []
        self.selected: Optional[dict[str, Any]] = None
        self.setWindowTitle("选择课程")
        self.setMinimumSize(620, 560)
        self._build_ui()

    # ---------- 界面 ----------

    def _build_ui(self) -> None:
        """一次性构建控件。

        Returns:
            None
        """
        root = QVBoxLayout(self)

        title = QLabel("选择要学习的课程")
        title.setStyleSheet("font-size:17px; font-weight:600;")
        root.addWidget(title)

        hint = QLabel(
            "首次使用会打开浏览器窗口，请在手机学习通扫码登录；已登录则直接扫描。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#57606a;")
        root.addWidget(hint)

        self.status_label = QLabel("准备就绪")
        self.status_label.setObjectName("lbl_scan_state")
        self.status_label.setStyleSheet(STATUS_STYLES["idle"])
        self.status_label.setWordWrap(True)
        root.addWidget(self.status_label)

        self.search = QLineEdit()
        self.search.setObjectName("edit_search")
        self.search.setPlaceholderText("按课程名或课程 id 过滤")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.on_filter)
        root.addWidget(self.search)

        self.table = QTableWidget(0, 2)
        self.table.setObjectName("tbl_courses")
        self.table.setHorizontalHeaderLabels(["课程", "已记录进度"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(self.COL_NAME, QHeaderView.Stretch)
        header.setSectionResizeMode(self.COL_PROGRESS, QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self.on_selection_changed)
        self.table.itemDoubleClicked.connect(lambda *_: self.accept())
        root.addWidget(self.table, 1)

        self.count_label = QLabel("")
        self.count_label.setStyleSheet("color:#57606a;")
        root.addWidget(self.count_label)

        buttons = QHBoxLayout()
        self.btn_rescan = QPushButton("重新扫描")
        self.btn_rescan.setObjectName("btn_rescan")
        self.btn_rescan.clicked.connect(self.start_scan)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("btn_cancel")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("开始学习")
        self.btn_ok.setObjectName("btn_ok")
        self.btn_ok.setStyleSheet("background:#2f6feb; color:#fff;")
        self.btn_ok.setEnabled(False)
        self.btn_ok.clicked.connect(self.accept)
        buttons.addWidget(self.btn_rescan)
        buttons.addStretch(1)
        buttons.addWidget(self.btn_cancel)
        buttons.addWidget(self.btn_ok)
        root.addLayout(buttons)

    def _set_status(self, text: str, kind: str = "idle") -> None:
        """更新状态条文字与配色。

        Args:
            text: 状态文案。
            kind: idle / busy / ok / error 之一。

        Returns:
            None
        """
        self.status_label.setText(text)
        self.status_label.setStyleSheet(STATUS_STYLES.get(kind, STATUS_STYLES["idle"]))

    # ---------- 扫描 ----------

    def start_scan(self) -> None:
        """启动后台扫描（可重复点击，扫描中会先忽略）。

        Returns:
            None
        """
        if self._worker is not None:
            return
        self._set_status(
            f"正在打开浏览器…（最多等待扫码 {self.login_timeout} 秒）", "busy"
        )
        # 重扫时旧的选择必须清掉：否则「开始学习」会在新列表还没渲染时就被启用，
        # 点下去拿到的是上一轮那门课
        self.selected = None
        self.btn_ok.setEnabled(False)
        self.btn_rescan.setEnabled(False)
        self.table.setRowCount(0)
        self.count_label.setText("")

        try:
            worker = self._worker_factory()
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"无法启动扫描：{exc}", "error")
            self.btn_rescan.setEnabled(True)
            return

        self._worker = worker
        worker.courses_ready.connect(self.on_courses)
        worker.error_raised.connect(self.on_error)
        worker.log_message.connect(self._on_worker_log)
        if hasattr(worker, "cancelled"):
            worker.cancelled.connect(self._on_cancelled)
        worker.finished.connect(self.on_worker_finished)
        worker.start()

    def _on_worker_log(self, level: str, text: str) -> None:
        """扫描过程中的日志只挑关键信息显示，其余打到程序日志。

        Args:
            level: 日志级别名。
            text: 日志正文。

        Returns:
            None
        """
        logger.info("[选课] %s: %s", level, text)

    def on_courses(self, courses: list[dict[str, Any]]) -> None:
        """收到课程列表：先全量登记到进度库，再合并库内进度并填表。

        登记是「以本次扫描为准」的：扫到的全部写入（没同步章节的课也写，课程名与
        链接先记住），没扫到的课程会被标记为不再展示。这样用户换号或退课后，主界面
        不会一直挂着一堆打不开的旧课。

        落库失败不影响选课——列表照常显示，只是本次不登记，日志留痕。

        Args:
            courses: ``scanner.scan_courses`` 的结果。

        Returns:
            None
        """
        courses = list(courses or [])
        try:
            written = progress.sync_course_list(self.conn, courses)
            logger.info("课程清单已登记 %d 门", written)
        except Exception as exc:  # noqa: BLE001
            logger.warning("课程清单落库失败，本次仅显示不登记：%s", exc)

        try:
            lib_courses = progress.all_courses(self.conn)
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取库内课程进度失败，进度列按未同步显示：%s", exc)
            lib_courses = []
        self._rows = course_picker.merge_courses(courses, lib_courses)
        self._fill(self.search.text())
        if not self._rows:
            self._set_status("没有扫描到课程，请确认账号下已有课程", "error")
        else:
            done = sum(1 for r in self._rows if int(r.get("total") or 0) > 0)
            self._set_status(
                f"已登录，扫描到 {len(self._rows)} 门课程（{done} 门已有进度记录）",
                "ok",
            )

    def on_filter(self, text: str = "") -> None:
        """按搜索词重填表格。

        Args:
            text: 搜索词。

        Returns:
            None
        """
        self._fill(text)

    def _fill(self, keyword: str) -> None:
        """用过滤后的行重建表格，尽量保持原选中项。

        Args:
            keyword: 搜索词。

        Returns:
            None
        """
        keep = self.selected.get("course_id") if self.selected else None
        rows = course_picker.filter_rows(self._rows, keyword)
        self._visible = rows
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            name_item = QTableWidgetItem(str(row["name"]))
            name_item.setData(Qt.UserRole, row)
            self.table.setItem(i, self.COL_NAME, name_item)
            self.table.setItem(i, self.COL_PROGRESS, QTableWidgetItem(course_picker.progress_text(row)))
        if keyword.strip():
            self.count_label.setText(f"筛选出 {len(rows)} / {len(self._rows)} 门")
        else:
            self.count_label.setText(f"共 {len(rows)} 门课程")
        if keep is not None:
            for i, row in enumerate(rows):
                if str(row.get("course_id")) == str(keep):
                    self.table.selectRow(i)
                    break

    def on_selection_changed(self) -> None:
        """选中行变化时更新 ``selected`` 并启用「开始学习」。

        Returns:
            None
        """
        row = self._current_row()
        self.selected = row
        self.btn_ok.setEnabled(row is not None and self._worker is None)

    def _current_row(self) -> Optional[dict[str, Any]]:
        """取当前选中行对应的课程数据。

        Returns:
            Optional[dict[str, Any]]: 课程行；没有选中时返回 None。
        """
        index = self.table.currentRow()
        if index < 0 or index >= len(self._visible):
            return None
        item = self.table.item(index, self.COL_NAME)
        return item.data(Qt.UserRole) if item else None

    def on_error(self, error_type: str, description: str) -> None:
        """扫描失败：把原因显示在状态条，并允许重试。

        Args:
            error_type: 错误类型标识。
            description: 错误描述。

        Returns:
            None
        """
        self._set_status(f"扫描失败：{description}", "error")
        logger.warning("选课扫描失败 [%s]：%s", error_type, description)

    def _on_cancelled(self) -> None:
        """扫描被用户中断（关闭窗口），无需提示错误。

        Returns:
            None
        """
        self._set_status("已取消扫描", "idle")

    def on_worker_finished(self) -> None:
        """线程结束后清理引用并恢复按钮。

        必须清空 ``_worker``：否则再次点「重新扫描」会因为「已有任务」被直接忽略，
        表现为按钮点了没反应。

        Returns:
            None
        """
        worker = self._worker
        self._worker = None
        # 用户可能反复点「重新扫描」；不回收的话，已结束的 QThread 会一直挂在
        # 对话框下累积
        if worker is not None:
            worker.deleteLater()
        self.btn_rescan.setEnabled(True)
        self.btn_ok.setEnabled(self.selected is not None)

    # ---------- 关闭 ----------

    def accept(self) -> None:
        """确认选择；没有选中课程时不关闭窗口。

        Returns:
            None
        """
        row = self._current_row()
        if row is None:
            self._set_status("请先在列表里选择一门课程", "error")
            return
        self.selected = row
        super().accept()

    def reject(self) -> None:
        """取消关闭；扫描仍在进行时先中断并等待线程收尾。

        直接关窗会让 QThread 在对象销毁后继续跑，Qt 会打印「Destroyed while
        thread is still running」并可能留下浏览器子进程，所以必须等它退出。中断
        通过 ``stop_event`` 传递，最坏情况要等一个 2 秒轮询周期加关闭浏览器的
        时间。

        Returns:
            None
        """
        worker = self._worker
        if worker is not None and worker.isRunning():
            abort = getattr(worker, "abort", None)
            if callable(abort):
                abort()
            if not worker.wait(6000):
                self._set_status("浏览器正在关闭，请稍候再试", "busy")
                return
        super().reject()
