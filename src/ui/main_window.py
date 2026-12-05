"""主窗口：登录状态、章节树、进度控制、实时日志。"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config import Config
from db import get_pending_all
from logger import set_sink
from models import ChapterStatus
import progress
from ui.course_dialog import CourseDialog
from ui.report_dialog import ReportDialog
from ui.settings_dialog import SettingsDialog
from ui.widgets import LogBridge, LogView
from worker import LoginWorker, OutlineWorker, SectionWorker

# 树节点上挂的业务数据放在 UserRole 之后的不同槽位：
# 主键/学习通 id/完成状态/标题分开存，避免从显示文本里反解析（标题一旦改动就会解析失败）
ROLE_DB_ID = Qt.UserRole
ROLE_EXT_ID = Qt.UserRole + 1
ROLE_STATUS = Qt.UserRole + 2
ROLE_TITLE = Qt.UserRole + 3

STATUS_TEXT = {
    ChapterStatus.DONE: ("已完成", "#1a7f37"),
    ChapterStatus.RUNNING: ("运行中", "#2f6feb"),
    ChapterStatus.PENDING: ("未开始", "#8b949e"),
}
STATUS_ICON = {
    ChapterStatus.DONE: "✓",
    ChapterStatus.RUNNING: "▶",
    ChapterStatus.PENDING: "○",
}


class MainWindow(QMainWindow):
    """应用主窗口，串起登录、章节选择、执行控制与日志展示。"""

    def __init__(self, cfg: Config, conn, scheduler_factory, parent=None):
        """搭建主窗口并接管日志输出。

        scheduler_factory 用工厂函数传入而非实例：每次点「开始」都要新建调度器，
        因为 stop_event 与信号连接都不宜复用。

        Args:
            cfg: 运行配置。
            conn: SQLite 连接，用于读取待确认题目。
            scheduler_factory: 无参可调用对象，返回已装配好的 Scheduler。
            parent: 父窗口，通常为 None。

        Returns:
            None
        """
        super().__init__(parent)
        self.cfg = cfg
        self.conn = conn
        self.scheduler_factory = scheduler_factory
        self.worker: SectionWorker | None = None
        # 选课后的章节同步任务；与执行任务分开，避免「正在同步章节」时误点开始
        self.outline_worker: OutlineWorker | None = None
        # 用户在选课屏选中的课程；树里的节点被清空时靠它兜底
        self.course_ext_id: int = 0
        self.current_chapter_id: int | None = None
        self.current_item: QTreeWidgetItem | None = None
        # 本次会话中「页面上已完成、被分拣跳过」的节；只影响显示，不写进度库。
        # 重建树后要重新应用，否则跑完一轮刷新就把它们变回待办，看着像没生效。
        self._auto_done_ids: set[str] = set()
        # 用户点了关闭、但后台线程还在收尾：先挂起关闭，等线程结束再真正退出。
        # 不这样做的话 QThread 会在窗口销毁后继续 emit 信号，表现为关闭即崩溃或
        # 报 "QThread: Destroyed while thread is still running"。
        self._pending_close = False
        # 未登录时「选择课程」必须是禁用的：程序不知道账号下有哪些课，点下去只会
        # 开一个停在登录页的浏览器，而用户以为自己在等课程列表
        self._logged_in = False
        self._login_worker: Any = None
        self.setWindowTitle("course bot")
        self.resize(980, 700)
        self._build_ui()
        # 日志 sink 会从任意线程被调用（worker 里的 logger.info 也算），必须经
        # LogBridge 转成信号再回主线程刷界面。直接把 on_log 交给 set_sink，等于
        # 允许子线程操作 QWidget，Windows 上会直接段错误。
        self._log_bridge = LogBridge(self)
        self._log_bridge.message.connect(lambda lv, tx: self.on_log(lv, tx))
        set_sink(self._log_bridge.message.emit)

    def _build_ui(self) -> None:
        """一次性构建全部控件与布局。

        用左右分栏（章节树 / 执行控制）而非多标签页：选章节与看进度是同时发生的
        动作，分栏能让两者在同一屏内可见。

        Returns:
            None
        """
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        toolbar = QHBoxLayout()
        # 用按钮而不是标签：登录必须是一步用户能主动触发的动作。做成 QLabel 时
        # 它只会显示「未登录」，用户想登录却无处可点，只能去点「选择课程」被动
        # 触发——顺序就变成了「先选课再登录」。
        self.login_label = QPushButton("扫码登录")
        self.login_label.setObjectName("btn_login")
        self.login_label.setCursor(Qt.PointingHandCursor)
        self.login_label.setStyleSheet(
            "background:#fff8e5; color:#9a6700; padding:5px 12px;"
            " border:1px solid #e5c07b; border-radius:999px;"
        )
        self.login_label.setToolTip("点此打开浏览器扫码登录")
        self.login_label.clicked.connect(self.on_login_clicked)

        # 「切换账号」放在登录徽标正下方：换号必须是一个显式入口，不能让人靠
        # 「点一下已登录试试」去发现。未登录时隐藏——没有旧账号可换。
        self.btn_switch = QPushButton("切换账号")
        self.btn_switch.setObjectName("btn_switch")
        self.btn_switch.setCursor(Qt.PointingHandCursor)
        self.btn_switch.setStyleSheet(
            "background:#ffffff; color:#1a7f37; padding:2px 10px;"
            " border:1px solid #a7d7b5; border-radius:999px; font-size:11px;"
        )
        self.btn_switch.setToolTip("用另一个学习通账号扫码；登录成功后旧账号会自动退出")
        self.btn_switch.clicked.connect(self.on_switch_account_clicked)
        self.btn_switch.setVisible(False)

        # 两行叠在工具栏左侧：上面是登录状态，下面是换号入口
        login_box = QWidget()
        login_col = QVBoxLayout(login_box)
        login_col.setContentsMargins(0, 0, 0, 0)
        login_col.setSpacing(3)
        login_col.addWidget(self.login_label)
        login_col.addWidget(self.btn_switch)

        self.account_label = QLabel("")
        self.account_label.setObjectName("lbl_account")
        toolbar.addWidget(login_box)
        toolbar.addWidget(self.account_label)
        toolbar.addStretch(1)

        self.btn_courses = QPushButton("选择课程")
        self.btn_courses.setObjectName("btn_courses")
        self.btn_courses.clicked.connect(self.open_courses)
        self.btn_settings = QPushButton("设置")
        self.btn_settings.setObjectName("btn_settings")
        self.btn_settings.clicked.connect(self.open_settings)
        self.btn_report = QPushButton("待确认报告")
        self.btn_report.setObjectName("btn_report")
        self.btn_report.clicked.connect(self.open_report)
        toolbar.addWidget(self.btn_courses)
        toolbar.addWidget(self.btn_settings)
        toolbar.addWidget(self.btn_report)
        root.addLayout(toolbar)

        splitter = QSplitter(Qt.Horizontal)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.addWidget(QLabel("课程与章节"))
        self.tree = QTreeWidget()
        self.tree.setObjectName("tree_chapters")
        self.tree.setHeaderHidden(True)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.itemClicked.connect(self.on_chapter_selected)
        left_layout.addWidget(self.tree)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.addWidget(QLabel("执行控制"))
        self.progress_label = QLabel("0 / 0")
        self.progress_label.setObjectName("lbl_progress")
        self.progress = QProgressBar()
        self.progress.setObjectName("bar_progress")
        right_layout.addWidget(self.progress_label)
        right_layout.addWidget(self.progress)

        self.current_label = QLabel("当前任务：待机")
        self.current_label.setObjectName("lbl_current")
        self.current_label.setStyleSheet(
            "background:#eaf1fe; border:1px solid #b6d0fb; padding:10px; border-radius:6px;"
        )
        right_layout.addWidget(self.current_label)

        self.stats_label = QLabel("")
        self.stats_label.setObjectName("lbl_stats")
        right_layout.addWidget(self.stats_label)

        btn_row = QHBoxLayout()
        self.btn_start = QPushButton("开始")
        self.btn_start.setObjectName("btn_start")
        self.btn_start.setStyleSheet("background:#2f6feb; color:#fff;")
        self.btn_start.setEnabled(False)
        self.btn_start.clicked.connect(self.on_start)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setObjectName("btn_stop")
        self.btn_stop.setStyleSheet("background:#ffeaea; color:#cf222e;")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.on_stop)
        btn_row.addWidget(self.btn_start)
        btn_row.addWidget(self.btn_stop)
        right_layout.addLayout(btn_row)
        right_layout.addStretch(1)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter)

        root.addWidget(QLabel("运行日志"))
        self.log_view = LogView(self.cfg.gui.log_lines)
        root.addWidget(self.log_view)

    def on_login_state(self, logged_in: bool, account: str = "") -> None:
        """根据登录状态刷新顶部徽标，并决定「选择课程」是否可用。

        未登录时禁用选课：此时程序并不知道账号下有哪些课程，点下去只会开一个停在
        登录页的浏览器，用户却在等课程列表。先把登录做完，再拉列表，顺序才对。

        Args:
            logged_in: 是否已登录。
            account: 账号显示名，仅在已登录时使用。

        Returns:
            None
        """
        self._logged_in = bool(logged_in)
        self.btn_switch.setText("切换账号")
        if logged_in:
            # 已登录时徽标只显示状态，不再兼作换号入口（换号走下方独立按钮）
            self.login_label.setText("已登录 ✓")
            self.login_label.setStyleSheet(
                "QPushButton#btn_login{background:#e6f4ea; color:#1a7f37;"
                " padding:5px 12px; border:1px solid #a7d7b5; border-radius:999px;}"
                "QPushButton#btn_login:disabled{background:#e6f4ea; color:#1a7f37;"
                " border:1px solid #a7d7b5;}"
            )
            self.login_label.setToolTip("当前已登录；换账号请点下方「切换账号」")
            self.login_label.setEnabled(False)
            # 账号名属于可选项：登录态是本地 Cookie 推断出来的，拿不到昵称时
            # 不要显示一个空的「当前账号：」后缀
            self.account_label.setText(f"当前账号：{account}" if account else "")
        else:
            self.login_label.setText("扫码登录")
            self.login_label.setStyleSheet(
                "background:#fff8e5; color:#9a6700; padding:5px 12px;"
                " border:1px solid #e5c07b; border-radius:999px;"
            )
            self.login_label.setToolTip("点此打开浏览器扫码登录")
            # 扫码过程中不要重新点亮：浏览器已经开着，再点只会被忽略
            self.login_label.setEnabled(self._login_worker is None)
            self.account_label.setText("未登录：先扫码，登录后才能选课")
        self.btn_switch.setVisible(self._logged_in)
        self.btn_switch.setEnabled(self._login_worker is None)
        self.btn_courses.setEnabled(self._logged_in)
        # 未登录时「开始」同样禁用：点下去也只会开浏览器等扫码，不如先把登录做完。
        # 已登录则按是否有可执行的节恢复，规则与 refresh_tree 保持一致。
        if not self._logged_in:
            self.btn_start.setEnabled(False)
        elif self.worker is None:
            self.btn_start.setEnabled(
                self.current_item is not None or self.course_ext_id > 0
            )

    def on_login_clicked(self) -> None:
        """未登录时打开浏览器扫码登录。

        已登录状态下这个徽标已被禁用、只显示状态；换账号走「切换账号」。

        Returns:
            None
        """
        if self._login_worker is not None:
            return
        if self.worker is not None or self.outline_worker is not None:
            self.on_log("WARN", "正在执行任务，请先停止再重新登录")
            return
        if self._logged_in:
            # 双保险：徽标理论上点不动，但别让一次误触把已有登录态带进新窗口
            self.on_log("INFO", "当前已登录；要换账号请点下方「切换账号」")
            return

        worker = LoginWorker(self)
        worker.login_succeeded.connect(self.on_login_succeeded)
        worker.account_switched.connect(self.on_account_switched)
        worker.log_message.connect(self.on_log)
        worker.error_raised.connect(self.on_login_error)
        worker.cancelled.connect(self.on_login_cancelled)
        worker.finished.connect(self.on_login_finished)
        self._login_worker = worker

        self.login_label.setText("等待扫码…")
        self.login_label.setEnabled(False)
        self.btn_courses.setEnabled(False)
        self.on_log("INFO", "已打开浏览器，请用手机学习通扫码登录（最多等 5 分钟）")
        worker.start()

    def on_switch_account_clicked(self) -> None:
        """用另一个账号扫码；成功后旧账号会自动退出。

        与「扫码登录」共用 ``LoginWorker``，区别只在入口文案与预期：这里必然
        已有一个登录态，扫码后要拿 ``_uid`` 比对新旧，真的换了才去注销旧会话。

        Returns:
            None
        """
        if self._login_worker is not None:
            return
        if self.worker is not None or self.outline_worker is not None:
            self.on_log("WARN", "正在执行任务，请先停止再切换账号")
            return
        if not self._logged_in:
            self.on_log("WARN", "当前未登录，请先扫码登录")
            return

        worker = LoginWorker(self, switch=True)
        worker.login_succeeded.connect(self.on_login_succeeded)
        worker.account_switched.connect(self.on_account_switched)
        worker.log_message.connect(self.on_log)
        worker.error_raised.connect(self.on_login_error)
        worker.cancelled.connect(self.on_login_cancelled)
        worker.finished.connect(self.on_login_finished)
        self._login_worker = worker

        self.btn_switch.setText("等待扫码…")
        self.btn_switch.setEnabled(False)
        self.btn_courses.setEnabled(False)
        self.on_log("INFO", "已打开新的登录窗口，请用另一个账号扫码（最多等 5 分钟）")
        worker.start()

    def on_account_switched(self, old_uid: str, new_uid: str) -> None:
        """账号确实换了：旧账号已退出，清掉旧账号的课程树。

        不清树的风险很实际：旧账号的 ``courseid`` 在新账号下不存在，点「开始」会
        直接打到一个不属于自己的课程页，报错信息还很难看懂。

        Args:
            old_uid: 旧账号 _uid，仅用于日志。
            new_uid: 新账号 _uid，仅用于日志。

        Returns:
            None
        """
        self.on_log(
            "INFO", f"账号已切换（{old_uid} → {new_uid}），旧账号已退出登录"
        )
        self.course_ext_id = 0
        self.current_chapter_id = None
        self.current_item = None
        # 旧账号「页面已完成」的跳过记录对新账号没有意义
        self._auto_done_ids = set()
        self.load_chapters([])
        self.on_log("INFO", "请重新点「选择课程」，同步新账号的课程列表")

    def on_login_succeeded(self, account: str = "") -> None:
        """扫码成功：解锁选课。

        Args:
            account: 账号显示名，可为空。

        Returns:
            None
        """
        self.on_log("INFO", "登录成功，现在可以「选择课程」了")
        self.on_login_state(True, account)

    def on_login_error(self, error_type: str, description: str) -> None:
        """登录失败：说明原因并恢复按钮，等用户重试。

        Args:
            error_type: 错误类型（login_expired / state_save_failed / unknown）。
            description: 面向用户的说明。

        Returns:
            None
        """
        self.on_log("ERROR", f"登录失败：{description}（{error_type}）")
        self.btn_switch.setText("切换账号")
        self.on_login_state(self._logged_in)

    def on_login_cancelled(self) -> None:
        """用户中断了扫码（关窗或点停止），这不是错误。

        Returns:
            None
        """
        self.on_log("WARN", "已取消扫码登录")
        self.btn_switch.setText("切换账号")

    def on_login_finished(self) -> None:
        """登录线程退出：核对磁盘上的登录态、收回按钮，必要时继续关闭窗口。

        以 ``inspect_state`` 为准而不是线程返回值：``state_save_failed`` 时线程算
        失败，但 Cookie 可能已经落了一部分；反过来也不能凭「发过成功信号」就认定
        下次启动不用再扫。

        Returns:
            None
        """
        worker = self._login_worker
        self._login_worker = None
        if worker is not None:
            worker.deleteLater()
        # 按钮状态统一交给 on_login_state：已登录徽标在这里不能被无条件点亮，
        # 否则「已登录只做状态提示」又退化回可点按钮
        try:
            import run_quiz_once as cli

            state = cli.inspect_state()
            # hit 非空不等于能用：只剩一个 Cookie 时它也为真，必须 missing 为空
            logged_in = bool(state.get("hit")) and not state.get("missing")
        except Exception:  # noqa: BLE001
            # 自检本身失败时退回线程给出的结论，别把「已登录」误降级成「未登录」
            logged_in = self._logged_in
        self.on_login_state(logged_in)
        if self._pending_close:
            self.close()

    def _apply_status(self, item: QTreeWidgetItem, status: ChapterStatus) -> None:
        """把节点的图标、文字、颜色与状态位一次性改成指定状态。

        建树与回填两处都要改状态，集中在这里可避免两处格式不一致（尤其是标题前
        的图标与状态后缀的空格，散落写法很容易慢慢跑偏）。

        Args:
            item: 章节节点。
            status: 目标状态。

        Returns:
            None
        """
        title = str(item.data(0, ROLE_TITLE) or "")
        text, color = STATUS_TEXT[status]
        item.setText(0, f"{STATUS_ICON[status]}  {title}    {text}")
        item.setData(0, ROLE_STATUS, status.value)
        # 状态色在浅色主题下偏亮，压深一档再用于文字，保证可读性
        item.setForeground(0, QColor(color).darker())

    def _apply_auto_done(self) -> None:
        """把本会话中「按页面状态判为已完成」的节重新标到树上。

        分拣结论只存在内存里，进度库没有变；树被重建（跑完一轮会自动刷新）后必须
        再标一次，否则用户会看到刚刚「已完成」的节又退回待办。

        Returns:
            None
        """
        if not self._auto_done_ids:
            return
        for i in range(self.tree.topLevelItemCount()):
            course_item = self.tree.topLevelItem(i)
            for j in range(course_item.childCount()):
                child = course_item.child(j)
                if str(child.data(0, ROLE_EXT_ID) or "") not in self._auto_done_ids:
                    continue
                if child.data(0, ROLE_STATUS) == ChapterStatus.DONE.value:
                    continue
                self._apply_status(child, ChapterStatus.DONE)
        # 这里改了树上的状态，统计要立刻跟上；否则「按页面跳过 N 节」之后
        # 右侧数字还是旧的，看起来像跳过没生效
        self._refresh_stats()

    @staticmethod
    def _stats_text(done: int, total: int) -> str:
        """生成右侧总进度文案。

        抽成静态方法是为了让「零章节」这种容易出除零错的分支能被单测直接覆盖，
        不必构造窗口。

        Args:
            done: 已完成节数。
            total: 总节数。

        Returns:
            str: 形如 ``已完成 39 / 107 节（36%）``；没有章节时给出引导文案。
        """
        if total <= 0:
            return "暂无章节：先点「选择课程」同步"
        return f"已完成 {done} / {total} 节（{round(done * 100 / total)}%）"

    def _refresh_stats(self) -> None:
        """把树里的完成情况汇总到右侧统计行。

        数据直接取自树节点而不是再查一次库：树刚被重建，两者本来同源；再查一次
        只会多一次 IO，还可能因为中途写库出现「树和统计不一致」。

        Returns:
            None
        """
        total = 0
        done = 0
        for i in range(self.tree.topLevelItemCount()):
            course_item = self.tree.topLevelItem(i)
            for j in range(course_item.childCount()):
                total += 1
                if course_item.child(j).data(0, ROLE_STATUS) == ChapterStatus.DONE.value:
                    done += 1
        self.stats_label.setText(self._stats_text(done, total))

    def load_chapters(self, courses: list[dict[str, Any]]) -> None:
        """用课程/章节数据重建左侧树。

        章节的数据库主键、学习通节 id、完成状态、原始标题分别存进不同的
        ``Qt.UserRole`` 槽位，而不是拼进显示文本里——文本会加图标和状态后缀，
        从里面反解析标题在改名后必然出错。

        Args:
            courses: 课程列表，每项含 name、ext_id 与 chapters，chapters 内每项含
                id/ext_id/title/status。

        Returns:
            None
        """
        self.tree.clear()
        self.current_item = None
        for course in courses:
            course_item = QTreeWidgetItem([course.get("name", "未命名课程")])
            course_item.setData(0, ROLE_EXT_ID, course.get("ext_id"))
            for chapter in course.get("chapters", []):
                status = ChapterStatus(chapter.get("status", "pending"))
                child = QTreeWidgetItem([""])
                child.setData(0, ROLE_DB_ID, chapter.get("id"))
                child.setData(0, ROLE_EXT_ID, str(chapter.get("ext_id") or ""))
                child.setData(0, ROLE_TITLE, chapter.get("title", ""))
                self._apply_status(child, status)
                course_item.addChild(child)
            course_item.setExpanded(True)
            self.tree.addTopLevelItem(course_item)
        # 库里没记、但本会话已确认打开页面时就是完成的节，重建后仍要显示为完成
        self._apply_auto_done()
        # 统计必须在 _apply_auto_done 之后：那批节也会计入已完成
        self._refresh_stats()

    def on_chapter_selected(self, item: QTreeWidgetItem, column: int) -> None:
        """记录选中的章节，并在空闲时启用「开始」。

        课程节点没有 ROLE_DB_ID 数据，据此跳过，避免把「点课程行」当成选了章节。

        Args:
            item: 被点击的树节点。
            column: 被点击的列号，本窗口只有一列，不使用。

        Returns:
            None
        """
        chapter_id = item.data(0, ROLE_DB_ID)
        if chapter_id is None:
            return
        self.current_chapter_id = int(chapter_id)
        self.current_item = item
        self.btn_start.setEnabled(self.worker is None)

    def _course_ext_id(self) -> int:
        """取当前要执行的课程 id。

        优先用选中节所属的课程节点；节点还没选时退回选课屏记下的课程。没有这层
        兜底，刚选完课但还没点章节就点「开始」会被判成「没有课程 id」。

        Returns:
            int: 课程 id；都无法确定时返回 0。
        """
        parent = self.current_item.parent() if self.current_item else None
        raw = parent.data(0, ROLE_EXT_ID) if parent else None
        if not raw:
            return int(self.course_ext_id or 0)
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return int(self.course_ext_id or 0)

    def _first_section_item(self, course_ext_id: int | str) -> QTreeWidgetItem | None:
        """找指定课程的第一个章节节点。

        Args:
            course_ext_id: 学习通课程 id。

        Returns:
            QTreeWidgetItem | None: 第一节节点；课程不在树里或没有章节时为 None。
        """
        key = str(course_ext_id or "").strip()
        if not key:
            return None
        for i in range(self.tree.topLevelItemCount()):
            course_item = self.tree.topLevelItem(i)
            if str(course_item.data(0, ROLE_EXT_ID) or "").strip() != key:
                continue
            return course_item.child(0) if course_item.childCount() > 0 else None
        return None

    def pending_sections(self) -> list[tuple[str, str]]:
        """从当前选中节开始，收集本课程后续所有未完成的节。

        以选中位置为起点而不是整门课从头跑：用户选哪一节就从哪一节开始，这是最
        符合直觉的行为，也让「先跑后面几节试试」不需要额外开关。

        Returns:
            list[tuple[str, str]]: ``[(学习通节id, 标题), ...]``，可能为空。
        """
        item = self.current_item
        if item is None:
            # 选课后由 select_course 定位，但用户可能手动取消了选中；
            # 此时按「从这门课第一节开始」处理，而不是直接报没有待跑节
            item = self._first_section_item(self.course_ext_id)
        course_item = item.parent() if item else None
        if course_item is None:
            return []
        siblings = [course_item.child(i) for i in range(course_item.childCount())]
        try:
            start = siblings.index(item)
        except ValueError:
            start = 0
        result: list[tuple[str, str]] = []
        for child in siblings[start:]:
            ext_id = str(child.data(0, ROLE_EXT_ID) or "").strip()
            if not ext_id:
                continue
            if child.data(0, ROLE_STATUS) == ChapterStatus.DONE.value:
                continue
            result.append((ext_id, str(child.data(0, ROLE_TITLE) or "")))
        return result

    def open_courses(self) -> None:
        """打开选课窗口，选中课程后自动同步其章节结构。

        扫描与登录都在对话框自己的后台线程里跑；这里只负责在用户确认后接手。
        正在执行任务时不允许换课：换课会让运行中的节执行器继续用旧课程 id，
        提交到错误的课程上。

        Returns:
            None
        """
        if not self._logged_in:
            self.on_log(
                "WARN", "请先点左上角「扫码登录」，登录后才能拉取课程列表"
            )
            return
        if self.worker is not None:
            self.on_log("WARN", "正在执行任务，请先停止再更换课程")
            return
        if self.outline_worker is not None:
            self.on_log("WARN", "正在同步章节，请稍候")
            return
        dialog = CourseDialog(self.conn, self)
        dialog.start_scan()
        if dialog.exec() != QDialog.Accepted or not dialog.selected:
            return
        self.load_course(dialog.selected)

    def load_course(self, course: dict[str, Any]) -> None:
        """把选中的课程记为当前课程，并在后台同步章节树。

        章节同步要开一次浏览器（约 15 秒），放主线程会冻住界面；同步完成后
        ``all_courses`` 才能画出完整章节，用户也才有起点可选。

        Args:
            course: 选课窗口返回的课程行，含 course_id / name / url。

        Returns:
            None
        """
        ext = str(course.get("course_id") or "").strip()
        if not ext:
            self.on_log("ERROR", "选中的课程没有课程 id，无法继续")
            return
        name = str(course.get("name") or f"课程 {ext}")
        self.course_ext_id = int(ext)
        try:
            progress.record_course(
                self.conn, ext, name=name, url=str(course.get("url") or "")
            )
        except Exception as exc:  # noqa: BLE001
            # 写库失败不该阻断后续：章节同步时还会再写一次
            self.on_log("WARN", f"记录课程名失败（继续）：{exc}")

        self.on_log("INFO", f"已选择《{name}》，正在进入课程同步章节…")
        self.btn_courses.setEnabled(False)
        self.btn_start.setEnabled(False)
        worker = OutlineWorker(ext, self.cfg, self)
        worker.log_message.connect(self.on_log)
        worker.outline_ready.connect(self.on_outline_ready)
        worker.error_raised.connect(self.on_outline_error)
        worker.finished.connect(self.on_outline_finished)
        self.outline_worker = worker
        worker.start()

    def on_outline_ready(self, course_ext_id: str, count: int) -> None:
        """章节同步完成：重建树并定位到该课第一节。

        自动选中第一节而不是让用户自己找：选课的下一步就是开跑，光标停在起点上
        能少点一次。

        Args:
            course_ext_id: 同步完成的课程 id。
            count: 同步到的节数。

        Returns:
            None
        """
        self.refresh_tree()
        self.select_course(course_ext_id, first_section=True)
        if count <= 0:
            self.on_log("WARN", "该课程没有扫描到章节，可能是页面结构变化或课程为空")
        else:
            self.on_log("INFO", f"章节已同步：{count} 节，确认起点后点「开始」")

    def on_outline_error(self, error_type: str, description: str) -> None:
        """章节同步失败：保留已选课程，提示原因。

        Args:
            error_type: 错误类型标识。
            description: 错误描述。

        Returns:
            None
        """
        self.on_log("ERROR", f"[{error_type}] 同步章节失败：{description}")

    def on_outline_finished(self) -> None:
        """同步线程结束：清理引用并恢复按钮。

        Returns:
            None
        """
        worker = self.outline_worker
        self.outline_worker = None
        if worker is not None:
            worker.deleteLater()
        self.btn_courses.setEnabled(True)
        self.btn_start.setEnabled(self.current_item is not None or self.course_ext_id > 0)
        # 同步章节时点了关闭：等这个线程退干净再关窗口
        if self._pending_close:
            self.close()

    def select_course(self, course_ext_id: int | str, first_section: bool = False) -> None:
        """在树里展开指定课程；``first_section`` 为真时选中它的第一节。

        Args:
            course_ext_id: 学习通课程 id。
            first_section: 是否把光标放到第一节上。

        Returns:
            None
        """
        key = str(course_ext_id or "").strip()
        if not key:
            return
        for i in range(self.tree.topLevelItemCount()):
            course_item = self.tree.topLevelItem(i)
            if str(course_item.data(0, ROLE_EXT_ID) or "").strip() != key:
                continue
            course_item.setExpanded(True)
            self.tree.scrollToItem(course_item)
            if first_section and course_item.childCount() > 0:
                child = course_item.child(0)
                self.tree.setCurrentItem(child)
                self.on_chapter_selected(child, 0)
            return

    def open_settings(self) -> None:
        """打开设置窗口，确认后将配置写回 YAML。

        仅 Accepted 时保存：取消/关闭不应把对话框里改了一半的值落盘。

        Returns:
            None
        """
        dialog = SettingsDialog(self.cfg, self)
        if dialog.exec() == QDialog.Accepted:
            from config import save

            save(self.cfg)
            self.on_log("INFO", "设置已保存")

    def open_report(self) -> None:
        """读取待确认题目并打开报告窗口。

        数据在打开时才查库，保证报告包含刚跑完那一章的最新结果。

        Returns:
            None
        """
        rows = get_pending_all(self.conn)
        paths = {
            "report_file": self.cfg.paths.report_file,
            "report_csv": "data/pending_report.csv",
        }
        ReportDialog(rows, paths, self).exec()

    def on_start(self) -> None:
        """创建后台工作线程，从选中的节开始连续执行。

        调度与页面操作跑在 QThread 里，UI 才不会在等视频进度或提交时卡死；所有
        回传都通过信号槽，避免跨线程直接操作控件。

        Returns:
            None
        """
        if self.worker is not None:
            return
        if self.outline_worker is not None:
            self.on_log("WARN", "正在同步章节，等同步完成再开始")
            return
        sections = self.pending_sections()
        if not sections:
            self.on_log(
                "WARN",
                "从选中节开始没有未完成的节；若左边课程是空的，先点「选择课程」同步章节",
            )
            return
        course_ext_id = self._course_ext_id()
        if not course_ext_id:
            self.on_log("ERROR", "当前节点没有课程 id，无法确定要跑哪门课")
            return
        try:
            scheduler = self.scheduler_factory(course_ext_id)
        except Exception as exc:  # noqa: BLE001
            self.on_log("ERROR", f"创建调度器失败：{exc}")
            return

        self.on_log(
            "INFO",
            f"候选 {len(sections)} 节，起点：{sections[0][1] or sections[0][0]}；"
            f"正在按页面状态筛选",
        )
        self.worker = SectionWorker(scheduler, sections, self)
        self.worker.sections_planned.connect(self.on_sections_planned)
        self.worker.progress_changed.connect(self.on_progress)
        self.worker.task_started.connect(self.on_task_started)
        self.worker.task_progress.connect(self.on_task_progress)
        self.worker.section_finished.connect(self.on_section_finished)
        self.worker.error_raised.connect(self.on_error)
        self.worker.all_finished.connect(self.on_worker_finished)
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.worker.start()

    def on_stop(self) -> None:
        """请求停止执行。

        停止信号会一直传到节执行器：视频播放按 3 秒巡检的粒度中断、文档停留按
        1 秒粒度中断，所以不必等整集播完。正在提交作业的那几秒不会被打断——
        半途取消提交比多等几秒危险得多。

        Returns:
            None
        """
        if self.worker:
            self.worker.stop()
            self.on_log("WARN", "已请求停止：视频/文档会立即中断，作业提交不会被打断")

    def on_progress(self, done: int, total: int) -> None:
        """刷新进度条与计数文本。

        最大值取 ``max(total, 1)``：空章节的 total 为 0，直接 setMaximum(0) 会让
        进度条进入 Qt 的不确定态动画。

        Args:
            done: 已完成任务数。
            total: 本章任务总数。

        Returns:
            None
        """
        self.progress.setMaximum(max(total, 1))
        self.progress.setValue(done)
        self.progress_label.setText(f"{done} / {total}")

    def on_task_started(self, title: str) -> None:
        """更新「当前任务」提示。

        Args:
            title: 正在执行的任务标题。

        Returns:
            None
        """
        self.current_label.setText(f"当前任务：{title}")

    def on_task_progress(self, label: str, detail: str) -> None:
        """显示媒体任务的实时进度（视频播放位置 / 文档阅读比例）。

        视频可以播十几分钟，只显示「当前任务：某节」会让人以为卡死了。这里把
        播放位置刷成 ``视频 01:23 / 12:30``，用户能看出它确实在动。

        Args:
            label: 任务名，如「视频」「文档」。
            detail: 已格式化的进度文本。

        Returns:
            None
        """
        self.current_label.setText(f"当前任务：{label} {detail}")

    def on_log(self, level: str, text: str) -> None:
        """把日志追加到界面日志区（同时作为 logging 的 sink 使用）。

        Args:
            level: 日志级别名，如 INFO / WARN / ERROR。
            text: 已格式化的日志正文。

        Returns:
            None
        """
        self.log_view.append_line(str(level), str(text))

    def on_sections_planned(self, to_run: list, skipped: list) -> None:
        """收到执行计划：把「页面上已完成」的节在树里标成已完成。

        分拣在浏览器会话建立后、真正开跑前发生，因此用户点完「开始」能看到待办
        数量立刻收缩。标记**只改界面，不写进度库**：图标「绿色=完成」是单向可信
        的（延迟只会多扫一次），但一旦持久化成完成，页面结构变化导致的误报就会
        让那节永久漏做且没有信号。重启程序后一切以库为准。

        Args:
            to_run: 本次将执行的节列表 ``[(节id, 标题), ...]``。
            skipped: 被跳过的节 ``[(节id, 标题, 原因), ...]``。

        Returns:
            None
        """
        if not skipped:
            return
        # skip_done 的节本来就显示已完成，只需处理「图标已完成」这一批
        icon_ids = {str(s[0]) for s in skipped if len(s) > 2 and s[2] == "skip_icon"}
        self._auto_done_ids |= icon_ids
        self._apply_auto_done()
        self.on_log(
            "INFO",
            f"按页面状态跳过 {len(skipped)} 节，其中 {len(icon_ids)} 节标记为已完成"
            f"（仅界面显示，未写进度库）",
        )
        self.on_log("INFO", f"本次实际执行 {len(to_run)} 节")

    def on_section_finished(self, section_ext_id: str, result: str) -> None:
        """单节结束后的收尾：记日志，并把执行结果用统一措辞展示。

        Args:
            section_ext_id: 学习通节 id。
            result: 业务结果标记（submitted / discuss / no_task / ...）。

        Returns:
            None
        """
        if result in ("submitted", "discuss", "discuss_ok", "media_ok"):
            level = "OK"
            text = f"节 {section_ext_id} 完成（{result}）"
        elif result == "media_deferred":
            # 不是失败：平台标记有延迟，这一节已挂起，跑下一节时会回头复核
            level = "INFO"
            text = f"节 {section_ext_id} 已播完，平台标记未刷新，已挂起待回查"
        else:
            level = "WARN"
            text = f"节 {section_ext_id} 结束：{result}"
        self.on_log(level, text)
        self.current_label.setText("当前任务：待机")

    def on_error(self, error_type: str, description: str) -> None:
        """把业务错误写进日志区。

        Args:
            error_type: 错误类型标识，如 login_expired。
            description: 错误描述。

        Returns:
            None
        """
        self.on_log("ERROR", f"[{error_type}] {description}")

    def on_worker_finished(self, done: int = 0, total: int = 0) -> None:
        """线程结束后复位按钮状态，并刷新章节树反映最新进度。

        必须清空 worker 引用，否则 ``on_start`` 会因「已有 worker」而拒绝再次
        启动。刷新树时会丢失选中项，因此先记下选中节的 id，重建后再找回。

        Args:
            done: 本次实际执行完的节数。
            total: 本次计划的节数。

        Returns:
            None
        """
        self.worker = None
        self.btn_stop.setEnabled(False)
        self.on_log("INFO", f"本轮结束：执行 {done} / {total} 节")
        self.current_label.setText("当前任务：待机")
        self.refresh_tree()
        # refresh_tree 只在找回原选中节时才会启用按钮；没有选中项但已知课程时
        # 也要能开始（pending_sections 会从第一节兜底）
        self.btn_start.setEnabled(self.current_item is not None or self.course_ext_id > 0)
        # 用户在执行中点了关闭：线程已退出，现在可以真正关窗口了
        if self._pending_close:
            self.close()

    def refresh_tree(self) -> None:
        """从进度库重新加载章节树，并尽量恢复原来的选中节点。

        Returns:
            None
        """
        keep = str(self.current_item.data(0, ROLE_EXT_ID) or "") if self.current_item else ""
        try:
            courses = progress.all_courses(self.conn)
        except Exception as exc:  # noqa: BLE001
            self.on_log("WARN", f"刷新章节树失败：{exc}")
            return
        self.load_chapters(courses)
        if not keep:
            return
        for i in range(self.tree.topLevelItemCount()):
            course_item = self.tree.topLevelItem(i)
            for j in range(course_item.childCount()):
                child = course_item.child(j)
                if str(child.data(0, ROLE_EXT_ID) or "") == keep:
                    self.tree.setCurrentItem(child)
                    self.current_item = child
                    self.current_chapter_id = int(child.data(0, ROLE_DB_ID))
                    self.btn_start.setEnabled(True)
                    return

    def closeEvent(self, event) -> None:
        """关闭窗口前先停掉后台线程，等它们收尾后再真正退出。

        默认实现会直接销毁窗口，而此时 QThread 可能还在跑：下一次 emit 就会打到
        已释放的对象上，轻则 ``QThread: Destroyed while thread is still running``，
        重则崩溃，浏览器子进程也会残留。

        处理方式是「第一次点关闭 → 请求停止并忽略这次事件，线程全部退出后再自动
        关一次」：用户只点一次，窗口稍等几秒自己关闭。视频按 3 秒巡检、文档按 1 秒
        响应停止，登录等待按 2 秒响应，因此这个等待通常只有几秒。

        Args:
            event: Qt 的关闭事件；忽略它可以阻止窗口被销毁。

        Returns:
            None
        """
        def _running(worker: Any) -> bool:
            """判断线程是否还在跑。

            用 ``getattr`` 探测而不是直接 ``worker.isRunning()``：测试与降级路径会
            塞入只有 ``stop`` 的替身对象，直接调用会在关闭窗口时抛 AttributeError，
            反而把「关不干净」变成「关就崩」。

            Args:
                worker: ``worker`` / ``outline_worker`` 的当前值，可为 None 或替身。

            Returns:
                bool: 仍在运行时为 True。
            """
            checker = getattr(worker, "isRunning", None)
            return bool(callable(checker) and checker())

        running = [
            worker
            for worker in (self.worker, self.outline_worker, self._login_worker)
            if _running(worker)
        ]
        if running:
            if not self._pending_close:
                self._pending_close = True
                for worker in running:
                    stopper = getattr(worker, "stop", None)
                    if callable(stopper):
                        stopper()
                self.btn_start.setEnabled(False)
                self.btn_stop.setEnabled(False)
                self.on_log("WARN", "正在停止后台任务，结束后会自动关闭窗口")
            event.ignore()
            return
        event.accept()
        # 窗口即将销毁，必须注销全局 sink：否则残留线程再打一行日志，就会调到
        # 已经释放的 LogBridge 上，又一次段错误
        set_sink(None)
