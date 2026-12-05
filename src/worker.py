"""QThread 工作线程：桥接 UI 信号与业务调度。"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from exceptions import LoginExpiredError
from logger import get
from scheduler import Scheduler

ROOT = Path(__file__).resolve().parents[1]

logger = get(__name__)


def _ensure_paths() -> None:
    """把 ``tools/`` 加进模块搜索路径。

    ``worker.py`` 本身不依赖命令行脚本，但选课与章节同步需要复用
    ``run_quiz_once`` 里已经验证过的登录逻辑，导入前必须保证路径可用。调用方
    （``main.py``）通常已经加过，这里只做幂等兜底，方便单独构造。

    Returns:
        None
    """
    for candidate in (str(ROOT / "src"), str(ROOT / "tools")):
        if candidate not in sys.path:
            sys.path.append(candidate)


# 登出旧的超星会话；个人空间用来复核「是否真的退出了」
LOGOUT_URL = "https://passport2.chaoxing.com/logout"
HOME_URL = "https://i.chaoxing.com/base"


def _cookie_value(cookies: list[dict], name: str) -> str:
    """从 storage_state 的 Cookie 列表里取某个值。

    Args:
        cookies: ``context.cookies()`` 或 state.json 里的 cookies 列表。
        name: Cookie 名，如 ``_uid``。

    Returns:
        str: 找到时返回值，找不到返回空串。
    """
    for item in cookies or []:
        if item.get("name") == name:
            return str(item.get("value") or "")
    return ""


def _cookies_from_state(path: Path) -> list[dict]:
    """读出磁盘登录态里的 Cookie，供切换账号后注销旧会话使用。

    Args:
        path: ``state.json`` 路径。

    Returns:
        list[dict]: Cookie 列表；文件缺失或损坏时返回空列表。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    cookies = data.get("cookies")
    return cookies if isinstance(cookies, list) else []


def _logout_old_account(playwright, cookies: list[dict]) -> bool:
    """用旧 Cookie 调一次登出，让旧账号在服务端下线。

    单独开一个 headless 浏览器：主窗口那个 context 正等着用户扫新账号，不能拿它
    去访问旧账号的页面，否则两套 Cookie 会互相牵连。失败只返回 False——本地
    登录态已经换成新账号，远端会话没注销不影响继续使用。

    Args:
        playwright: 已启动的 Playwright 实例。
        cookies: 旧账号的 Cookie 列表。

    Returns:
        bool: 复核时已落回登录页（确实退出）返回 True。
    """
    if not cookies:
        return False
    browser = None
    try:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        ctx = browser.new_context(
            storage_state={"cookies": cookies, "origins": []}
        )
        page = ctx.new_page()
        page.goto(LOGOUT_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1200)
        # 复核：注销成功后再进个人空间，应被踢回 passport
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1200)
        return "passport" in (page.url or "")
    except Exception:  # noqa: BLE001
        return False
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass

# 出现这些结果就不该继续跑下一节（宁停不错）：
# - quota：额度耗尽，继续只会反复拿到同样的 4xx
# - error：本节出错，页面状态未知，继续可能连环失败
# - already：平台显示已提交但进度库没记，需要人工核对
# - stopped：已收到停止信号
#
# **media_failed / media_deferred 不再停**：平台完成标记本来就有几十秒延迟，
# 一遇「播完不算」就整轮停下，等于把「延迟」当成「失败」。现在播完只快速看一眼，
# 没刷新就先跑下一节，回头用章节树图标复核并补记进度（见 SectionRunner）。
STOP_RESULTS = frozenset({"quota", "error", "already", "stopped"})


class SectionWorker(QThread):
    """按节批量执行的工作线程（GUI 主流程）。

    与 ``TaskWorker`` 的分工：本类以「节」为执行单元，一次可以跑完一整门课；后者
    只跑一个数据库章节里的任务行。学习通的一节在页面上是整体（一页多题的作业、
    多个话题的讨论），所以 GUI 走本类。

    结果信号里的字符串沿用业务标记（submitted / discuss / no_task / ...），界面
    只做显示，不解释含义。
    """

    task_started = Signal(str)
    progress_changed = Signal(int, int)
    section_finished = Signal(str, str)
    # (待执行列表, 跳过列表)；跳过项为 (节id, 标题, 原因)，供界面同步显示
    sections_planned = Signal(object, object)
    # (任务名, 进度文本)，如 ("视频", "01:23 / 12:30")；没有媒体任务时不会发
    task_progress = Signal(str, str)
    error_raised = Signal(str, str)
    all_finished = Signal(int, int)

    def __init__(
        self,
        scheduler: Scheduler,
        sections: list[tuple[str, str]],
        parent=None,
        start_ext_id: str | None = None,
    ):
        """绑定调度器与待执行的节列表。

        Args:
            scheduler: 已注入 ``section_handler`` 的调度器。
            sections: ``[(节id, 标题), ...]``，按期望执行顺序排列。
            parent: 父对象，由 Qt 负责生命周期。
            start_ext_id: 起点节 id；给出时分拣只覆盖它及其之后的节。

        Returns:
            None
        """
        super().__init__(parent)
        self.scheduler = scheduler
        self.sections = list(sections)
        self.start_ext_id = start_ext_id
        self.scheduler.signals = self
        self.scheduler.stop_event = threading.Event()

    def _plan(self) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
        """按页面实时状态分拣待跑节，过滤掉页面上早已完成的节。

        进度库只记「本工具提交过」的节，手工在页面上做完的节在库里仍是 pending，
        直接按库顺序执行会把它们重新扫一遍（95 节约 14 分钟）。执行器提供了
        ``plan_sections`` 就交给它分拣；没有（如测试里的假 handler）则原样返回，
        保持旧行为。

        分拣失败不阻断执行：退回原始列表并报错，宁可多扫也不能少跑。

        Returns:
            tuple: ``(待执行, 跳过)``。
        """
        planner = getattr(getattr(self.scheduler, "section_handler", None), "plan_sections", None)
        if not callable(planner):
            return self.sections, []
        # 未显式指定起点时，以原列表第一项为起点：调用方传进来的列表本来就是
        # 「从用户选中那节开始」，全课分拣会把起点之前的节也放回来。
        start = self.start_ext_id
        if start is None and self.sections:
            start = self.sections[0][0]
        try:
            to_run, skipped = planner(start)
        except Exception as exc:  # noqa: BLE001
            # 必须落一条日志：这里吞掉的往往是「课程不在当前账号下」「章节入口变了」
            # 这类真问题，只发界面信号的话日志里只剩后面那句误导性的 asyncio 报错。
            logger.warning("按页面状态分拣失败，按原列表执行：%s", exc)
            self.error_raised.emit("unknown", f"按页面状态分拣失败，按原列表执行：{exc}")
            return self.sections, []
        return list(to_run), list(skipped)

    def run(self) -> None:
        """线程入口：先分拣、再逐节执行，遇到停止条件立即中断。

        顶层 try 兜住未预期异常：QThread 里抛出的异常不会冒泡到主线程，不接住会
        静默退出并让界面停在「运行中」。

        Returns:
            None
        """
        done = 0
        total = 0
        handler = getattr(self.scheduler, "section_handler", None)
        self._bind_handler(handler)
        try:
            if not self.scheduler.stop_event.is_set():
                self.sections, skipped = self._plan()
                self.sections_planned.emit(list(self.sections), list(skipped))
                total = len(self.sections)
                for section_ext_id, title in self.sections:
                    if self.scheduler.stop_event.is_set():
                        break
                    result = self.scheduler.run_section(section_ext_id, title)
                    self.section_finished.emit(section_ext_id, result)
                    done += 1
                    self.progress_changed.emit(done, total)
                    if result in STOP_RESULTS:
                        break
        except Exception as exc:  # noqa: BLE001
            self.error_raised.emit("unknown", str(exc))
        finally:
            # 节执行器可能自己持有浏览器会话，线程结束时必须释放，否则窗口关了
            # 进程还在（Edge 子进程残留）
            closer = getattr(handler, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception as exc:  # noqa: BLE001
                    self.error_raised.emit("unknown", f"关闭浏览器会话失败：{exc}")
            self.all_finished.emit(done, total)

    def _bind_handler(self, handler) -> None:
        """把进度回调与停止信号接到节执行器上。

        不再往 ``Scheduler`` 加参数：这两个能力只有「有浏览器、能长时间阻塞」的
        真实执行器才需要，测试里的假 handler 没有它们也完全能跑，因此按
        ``getattr`` 探测、有就接、没有就跳过。

        停止信号必须接：视频一节要播十几分钟，接不上的话点「停止」只能等它播完。

        Args:
            handler: ``Scheduler.section_handler``，可为 None。

        Returns:
            None
        """
        setter = getattr(handler, "set_progress", None)
        if callable(setter):
            try:
                setter(lambda label, detail: self.task_progress.emit(label, detail))
            except Exception as exc:  # noqa: BLE001
                self.error_raised.emit("unknown", f"接入进度回调失败：{exc}")

        binder = getattr(handler, "set_stop_event", None)
        if callable(binder):
            try:
                binder(self.scheduler.stop_event)
            except Exception as exc:  # noqa: BLE001
                self.error_raised.emit("unknown", f"接入停止信号失败：{exc}")

    def stop(self) -> None:
        """请求在当前节结束后停止。

        Returns:
            None
        """
        self.scheduler.stop()


class TaskWorker(QThread):
    """把 Scheduler 放进 QThread 执行，并向 UI 转发进度与日志信号。"""

    progress_changed = Signal(int, int)
    task_started = Signal(str)
    log_message = Signal(str, str)
    chapter_finished = Signal(int)
    error_raised = Signal(str, str)

    def __init__(self, scheduler: Scheduler, chapter_id: int, parent=None):
        """绑定调度器并把它挂到本线程的信号总线上。

        Scheduler 只要求 ``signals`` 具备同名信号属性，因此这里直接把自身赋给
        scheduler.signals，省掉一层适配器。

        Args:
            scheduler: 已装配好的调度器实例。
            chapter_id: 本次要执行的章节 id。
            parent: 父对象，由 Qt 负责生命周期。

        Returns:
            None
        """
        super().__init__(parent)
        self.scheduler = scheduler
        self.chapter_id = chapter_id
        self.scheduler.signals = self
        self.scheduler.stop_event = threading.Event()

    def run(self) -> None:
        """线程入口：执行章节调度。

        顶层 try 兜住未预期异常并转成 error_raised 信号——线程里抛异常在 Qt 中
        不会冒泡到主线程，不接住就会静默退出，界面停在「运行中」无法恢复。

        Returns:
            None
        """
        try:
            self.scheduler.run_chapter(self.chapter_id)
        except Exception as exc:
            self.error_raised.emit("unknown", str(exc))

    def stop(self) -> None:
        """请求调度器尽快停止（在下一个任务边界生效）。

        Returns:
            None
        """
        self.scheduler.stop()


class LoginWorker(QThread):
    """扫码登录：开浏览器 → 等扫码 → 落盘 Cookie → 关浏览器。

    与 ``CourseScanWorker`` 的区别是只登录、不扫课。界面上必须先有独立的一步：
    未登录时程序不知道账号下有哪些课程，也就无法提供可选列表；把登录塞进「选课」
    里，第一次使用的人看到的是「还没让我登录就问我要选哪门课」的倒序体验。

    登录成功后立即关浏览器：Cookie 已由 ``save_state`` 导出到
    ``data/browser/state.json``，选课时再开一次就能复用。留一个空窗口会让人
    以为还要在里面操作点什么。
    """

    # 登录成功；参数是账号显示名，取不到时为空串（不伪造昵称）
    login_succeeded = Signal(str)
    log_message = Signal(str, str)
    error_raised = Signal(str, str)
    # 被用户中断（关窗 / 点停止），不是错误，界面不该弹红字
    cancelled = Signal()
    # 账号确实换了：(旧 _uid, 新 _uid)；同一个账号重新扫码不会有这个信号
    account_switched = Signal(str, str)

    def __init__(self, parent=None, login_timeout: int = 300, switch: bool = False):
        """构造登录任务，不启动浏览器。

        Args:
            parent: 父对象，由 Qt 负责生命周期。
            login_timeout: 提示扫码后最长等待秒数。
            switch: 是否为「切换账号」入口。只影响日志文案；是否真的换了账号
                一律以扫码前后的 ``_uid`` 比较结果为准。

        Returns:
            None
        """
        super().__init__(parent)
        self.login_timeout = login_timeout
        self.switch = bool(switch)
        self._stop = threading.Event()

    def stop(self) -> None:
        """请求中断等待。

        真正退出发生在 ``wait_login`` 的 2 秒轮询边界，最多滞后 2 秒。不用
        ``terminate()``：强杀线程会留下未关闭的浏览器子进程。

        Returns:
            None
        """
        self._stop.set()

    def _sink(self, level: str, text: str) -> None:
        """把登录过程日志转发成信号。

        Args:
            level: 日志级别名。
            text: 日志正文。

        Returns:
            None
        """
        self.log_message.emit(str(level), str(text))

    def run(self) -> None:
        """线程入口：开浏览器 → 等扫码 → 保存登录态 → 关闭浏览器。

        Returns:
            None
        """
        _ensure_paths()
        browser = context = playwright = None
        cli = None
        try:
            from playwright.sync_api import sync_playwright

            import run_quiz_once as cli_module

            cli = cli_module
            cli.set_log_sink(self._sink)

            state = cli.inspect_state()
            old_cookies = _cookies_from_state(cli.STATE_PATH)
            self._sink(
                "INFO",
                "当前登录态：文件%s，关键 Cookie %d/%d；本次按「%s」处理"
                % (
                    "存在" if state["exists"] else "不存在",
                    len(state["hit"]),
                    len(cli.LOGIN_COOKIES),
                    "切换账号" if self.switch else "重新登录",
                ),
            )

            playwright = sync_playwright().start()
            browser = playwright.chromium.launch(
                channel="msedge",
                headless=False,
                slow_mo=80,
                args=cli.LAUNCH_ARGS,
            )
            # 这里绝不能再注入旧 storage_state：这个入口的语义是「扫码登录 / 换账号」，
            # 一旦把旧 Cookie 带进 context，页面一开就是上一个账号的已登录首页，
            # wait_login 立刻判成功、3 秒后浏览器自动关闭——用户既没看到二维码，
            # 也没能把旧账号换掉，只看到「登录成功」四个字。
            # 干净的 context 保证页面一定落在 passport 登录页，扫码后 save_state
            # 覆盖旧文件，账号才会真的切过去。
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.goto(cli.HOME_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)

            # grace_sec=0：这里必然要扫码，不必再空等 20 秒的「可能还在跳转」观察期
            if not cli.wait_login(
                page, self.login_timeout, stop_event=self._stop, grace_sec=0
            ):
                if self._stop.is_set():
                    self.cancelled.emit()
                else:
                    self.error_raised.emit(
                        "login_expired",
                        "等待扫码超时（%d 秒），请重试" % self.login_timeout,
                    )
                return

            # 先比对新旧账号；真正的注销放在落盘成功之后——否则新账号没保存、
            # 旧账号又被登出，用户会两边都掉线。
            new_cookies = context.cookies()
            old_uid = _cookie_value(old_cookies, "_uid")
            new_uid = _cookie_value(new_cookies, "_uid")
            switched = bool(old_uid and new_uid and old_uid != new_uid)

            if not cli.save_state(context):
                # 扫码其实成功了，只是没能落盘；如实说明，别让用户以为白扫一次
                self.error_raised.emit(
                    "state_save_failed",
                    "扫码已成功，但登录态未能写入磁盘，下次启动可能还要再扫",
                )
                return

            if switched:
                self._sink(
                    "INFO",
                    "检测到账号已变化（旧 %s → 新 %s），正在退出旧账号登录" % (old_uid, new_uid),
                )
                if _logout_old_account(playwright, old_cookies):
                    self._sink("INFO", "旧账号已退出登录")
                else:
                    self._sink(
                        "WARN",
                        "旧账号会话未能远端注销（可能本就过期），本地已切换为新账号",
                    )

            self._sink("INFO", "登录成功，登录态已保存")
            if switched:
                self.account_switched.emit(old_uid, new_uid)
            self.login_succeeded.emit("")
        except LoginExpiredError as exc:
            self.error_raised.emit("login_expired", str(exc))
        except Exception as exc:  # noqa: BLE001
            self.error_raised.emit("unknown", str(exc))
        finally:
            for closer in (context, browser, playwright):
                if closer is None:
                    continue
                try:
                    closer.close() if hasattr(closer, "close") else closer.stop()
                except Exception:  # noqa: BLE001
                    # 关闭失败不该盖住真正的错误，浏览器进程由系统回收
                    pass
            if cli is not None:
                cli.set_log_sink(None)


class CourseScanWorker(QThread):
    """打开浏览器、等待扫码、扫描课程列表（选课屏的后台任务）。

    为什么必须单开线程：Playwright 的同步 API 会阻塞所在线程。放主线程的话，
    等待扫码的几分钟里界面完全冻结，连「正在等待扫码」都刷不出来。

    会话建立后的扫码由 ``cli.wait_login`` 负责：它只在真的停在登录页时才提示，
    已登录则静默通过，避免每次选课都误报一次「请扫码」。
    """

    # 扫描到的课程列表（scanner.scan_courses 的原样结果）
    courses_ready = Signal(object)
    log_message = Signal(str, str)
    error_raised = Signal(str, str)
    # 被中断（用户关掉选课窗口），非错误，界面不该弹红字
    cancelled = Signal()

    def __init__(self, parent=None, login_timeout: int = 180):
        """构造后台扫描任务，不启动浏览器。

        Args:
            parent: 父对象，由 Qt 负责生命周期。
            login_timeout: 提示扫码后最长等待秒数。

        Returns:
            None
        """
        super().__init__(parent)
        self.login_timeout = login_timeout
        self._stop = threading.Event()

    def abort(self) -> None:
        """请求中断等待。

        只置位事件，真正退出发生在 ``wait_login`` 的 2 秒轮询边界，最多滞后 2 秒。
        不用 ``terminate()``：强杀线程会留下未关闭的浏览器子进程。

        Returns:
            None
        """
        self._stop.set()

    def _sink(self, level: str, text: str) -> None:
        """把节执行库的日志转发成信号。

        Args:
            level: 日志级别名。
            text: 日志正文。

        Returns:
            None
        """
        self.log_message.emit(str(level), str(text))

    def run(self) -> None:
        """线程入口：开浏览器 → 等登录 → 扫课程 → 关闭浏览器。

        Returns:
            None
        """
        _ensure_paths()
        browser = context = playwright = None
        cli = None
        try:
            from playwright.sync_api import sync_playwright

            import run_quiz_once as cli_module
            import scanner

            cli = cli_module
            cli.set_log_sink(self._sink)

            state = cli.inspect_state()
            self._sink(
                "INFO",
                "登录态：文件%s，关键 Cookie %d/%d"
                % (
                    "存在" if state["exists"] else "不存在",
                    len(state["hit"]),
                    len(cli.LOGIN_COOKIES),
                ),
            )

            playwright = sync_playwright().start()
            browser = playwright.chromium.launch(
                channel="msedge",
                headless=False,
                slow_mo=80,
                args=cli.LAUNCH_ARGS,
            )
            # 关键 Cookie 不全时不要注入残缺状态：那会让页面停在半登录态，
            # 反倒比干净地走一次扫码更难排查。判 ``missing`` 而不是 ``hit`` 非空，
            # 因为只剩一个 Cookie 时 ``hit`` 同样为真。
            usable = state["exists"] and not state.get("missing")
            storage = str(cli.STATE_PATH) if usable else None
            context = browser.new_context(
                viewport={"width": 1440, "height": 900}, storage_state=storage
            )
            page = context.new_page()
            page.goto(cli.HOME_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)

            if not cli.wait_login(page, self.login_timeout, stop_event=self._stop):
                if self._stop.is_set():
                    self.cancelled.emit()
                else:
                    self.error_raised.emit(
                        "login_expired",
                        f"等待扫码超时（{self.login_timeout} 秒），请重试",
                    )
                return

            # 无论复用还是新扫码都重新导出，确保下次不必再扫
            cli.save_state(context)
            courses = scanner.scan_courses(page)
            self._sink("INFO", "扫描到 %d 门课程" % len(courses))
            self.courses_ready.emit(courses)
        except LoginExpiredError as exc:
            self.error_raised.emit("login_expired", str(exc))
        except Exception as exc:  # noqa: BLE001
            self.error_raised.emit("unknown", str(exc))
        finally:
            for closer in (context, browser, playwright):
                if closer is None:
                    continue
                try:
                    closer.close() if hasattr(closer, "close") else closer.stop()
                except Exception:  # noqa: BLE001
                    # 关闭失败不该盖住真正的错误，浏览器进程由系统回收
                    pass
            if cli is not None:
                cli.set_log_sink(None)


class OutlineWorker(QThread):
    """进课程扫章节树并写进度库（选课完成后的收尾任务）。

    选课只拿到课程 id 与名字，进度库里这门课还是空的；不扫一次章节树，主界面
    左侧就是一行空课程。扫描结果通过 ``progress.sync_sections`` 落库，之后
    ``all_courses`` 就能画出完整章节。
    """

    # (课程学习通 id, 节数)
    outline_ready = Signal(str, int)
    log_message = Signal(str, str)
    error_raised = Signal(str, str)

    def __init__(self, course_ext_id: int | str, cfg, parent=None):
        """绑定课程与配置，构造阶段不启动浏览器。

        Args:
            course_ext_id: 学习通课程 id。
            cfg: 运行配置。
            parent: 父对象，由 Qt 负责生命周期。

        Returns:
            None
        """
        super().__init__(parent)
        self.course_ext_id = str(course_ext_id)
        self.cfg = cfg
        # 与 SectionWorker 一样需要可中断：选课后的章节同步要先等登录，登录态失效
        # 时会卡满 5 分钟，期间「停止」和「关窗」都不该被绑住。
        self.stop_event = threading.Event()

    def stop(self) -> None:
        """请求中断同步（浏览器会在 2 秒内响应，见 ``wait_login``）。

        Returns:
            None
        """
        self.stop_event.set()

    def _sink(self, level: str, text: str) -> None:
        """把日志转发成信号。

        Args:
            level: 日志级别名。
            text: 日志正文。

        Returns:
            None
        """
        self.log_message.emit(str(level), str(text))

    def run(self) -> None:
        """线程入口：进课程 → 扫章节树 → 入库 → 关浏览器。

        Returns:
            None
        """
        _ensure_paths()
        runner = None
        try:
            from section_runner import SectionRunner

            runner = SectionRunner(self.course_ext_id, self.cfg, log_sink=self._sink)
            # 必须在 start() 之前注入：start 里就会等登录，之后再设已经来不及
            runner.stop_event = self.stop_event
            runner.start()
            chapters = runner.sync_outline()
            self.outline_ready.emit(self.course_ext_id, len(chapters))
        except LoginExpiredError as exc:
            self.error_raised.emit("login_expired", str(exc))
        except Exception as exc:  # noqa: BLE001
            self.error_raised.emit("unknown", str(exc))
        finally:
            if runner is not None:
                try:
                    runner.close()
                except Exception:  # noqa: BLE001
                    pass
