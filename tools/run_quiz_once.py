"""实测脚本：完整跑一遍「登录 → 课程 → 章节 → 作业 → 三路作答 → 提交」。

用于验证 quiz 的三路投票链路（搜题接口 + LLM 两次独立作答）在真实页面上的
效果，并抓取提交后的成绩页用于核对正确率。与 scheduler 的区别是它只处理一个
作业就退出，且提交前会把每题的三路答案打印出来。

用法：
    .venv/Scripts/python.exe tools/run_quiz_once.py --list-courses
    .venv/Scripts/python.exe tools/run_quiz_once.py --course <课程id> --list
    .venv/Scripts/python.exe tools/run_quiz_once.py --course <课程id> --start 8
    .venv/Scripts/python.exe tools/run_quiz_once.py --course <课程id> --chapter <节id>

``--course`` 没有默认值，由使用者指定（源码里不写死任何课程 id）。课程 id 用
``--list-courses`` 查：登录后列出账号下所有课程的「序号 / id / 课程名」后退出，
不进入任何课程，也不调用模型。

``--list`` 先列出章节序号与标题，再用 ``--start`` 指定从第几节开始扫，避免每次
从头逐节点击（每节要等 4 秒，几十节非常慢）。``--chapter`` 直接指定某一节。
脚本还会把成功提交过的节记进进度库，下次自动跳过。
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import config as config_module  # noqa: E402
import discussion  # noqa: E402
import document  # noqa: E402
import logger as app_logger  # noqa: E402
import media  # noqa: E402
import model_pool  # noqa: E402
import progress as progress_store  # noqa: E402
import quiz  # noqa: E402
import scanner  # noqa: E402
import video  # noqa: E402
from exceptions import QuotaExhaustedError  # noqa: E402
from models import TaskType  # noqa: E402
from verifier import Verifier  # noqa: E402

HOME_URL = "https://i.chaoxing.com"
# 视频播放依赖页面可见：窗口被遮挡或最小化时 Chrome 会把定时器降频，播放速度掉到
# 约 0.3x（调研报告 D4 实测）。这几个开关关掉后台节流，是「视频能按 2x 跑完」的
# 前提，不是可选优化。
LAUNCH_ARGS = [
    "--start-maximized",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
]
# 未登录时 URL 会落在 passport 域，用它判断登录态
PASSPORT_HINT = "passport"
BROWSER_DIR = ROOT / "data" / "browser"
# 学习通的 JSESSIONID/retainlogin/_uid 都是会话 Cookie（浏览器关闭即失效），
# persistent context 的磁盘 profile 存不住它们，必须显式导出 storage_state。
STATE_PATH = ROOT / "data" / "browser" / "state.json"
LOGIN_COOKIES = ("_uid", "p_auth_token", "JSESSIONID")
# 旧进度文件：早期版本按「课程 id → 已完成节 id 列表」存在这里。现在进度统一存
# data/progress.db，本文件只在首次运行时被导入一次，随后改名为 *.imported 留档。
PROGRESS_PATH = ROOT / "data" / "progress.json"

# 进度库连接：**按线程各持一条**。以前是进程级单例，GUI 主线程建好连接后，
# SectionWorker 线程拿它去查章节树，sqlite3 直接拒绝：
# ``SQLite objects created in a thread can only be used in that same thread``。
# 那条错误被 ``SectionWorker._plan`` 吞成「分拣失败，按原列表执行」，真正的
# 失败原因（章节入口未命中）反而被盖在后面。
_PROGRESS_LOCAL = threading.local()
# 首次建表 / 迁移只做一次，多线程同时首次取连接时用它串行化
_PROGRESS_INIT_LOCK = threading.Lock()

# 日志重定向回调（GUI 注入）；为 None 时输出到 stdout
_LOG_SINK = None


def log(msg: str, *args: Any) -> None:
    """打印带时间戳的进度信息，便于观察长流程卡在哪一步。

    支持重定向：GUI 通过 ``set_log_sink`` 注入回调后，日志改走回调进界面日志区，
    不再打到 stdout。这样同一套节执行代码能同时服务命令行与图形界面。

    Args:
        msg: 格式化字符串。
        *args: 格式化参数。

    Returns:
        None
    """
    text = msg % args if args else msg
    if _LOG_SINK is not None:
        try:
            _LOG_SINK("INFO", text)
            return
        except Exception:  # noqa: BLE001
            # 界面已销毁等情况下退回 stdout，绝不能因为日志回调把主流程打断
            pass
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def set_log_sink(sink: Optional[Any]) -> None:
    """把日志输出重定向到外部回调（GUI 的日志面板）。

    Args:
        sink: 形如 ``fn(level, text)`` 的可调用对象；传 None 恢复为 stdout。

    Returns:
        None
    """
    global _LOG_SINK
    _LOG_SINK = sink


def inspect_state() -> dict[str, Any]:
    """自检登录态文件：确认关键 Cookie 是否落盘、文件是否新鲜。

    学习通的登录 Cookie 都是会话级的，persistent context 的 profile 目录
    存不住（实测 JSESSIONID/retainlogin 的 expires=0、persistent=0）。唯一
    可靠的持久化方式是 ``context.storage_state()`` 导出的 JSON。这里在每次
    运行前把文件读出来核对，避免再出现「以为登录态还在，结果一开就扫码」。

    Returns:
        dict[str, Any]: 含 exists/age_sec/hit/missing 的自检结果。
    """
    if not STATE_PATH.exists():
        return {"exists": False, "age_sec": -1, "hit": [], "missing": list(LOGIN_COOKIES)}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        names = {c.get("name") for c in data.get("cookies", [])}
    except Exception as exc:  # noqa: BLE001
        log("读取登录态文件失败：%s", exc)
        return {"exists": True, "age_sec": -1, "hit": [], "missing": list(LOGIN_COOKIES)}
    hit = [n for n in LOGIN_COOKIES if n in names]
    return {
        "exists": True,
        "age_sec": int(time.time() - STATE_PATH.stat().st_mtime),
        "hit": hit,
        "missing": [n for n in LOGIN_COOKIES if n not in names],
    }


def progress_conn():
    """惰性打开进度库，并在首次打开时把旧 JSON 进度导入。

    进度以前写在 ``data/progress.json``，GUI 用的却是 ``data/progress.db``，两边互不
    相通。统一到 SQLite 后由本函数负责一次性迁移；迁移统计会打进日志，便于确认
    「之前跑过的节没有丢」。

    **每个线程各持一条连接**：sqlite3 默认禁止跨线程使用连接对象，而 GUI 主线程
    与 SectionWorker 线程都会读进度库。共用一条时会抛
    ``SQLite objects created in a thread can only be used in that same thread``，
    且这条错误会被分拣逻辑吞成「按原列表执行」，把真正的故障藏在后面。

    Returns:
        sqlite3.Connection: schema 已就绪、且旧数据已导入的连接（当前线程专属）。
    """
    conn = getattr(_PROGRESS_LOCAL, "conn", None)
    if conn is not None:
        return conn
    with _PROGRESS_INIT_LOCK:
        conn = getattr(_PROGRESS_LOCAL, "conn", None)
        if conn is None:
            conn = progress_store.connect(ROOT)
            stats = progress_store.ensure_migrated(conn, PROGRESS_PATH)
            if stats["sections"] or stats["courses"]:
                log(
                    "已把旧进度导入数据库：%d 门课 / %d 节；原文件保留为 %s.imported",
                    stats["courses"],
                    stats["sections"],
                    PROGRESS_PATH.name,
                )
            _PROGRESS_LOCAL.conn = conn
    return conn


def load_progress(course_id: int) -> set[str]:
    """读取某门课已成功提交过的节 id 集合。

    进度只记录「确认提交成功」的节：干跑、提交失败、冲突跳过都不计入，这样下次
    还会重试。数据来源统一为 SQLite（见 ``progress`` 模块）。

    Args:
        course_id: 学习通课程 id。

    Returns:
        set[str]: 已完成节的 id 字符串集合。
    """
    return progress_store.load_done_sections(progress_conn(), course_id)


def save_progress(course_id: int, chapter_id: int, title: str = "", total_tasks: int = 0) -> None:
    """把一节标记为已完成并落库。

    幂等：同一节重复标记不会产生重复行，也不会把已完成改回未完成。进度按课程分开
    存放，多门课交替运行时互不覆盖。

    Args:
        course_id: 学习通课程 id。
        chapter_id: 刚成功提交的节 id。
        title: 节标题；为空则沿用库里已有标题。
        total_tasks: 本节任务点总数，仅在新记录时写入。

    Returns:
        None
    """
    conn = progress_conn()
    progress_store.record_section_done(
        conn, course_id, chapter_id, title=title, total_tasks=total_tasks
    )
    done = progress_store.load_done_sections(conn, course_id)
    log("进度已记录：课程 %s 的节 %s（累计 %d 节）", course_id, chapter_id, len(done))


def remember_course(course: dict[str, Any]) -> None:
    """把课程名与链接写入进度库，供 GUI 显示真实课程名。

    迁移时只能用「课程 <id>」这种占位名；扫到课程列表后立即补上真实名字，GUI 的
    课程列表才不会显示一串数字。

    Args:
        course: ``scanner.scan_courses`` 返回的课程字典，含 course_id 与 name。

    Returns:
        None
    """
    course_ext = str(course.get("course_id") or "").strip()
    if not course_ext:
        return
    progress_store.record_course(
        progress_conn(),
        course_ext,
        name=str(course.get("name") or ""),
        url=str(course.get("url") or ""),
    )


def list_sections(
    holder, done: set[str], course_id: int | None = None
) -> list[dict[str, Any]]:
    """列出所有二级节的序号、id、标题和完成状态。

    章节树读取是一次性的 DOM 查询，很快；慢的是逐节点击扫任务点。因此先让用户
    看清序号再决定从哪节开始，避免盲目从头扫。

    Args:
        holder: 停在章节学习页的 Page。
        done: 进度库里已完成的节 id 集合。
        course_id: 学习通课程 id；给出时把本节列表与标题同步进库，供 GUI 显示。

    Returns:
        list[dict[str, Any]]: 二级节列表，每项含 chapter_id/title/done。
    """
    sections = [c for c in scanner.scan_chapters(holder) if c["level"] == 2]
    log("章节树共 %d 节：", len(sections))
    if course_id:
        stats = progress_store.sync_sections(progress_conn(), course_id, sections)
        log(
            "章节结构已同步到进度库：新增 %d / 更新 %d",
            stats["added"],
            stats["updated"],
        )
    for i, s in enumerate(sections, 1):
        sid = str(s["chapter_id"])
        tag = "已做" if sid in done else ("页内完成" if s.get("done") else "未完成")
        log("  %2d. id=%-12s [%s] %s", i, sid, tag, s.get("title", "")[:40])
    return sections


def save_state(context) -> bool:
    """把当前上下文的 Cookie 导出到磁盘并立即回读校验。

    只调用 ``storage_state(path=...)`` 不保险：写入失败或路径错误时不会抛异常。
    因此写完立刻重新解析文件，确认关键 Cookie 真的落盘，才算持久化成功。

    Args:
        context: Playwright 的 BrowserContext。

    Returns:
        bool: 关键 Cookie 至少命中一个时返回 True。
    """
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    context.storage_state(path=str(STATE_PATH))
    check = inspect_state()
    log(
        "登录态自检：存在=%s 关键Cookie=%s 缺失=%s 文件年龄=%ss",
        check["exists"], check["hit"], check["missing"], check["age_sec"],
    )
    return bool(check["hit"])


def wait_login(
    page, timeout_sec: int = 300, stop_event: Any = None, grace_sec: int = 20
) -> bool:
    """等待登录态就绪；确实需要扫码时才提示用户。

    页面刚打开时还停在登录域名的跳转中间态，此时读 URL 一定是 ``passport``。
    之前直接据此判定「未登录」并提示扫码，实际上登录态早就存在、只是页面还没
    跳完，导致每次运行都误报一次「请扫码」。因此先静默给页面一段跳转时间，只有
    真的停在登录页才提示。

    轮询粒度固定 2 秒：``stop_event`` 只能在这个粒度内响应。GUI 关掉选课窗口时
    靠它及时收工，否则线程要空等满 ``timeout_sec`` 才能退出。

    Args:
        page: 当前 Page。
        timeout_sec: 提示扫码后最长等待秒数。
        stop_event: 可选的中断信号（需具备 ``is_set()``）；置位后立即返回 False。
        grace_sec: 首次判定前的静默观察秒数。带登录态进页面时用默认值，等它跳完
            免得误报；确定没带登录态（换账号重扫）时传 0，立刻给出扫码提示。

    Returns:
        bool: 检测到登录态时返回 True；超时或被中断时返回 False。

    Raises:
        RuntimeError: 等待期间浏览器窗口被用户关闭，Playwright 无法继续读页面。
    """
    stopped = getattr(stop_event, "is_set", None)
    grace_rounds = max(0, int(grace_sec) // 2)

    def _aborted() -> bool:
        """判断外部是否已请求中断。

        Returns:
            bool: 已请求中断时为 True。
        """
        return bool(callable(stopped) and stopped())

    try:
        for _ in range(grace_rounds):
            if _aborted():
                log("已请求中断，停止等待登录")
                return False
            if PASSPORT_HINT not in (page.url or ""):
                return True
            page.wait_for_timeout(2000)

        if _aborted():
            return False
        log("确实未登录，请在弹出的浏览器窗口扫码（最长等待 %d 秒）", timeout_sec)
        waited = 0
        while waited < timeout_sec:
            if _aborted():
                log("已请求中断，停止等待登录")
                return False
            if PASSPORT_HINT not in (page.url or ""):
                log("扫码完成，登录态已就绪")
                return True
            page.wait_for_timeout(2000)
            waited += 2
    except Exception as exc:  # noqa: BLE001
        # 用户直接关掉浏览器窗口时，读 page.url 会抛「Target closed」之类。
        # 这种中断是用户主动行为，转成可读错误而不是把栈打到界面上。
        raise RuntimeError(f"浏览器窗口已关闭或连接中断：{exc}") from exc
    return False


def ensure_course_selected(course_id: Optional[int], list_only: bool) -> int:
    """校验是否指定了要跑的课程。

    源码里不再写死默认课程 id：不给 ``--course`` 就直接报错，避免「没指定就默默
    跑某一门课」这种会真实提交作业的行为。查课程 id 用 ``--list-courses``。

    Args:
        course_id: 命令行给的 ``--course`` 值，未给时为 None。
        list_only: 是否只要列课程（该模式不需要 course_id）。

    Returns:
        int: 可用的课程 id；``list_only`` 为真且未给 id 时返回 0。

    Raises:
        ValueError: 既没给 ``--course`` 也没要求列课程。
    """
    if course_id is None and not list_only:
        raise ValueError(
            "必须用 --course <课程id> 指定课程；不确定 id 时先跑 --list-courses"
        )
    return int(course_id or 0)


def format_course_list(courses: list[dict[str, Any]]) -> list[str]:
    """把 ``scanner.scan_courses`` 的结果排成「序号 / id / 课程名」可打印行。

    只做格式化、不访问页面，便于单独测试；课程名取不到时留占位符，不整行丢弃。

    Args:
        courses: scan_courses 返回的课程字典列表。

    Returns:
        list[str]: 每门课一行；输入为空时返回空列表。
    """
    lines: list[str] = []
    for idx, course in enumerate(courses, start=1):
        lines.append(
            "%2d. id=%s  %s"
            % (
                idx,
                course.get("course_id") or "?",
                course.get("name") or "（未取到课程名）",
            )
        )
    return lines


def open_target_course(page, course_id: int) -> dict[str, Any]:
    """在课程列表里按 id 找到目标课程并打开。

    Args:
        page: 停在个人空间的 Page。
        course_id: 目标课程 id。

    Returns:
        dict[str, Any]: 命中的课程字典。

    Raises:
        RuntimeError: 课程列表里没有该 id。
    """
    courses = scanner.scan_courses(page)
    for course in courses:
        if course["course_id"] == course_id:
            log("命中课程《%s》(id=%s)", course["name"], course_id)
            return course
    raise RuntimeError(f"课程列表里没有 id={course_id}（共 {len(courses)} 门）")


# 章节树上「已完成」图标不可信的节标题。讨论答疑的图标在「点进话题页看过」时
# 就会变绿，实测出现过树上显示已做、实际一条回复都没发的情况（第 45 节那轮），
# 所以这类节即使图标已绿也必须点开看一眼任务点，其余节直接信图标。
ICON_UNRELIABLE_TITLES = frozenset({"讨论答疑", "讨论"})

# 选节阶段对某节的处理方式
MODE_SKIP_DONE = "skip_done"  # 进度库已记录提交成功
MODE_SKIP_ICON = "skip_icon"  # 章节树标记已完成，图标可信
MODE_PROBE = "probe"  # 章节树标记已完成，但图标不可信 → 轻量判定
MODE_SCAN = "scan"  # 章节树未完成 → 全量扫描


def section_scan_mode(section: dict[str, Any], done: set[str]) -> str:
    """判断某节在选节阶段该怎么处理（纯函数，便于单测）。

    三级判定，顺序不能换：进度库是自己写下的「确实提交过」的记录，优先级最高；
    其次是章节树的完成图标，但讨论答疑节的图标不可信，只能降级为轻量判定。

    Args:
        section: 章节树里的一项，含 chapter_id / title / done。
        done: 进度库里已提交成功的节 id 集合。

    Returns:
        str: ``skip_done`` / ``skip_icon`` / ``probe`` / ``scan`` 之一。
    """
    if str(section.get("chapter_id")) in done:
        return MODE_SKIP_DONE
    if not section.get("done"):
        return MODE_SCAN
    title = str(section.get("title") or "").strip()
    return MODE_PROBE if title in ICON_UNRELIABLE_TITLES else MODE_SKIP_ICON


def pending_section_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """筛出「作业 / 讨论答疑」里尚未完成的任务点。

    讨论答疑不是作业，但同样是未完成的任务点，自动遍历时必须算进来，否则从
    第 46 节起会一直跳到下一个纯作业节。

    Args:
        tasks: ``scanner.scan_tasks`` 的返回值。

    Returns:
        list[dict[str, Any]]: 未完成的作业 / 讨论任务点。
    """
    return [
        t
        for t in tasks
        if t["type"] in (TaskType.QUIZ, TaskType.DISCUSS) and not t["done"]
    ]


def pick_section(
    holder,
    chapter_id: int | None,
    start: int = 1,
    done: set[str] | None = None,
    sections: list[dict[str, Any]] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """挑出一个要做作业的节，并返回它的任务点。

    指定 ``chapter_id`` 时直接用；否则从 ``start``（1 基序号）开始按章节树顺序
    扫描，返回第一个含「未完成作业 / 讨论任务点」的节。

    跳过规则分三级（见 ``section_scan_mode``）：进度库记录过的节直接跳过；
    章节树标记已完成且图标可信的节也跳过，不再点开；只有讨论答疑节在图标已绿时
    仍做一次轻量判定（首张卡），因为它的完成图标在「看过话题页」时就会变绿。

    Args:
        holder: 停在章节学习页的 Page。
        chapter_id: 用户指定的节 id；None 表示自动挑选。
        start: 起始序号（1 基），默认从第一节开始。
        done: 进度库里已完成的节 id 集合。
        sections: 已扫描好的章节列表；None 时内部重新扫描。

    Returns:
        tuple[int, list[dict[str, Any]]]: (节 id, 该节任务点列表)。

    Raises:
        RuntimeError: 没有找到符合条件的节。
    """
    if sections is None:
        sections = [c for c in scanner.scan_chapters(holder) if c["level"] == 2]
    done = done or set()
    log(
        "章节树共 %d 节（未完成 %d 节，进度已完成 %d 节，从第 %d 节开始）",
        len(sections),
        sum(1 for c in sections if not c["done"]),
        len(done),
        start,
    )

    if chapter_id:
        tasks = scanner.scan_tasks(holder, chapter_id)
        return chapter_id, tasks

    scanned = 0
    for section in sections[start - 1:]:
        sid = str(section["chapter_id"])
        mode = section_scan_mode(section, done)
        if mode == MODE_SKIP_DONE:
            log("跳过第 %s 节（进度库记录已完成）", sid)
            continue
        if mode == MODE_SKIP_ICON:
            log("跳过第 %s 节《%s》（章节树标记已完成）", sid, section["title"])
            continue
        scanned += 1
        if mode == MODE_PROBE:
            # 讨论节图标不可信：先只读第一张卡（讨论节恒为单卡）看有没有未回帖的
            # 话题，没有就跳过；命中则全量复核一次再决定，避免把翻卡片的等待花在
            # 早已做完的节上。
            tasks = scanner.scan_tasks(holder, section["chapter_id"], max_cards=1)
            if not pending_section_tasks(tasks):
                log("跳过第 %s 节《%s》（讨论节轻量判定无待办）", sid, section["title"])
                continue
            tasks = scanner.scan_tasks(holder, section["chapter_id"])
        else:
            tasks = scanner.scan_tasks(holder, section["chapter_id"])
        pending = pending_section_tasks(tasks)
        if pending:
            quizzes = sum(1 for t in pending if t["type"] == TaskType.QUIZ)
            log(
                "选中《%s》→ 未完成任务 %d 个（作业 %d / 讨论 %d）",
                section["title"],
                len(pending),
                quizzes,
                len(pending) - quizzes,
            )
            return section["chapter_id"], tasks
    raise RuntimeError(f"从第 {start} 节起扫了 {scanned} 节，都没有未完成的作业或讨论任务点")


def open_quiz_tab(context, holder, jobid: str, card: int = 0):
    """点击作业任务点并返回作业页所在的 Page 与帧。

    有两个坑必须处理：任务点列表在子 frame 里（顶层 page 上取不到），且章节内容
    按卡片分页，作业可能不在当前这张卡片上。因此先切到任务点所在的卡片，再从
    子帧里按 iframe 的 jobid 精确定位。

    作业可能原地加载也可能以新标签打开，两种都要兼容：点之前记住已有页面，
    点完比较新增页面即可判断走了哪条路。

    Args:
        context: Playwright 的 BrowserContext。
        holder: 停在章节学习页的 Page。
        jobid: 作业任务点的 jobid。
        card: 该任务点所在的卡片序号，由 ``scanner.scan_tasks`` 给出。

    Returns:
        tuple[Any, Any]: (作业所在 Page, 作业页帧)。

    Raises:
        RuntimeError: 找不到任务点，或点击后作业页始终没加载。
    """
    cards = holder.locator(".prev_list li").count()
    if cards > 1 and 0 <= card < cards:
        holder.locator(".prev_list li").nth(card).click()
        holder.wait_for_timeout(3000)

    task_frame = scanner._frame_with(holder, "div.ans-attach-ct", timeout_ms=8000)
    if task_frame is None:
        raise RuntimeError("任务点所在帧未就绪（div.ans-attach-ct 未命中）")

    before = set(context.pages)
    box = task_frame.locator(f'div.ans-attach-ct:has(iframe[jobid="{jobid}"])').first
    if box.count() == 0:
        # jobid 有时只写在 iframe 的 data 属性 JSON 里，退化为模糊匹配
        box = task_frame.locator("div.ans-attach-ct").first
    box.scroll_into_view_if_needed(timeout=3000)
    box.click(timeout=8000)
    log("已点击作业任务点 %s（卡片 %d）", jobid, card)

    for _ in range(40):
        holder.wait_for_timeout(500)
        for page in context.pages:
            if page.is_closed():
                continue
            frame = quiz.find_quiz_frame(page, timeout_ms=0)
            if frame is not None:
                log("作业页已加载：%s", page.url[:90])
                return page, frame
    raise RuntimeError("点击作业任务点后作业页未加载")


def knowledge_path(cfg, course_id: int) -> Path:
    """按课程 id 拼出自动知识库文件路径。

    与 ``quiz.solve_page`` 使用同一套规则（``answer.course_docs_dir`` + 
    ``course_<id>.yaml``），保证采集写出与答题读取指向同一个文件。

    Args:
        cfg: 运行配置。
        course_id: 课程 id。

    Returns:
        Path: 知识库 YAML 的绝对路径。
    """
    docs_dir = str(getattr(cfg.answer, "course_docs_dir", "") or "data/knowledge")
    base = Path(docs_dir)
    if not base.is_absolute():
        base = ROOT / base
    return base / f"course_{course_id}.yaml"


def collect_chapter_docs(
    holder,
    chapter_id: int,
    tasks: list[dict[str, Any]],
    course_id: int,
    cfg,
    max_pages: int = 0,
    budget_cny: float = 5.0,
) -> int:
    """采集本节 PDF/文档讲义并并入该课程自动知识库。

    这是答题前的固定步骤，不再逐次向用户确认：成本用预算闸门控制，单节预估超过
    ``budget_cny`` 才跳过。模型按免费额度池顺序使用，额度耗尽会中断并把进度写进
    断点，用户换模型后重跑可从断点续采。

    Args:
        holder: 停在章节学习页的 Page。
        chapter_id: 节 id。
        tasks: ``scanner.scan_tasks`` 返回的任务点列表。
        course_id: 课程 id。
        cfg: 运行配置。
        max_pages: 每份文档最多识别几页；0 表示不限。
        budget_cny: 单节预估费用上限（元）；<=0 表示不限制。

    Returns:
        int: 新增的知识条目数；无文档、均已采集或超预算时返回 0。

    Raises:
        QuotaExhaustedError: 所有模型免费额度耗尽，采集无法继续。
    """
    import course_docs

    docs = [t for t in tasks if course_docs.is_doc_task(t)]
    if not docs:
        log("本节没有 PDF/文档讲义，跳过采集")
        return 0

    target = knowledge_path(cfg, course_id)
    store = course_docs.load_store(target)
    done_ids = {d.objectid for d in store.docs}
    pending = [
        t for t in docs if (course_docs.doc_meta(t)["objectid"] or "") not in done_ids
    ]
    if not pending:
        log("本节讲义已采集过（%s），直接复用", target.name)
        return 0

    pages = sum(course_docs.doc_meta(t)["pagenum"] for t in pending)
    cost = pages * course_docs.COST_PER_PAGE
    if budget_cny > 0 and cost > budget_cny:
        log(
            "本节讲义 %d 页、预估 %.2f 元，超过单节预算 %.2f 元，跳过采集",
            pages,
            cost,
            budget_cny,
        )
        return 0
    log("本节有 %d 份讲义待采集、约 %d 页，预估 %.2f 元（走免费额度模型池）", len(pending), pages, cost)

    store.course = store.course or str(getattr(cfg.answer, "course_context", "") or "")
    store.course_id = course_id
    added_total = 0
    for index, task in enumerate(pending, 1):
        meta = course_docs.doc_meta(task)
        log("[%d/%d] 采集《%s》", index, len(pending), meta["title"] or meta["objectid"])
        doc = course_docs.read_document(
            holder,
            task,
            chapter_id=chapter_id,
            max_pages=max_pages,
            course_id=course_id,
        )
        if doc is None:
            log("  采集失败，跳过")
            continue
        notes = course_docs.build_notes(doc, cfg.answer)
        added = course_docs.merge_doc(store, doc, notes)
        course_docs.save_store(target, store)
        # 落库成功才清断点：中途崩溃时下次仍能续采，不白花 OCR 的钱
        course_docs.clear_checkpoint(doc.objectid)
        added_total += added
        log("  新增 %d 条知识（累计 %d 条）", added, len(store.notes))
    return added_total


def report_outcomes(outcomes: list[Any]) -> None:
    """把逐题结论打印成表格，供提交前人工扫一眼。

    Args:
        outcomes: ``quiz.solve_page`` 返回的结论列表。

    Returns:
        None
    """
    log("=" * 78)
    log("%-4s %-6s %-14s %-14s %-14s %s", "序号", "题型", "搜题", "LLM", "复核", "结论")
    for out in outcomes:
        q = out.question
        if out.values:
            # 填空题的 values 是每空的文本，直接相连会粘成一串，用 | 分隔
            verdict = " | ".join(out.values) if q.is_blank else "".join(out.values)
        else:
            verdict = out.reason
        log(
            "%-4d %-6s %-14s %-14s %-14s %s",
            q.index,
            q.kind,
            (out.search_answer or "-")[:12],
            (out.llm_answer or "-")[:12],
            (out.llm_check_answer or "-")[:12],
            verdict,
        )
    answered = sum(1 for o in outcomes if o.values)
    log("=" * 78)
    log("作答 %d / %d 题", answered, len(outcomes))


def dump_result(page, frame) -> None:
    """抓取提交后的页面文本与 HTML，用于解析正确率。

    Args:
        page: 作业所在 Page。
        frame: 作业页帧。

    Returns:
        None
    """
    page.wait_for_timeout(4000)
    text = ""
    try:
        text = frame.locator("body").inner_text(timeout=5000)
    except Exception:
        try:
            text = page.locator("body").inner_text(timeout=5000)
        except Exception:
            text = ""
    stamp = time.strftime("%H%M%S")
    out_dir = ROOT / "logs"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"quiz_result_{stamp}.txt").write_text(text, encoding="utf-8")
    try:
        # 作业在 iframe 里，顶层 page.content() 拿不到题目与按钮，必须取帧内容
        html = frame.content() if frame is not None else page.content()
        (out_dir / f"quiz_result_{stamp}.html").write_text(html, encoding="utf-8")
        page.screenshot(path=str(out_dir / f"quiz_result_{stamp}.png"), full_page=True)
    except Exception as exc:  # noqa: BLE001
        log("保存结果页失败：%s", exc)
    log("结果页已保存到 logs/quiz_result_%s.*", stamp)

    for pattern in (r"得分[：:\s]*([0-9.]+)", r"([0-9.]+)\s*分", r"正确率[：:\s]*([0-9.]+%)"):
        hits = re.findall(pattern, text)
        if hits:
            log("成绩线索 %s → %s", pattern, hits[:5])
    preview = " ".join(text.split())[:300]
    log("结果页文本预览：%s", preview)


def probe_section(holder, chapter_id: int) -> None:
    """逐卡片打印任务点的原始 DOM 信息，用于排查 jobid 与完成状态异常。

    作业任务点的 jobid 在不同次加载中可能不同，``ans-job-finished`` 也可能因为
    上一轮操作而改变，光看 scanner 汇总后的结果无法定位问题，因此这里把每个
    卡片的 class、iframe 属性、data JSON 以及承载帧的 URL 原样打出来。帧 URL
    用来判断内容是否真的切到了目标章节。

    Args:
        holder: 停在章节学习页的 Page。
        chapter_id: 目标节 id。

    Returns:
        None
    """
    for selector in (f"#cur{chapter_id}", f'[id="{chapter_id}"]'):
        locator = holder.locator(selector)
        if locator.count() > 0:
            locator.first.click()
            break
    holder.wait_for_timeout(5000)
    log("点击节 %s 后顶层 URL：%s", chapter_id, holder.url[-120:])

    cards = holder.locator(".prev_list li").count() or 1
    log("探测节 %s：%d 张卡片", chapter_id, cards)
    for card in range(cards):
        if cards > 1:
            holder.locator(".prev_list li").nth(card).click()
            holder.wait_for_timeout(3000)
        frame = scanner._frame_with(holder, "div.ans-attach-ct", timeout_ms=8000)
        if frame is None:
            log("卡片 %d：找不到任务点帧", card)
            continue
        log("卡片 %d：任务点帧 URL=%s", card, (frame.url or "")[-130:])
        items = frame.eval_on_selector_all(
            "div.ans-attach-ct",
            """els => els.map(box => {
                const f = box.querySelector('iframe');
                return {
                    cls: box.className,
                    jobid: f ? f.getAttribute('jobid') : null,
                    src: f ? (f.getAttribute('src') || '') : '',
                    data: f ? (f.getAttribute('data') || '') : '',
                    text: (box.innerText || '').replace(/\\s+/g, ' ').slice(0, 40)
                };
            })""",
        )
        log("卡片 %d：%d 个任务点", card, len(items))
        for item in items:
            log(
                "  cls=%s | jobid=%s | src=%s | data=%s | text=%s",
                item["cls"], item["jobid"], item["src"][:70], item["data"][:90], item["text"],
            )


def inspect_quiz(quiz_page, frame) -> None:
    """只读检查作业页当前状态：是否已提交、是否有成绩、页面写了什么。

    提交失败后最怕的是「其实提交成功了但没检测到」，此时再跑一次作答会撞上
    「只允许提交一次」的限制。先只读看一眼页面，比盲目重试安全。

    Args:
        quiz_page: 作业所在 Page。
        frame: 作业页帧。

    Returns:
        None
    """
    log("作业页 URL：%s", quiz_page.url)
    log("提交按钮数量：%d", frame.locator(quiz.SUBMIT_SELECTOR).count())
    try:
        log(
            "提交按钮 outerHTML：%s",
            frame.eval_on_selector(
                quiz.SUBMIT_SELECTOR,
                "el => el.outerHTML.slice(0, 300)",
            ),
        )
    except Exception as exc:  # noqa: BLE001
        log("读取提交按钮失败：%s", exc)
    try:
        log(
            "按钮附近结构：%s",
            frame.evaluate(
                """() => {
                    const a = document.querySelector('a.btnSubmit');
                    if (!a) return 'no-btn';
                    const box = a.closest('div') || a.parentElement;
                    return (box ? box.outerHTML : '').replace(/\\s+/g, ' ').slice(0, 500);
                }"""
            ),
        )
    except Exception as exc:  # noqa: BLE001
        log("读取按钮容器失败：%s", exc)
    try:
        log(
            "关键函数存在性：%s",
            frame.evaluate(
                """() => {
                    const names = ['btnBlueSubmit', 'submitCheckTimes', 'noSubmit', 'hideWindow'];
                    return names.map(n => n + '=' + typeof window[n]).join(', ');
                }"""
            ),
        )
    except Exception as exc:  # noqa: BLE001
        log("检查函数存在性失败：%s", exc)
    # 源码可能上百行，stdout 经管道 grep 时只剩第一行，且中途中断就没了。
    # 直接写文件 + logger 双落盘，确保任何情况下都能完整拿到。
    try:
        sources = frame.evaluate(
            """() => {
                const names = [
                    'btnBlueSubmit', 'validateTimeNew', 'toadd', 'form1submit',
                    'submitCheckTimes', 'showWorkVerify', 'noSubmit', 'hideWindow'
                ];
                const out = {};
                for (const n of names) {
                    out[n] = typeof window[n] === 'function'
                        ? window[n].toString()
                        : '(not a function: ' + typeof window[n] + ')';
                }
                const val = id => {
                    const el = document.querySelector(id);
                    return el ? (el.value || '') : '(no element)';
                };
                out['__runtime'] = [
                    'reqLimit=' + (typeof reqLimit !== 'undefined' ? reqLimit : 'undefined'),
                    'addTimes=' + val('#addTimes'),
                    'limitWorkSubmitTimes=' + val('#limitWorkSubmitTimes'),
                    'tempsave=' + val('#tempsave')
                ].join(' | ');
                return out;
            }"""
        )
        blob = "\n\n".join(f"===== {name} =====\n{src}" for name, src in sources.items())
        dump_path = ROOT / "logs" / "submit_functions.js.txt"
        dump_path.write_text(blob, encoding="utf-8")
        log("提交函数源码已落盘：logs/submit_functions.js.txt（%d 字符）", len(blob))
        logging.getLogger("run_quiz_once").info("提交函数源码：\n%s", blob)
    except Exception as exc:  # noqa: BLE001
        log("读取提交函数源码失败：%s", exc)
    try:
        body = frame.locator("body").inner_text(timeout=5000)
    except Exception:
        body = ""
    preview = " ".join(body.split())[:400]
    log("is_submitted=%s", quiz.is_submitted(frame))
    log("页面文本：%s", preview)

    stamp = time.strftime("%H%M%S")
    out_dir = ROOT / "logs"
    out_dir.mkdir(parents=True, exist_ok=True)
    quiz_page.screenshot(path=str(out_dir / f"quiz_state_{stamp}.png"), full_page=True)
    log("截图已保存：logs/quiz_state_%s.png", stamp)


def trace_submit(quiz_page, frame) -> None:
    """诊断提交链路卡点：只点提交按钮，绝不点确定。

    提交是两步：点按钮触发 ``btnBlueSubmit`` → ``validateTimeNew`` → ``toadd``
    → ``workPop`` 弹确认框，点确定才真正提交。之前一直误以为卡在 ``#workpop``
    显示上，但没证据。这里在点击后把顶层与 iframe 两侧的弹窗 DOM、校验接口
    返回、页面报错全部抓出来，定位到底停在哪一环；最后不点确定，保证不提交。

    Args:
        quiz_page: 作业所在 Page。
        frame: 作业页帧。

    Returns:
        None
    """
    responses: list[tuple[int, str, str]] = []
    dialogs: list[str] = []
    errors: list[str] = []

    def _on_response(resp) -> None:
        """记录校验与提交相关请求的返回体。

        Args:
            resp: Playwright Response 对象。

        Returns:
            None
        """
        url = resp.url or ""
        if any(k in url for k in ("validate", "submit", "form1", "work/")):
            try:
                body = resp.text()[:200]
            except Exception:  # noqa: BLE001
                body = "(读取失败)"
            responses.append((resp.status, url[-80:], body))

    def _on_dialog(dialog) -> None:
        """记录并取消 alert/confirm，避免它阻塞流程。

        Args:
            dialog: Playwright Dialog 对象。

        Returns:
            None
        """
        dialogs.append(f"{dialog.type}:{dialog.message[:200]}")
        try:
            dialog.dismiss()
        except Exception:  # noqa: BLE001
            pass

    def _on_error(err) -> None:
        """记录页面 JS 异常。

        Args:
            err: 异常对象。

        Returns:
            None
        """
        errors.append(str(err)[:200])

    quiz_page.on("response", _on_response)
    quiz_page.on("dialog", _on_dialog)
    quiz_page.on("pageerror", _on_error)

    probe_js = """() => {
        const desc = id => {
            const el = document.querySelector('#' + id);
            if (!el) return 'ABSENT';
            const s = getComputedStyle(el);
            return 'display=' + s.display + ',vis=' + s.visibility
                 + ',text=' + (el.textContent || '').replace(/\\s+/g,' ').slice(0,60)
                 + ',html=' + el.outerHTML.slice(0,180);
        };
        return {
            workpop: desc('workpop'),
            confirmSubWin: desc('confirmSubWin'),
            verifyCodeWin: desc('verifyCodeWin'),
            popok: desc('popok'),
            enc: (document.querySelector('#enc') || {}).value || '',
            answerwqbid: ((document.querySelector('#answerwqbid') || {}).value || '').slice(0,60),
            reqLimit: (typeof reqLimit !== 'undefined' ? reqLimit : 'undefined'),
            submitLock: (typeof submitLock !== 'undefined' ? submitLock : 'undefined'),
            topWorkPop: (typeof window.top.workPop),
            selfWorkPop: (typeof window.workPop)
        };
    }"""

    try:
        frame.locator(quiz.SUBMIT_SELECTOR).first.click(timeout=8000)
        log("【诊断】已点击提交按钮（不会点确定）")
    except Exception as exc:  # noqa: BLE001
        log("【诊断】点击提交按钮失败：%s", exc)

    quiz_page.wait_for_timeout(6000)

    for label, target in (("顶层", quiz_page.main_frame), ("帧内", frame)):
        try:
            state = target.evaluate(probe_js)
            for key, value in state.items():
                log("【诊断】%s %s = %s", label, key, value)
        except Exception as exc:  # noqa: BLE001
            log("【诊断】%s 读取失败：%s", label, exc)

    log("【诊断】校验/提交请求：%s", responses)
    log("【诊断】页面对话框：%s", dialogs)
    log("【诊断】页面 JS 报错：%s", errors)

    for name, handler in (
        ("response", _on_response), ("dialog", _on_dialog), ("pageerror", _on_error)
    ):
        try:
            quiz_page.remove_listener(name, handler)
        except Exception:  # noqa: BLE001
            pass


# ---------- 连跑（章节遍历）控制 ----------

# 单节执行结果标记。连跑只认「确实完成并记了进度」的两种，其余一律停：
# 把没做完的节当成做完了往下推，会把整门课的失败悄悄累加。
RESULT_SUBMITTED = "submitted"
RESULT_DISCUSS = "discuss_ok"
RESULT_DRY_RUN = "dry_run"
RESULT_ALREADY = "already_submitted"
RESULT_NO_TASK = "no_task"
RESULT_DIAGNOSTIC = "diagnostic"
RESULT_QUOTA = "quota_exhausted"
RESULT_ERROR = "error"
# 本节只有视频/文档任务，已全部被平台确认完成（会写进度库）
RESULT_MEDIA_DONE = "media_ok"
# 媒体任务做完动作但平台没确认；本节不记进度，避免「假刷课」
RESULT_MEDIA_FAILED = "media_failed"
# 播够了、平台标记还没刷出来：本节先记「待确认」，不阻塞也不记进度，
# 由上层（SectionRunner）隔一会儿用章节树图标回查，确认后再补记进度。
RESULT_MEDIA_DEFERRED = "media_deferred"
# 用户点了停止（视频播放 / 文档停留会立即中断）
RESULT_STOPPED = "stopped"

# 允许连跑继续的结果：作业已提交、讨论已回帖、媒体任务已完成（三者都会写进度库）
LOOP_CONTINUABLE = (RESULT_SUBMITTED, RESULT_DISCUSS, RESULT_MEDIA_DONE)


def should_continue_loop(
    result: str,
    completed: int,
    max_sections: int,
    chapter_fixed: bool,
    loop_enabled: bool,
) -> bool:
    """判断连跑是否继续到下一节。

    规则按「宁停不错」排：只有本次真的完成并记了进度，且没有指定具体节、没有
    触到节数上限时，才继续。干跑、已提交、无任务、额度耗尽、出错、诊断模式
    全部停——这些情况继续跑没有意义，或者会掩盖失败。

    Args:
        result: 单节结果标记，取值见 ``RESULT_*`` 常量。
        completed: 本次进程内已完成的节数（含本节）。
        max_sections: 连跑上限，0 表示不限。
        chapter_fixed: 是否用 ``--chapter`` 指定了具体节。
        loop_enabled: 是否开启了 ``--loop``。

    Returns:
        bool: True 表示继续找下一节。
    """
    if not loop_enabled:
        return False
    if chapter_fixed:
        # 指定了具体节：同一节再跑一次只会撞上「已提交」，没有意义
        return False
    if result not in LOOP_CONTINUABLE:
        return False
    if max_sections and completed >= max_sections:
        return False
    return True


def exit_code_for(result: str) -> int:
    """把单节结果映射成进程退出码。

    正常完成与「只读诊断」都算 0；额度全耗尽沿用既有约定返回 2（与中断采信的
    分支一致），其余失败返回 1。

    Args:
        result: 单节结果标记，取值见 ``RESULT_*`` 常量。

    Returns:
        int: 0 成功 / 1 失败 / 2 额度耗尽。
    """
    if result in (
        RESULT_SUBMITTED,
        RESULT_DISCUSS,
        RESULT_MEDIA_DONE,
        RESULT_DRY_RUN,
        RESULT_DIAGNOSTIC,
    ):
        return 0
    if result == RESULT_QUOTA:
        return 2
    return 1


def media_enabled(cfg, args) -> tuple[bool, bool]:
    """解析「是否执行视频 / 文档任务」两个开关。

    配置项是默认值（``task.auto_video`` / ``task.auto_document``），命令行开关
    ``--skip-video`` / ``--skip-doc`` 只能在配置基础上关闭，不能反过来强开——
    「配置里关了却因为命令行没写而跑起来」是不可接受的。

    用 ``getattr`` 而不是直接读属性：测试与外部脚本会塞进精简的 Namespace，
    缺字段不该让整节执行崩在参数解析上。

    Args:
        cfg: 运行配置。
        args: 命令行 / 选项命名空间。

    Returns:
        tuple[bool, bool]: ``(是否执行视频, 是否执行文档)``。
    """
    want_video = bool(getattr(cfg.task, "auto_video", True))
    want_demo = bool(getattr(cfg.task, "auto_document", True))
    if getattr(args, "skip_video", False):
        want_video = False
    if getattr(args, "skip_doc", False):
        want_demo = False
    return want_video, want_demo


def run_media_tasks(
    holder,
    tasks: list[dict[str, Any]],
    cfg,
    args,
    on_progress: Optional[Any] = None,
    stop_event: Optional[Any] = None,
    on_deferred: Optional[Any] = None,
) -> tuple[Optional[str], bool]:
    """执行本节待办的视频与文档任务。

    顺序固定为**文档 → 视频**：文档通常几十秒，视频动辄十几分钟。先做完快的，
    中途被打断时已完成的任务不会白费。

    判定只认平台完成标记（``media.RESULT_DONE``）。做完动作但平台没确认的，一律
    计入失败——把「我播够了」写成本节完成，就是项目一直拒绝的「假刷课」。

    Args:
        holder: 停在章节学习页的 Page。
        tasks: 本节任务点列表。
        cfg: 运行配置。
        args: 选项命名空间，读取 skip_video / skip_doc。
        on_progress: 进度回调 ``fn(label, detail)``，透传给 video / document。
        stop_event: 停止信号，置位后尽快返回。
        on_deferred: 平台标记还没刷出来的媒体任务回调 ``fn(task)``，供上层挂起回查。

    Returns:
        tuple: ``(状态, 是否确实完成了至少一个媒体任务)``。状态为 None 表示本节
        媒体任务全部通过（可以继续答题）；``RESULT_MEDIA_DEFERRED`` 表示动作都做完
        了、只等平台确认（不阻塞，由上层回查）；否则为 ``RESULT_MEDIA_FAILED`` /
        ``RESULT_STOPPED``。
    """
    want_video, want_doc = media_enabled(cfg, args)

    queue: list[dict[str, Any]] = []
    if want_doc:
        queue.extend(
            t for t in tasks if t["type"] == TaskType.DOCUMENT and not t["done"]
        )
    if want_video:
        queue.extend(t for t in tasks if t["type"] == TaskType.VIDEO and not t["done"])

    if not queue:
        skipped = [
            t
            for t in tasks
            if t["type"] in (TaskType.DOCUMENT, TaskType.VIDEO) and not t["done"]
        ]
        if skipped:
            log(
                "按配置跳过媒体任务 %d 个（视频=%s 文档=%s）",
                len(skipped),
                "开" if want_video else "关",
                "开" if want_doc else "关",
            )
        return None, False

    log("本节待办媒体任务 %d 个（文档在前，视频在后）", len(queue))
    completed_any = False
    failures: list[str] = []
    deferred: list[str] = []

    for index, task in enumerate(queue, 1):
        if stop_event is not None and stop_event.is_set():
            return RESULT_STOPPED, completed_any

        is_doc = task["type"] == TaskType.DOCUMENT
        label = "文档" if is_doc else "视频"
        log("[%d/%d] %s任务：%s", index, len(queue), label, task.get("title") or "未命名")

        runner = document.read_task if is_doc else video.play_task
        result = runner(
            holder,
            task,
            cfg,
            stop_event=stop_event,
            on_progress=on_progress,
        )

        if result == media.RESULT_STOPPED:
            log("%s任务被停止：%s", label, task.get("title") or "未命名")
            return RESULT_STOPPED, completed_any
        if result == media.RESULT_DONE:
            completed_any = True
            log("%s任务已完成：%s", label, task.get("title") or "未命名")
            continue
        if result == media.RESULT_DEFERRED:
            # 播够了、只是标记还没落库。交给上层挂起，本节继续往下走，
            # 下一节开始前会用章节树图标回查（见 SectionRunner._resolve_pending）。
            name = task.get("title") or "未命名"
            deferred.append(name)
            if on_deferred is not None:
                try:
                    on_deferred(task)
                except Exception as exc:  # noqa: BLE001
                    log("登记待确认媒体任务失败（忽略）：%s", exc)
            log("%s任务平台标记未刷新，挂起待回查：%s", label, name)
            continue
        # unverified / no_player 都算没拿到平台确认
        reason = "页面结构不匹配" if result == media.RESULT_NO_PLAYER else "平台未确认"
        failures.append(f"{label}「{task.get('title') or '未命名'}」{reason}")
        log("%s任务未确认完成：%s（%s）", label, task.get("title") or "未命名", reason)

    if failures:
        log("媒体任务有 %d 项未确认：%s", len(failures), "；".join(failures))
        return RESULT_MEDIA_FAILED, completed_any
    if deferred:
        log(
            "媒体任务有 %d 项待平台确认：%s（不阻塞，继续下一节，稍后回查）",
            len(deferred),
            "；".join(deferred),
        )
        return RESULT_MEDIA_DEFERRED, completed_any
    return None, completed_any


def run_one_section(
    context,
    holder,
    chapter_id: int,
    tasks: list[dict[str, Any]],
    args,
    cfg,
    verifier,
    section_title: str,
    on_progress: Optional[Any] = None,
    stop_event: Optional[Any] = None,
    on_deferred: Optional[Any] = None,
) -> str:
    """在一节内跑完「采讲义 → 看视频 / 读文档 → 答题 / 回帖 → 提交 → 记进度」。

    从 main 里抽出来，让连跑循环能对每一节复用同一套流程。函数只管跑和回报
    结果类型，不管循环去留（那由 ``should_continue_loop`` 决定），也不关浏览器
    （连跑要复用同一个 context）。

    Args:
        context: Playwright 的 BrowserContext。
        holder: 停在章节学习页的 Page（章节树所在页）。
        chapter_id: 目标节 id。
        tasks: 该节任务点列表，``scanner.scan_tasks`` 的返回值。
        args: 命令行参数命名空间。
        cfg: 运行配置。
        verifier: 答案校验器。
        section_title: 本节位置描述（章 / 节标题），供讨论题限定技术栈。
        on_progress: 进度回调 ``fn(label, detail)``，供 GUI 显示播放 / 阅读进度。
        stop_event: 停止信号；视频播放与文档停留都按它中断。

    Returns:
        str: 结果标记，取值见 ``RESULT_*`` 常量。
    """
    # 讲义采集是答题前的固定步骤：默认开启（配置可关），成本由预算闸门控制，
    # 不再逐次询问用户。额度耗尽时中断并留下断点，由用户决定换模型还是等待。
    want_collect = bool(
        getattr(cfg.answer, "course_docs_auto_collect", True)
    ) or args.collect_docs
    if args.no_collect:
        want_collect = False
    if want_collect:
        try:
            collect_chapter_docs(
                holder,
                chapter_id,
                tasks,
                args.course,
                cfg,
                max_pages=max(0, args.max_pages),
                budget_cny=float(
                    getattr(cfg.answer, "course_docs_budget_cny", 5.0) or 0
                ),
            )
        except QuotaExhaustedError as exc:
            import course_docs

            cp = course_docs.load_checkpoint()
            latest = model_pool.load_state()
            remain = model_pool.pick_models(None, state=latest)
            log("=" * 60)
            log("免费额度已全部耗尽，本次采集中断：%s", exc.message)
            log("已中断在：%s", cp.get("title") or "未知文档")
            log(
                "进度：第 %s/%s 页（已识别 %d 页文本已保存，重跑可续采）",
                cp.get("next_page") or "?",
                cp.get("page_total") or "?",
                len(cp.get("chunks") or []),
            )
            log("耗尽模型：%s", latest.summary() or "、".join(exc.models) or "未知")
            log(
                "剩余模型：%s",
                "、".join(remain) or "无（请在 config/config.yaml 的 ocr_models 里换成还有额度的模型）",
            )
            log("换好模型后直接重跑本命令即可，会从断点继续；若已充值可用 --reset-quota 清标记")
            log("=" * 60)
            return RESULT_QUOTA
    else:
        docs = [t for t in tasks if t["type"] == TaskType.DOCUMENT]
        if docs:
            log("按配置跳过讲义采集，本次只用现有知识库（%d 份讲义未采）", len(docs))

    # 视频与文档是「看过才算」的任务点，放在作业之前做：顺序符合真实学习流程，
    # 也避免作业提交后本节被记为完成、媒体却没看的情况。
    media_status, media_done = run_media_tasks(
        holder,
        tasks,
        cfg,
        args,
        on_progress=on_progress,
        stop_event=stop_event,
        on_deferred=on_deferred,
    )
    if media_status == RESULT_STOPPED:
        log("本节媒体任务被停止，未提交作业，本节不记进度")
        return RESULT_STOPPED

    target = next(
        (t for t in tasks if t["type"] == TaskType.QUIZ and not t["done"]), None
    )
    discuss_pending = [
        t for t in tasks if t["type"] == TaskType.DISCUSS and not t["done"]
    ]
    if target is None and discuss_pending:
        # 讨论答疑节只有讨论卡，没有作业：走回帖链路（生成 → 填框 → 提交）
        try:
            ok, total = discussion.answer_tasks(
                context,
                holder,
                tasks,
                cfg.answer,
                on_log=log,
                section_title=section_title,
            )
        except QuotaExhaustedError as exc:
            log("=" * 60)
            log("作答模型额度已全部耗尽，本节讨论回帖中断：%s", exc.message)
            log("耗尽模型：%s", "、".join(exc.models) or "未知")
            log("充值或换模型后重跑本命令即可（可用 --reset-quota 清额度标记）")
            log("=" * 60)
            return RESULT_QUOTA
        if ok and media_status is None:
            save_progress(args.course, chapter_id, title=section_title, total_tasks=len(tasks))
        log("讨论答疑完成 %d/%d 个话题%s", ok, total, "，已记进度" if ok else "")
        if ok and media_status is not None:
            log("但媒体任务未确认完成，本节不记进度，下次会重新处理")
            return (
                RESULT_MEDIA_DEFERRED
                if media_status == RESULT_MEDIA_DEFERRED
                else RESULT_MEDIA_FAILED
            )
        return RESULT_DISCUSS if ok else RESULT_ERROR
    if target is None:
        if media_status is not None:
            log("媒体任务未确认完成，本节不记进度")
            return (
                RESULT_MEDIA_DEFERRED
                if media_status == RESULT_MEDIA_DEFERRED
                else RESULT_MEDIA_FAILED
            )
        if media_done:
            save_progress(
                args.course, chapter_id, title=section_title, total_tasks=len(tasks)
            )
            log("该节只有媒体任务，已全部通过平台确认，已记进度")
            return RESULT_MEDIA_DONE
        log("该节没有未完成的作业或讨论")
        return RESULT_NO_TASK

    quiz_page, frame = open_quiz_tab(
        context, holder, target["jobid"], target.get("card", 0)
    )
    try:
        if args.trace_submit:
            quiz_page.wait_for_timeout(1500)
            trace_submit(quiz_page, frame)
            return RESULT_DIAGNOSTIC
        if args.status:
            quiz_page.wait_for_timeout(2000)
            inspect_quiz(quiz_page, frame)
            return RESULT_DIAGNOSTIC
        if quiz.is_submitted(frame):
            # 平台说交过了但进度库没记：记了怕掩盖真实的加载失败，不记又会反复
            # 选中同一节。选择停在这里，交给人工核对后决定补记还是 --start 跳过。
            log("该作业已提交过（提交按钮已消失），进度库缺少本节记录，连跑停止")
            return RESULT_ALREADY

        outcomes, info = quiz.solve_page(
            frame,
            cfg,
            verifier,
            submit_after=not args.dry_run,
            on_progress=lambda done, total, q: log("进度 %d/%d：%s", done, total, q.kind),
            course_id=args.course,
            section_id=chapter_id,
        )
        report_outcomes(outcomes)
        log("回填结果：%s", info)

        if args.dry_run:
            log("干跑模式，未提交")
            return RESULT_DRY_RUN
        if info.get("submitted"):
            log("提交成功，抓取成绩页")
            dump_result(quiz_page, frame)
            if media_status is not None:
                # 作业交了但视频 / 文档没被平台确认：进度库里不记这一节，下次仍会
                # 选中它。这是有意的——记了就等于把「没看完」写成「做完了」。
                log("但媒体任务未确认完成，本节不记进度，下次会重新处理")
                return (
                    RESULT_MEDIA_DEFERRED
                    if media_status == RESULT_MEDIA_DEFERRED
                    else RESULT_MEDIA_FAILED
                )
            save_progress(args.course, chapter_id, title=section_title, total_tasks=len(tasks))
            # 少数节同时挂作业与讨论卡；作业交完顺手把讨论也做掉，避免下次重扫
            if discuss_pending:
                log("本节还有 %d 个讨论话题，继续回帖", len(discuss_pending))
                discussion.answer_tasks(
                    context,
                    holder,
                    tasks,
                    cfg.answer,
                    on_log=log,
                    section_title=section_title,
                )
            return RESULT_SUBMITTED
        log("提交未确认成功，抓取现场用于排查")
        dump_result(quiz_page, frame)
        return RESULT_ERROR
    except QuotaExhaustedError as exc:
        # 作答模型全部耗尽：继续答只会反复拿同样的 4xx。中断本节，进度不写，
        # 重跑会重新作答（已提交的节不受影响）。
        log("=" * 60)
        log("作答模型额度已全部耗尽，本节中断：%s", exc.message)
        log("耗尽模型：%s", "、".join(exc.models) or "未知")
        log(
            "已填答案未提交；充值或换模型后重跑本命令即可（可用 --reset-quota 清额度标记）"
        )
        log("=" * 60)
        return RESULT_QUOTA
    finally:
        # 连跑时每节会新开一个作业标签，不关会越开越多（同账号多标签有风控风险）。
        # 作业若在原地加载，quiz_page 就是 holder，绝不能关。
        if quiz_page is not holder:
            try:
                quiz_page.close()
            except Exception as exc:  # noqa: BLE001
                log("关闭作业标签失败（忽略）：%s", exc)


def main() -> int:
    """执行一次完整的作业作答并提交。

    默认只做一节；加 ``--loop`` 后会连跑到没有未完成节为止（见
    ``should_continue_loop`` 的停止规则）。

    Returns:
        int: 进程退出码，0 成功。
    """
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--course",
        type=int,
        default=None,
        help="课程 id；必填（源码不设默认值）。不确定时先跑 --list-courses",
    )
    parser.add_argument(
        "--list-courses",
        action="store_true",
        help="只列出账号下的课程（序号 / id / 课程名）后退出，不进入课程",
    )
    parser.add_argument("--chapter", default="", help="节 id；探测模式可用逗号分隔多个")
    parser.add_argument("--start", type=int, default=1, help="从第几节开始扫（配合 --list 使用）")
    parser.add_argument("--list", action="store_true", help="列出章节序号和标题后退出")
    parser.add_argument("--dry-run", action="store_true", help="只回填不提交")
    parser.add_argument("--probe", action="store_true", help="只打印任务点原始信息")
    parser.add_argument("--status", action="store_true", help="只读检查作业页状态")
    parser.add_argument("--trace-submit", action="store_true", help="点提交按钮抓现场但不点确定")
    parser.add_argument(
        "--collect-docs",
        action="store_true",
        help="强制采集本节讲义（默认已按配置自动采集）",
    )
    parser.add_argument(
        "--no-collect",
        action="store_true",
        help="本次不采集讲义，直接用现有知识库答题",
    )
    parser.add_argument(
        "--reset-quota",
        action="store_true",
        help="清空模型额度耗尽标记（换模型或充值后使用）",
    )
    parser.add_argument(
        "--skip-video",
        action="store_true",
        help="本次不播放视频任务点（视频是实时耗时的主要来源）",
    )
    parser.add_argument(
        "--skip-doc",
        action="store_true",
        help="本次不执行文档阅读任务点",
    )
    parser.add_argument("--max-pages", type=int, default=0, help="每份讲义最多识别几页")
    parser.add_argument(
        "--loop",
        action="store_true",
        help="连跑：一节完成后自动选下一节，直到没有未完成节或出错为止",
    )
    parser.add_argument(
        "--max-sections",
        type=int,
        default=0,
        help="连跑最多跑几节（0 = 不限，配合 --loop 使用）",
    )
    parser.add_argument(
        "--yes", action="store_true", help="兼容旧参数，现在采集不再需要确认"
    )
    args = parser.parse_args()

    # 不设默认课程：没指定就直接退出，避免「忘了带 --course 就默默跑了某一门课」
    try:
        args.course = ensure_course_selected(args.course, args.list_courses)
    except ValueError as exc:
        parser.error(str(exc))

    app_logger.setup(str(ROOT / "logs"))
    cfg = config_module.load(str(ROOT / "config" / "config.yaml"))
    # 模型池由配置驱动：ocr_models 决定尝试顺序，额度状态落盘在 data/model_quota.json
    model_pool.configure(getattr(cfg.answer, "ocr_models", None))
    if args.reset_quota:
        model_pool.reset()
    quota_state = model_pool.load_state()
    log(
        "OCR 模型池：%s；已耗尽：%s",
        " -> ".join(model_pool.default_models()),
        quota_state.summary() or "无",
    )
    # 作答模型也走同一份额度文件（键是模型名，两条链互不覆盖），这里一并报出来，
    # 否则「主模型被标耗尽、直接跑备用模型」这件事在日志里看不出来。
    llm_chain = [
        m
        for m in (str(cfg.answer.llm_model), str(cfg.answer.llm_fallback_model))
        if m
    ]
    log(
        "作答模型链：%s；额度文件已标记：%s",
        " -> ".join(llm_chain) or "未配置",
        quota_state.summary() or "无",
    )
    verifier = Verifier(
        config_module.load_synonyms(str(ROOT / cfg.answer.synonyms_file)), cfg.answer
    )
    log("二次作答：%s（temperature=%s）", cfg.answer.llm_check_enabled, cfg.answer.llm_check_temperature)

    from playwright.sync_api import sync_playwright

    # 运行前先自检：日志里明确写出这次是否需要扫码，不再靠页面 URL 猜
    pre = inspect_state()
    log(
        "启动前登录态自检：文件存在=%s 关键Cookie=%s 缺失=%s 年龄=%ss",
        pre["exists"], pre["hit"], pre["missing"], pre["age_sec"],
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel="msedge",
            headless=False,
            slow_mo=80,
            args=LAUNCH_ARGS,
        )
        # 用 storage_state 注入而非 persistent profile：后者存不住会话 Cookie
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            storage_state=str(STATE_PATH) if pre["exists"] and pre["hit"] else None,
        )
        page = context.new_page()
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)

        if not wait_login(page):
            log("登录超时，退出")
            context.close()
            browser.close()
            return 1
        log("登录态正常：%s", page.url[:80])

        # 无论复用还是新扫码，都重新导出一次并自检，确保下次不用再扫
        if not save_state(context):
            log("警告：登录态未能持久化，下次运行可能仍需扫码")
        else:
            log("登录态已持久化：%s", STATE_PATH)

        if args.list_courses:
            # 只读：列完就退出，不点进任何课程、不扫描章节、不调模型
            courses = scanner.scan_courses(page)
            log("账号下共 %d 门课程：", len(courses))
            for line in format_course_list(courses):
                log("%s", line)
            log("选定后用 --course <课程id> 指定要跑的那门")
            context.close()
            browser.close()
            return 0

        course = open_target_course(page, args.course)
        remember_course(course)
        scanner.open_course(page, course)
        holder, _ = scanner.enter_study_page(page)

        if args.probe:
            for cid in [int(x) for x in str(args.chapter).split(",") if x.strip()]:
                probe_section(holder, cid)
            context.close()
            browser.close()
            return 0

        done = load_progress(args.course)
        if args.list:
            list_sections(holder, done, args.course)
            context.close()
            browser.close()
            return 0

        chapter_fixed = int(args.chapter) if args.chapter else None
        last_result = ""
        completed = 0
        while True:
            try:
                chapter_id, tasks = pick_section(
                    holder, chapter_fixed, start=max(1, args.start), done=done
                )
            except RuntimeError as exc:
                # 没有待办节属正常收尾：整门课做完，或 --start 之后都已跑过
                log("没有可继续的节：%s", exc)
                break
            log("节 %s 的任务点：%s", chapter_id, [(t["type"].value, t["jobid"], t["done"]) for t in tasks])

            # 本节位置描述（章 / 节标题）供讨论题生成时限定技术栈：讨论题没有选项、
            # 也没有讲义条目可检索，只靠题干时模型会拿训练语料里更常见的框架举例
            # （实测在 Azkaban 那节写了 Airflow）。读一次全节复用，读不到降级空串。
            section_title = scanner.section_title(holder, chapter_id)
            log(
                "本节位置：%s",
                section_title or "（标题未读取到，讨论题只带课程名）",
            )

            last_result = run_one_section(
                context, holder, chapter_id, tasks, args, cfg, verifier, section_title
            )
            log("本节结果：%s", last_result)
            if last_result in LOOP_CONTINUABLE:
                completed += 1
            if not should_continue_loop(
                last_result,
                completed,
                args.max_sections,
                chapter_fixed is not None,
                args.loop,
            ):
                break
            # 进度按节落盘，每轮重读：沿用上一节结束时的旧集合会漏掉刚写进去的节
            done = load_progress(args.course)
            log(
                "连跑：累计完成 %d 节，进度库 %d 节，继续找下一节",
                completed,
                len(done),
            )

        context.close()
        browser.close()
    return exit_code_for(last_result) if last_result else 0


if __name__ == "__main__":
    sys.exit(main())
