"""GUI 用的节级执行器：自己管理浏览器会话，供 ``Scheduler.section_handler`` 注入。

为什么需要这一层
----------------
节级执行的全部页面动作（采讲义、答题、回帖、提交、记进度）已经在
``tools/run_quiz_once.py`` 里跑通并验证过 107 节，这里**不重写**，只做三件事：

1. 管浏览器生命周期（启动 → 注入 storage_state → 校验登录 → 进课程 → 留在章节页）；
2. 把 GUI 的执行单元（节）翻译成 ``run_one_section`` 的入参；
3. 把日志接进界面。

刻意不复用 CLI 的 ``argparse.Namespace`` 作为长期接口：那份「参数对象」里混着
诊断开关（--status / --trace-submit）与连跑开关（--loop），GUI 永远用不到，直接
依赖它会让界面层被命令行语义绑死。这里用 ``build_options`` 显式构造最小集合。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
# run_quiz_once 与本文件同目录，import 时会把 src 加入 sys.path
sys.path.insert(0, str(ROOT / "tools"))

import config as config_module  # noqa: E402
import progress as progress_store  # noqa: E402
import run_quiz_once as cli  # noqa: E402
import scanner  # noqa: E402
from exceptions import LoginExpiredError  # noqa: E402
from verifier import Verifier  # noqa: E402


def build_options(course_ext_id: int | str, *, dry_run: bool = False) -> SimpleNamespace:
    """构造节执行所需的最小选项集合。

    与 CLI 的 argparse 命名空间保持字段名一致，这样 ``run_one_section`` 无需改动；
    但只保留真正影响执行的项，诊断类开关一律关掉。

    Args:
        course_ext_id: 学习通课程 id。
        dry_run: 是否只回填不提交（调试用）。

    Returns:
        SimpleNamespace: 含 run_one_section 会读取的全部字段。
    """
    return SimpleNamespace(
        course=int(course_ext_id),
        chapter="",
        start=1,
        list=False,
        dry_run=dry_run,
        probe=False,
        status=False,
        trace_submit=False,
        collect_docs=False,
        no_collect=False,
        reset_quota=False,
        max_pages=0,
        loop=False,
        max_sections=0,
        yes=True,
        list_courses=False,
        # GUI 不做「跳过媒体」的单独开关：要不要跑媒体由配置项
        # task.auto_video / auto_document 决定，界面不该多两个没人懂的勾选框
        skip_video=False,
        skip_doc=False,
    )


class SectionRunner:
    """按节执行学习通任务，负责浏览器会话的建立与复用。

    作为上下文管理器使用：进入时启动浏览器并停在目标课程的章节学习页，退出时关闭。
    一节跑完后 ``holder`` 仍然可用（``run_one_section`` 不会关掉它），因此可以在
    同一个会话里连续跑 100+ 节，避免反复登录。

    Attributes:
        course_ext_id: 学习通课程 id。
        holder: 停在章节学习页的 Page，后续选节与执行都基于它。
    """

    def __init__(
        self,
        course_ext_id: int | str,
        cfg: config_module.Config,
        *,
        dry_run: bool = False,
        log_sink: Optional[Callable[[str, str], None]] = None,
        headless: bool = False,
    ):
        """保存配置与课程，构造阶段不启动浏览器。

        Args:
            course_ext_id: 学习通课程 id。
            cfg: 运行配置。
            dry_run: 是否干跑（只回填不提交）。
            log_sink: 日志回调 ``fn(level, text)``，为空则打到 stdout。
            headless: 是否无头运行；首次扫码登录必须为 False。

        Returns:
            None
        """
        self.course_ext_id = int(course_ext_id)
        self.cfg = cfg
        self.dry_run = dry_run
        self.headless = headless
        self.options = build_options(course_ext_id, dry_run=dry_run)
        self.verifier = Verifier(
            config_module.load_synonyms(str(ROOT / cfg.answer.synonyms_file)), cfg.answer
        )
        self._log_sink = log_sink
        self._pw = None
        self.browser = None
        self.context = None
        self.page = None
        self.holder = None
        self.course: dict[str, Any] = {}
        # GUI 想要的「当前在播放哪段视频 / 读到百分之几」回调，签名 fn(label, detail)
        self.on_task_progress: Optional[Callable[[str, str], None]] = None
        # 停止信号：视频播放与文档停留都按它中断，否则点「停止」要等一整集视频
        self.stop_event: Any = None
        # 播够了、但平台完成标记还没刷出来的节。不阻塞在等标记上，先跑下一节，
        # 之后用章节树图标回查（见 _resolve_pending）。
        self.pending_media: list[dict[str, Any]] = []
        self._current_section: str = ""

    # ---------- 上下文管理 ----------

    def __enter__(self) -> "SectionRunner":
        """启动浏览器并进入课程，返回自身。

        Returns:
            SectionRunner: 已停在章节学习页的执行器。

        Raises:
            LoginExpiredError: 登录超时或登录态失效。
            RuntimeError: 课程列表里找不到目标课程。
        """
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        """无论成功失败都关闭浏览器与 Playwright，避免进程残留。

        Args:
            exc_type: 异常类型。
            exc: 异常实例。
            tb: 异常栈。

        Returns:
            None
        """
        self.close()

    # ---------- 会话 ----------

    def start(self) -> None:
        """打开浏览器、校验登录、进入目标课程并停在章节学习页。

        登录态靠 ``storage_state``（``data/browser/state.json``）注入；文件缺失或
        关键 Cookie 不全时窗口会停在登录页，等用户扫码（非无头模式）。

        Returns:
            None

        Raises:
            LoginExpiredError: 等待登录超时。
            RuntimeError: 找不到目标课程。
        """
        from playwright.sync_api import sync_playwright

        if self._log_sink is not None:
            cli.set_log_sink(self._log_sink)

        pre = cli.inspect_state()
        cli.log(
            "启动：课程 %s；登录态 文件=%s Cookie=%s 年龄=%ss",
            self.course_ext_id,
            pre["exists"],
            pre["hit"],
            pre["age_sec"],
        )

        self._pw = sync_playwright().start()
        try:
            self.browser = self._pw.chromium.launch(
                channel="msedge",
                headless=self.headless,
                slow_mo=80,
                args=cli.LAUNCH_ARGS,
            )
            storage = str(cli.STATE_PATH) if pre["exists"] and pre["hit"] else None
            self.context = self.browser.new_context(
                viewport={"width": 1440, "height": 900}, storage_state=storage
            )
            self.page = self.context.new_page()
            self.page.goto(cli.HOME_URL, wait_until="domcontentloaded", timeout=60000)
            self.page.wait_for_timeout(3000)

            # 必须把停止信号传进去：登录态失效时这里默认要等满 300 秒，期间点「停止」
            # 完全没反应，用户只能强关窗口（那又会撞上 QThread 未结束的问题）。
            if not cli.wait_login(self.page, stop_event=self.stop_event):
                raise LoginExpiredError("扫码登录超时、已请求停止或登录态已失效，请重新扫码")

            # 无论复用还是新扫码都重新导出一次，确保下次不必再扫
            cli.save_state(self.context)

            self.course = cli.open_target_course(self.page, self.course_ext_id)
            cli.remember_course(self.course)
            scanner.open_course(self.page, self.course)
            self.holder, _ = scanner.enter_study_page(self.page)
            cli.log("已进入课程《%s》，停在章节学习页", self.course.get("name", ""))
        except Exception:
            # 起浏览器之后的任何一步失败，都必须把已经开着的 Playwright 关掉。
            # 它会在当前线程留下一个 running 的 event loop，下一次 start 会被判成
            # 「Playwright Sync API inside the asyncio loop」——真正的错误
            # （课程不在账号下 / 章节入口变了）就被这句误导性报错盖住了。
            self.close()
            raise

    def close(self) -> None:
        """依次关闭 context / browser / playwright，任一步失败都不影响后续。

        Returns:
            None
        """
        # 收尾前把挂起的节再复核一轮：平台标记常常在最后几十秒才刷出来，这会儿
        # 不查就得等下次运行。停止/关窗时不等（那会让人以为程序卡住），正常结束时
        # 最多等 10 秒。用 getattr 探测：测试里常用 ``__new__`` 造半成品实例。
        if getattr(self, "pending_media", None) and self.holder is not None:
            rounds = 1 if (self.stop_event is not None and self.stop_event.is_set()) else 2
            try:
                self._resolve_pending(rounds=rounds)
            except Exception as exc:  # noqa: BLE001
                cli.log("收尾复核待确认节失败（忽略）：%s", exc)
        for closer in (self.context, self.browser, self._pw):
            if closer is None:
                continue
            try:
                closer.close() if hasattr(closer, "close") else closer.stop()
            except Exception as exc:  # noqa: BLE001
                cli.log("关闭浏览器资源失败（忽略）：%s", exc)
        self.context = self.browser = self._pw = None
        if self._log_sink is not None:
            cli.set_log_sink(None)

    # ---------- 选节与执行 ----------

    def pending_sections(self) -> list[tuple[str, str]]:
        """从进度库取出尚未标记完成的节，按入库顺序返回。

        用库里的记录而不是重新扫章节树：扫描要逐节点击（每节约 4 秒），107 节要
        7 分钟以上，而 ``sync_sections`` 在 ``--list`` 时已经把整棵树登记好了。
        库里没有记录时再退回扫页面。

        Returns:
            list[tuple[str, str]]: ``[(节id, 标题), ...]``，可能为空。
        """
        conn = progress_store.connect(ROOT)
        try:
            tree = progress_store.course_tree(conn, self.course_ext_id)
        finally:
            conn.close()
        sections = [
            (str(s["ext_id"]), s["title"])
            for s in tree
            if s["ext_id"] and s["status"] != progress_store.STATUS_DONE
        ]
        if sections:
            return sections
        # 库里没有可用记录（首次运行且没跑过 --list）：退回扫页面，顺手补库
        chapters = [c for c in scanner.scan_chapters(self.holder) if c["level"] == 2]
        conn = progress_store.connect(ROOT)
        try:
            progress_store.sync_sections(conn, self.course_ext_id, chapters)
            conn.commit()
            done = progress_store.load_done_sections(conn, self.course_ext_id)
        finally:
            conn.close()
        return [
            (str(c["chapter_id"]), str(c.get("title") or ""))
            for c in chapters
            if str(c["chapter_id"]) not in done
        ]

    def sync_outline(self) -> list[dict[str, Any]]:
        """扫章节树并把结构写进进度库，供主界面渲染。

        必须在 ``start()`` 之后调用（此时 ``holder`` 停在章节学习页）。写入走
        ``progress.sync_sections``，它只补标题与结构、**不回退完成状态**，所以
        在已跑过一半的课程上重复调用也安全。

        Returns:
            list[dict[str, Any]]: 二级节列表，每项含 chapter_id / title。
        """
        chapters = [c for c in scanner.scan_chapters(self.holder) if c["level"] == 2]
        conn = progress_store.connect(ROOT)
        try:
            progress_store.sync_sections(conn, self.course_ext_id, chapters)
            conn.commit()
        finally:
            conn.close()
        cli.log("章节结构已同步：%d 节", len(chapters))
        return chapters

    def plan_sections(
        self, start_ext_id: str | int | None = None
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
        """按页面实时状态分拣待跑节，避免重复扫「页面上早已完成」的节。

        进度库只记「本工具提交成功过」的节，页面上手工做完的节在库里仍是 pending。
        直接按库顺序逐节扫，会把大量早已完成的节重新扫一遍（实测 95 节约 14 分钟），
        这也是 GUI 与命令行的最大行为差异——命令行早就在用 ``section_scan_mode``
        的三级判定了。

        这里复用同一套判定，但**只影响本次执行列表，不写库**：图标「绿色=完成」是
        单向可信的（延迟只会让节多扫一次，不会漏），但把图标结论持久化成「完成」
        后，一旦页面结构变化导致误报，那节就永久漏做且没有任何信号。

        Args:
            start_ext_id: 起点节 id；给出时只分拣它及其之后的节，保持「从选中节
                开始」的语义。为 None 时全课分拣。

        Returns:
            tuple: ``(to_run, skipped)``。``to_run`` 为 ``[(节id, 标题), ...]``；
            ``skipped`` 为 ``[(节id, 标题, 原因), ...]``，原因为 ``skip_done`` 或
            ``skip_icon``。章节树扫描失败时退回库顺序且不做图标过滤，宁可多扫。
        """
        conn = progress_store.connect(ROOT)
        try:
            tree = progress_store.course_tree(conn, self.course_ext_id)
            done = progress_store.load_done_sections(conn, self.course_ext_id)
        finally:
            conn.close()

        lib_sections = [
            (str(s["ext_id"]), str(s.get("title") or ""))
            for s in tree
            if s.get("ext_id")
        ]
        if not lib_sections:
            return [], []

        by_id: dict[str, dict[str, Any]] = {}
        if self.holder is not None:
            try:
                chapters = [
                    c for c in scanner.scan_chapters(self.holder) if c["level"] == 2
                ]
                by_id = {str(c["chapter_id"]): c for c in chapters}
            except Exception as exc:  # noqa: BLE001
                cli.log("扫描章节树失败，退回按进度库顺序执行：%s", exc)
        if not by_id:
            cli.log(
                "章节树状态不可用，按进度库顺序执行 %d 节（不做图标过滤）",
                len(lib_sections),
            )

        to_run: list[tuple[str, str]] = []
        skipped: list[tuple[str, str, str]] = []
        for ext_id, title in lib_sections:
            chapter = by_id.get(ext_id)
            if chapter is None:
                # 页面里没有这节（可能未渲染或 id 形式不同）：保留，避免漏做
                to_run.append((ext_id, title))
                continue
            mode = cli.section_scan_mode(
                {
                    "chapter_id": ext_id,
                    "title": chapter.get("title") or title,
                    "done": chapter.get("done"),
                },
                done,
            )
            if mode in (cli.MODE_SKIP_DONE, cli.MODE_SKIP_ICON):
                skipped.append((ext_id, title, mode))
            else:
                to_run.append((ext_id, title))

        if start_ext_id is not None:
            key = str(start_ext_id)
            order = [e for e, _ in lib_sections]
            if key in order:
                keep = set(order[order.index(key):])
                to_run = [x for x in to_run if x[0] in keep]
                skipped = [x for x in skipped if x[0] in keep]

        cli.log(
            "计划：执行 %d 节，跳过 %d 节（进度库已完成 %d、图标已完成 %d）",
            len(to_run),
            len(skipped),
            sum(1 for s in skipped if s[2] == cli.MODE_SKIP_DONE),
            sum(1 for s in skipped if s[2] == cli.MODE_SKIP_ICON),
        )
        return to_run, skipped

    def run(self, section_ext_id: str | int, title: str = "") -> str:
        """扫本节任务点并执行完整流程（采讲义 → 媒体 → 答题 / 回帖 → 提交 → 记进度）。

        Args:
            section_ext_id: 学习通节 id。
            title: 节标题；为空时从页面读取。

        Returns:
            str: ``run_quiz_once`` 的结果标记（submitted / discuss / media_ok / ...）。
        """
        section_id = int(section_ext_id)
        self._current_section = str(section_id)
        # 开跑前先回查上一节：平台标记的延迟常见几十秒，等一节的时间通常就够了
        self._resolve_pending()
        tasks = scanner.scan_tasks(self.holder, section_id)
        if not tasks:
            cli.log("节 %s 没有任务点，跳过", section_id)
            return cli.RESULT_NO_TASK
        if not title:
            title = scanner.section_title(self.holder, section_id)
        return cli.run_one_section(
            self.context,
            self.holder,
            section_id,
            tasks,
            self.options,
            self.cfg,
            self.verifier,
            title,
            on_progress=self.on_task_progress,
            stop_event=self.stop_event,
            on_deferred=self._remember_deferred,
        )

    # ---------- 延迟确认 ----------

    def _remember_deferred(self, task: dict[str, Any]) -> None:
        """登记「播够了但平台标记没刷新」的节，稍后回查。

        Args:
            task: 未确认完成的视频任务点（``scanner.scan_tasks`` 的字典）。

        Returns:
            None
        """
        section = self._current_section
        if not section:
            return
        if any(item["section_id"] == section for item in self.pending_media):
            return
        self.pending_media.append(
            {
                "section_id": section,
                "title": str(task.get("title") or ""),
                "jobid": str(task.get("jobid") or ""),
            }
        )
        cli.log(
            "已登记待确认：节 %s「%s」，跑下一节时回头查",
            section,
            task.get("title") or "视频",
        )

    def _resolve_pending(self, rounds: int = 1) -> None:
        """用章节树的完成图标回查挂起的节，确认了就补记进度。

        为什么用 ``.icon_Completed`` 而不是 ``.ans-job-finished``：后者只存在于
        「当前正停在那一节」的任务点区域，切走就查不到了；章节树是服务端渲染的，
        停在任意节都能读到，正好适合延迟回查。

        图片标是单向可信的：图标变绿一定代表平台算完成；没变绿只是「还没刷出来」，
        所以这里只做「确认后补记」，绝不因为看不到图标就判失败。

        Args:
            rounds: 最多扫描几轮；每轮之间等 10 秒（停止信号置位时立即返回）。

        Returns:
            None
        """
        if not self.pending_media or self.holder is None:
            return

        for index in range(max(1, rounds)):
            try:
                tree = scanner.scan_chapters(self.holder, force=True)
            except Exception as exc:  # noqa: BLE001
                cli.log("回查待确认节失败（忽略）：%s", exc)
                return
            by_id = {str(c["chapter_id"]): c for c in tree if c.get("level") == 2}

            still: list[dict[str, Any]] = []
            for item in self.pending_media:
                node = by_id.get(item["section_id"])
                if node is None or not node.get("done"):
                    still.append(item)
                    continue
                try:
                    progress_store.record_section_done(
                        cli.progress_conn(),
                        self.course_ext_id,
                        item["section_id"],
                        title=item.get("title") or "",
                    )
                except Exception as exc:  # noqa: BLE001
                    cli.log("待确认节补记进度失败（%s）：%s", item["section_id"], exc)
                    still.append(item)
                    continue
                cli.log(
                    "延迟确认：节 %s「%s」平台已标完成，已补记进度",
                    item["section_id"],
                    item.get("title") or "",
                )
            self.pending_media = still
            if not self.pending_media:
                return
            if index + 1 >= max(1, rounds):
                break
            if self.stop_event is not None and self.stop_event.is_set():
                return
            try:
                self.holder.wait_for_timeout(10000)
            except Exception:  # noqa: BLE001
                return

        for item in self.pending_media:
            # 每节开始前的单轮回查是常规动作，不要在日志里反复念同一句；
            # 只有收尾的多轮复核（确实等过了）才报告剩余项。
            if rounds <= 1:
                continue
            cli.log(
                "仍未确认：节 %s「%s」（平台标记未刷新，下次运行会重新处理）",
                item["section_id"],
                item.get("title") or "",
            )


def build_section_handler(
    course_ext_id: int | str,
    cfg: config_module.Config,
    *,
    dry_run: bool = False,
    log_sink: Optional[Callable[[str, str], None]] = None,
) -> Callable[[str, str], str]:
    """为 ``Scheduler.section_handler`` 构造一个可直接注入的闭包。

    惰性启动浏览器：真正执行第一节时才开会话，避免「点了开始但一直没有任务」时
    白开一个窗口。会话在闭包生命周期内复用，全部节跑完后由 ``close`` 释放。

    Args:
        course_ext_id: 学习通课程 id。
        cfg: 运行配置。
        dry_run: 是否干跑。
        log_sink: 日志回调。

    Returns:
        Callable[[str, str], str]: 接受 ``(节id, 标题)`` 并返回结果标记的函数。
    """
    runner = SectionRunner(course_ext_id, cfg, dry_run=dry_run, log_sink=log_sink)
    state: dict[str, Any] = {"started": False}

    def ensure_started() -> None:
        """确保浏览器会话已建立（幂等）。

        分拣需要在真实页面状态下进行，因此把「惰性启动」从 handler 内部抽出来，
        让调用方可以先 ``ensure_started()`` 再 ``plan_sections()``。

        Returns:
            None
        """
        if not state["started"]:
            runner.start()
            state["started"] = True

    def handler(section_ext_id: str, title: str) -> str:
        """执行一节；首次调用时才启动浏览器会话。

        Args:
            section_ext_id: 学习通节 id。
            title: 节标题。

        Returns:
            str: 结果标记。
        """
        ensure_started()
        return runner.run(section_ext_id, title)

    def plan(start_ext_id: str | int | None = None):
        """确保会话可用后按页面实时状态分拣待跑节。

        Args:
            start_ext_id: 起点节 id，为 None 时全课分拣。

        Returns:
            tuple: ``(to_run, skipped)``，含义见 ``SectionRunner.plan_sections``。
        """
        ensure_started()
        return runner.plan_sections(start_ext_id)

    def close() -> None:
        """释放浏览器会话（幂等）。

        Returns:
            None
        """
        if state["started"]:
            runner.close()
            state["started"] = False

    def set_progress(cb: Optional[Callable[[str, str], None]]) -> None:
        """注入媒体任务进度回调。

        走函数属性而不是构造参数，是为了让不需要进度的调用方（命令行、测试）
        完全不用关心这个能力是否存在。

        Args:
            cb: ``fn(label, detail)``；传 None 表示不关心进度。

        Returns:
            None
        """
        runner.on_task_progress = cb

    def set_stop_event(event: Any) -> None:
        """注入停止信号，让视频播放与文档停留可被「停止」按钮中断。

        Args:
            event: 带 ``is_set()`` 的对象，通常就是调度器的 ``threading.Event``。

        Returns:
            None
        """
        runner.stop_event = event

    # 把关闭 / 分拣 / 进度 / 停止句柄挂在函数上，装配方可按需调用，不额外引入一个类
    handler.close = close  # type: ignore[attr-defined]
    handler.runner = runner  # type: ignore[attr-defined]
    handler.ensure_started = ensure_started  # type: ignore[attr-defined]
    handler.plan_sections = plan  # type: ignore[attr-defined]
    handler.set_progress = set_progress  # type: ignore[attr-defined]
    handler.set_stop_event = set_stop_event  # type: ignore[attr-defined]
    return handler
