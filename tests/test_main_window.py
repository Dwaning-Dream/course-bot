"""主窗口选节逻辑测试（offscreen）。

这里防的是一类只会在界面里暴露的错：业务数据存进 ``Qt.UserRole`` 时参数写错，
Python 不报错，但取出来是 None，表现为「点了开始却说没有课程 id」。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import progress  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def window(qapp, tmp_path):
    from ui.main_window import MainWindow

    conn = progress.connect(tmp_path)
    cfg = SimpleNamespace(gui=SimpleNamespace(log_lines=50))
    win = MainWindow(cfg, conn, lambda course_id: None)
    yield win
    win.close()
    conn.close()


def _seed(conn):
    """造一门课：3 节，其中第 2 节已完成。"""
    progress.record_section_done(conn, "900001", "900101", title="第 1 节")
    progress.sync_sections(
        conn,
        "900001",
        [
            {"chapter_id": 900102, "title": "第 2 节"},
            {"chapter_id": 900103, "title": "第 3 节"},
        ],
    )
    return progress.all_courses(conn)


def test_course_and_section_ids_survive_qt_storage(window):
    from ui.main_window import ROLE_EXT_ID

    courses = _seed(window.conn)
    window.load_chapters(courses)

    course_item = window.tree.topLevelItem(0)
    assert str(course_item.data(0, ROLE_EXT_ID)) == "900001"

    window.on_chapter_selected(course_item.child(0), 0)
    assert window._course_ext_id() == 900001


def test_pending_sections_start_from_selection(window):
    courses = _seed(window.conn)
    window.load_chapters(courses)
    course_item = window.tree.topLevelItem(0)

    window.on_chapter_selected(course_item.child(0), 0)
    assert [s[0] for s in window.pending_sections()] == ["900102", "900103"]

    # 从第 2 节起：它自己未完成，应包含在内
    window.on_chapter_selected(course_item.child(1), 0)
    assert [s[0] for s in window.pending_sections()] == ["900102", "900103"]

    # 从第 3 节起：只剩它自己
    window.on_chapter_selected(course_item.child(2), 0)
    assert [s[0] for s in window.pending_sections()] == ["900103"]


def test_pending_sections_skip_done(window):
    """已完成的节不出现在待跑列表里，即使用户把它选为起点。"""
    courses = _seed(window.conn)
    window.load_chapters(courses)
    course_item = window.tree.topLevelItem(0)

    window.on_chapter_selected(course_item.child(0), 0)
    assert "900101" not in [s[0] for s in window.pending_sections()]


def test_clicking_course_row_does_not_select_section(window):
    courses = _seed(window.conn)
    window.load_chapters(courses)

    window.on_chapter_selected(window.tree.topLevelItem(0), 0)
    assert window.current_item is None
    assert window.pending_sections() == []


def test_start_without_sections_warns(window):
    """没有待跑节时不能静默什么都不做。"""
    courses = _seed(window.conn)
    window.load_chapters(courses)
    window.on_chapter_selected(window.tree.topLevelItem(0).child(0), 0)
    window.current_item = None  # 模拟选中被清空

    logs: list[tuple[str, str]] = []
    window.on_log = lambda level, text: logs.append((level, text))
    window.on_start()

    assert any(level == "WARN" for level, _ in logs)
    assert window.worker is None


# ---------- 分拣结果回填到树 ----------


def test_icon_skipped_section_is_marked_done(window):
    """按页面状态跳过的节要在树上显示为已完成。"""
    from models import ChapterStatus
    from ui.main_window import ROLE_STATUS

    courses = _seed(window.conn)
    window.load_chapters(courses)

    window.on_sections_planned([("900102", "第 2 节")], [("900103", "第 3 节", "skip_icon")])

    node = window.tree.topLevelItem(0).child(2)
    assert node.data(0, ROLE_STATUS) == ChapterStatus.DONE.value
    assert "已完成" in node.text(0)


def test_skip_done_reason_does_not_touch_tree(window):
    """进度库里本来就完成的节无需再标记，也不该进自动完成集合。"""
    courses = _seed(window.conn)
    window.load_chapters(courses)

    window.on_sections_planned([], [("900101", "第 1 节", "skip_done")])

    assert window._auto_done_ids == set()


def test_auto_done_survives_tree_reload(window):
    """树重建后仍显示已完成，否则跑完一轮刷新就退回待办，看着像没生效。"""
    from models import ChapterStatus
    from ui.main_window import ROLE_STATUS

    courses = _seed(window.conn)
    window.load_chapters(courses)
    window.on_sections_planned([], [("900103", "第 3 节", "skip_icon")])

    window.load_chapters(progress.all_courses(window.conn))

    node = window.tree.topLevelItem(0).child(2)
    assert node.data(0, ROLE_STATUS) == ChapterStatus.DONE.value


def test_auto_done_does_not_write_database(window):
    """回填只改显示：图标可能误报，写库会让那节永久漏做。"""
    courses = _seed(window.conn)
    window.load_chapters(courses)

    window.on_sections_planned([], [("900102", "第 2 节", "skip_icon")])

    assert "900102" not in progress.load_done_sections(window.conn, "900001")


def test_pending_sections_exclude_auto_done(window):
    """回填后再次点开始不应重跑刚被跳过的节。"""
    courses = _seed(window.conn)
    window.load_chapters(courses)
    course_item = window.tree.topLevelItem(0)
    window.on_chapter_selected(course_item.child(1), 0)

    assert [s[0] for s in window.pending_sections()] == ["900102", "900103"]

    window.on_sections_planned([("900102", "第 2 节")], [("900103", "第 3 节", "skip_icon")])

    assert [s[0] for s in window.pending_sections()] == ["900102"]


# ---------- 选课结果接入 ----------


class _FakeOutlineWorker:
    """替身：只记账不启动浏览器。"""

    def __init__(self, ext, cfg, parent=None):
        from PySide6.QtCore import QObject, Signal

        class _Worker(QObject):
            log_message = Signal(str, str)
            outline_ready = Signal(str, int)
            error_raised = Signal(str, str)
            finished = Signal()

            def __init__(self, course):
                QObject.__init__(self)
                self.course = course
                self.started = 0

            def start(self):
                self.started += 1

        self.instance = _Worker(ext)


def test_load_course_records_name_and_starts_outline(window, monkeypatch):
    import ui.main_window as mw

    made: list[_FakeOutlineWorker] = []

    def factory(ext, cfg, parent=None):
        holder = _FakeOutlineWorker(ext, cfg, parent)
        made.append(holder)
        return holder.instance

    monkeypatch.setattr(mw, "OutlineWorker", factory)

    window.load_course({"course_id": 900001, "name": "数据结构", "url": "http://x"})

    assert window.course_ext_id == 900001
    assert len(made) == 1
    assert made[0].instance.started == 1
    assert window.outline_worker is made[0].instance
    row = window.conn.execute(
        "SELECT name FROM courses WHERE ext_id = '900001'"
    ).fetchone()
    assert row["name"] == "数据结构"


def test_load_course_rejects_missing_course_id(window):
    logs: list[tuple[str, str]] = []
    window.on_log = lambda level, text: logs.append((level, text))

    window.load_course({"course_id": "", "name": "空 id"})

    assert any(level == "ERROR" for level, _ in logs)
    assert window.outline_worker is None


def test_outline_ready_selects_first_section(window):
    from ui.main_window import ROLE_EXT_ID

    courses = _seed(window.conn)
    window.load_chapters(courses)
    window.course_ext_id = 900001

    window.on_outline_ready("900001", 3)

    assert window.current_item is not None
    assert window.current_item.data(0, ROLE_EXT_ID) == "900101"
    # 第一节已完成，待跑从下一节开始
    assert [s[0] for s in window.pending_sections()] == ["900102", "900103"]


def test_outline_finished_clears_reference_and_restores_buttons(window):
    from PySide6.QtCore import QObject

    window.outline_worker = QObject()
    window.btn_courses.setEnabled(False)

    window.on_outline_finished()

    assert window.outline_worker is None
    assert window.btn_courses.isEnabled() is True


def test_open_courses_blocked_while_running(window):
    logs: list[tuple[str, str]] = []
    window.on_log = lambda level, text: logs.append((level, text))
    window.worker = object()

    window.open_courses()

    assert any(level == "WARN" for level, _ in logs)


def test_course_ext_id_falls_back_to_selected_course(window):
    courses = _seed(window.conn)
    window.load_chapters(courses)
    window.current_item = None

    assert window._course_ext_id() == 0

    window.course_ext_id = 900001

    assert window._course_ext_id() == 900001


def test_pending_sections_fall_back_to_first_section(window):
    """选课后光标被清掉时，从这门课第一节开始，而不是报「没有待跑节」。"""
    courses = _seed(window.conn)
    window.load_chapters(courses)
    window.current_item = None
    window.course_ext_id = 900001

    assert [s[0] for s in window.pending_sections()] == ["900102", "900103"]


def test_task_progress_updates_current_label(window):
    """视频/文档进度要显示在「当前任务」上，否则长时间播放看起来像卡死。"""
    window.on_task_progress("视频", "01:23 / 12:30")
    assert window.current_label.text() == "当前任务：视频 01:23 / 12:30"

    window.on_task_progress("文档", "45%")
    assert window.current_label.text() == "当前任务：文档 45%"


def test_stop_message_mentions_immediate_interrupt(window):
    """停止提示要如实：视频会立刻中断，作业提交不会被打断。"""
    logs: list[tuple[str, str]] = []
    window.on_log = lambda level, text: logs.append((level, text))
    window.worker = SimpleNamespace(stop=lambda: None)

    window.on_stop()

    assert logs and "立即中断" in logs[0][1]
    assert "作业提交不会被打断" in logs[0][1]




# ---------- 关窗：先停线程，再退出 ----------


class _RunningWorker:
    """正在运行的工作线程替身：只记录是否被要求停止。"""

    def __init__(self) -> None:
        self.stopped = 0

    def isRunning(self) -> bool:
        return True

    def stop(self) -> None:
        self.stopped += 1


def _close_event():
    from PySide6.QtGui import QCloseEvent

    return QCloseEvent()


def test_close_is_accepted_when_idle(window):
    """没有后台任务时正常关闭，不能因为加了 closeEvent 就关不掉窗口。"""
    event = _close_event()

    window.closeEvent(event)

    assert event.isAccepted() is True
    assert window._pending_close is False


def test_close_during_run_requests_stop_and_waits(window):
    """执行中关窗：先置停止信号、忽略这次关闭，等线程退出后再自动关。"""
    worker = _RunningWorker()
    window.worker = worker
    logs: list[tuple[str, str]] = []
    window.on_log = lambda level, text: logs.append((level, text))
    event = _close_event()

    window.closeEvent(event)

    assert worker.stopped == 1, "必须请求停止，否则线程会在窗口销毁后继续发信号"
    assert event.isAccepted() is False, "线程还在跑时不能真的销毁窗口"
    assert window._pending_close is True
    assert any(level == "WARN" and "自动关闭" in text for level, text in logs)


def test_second_close_does_not_stop_twice(window):
    """停机过程中再点关闭，不应重复下发停止（可能打断正在收尾的提交）。"""
    worker = _RunningWorker()
    window.worker = worker
    window.on_log = lambda level, text: None

    window.closeEvent(_close_event())
    window.closeEvent(_close_event())

    assert worker.stopped == 1


def test_close_also_stops_outline_worker(window):
    """选课后同步章节时关窗也要能停：那条链路同样会等登录。"""
    worker = _RunningWorker()
    window.outline_worker = worker
    window.on_log = lambda level, text: None

    event = _close_event()
    window.closeEvent(event)

    assert worker.stopped == 1
    assert event.isAccepted() is False


def test_worker_finished_triggers_pending_close(window):
    """线程退出后要接着把窗口关掉，否则窗口会一直挂在那里。"""
    closed: list[int] = []
    window.worker = None
    window._pending_close = True
    window.close = lambda: closed.append(1)

    window.on_worker_finished(1, 1)

    assert closed == [1]


def test_outline_finished_triggers_pending_close(window):
    """章节同步结束时同样要收尾关闭。"""
    closed: list[int] = []
    window.outline_worker = None
    window._pending_close = True
    window.close = lambda: closed.append(1)

    window.on_outline_finished()

    assert closed == [1]


# ---------- 右侧总进度 ----------


def test_stats_text_handles_empty_tree():
    """没有章节时不能除零，且要提示下一步该做什么。"""
    from ui.main_window import MainWindow

    assert "暂无章节" in MainWindow._stats_text(0, 0)
    assert "暂无章节" in MainWindow._stats_text(0, -1)


def test_stats_text_reports_ratio():
    from ui.main_window import MainWindow

    assert MainWindow._stats_text(39, 107) == "已完成 39 / 107 节（36%）"
    assert MainWindow._stats_text(107, 107) == "已完成 107 / 107 节（100%）"


def test_load_chapters_fills_stats_label(window):
    """stats_label 曾经构造后从不赋值，右侧永远空白。"""
    courses = _seed(window.conn)

    window.load_chapters(courses)

    # 3 节里 1 节完成
    assert window.stats_label.text() == "已完成 1 / 3 节（33%）"


def test_stats_counts_icon_skipped_sections(window):
    """按页面状态跳过的节也显示为完成，统计要跟树一致。"""
    courses = _seed(window.conn)
    window.load_chapters(courses)

    window.on_sections_planned([], [("900102", "第 2 节", "skip_icon")])

    assert window.stats_label.text() == "已完成 2 / 3 节（67%）"


# ---------- 登录是选课的前置条件 ----------

from PySide6.QtCore import QObject, Signal  # noqa: E402

# 登录线程结束后要回读磁盘登录态，那段会 import run_quiz_once（在 tools/ 下）
sys.path.insert(0, str(ROOT / "tools"))


class _FakeLoginWorker(QObject):
    """登录线程替身：只记录被启动几次，信号由测试手动触发。"""

    login_succeeded = Signal(str)
    log_message = Signal(str, str)
    error_raised = Signal(str, str)
    cancelled = Signal()
    account_switched = Signal(str, str)
    finished = Signal()

    def __init__(self, parent=None, **kwargs) -> None:
        super().__init__(parent)
        self.started = 0
        self.stop_called = 0
        self.kwargs = kwargs

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stop_called += 1


def test_unlogged_window_disables_picker_and_start(window):
    """未登录时「选择课程」和「开始」都必须禁用：程序不知道账号下有哪些课。"""
    window.on_login_state(False)

    assert window.btn_courses.isEnabled() is False
    assert window.btn_start.isEnabled() is False
    assert window.login_label.text() == "扫码登录"
    assert "先扫码" in window.account_label.text()
    # 窗口在测试里不 show()，isVisible() 恒为 False，只能看是否被显式隐藏
    assert window.btn_switch.isHidden() is True


def test_logged_in_enables_picker(window):
    """登录成功后选课解禁，徽标变成绿色「已登录」。"""
    window.on_login_state(True, "张三")

    assert window.btn_courses.isEnabled() is True
    assert "已登录" in window.login_label.text()
    assert "张三" in window.account_label.text()


def test_logged_in_badge_is_status_only(window):
    """已登录徽标只提示状态：点不动，换号必须走独立按钮。"""
    window.on_login_state(True, "张三")

    assert window.login_label.isEnabled() is False
    assert window.btn_switch.isHidden() is False
    assert "切换账号" in window.btn_switch.text()


def test_login_click_while_logged_in_does_not_open_browser(window, monkeypatch):
    """已登录时徽标禁用 + 处理函数兜底，双击也不会再开一个扫码窗口。"""
    import ui.main_window as mw

    monkeypatch.setattr(mw, "LoginWorker", _FakeLoginWorker)
    window.on_login_state(True)

    window.on_login_clicked()

    assert window._login_worker is None


def test_switch_account_opens_worker_with_switch_flag(window, monkeypatch):
    """点「切换账号」要起一个带 switch=True 的登录线程，并把选课锁住。"""
    import ui.main_window as mw

    monkeypatch.setattr(mw, "LoginWorker", _FakeLoginWorker)
    window.on_login_state(True)

    window.on_switch_account_clicked()

    assert window._login_worker is not None
    assert window._login_worker.started == 1
    assert window._login_worker.kwargs.get("switch") is True
    assert window.btn_switch.text() == "等待扫码…"
    assert window.btn_switch.isEnabled() is False
    assert window.btn_courses.isEnabled() is False


def test_switch_requires_logged_in(window, monkeypatch):
    """未登录时没有旧账号可换，点了只提示。"""
    import ui.main_window as mw

    monkeypatch.setattr(mw, "LoginWorker", _FakeLoginWorker)
    logs: list[tuple[str, str]] = []
    window.on_log = lambda level, text: logs.append((level, text))
    window.on_login_state(False)

    window.on_switch_account_clicked()

    assert window._login_worker is None
    assert any(level == "WARN" for level, _ in logs)


def test_account_switched_clears_old_course_tree(window):
    """切换账号后要清掉旧账号的课程树：旧 courseid 在新账号下不存在。"""
    window.load_chapters(_seed(window.conn))
    window.select_course("900001", first_section=True)
    window.on_login_state(True)

    window.on_account_switched("111", "222")

    assert window.tree.topLevelItemCount() == 0
    assert window.course_ext_id == 0
    assert window.current_item is None


def test_login_state_restores_start_after_selecting_section(window):
    """登录后「开始」按是否有可执行的节恢复，而不是一直锁着。"""
    window.load_chapters(_seed(window.conn))
    window.select_course("900001", first_section=True)

    window.on_login_state(False)
    assert window.btn_start.isEnabled() is False

    window.on_login_state(True)
    assert window.btn_start.isEnabled() is True


def test_click_login_starts_worker_and_locks_picker(window, monkeypatch):
    """未登录时点「扫码登录」要真的起线程，并在等待期间锁住选课，避免用户连点。"""
    import ui.main_window as mw

    monkeypatch.setattr(mw, "LoginWorker", _FakeLoginWorker)
    window.on_login_state(False)

    window.on_login_clicked()

    assert window._login_worker is not None
    assert window._login_worker.started == 1
    assert window.btn_courses.isEnabled() is False
    assert window.login_label.text() == "等待扫码…"
    assert window.login_label.isEnabled() is False


def test_second_login_click_is_ignored(window, monkeypatch):
    """扫码窗口已经开着时再点一次，不该再开一个浏览器。"""
    import ui.main_window as mw

    monkeypatch.setattr(mw, "LoginWorker", _FakeLoginWorker)
    window.on_login_state(False)

    window.on_login_clicked()
    window.on_login_clicked()

    assert window._login_worker.started == 1


def test_login_blocked_while_running(window, monkeypatch):
    """执行任务期间不允许重新登录：换号会让运行中的节提交到错误账号。"""
    import ui.main_window as mw

    monkeypatch.setattr(mw, "LoginWorker", _FakeLoginWorker)
    logs: list[tuple[str, str]] = []
    window.on_log = lambda level, text: logs.append((level, text))
    window.worker = _RunningWorker()

    window.on_login_clicked()

    assert window._login_worker is None
    assert any(level == "WARN" for level, _ in logs)


def test_course_picker_blocked_when_not_logged_in(window):
    """未登录点选课只提示引导，不能真去开浏览器。"""
    logs: list[tuple[str, str]] = []
    window.on_log = lambda level, text: logs.append((level, text))
    window.on_login_state(False)

    window.open_courses()

    assert any("扫码登录" in text for _, text in logs)


def test_login_error_keeps_picker_locked(window):
    """扫码超时后徽标回到「扫码登录」，选课仍然锁着。"""
    window.on_login_state(False)

    window.on_login_error("login_expired", "等待扫码超时（300 秒），请重试")

    assert window.btn_courses.isEnabled() is False
    assert window.login_label.text() == "扫码登录"
    assert window.login_label.isEnabled() is True


def test_login_finished_reads_state_from_disk(window, monkeypatch):
    """线程结束后以磁盘登录态为准，而不是线程自己说的。"""
    import run_quiz_once as cli

    monkeypatch.setattr(
        cli,
        "inspect_state",
        lambda: {"exists": True, "hit": ["_uid", "JSESSIONID"], "missing": []},
    )
    window._logged_in = False

    window.on_login_finished()

    assert window._login_worker is None
    assert window.btn_courses.isEnabled() is True
    assert "已登录" in window.login_label.text()


def test_close_stops_login_worker(window):
    """扫码等待中关窗也要能停：否则线程会在窗口销毁后继续 emit。"""
    worker = _RunningWorker()
    window._login_worker = worker
    window.on_log = lambda level, text: None

    event = _close_event()
    window.closeEvent(event)

    assert worker.stopped == 1
    assert event.isAccepted() is False



# ---------- 日志不能跨线程碰控件 ----------

import threading as _threading  # noqa: E402

import logger as _logger_mod  # noqa: E402


def test_log_sink_never_touches_widget_from_worker_thread(window, qapp):
    """后台线程打日志必须排队到主线程，不能在子线程里刷 QPlainTextEdit。

    真机崩溃就出在这里：``scanner.scan_courses`` 在 QThread 里 ``logger.info``，
    sink 直连 ``on_log`` 就是子线程操作 QWidget，Windows 直接 access violation。
    """
    calls: list[tuple[str, str]] = []
    window.log_view.append_line = lambda lv, tx: calls.append((str(lv), str(tx)))

    sink = _logger_mod._sink
    assert sink is not None  # MainWindow 构造时就该注册好

    t = _threading.Thread(target=lambda: sink("INFO", "from worker thread"))
    t.start()
    t.join()

    # 子线程里不能已经落到控件上——落到就是崩溃那一幕
    assert calls == []

    qapp.processEvents()
    assert calls == [("INFO", "from worker thread")]


def test_close_unregisters_log_sink(window):
    """窗口关闭后必须注销 sink：残留线程再打日志不能调到已释放的桥。"""
    event = _close_event()
    window.closeEvent(event)

    assert event.isAccepted() is True
    assert _logger_mod._sink is None


def test_section_finished_shows_deferred_as_info(window):
    """「播完但标记没刷新」不能显示成失败：它不是错误，只是还没确认。"""
    lines: list[tuple[str, str]] = []
    window.on_log = lambda level, text: lines.append((level, text))

    window.on_section_finished("100000001", "media_deferred")

    assert lines and lines[0][0] == "INFO"
    assert "挂起" in lines[0][1]


def test_section_finished_marks_media_ok_as_ok(window):
    """媒体任务全被平台确认时要显示成成功，而不是一条黄色 WARN。"""
    lines: list[tuple[str, str]] = []
    window.on_log = lambda level, text: lines.append((level, text))

    window.on_section_finished("100000002", "media_ok")

    assert lines and lines[0][0] == "OK"
