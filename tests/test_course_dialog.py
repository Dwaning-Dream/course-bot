"""选课窗口测试（offscreen，不启动浏览器）。

扫描任务用假 worker 注入：真实 ``CourseScanWorker`` 会打开 Edge 并等待扫码，
在单测里既不现实也不该做。这里只验证窗口自己的状态机——填表、筛选、选中、
确认、失败提示、重复扫描。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QDialog  # noqa: E402

import progress  # noqa: E402


class FakeWorker(QObject):
    """模拟 CourseScanWorker 的信号与生命周期。

    QObject 不需要 QApplication 就能构造，因此可以定义在模块级；只有用到控件时
    才依赖 qapp。
    """

    courses_ready = Signal(object)
    log_message = Signal(str, str)
    error_raised = Signal(str, str)
    cancelled = Signal()
    finished = Signal()

    def __init__(self):
        super().__init__()
        self.started = 0
        self.aborted = 0
        self.running = False

    def start(self):
        self.started += 1
        self.running = True

    def isRunning(self):
        return self.running

    def abort(self):
        self.aborted += 1

    def wait(self, ms=0):
        self.running = False
        return True

    def finish(self):
        """模拟线程正常结束。"""
        self.running = False
        self.finished.emit()


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def ctx(qapp, tmp_path):
    """返回 (对话框, 已创建的假 worker 列表, 数据库连接)。"""
    from ui.course_dialog import CourseDialog

    conn = progress.connect(tmp_path)
    made: list = []

    def factory():
        worker = FakeWorker()
        made.append(worker)
        return worker

    dialog = CourseDialog(conn, worker_factory=factory)
    yield dialog, made, conn
    dialog.close()
    conn.close()


def _scan(dialog, made, courses):
    """启动一次扫描并喂入课程，然后模拟线程结束。"""
    dialog.start_scan()
    worker = made[-1]
    worker.courses_ready.emit(courses)
    worker.finish()
    return worker


COURSES = [
    {"course_id": 900001, "name": "数据结构"},
    {"course_id": 900002, "name": "操作系统"},
]


def test_scan_fills_table_with_library_progress(ctx):
    dialog, made, conn = ctx
    progress.record_section_done(conn, "900001", "901", title="第 1 节")
    progress.sync_sections(conn, "900001", [{"chapter_id": 902, "title": "第 2 节"}])

    _scan(dialog, made, COURSES)

    assert dialog.table.rowCount() == 2
    assert dialog.table.item(0, dialog.COL_NAME).text() == "数据结构"
    assert dialog.table.item(0, dialog.COL_PROGRESS).text() == "1/2 节"
    # 库里没这门课：显示未同步而不是「0/0 节」，后者会被误读成课程没有内容
    assert dialog.table.item(1, dialog.COL_PROGRESS).text() == "未同步"


def test_scan_status_reports_counts(ctx):
    dialog, made, conn = ctx
    progress.record_section_done(conn, "900001", "901", title="第 1 节")

    _scan(dialog, made, COURSES)

    text = dialog.status_label.text()
    assert "2 门课程" in text
    assert "1 门已有进度记录" in text


def test_empty_scan_reports_error(ctx):
    dialog, made, _ = ctx

    _scan(dialog, made, [])

    assert "没有扫描到课程" in dialog.status_label.text()
    assert dialog.table.rowCount() == 0


def test_filter_narrows_rows_and_updates_count(ctx):
    dialog, made, _ = ctx
    _scan(dialog, made, COURSES)

    dialog.search.setText("操作")

    assert dialog.table.rowCount() == 1
    assert dialog.table.item(0, dialog.COL_NAME).text() == "操作系统"
    assert "1 / 2" in dialog.count_label.text()


def test_filter_reset_restores_all_rows(ctx):
    dialog, made, _ = ctx
    _scan(dialog, made, COURSES)

    dialog.search.setText("操作")
    dialog.search.setText("")

    assert dialog.table.rowCount() == 2


def test_selection_enables_ok_and_accept_returns_course(ctx):
    from PySide6.QtWidgets import QDialog

    dialog, made, _ = ctx
    _scan(dialog, made, COURSES)
    assert dialog.btn_ok.isEnabled() is False

    dialog.table.selectRow(1)

    assert dialog.btn_ok.isEnabled() is True
    assert dialog.selected["course_id"] == 900002

    dialog.accept()
    assert dialog.result() == QDialog.Accepted
    assert dialog.selected["name"] == "操作系统"


def test_accept_without_selection_keeps_dialog_open(ctx):
    from PySide6.QtWidgets import QDialog

    dialog, made, _ = ctx
    _scan(dialog, made, COURSES)

    dialog.accept()

    assert dialog.result() != QDialog.Accepted
    assert "请先" in dialog.status_label.text()


def test_error_is_shown_in_status(ctx):
    dialog, made, _ = ctx
    dialog.start_scan()

    made[-1].error_raised.emit("login_expired", "等待扫码超时（180 秒）")

    assert "等待扫码超时" in dialog.status_label.text()
    assert "cf222e" in dialog.status_label.styleSheet()


def test_cancelled_scan_is_not_reported_as_error(ctx):
    dialog, made, _ = ctx
    dialog.start_scan()

    made[-1].cancelled.emit()

    assert dialog.status_label.text() == "已取消扫描"
    assert "cf222e" not in dialog.status_label.styleSheet()


def test_finish_clears_worker_and_allows_rescan(ctx):
    dialog, made, _ = ctx
    _scan(dialog, made, COURSES)

    assert dialog._worker is None
    assert dialog.btn_rescan.isEnabled() is True

    dialog.start_scan()

    assert len(made) == 2
    assert dialog.btn_rescan.isEnabled() is False


def test_rescan_drops_previous_selection(ctx):
    """重扫时旧选择必须清掉，否则会拿到上一轮那门课。"""
    dialog, made, _ = ctx
    _scan(dialog, made, COURSES)
    dialog.table.selectRow(0)
    assert dialog.selected is not None

    dialog.start_scan()

    assert dialog.selected is None
    assert dialog.btn_ok.isEnabled() is False


def test_reject_during_scan_aborts_worker(ctx):
    from PySide6.QtWidgets import QDialog

    dialog, made, _ = ctx
    dialog.start_scan()

    dialog.reject()

    assert made[-1].aborted == 1
    assert dialog.result() != QDialog.Accepted


def test_library_read_failure_degrades_to_unsynced(ctx, monkeypatch):
    """读库失败不能连课程列表一起丢掉，进度列降级为未同步即可。"""
    dialog, made, _ = ctx

    def boom(*_args, **_kwargs):
        raise RuntimeError("库损坏")

    monkeypatch.setattr(progress, "all_courses", boom)
    _scan(dialog, made, COURSES)

    assert dialog.table.rowCount() == 2
    assert dialog.table.item(0, dialog.COL_PROGRESS).text() == "未同步"


# ---------- 扫描即登记 ----------


def test_scan_registers_every_course_to_library(ctx):
    """扫到的课程全部落库，包括一门都还没同步章节的课。"""
    dialog, made, conn = ctx

    _scan(dialog, made, COURSES)

    rows = conn.execute(
        "SELECT ext_id, name, last_seen_at FROM courses ORDER BY ext_id"
    ).fetchall()
    assert [r["ext_id"] for r in rows] == ["900001", "900002"]
    assert rows[0]["name"] == "数据结构"
    assert all(r["last_seen_at"] for r in rows)


def test_rescan_marks_vanished_course_as_gone(ctx):
    """重新扫描少了哪门课，库里就把哪门标记为不再展示。"""
    dialog, made, conn = ctx
    _scan(dialog, made, COURSES)

    _scan(dialog, made, [{"course_id": 900002, "name": "操作系统"}])

    gone = conn.execute(
        "SELECT last_seen_at FROM courses WHERE ext_id = '900001'"
    ).fetchone()
    kept = conn.execute(
        "SELECT last_seen_at FROM courses WHERE ext_id = '900002'"
    ).fetchone()
    assert gone["last_seen_at"] is None
    assert kept["last_seen_at"]


def test_register_failure_does_not_block_listing(ctx, monkeypatch):
    """落库失败只记日志，列表照常显示——选课不能被一次写库异常拦住。"""
    dialog, made, conn = ctx

    def boom(*_args, **_kwargs):
        raise RuntimeError("库只读")

    monkeypatch.setattr(progress, "sync_course_list", boom)
    _scan(dialog, made, COURSES)

    assert dialog.table.rowCount() == 2
    assert dialog.btn_rescan.isEnabled() is True


# ---------- 扫描即登记 ----------




