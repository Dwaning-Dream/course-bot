"""课程 / 章节 / 任务点扫描。

选择器全部来自 2026-12-02 账号实测的真实 DOM（见 data/collect/ 下的采集样本），
不再使用调研阶段的猜测值。三处入口：

- 课程列表：个人空间的 iframe（``#frame_content``）里 ``ul#courseList > li.course``，
  ``courseid`` / ``clazzid`` / ``personid`` 三个 id 直接是 ``<li>`` 的属性，不必解析 URL。
- 章节树：章节学习页 ``div#coursetree``。一级是 ``div.posCatalog_select.firstLayer``
  （``id`` 为 chapterId），二级是同一父节点下 ``div.posCatalog_select#cur<chapterId>``，
  完成标记为 ``span.icon_Completed``。
- 任务点：章节内容帧里的 ``div.ans-attach-ct``，已完成则带 ``.ans-job-finished``；
  任务 iframe 带 ``jobid``，类型只能看 ``src`` 的 ``/ananas/modules/<类型>/`` 段。

为什么必须点一次章节而不是拼 URL
--------------------------------
章节学习页的 URL 带 ``enc`` 会话令牌，该令牌由课程主页的 ``toOld()`` 或目录点击
即时生成，手工拼接会被服务端判为校验失败（调研报告 D1 已记录，本次实测再次确认：
同一个 enc 在换章节后仍可用，但最初那份只能由页面生成）。因此本模块的流程是
「打开课程主页 → 点一个章节 → 拿到带 enc 的学习页 → 再在树里切章节」。
"""
from __future__ import annotations

import re
import time
from typing import Any, Optional

from logger import get
from models import TaskType

# 章节树扫描缓存：跑一节的过程中会扫 2-3 次，每次 2-8 秒，而树的结构与完成
# 标记在十几秒内不会变。TTL 取 12 秒——同节内的连续扫描能被合并，跨节时
# （每节至少 40 秒）一定过期，不会拿到上一节的旧完成标记。
# value 里同时保存 page 引用，避免对象被回收后 id 被复用导致串数据。
CHAPTER_CACHE_TTL_SEC = 12.0
_chapter_cache: dict[int, tuple[float, Any, list[dict[str, Any]]]] = {}

logger = get(__name__)

# 没有信息量的节标题：讨论答疑节的标题就是这四个字，真正的技术栈全在所属章里。
# 拼上下文时这类标题直接丢掉，只用章标题（实测 10 个讨论节全部如此）。
GENERIC_SECTION_TITLES = {"讨论答疑", "讨论", "作业", "测验", "章节测验", "任务点"}

# 课程列表：li 上挂着 courseid / clazzid / personid
COURSE_ITEM = "ul#courseList > li.course"
# 章节树容器（只在章节学习页出现）
CATALOG_ROOT = "#coursetree"
# 任务点容器（章节内容帧）
TASK_ITEM = "div.ans-attach-ct"
# 课程主页的章节入口，onclick 为 toOld(courseid, chapterId, clazzid, hidetype)
CHAPTER_ENTRY = "div.chapter_item[id]"
# 新版课程主页落在「课程门户」（/mycourse/stu），默认不渲染目录；同一套 query
# 换成 studentcourse 才是直接带目录的页面。
STUDY_PAGE_MARK = "/mycourse/stu"
STUDY_PAGE_PATH = "/mycourse/studentcourse"

# 个人空间的课程页 / 课程主页 / 章节学习页
HOME_URL = "https://i.chaoxing.com/base?ws=1"
COURSE_MIDDLE = (
    "https://mooc1-1.chaoxing.com/mooc-ans/visit/stucoursemiddle"
    "?courseid={course_id}&clazzid={clazz_id}&vc=1&cpi={person_id}&ismooc2=1&v=2"
)

# 任务类型 → 判定依据（iframe src 里的模块路径）
TYPE_KEYWORDS: list[tuple[str, TaskType]] = [
    ("modules/video", TaskType.VIDEO),
    ("modules/pdf", TaskType.DOCUMENT),
    ("modules/document", TaskType.DOCUMENT),
    ("modules/insertbook", TaskType.DOCUMENT),
    ("modules/work", TaskType.QUIZ),
    ("modules/exam", TaskType.QUIZ),
    ("modules/phoneexam", TaskType.QUIZ),
    # 「讨论答疑」节的任务点：iframe 是 insertbbs/index.html，里面再套一层
    # bbscircle 卡片，点卡片会在新窗口打开 groupweb 的「话题详情」页，回帖才算完成。
    # 它不是作业，没有选项也没有交卷按钮，答题链路无法处理，只能单独实现回帖。
    ("modules/insertbbs", TaskType.DISCUSS),
]


def _wait_content_match(holder, chapter_id: int, timeout_ms: int = 15000) -> bool:
    """等待章节内容帧真正切换到目标节。

    点章节树节点只是发出切换请求，内容区（``knowledge/cards`` 那个 frame）的
    URL 要过一会儿才会带上新的 ``knowledgeid``。不等这一步就解析，会读到上一节
    残留的任务点：实测中曾把「某个已完成的节」的作业当成目标节的未完成作业，
    jobid 与完成状态全是错的，后续点击自然全部落空。

    以 URL 里的 ``knowledgeid`` 作为判据，是因为它由服务端渲染、与章节树 id
    一一对应，比「DOM 变化」这类模糊信号可靠。

    Args:
        holder: 停在章节学习页的 Page。
        chapter_id: 目标节 id。
        timeout_ms: 最长等待毫秒数。

    Returns:
        bool: 内容帧 URL 已带目标节 id 时返回 True，超时返回 False。
    """
    pattern = re.compile(rf"knowledgeid={chapter_id}(?:&|$)")
    waited = 0
    while waited <= timeout_ms:
        for frame in holder.frames:
            if pattern.search(frame.url or ""):
                return True
        holder.wait_for_timeout(500)
        waited += 500
    return False


def _frame_with(page, selector: str, timeout_ms: int = 10000):
    """在页面的所有 frame 里轮询，返回第一个能命中选择器的 frame。

    章节页是四层 iframe 嵌套，同一份内容在不同账号/课程下可能落在不同层，
    所以按「谁命中算谁」的方式找，而不是写死 frame 序号。

    Args:
        page: Playwright 的 Page 对象。
        selector: CSS 选择器。
        timeout_ms: 最长等待毫秒数。

    Returns:
        Frame | None: 命中的 frame；超时返回 None。
    """
    waited = 0
    step = 500
    while waited <= timeout_ms:
        for frame in page.frames:
            try:
                if frame.locator(selector).count() > 0:
                    return frame
            except Exception:
                # 跨域 frame 或页面正在导航时 contentFrame 可能瞬时报错，跳过即可
                continue
        page.wait_for_timeout(step)
        waited += step
    return None


def _page_with(frame_selector: str, page, timeout_ms: int = 15000):
    """跨标签页查找：课程主页点章节后可能原地跳转，也可能开新标签。

    Args:
        frame_selector: 用来判定「目标页已就绪」的选择器。
        page: 起始 Page，用于取 context 与 sleep。
        timeout_ms: 最长等待毫秒数。

    Returns:
        tuple[Any, Any] | tuple[None, None]: (page, frame)；超时返回 (None, None)。
    """
    waited = 0
    step = 500
    while waited <= timeout_ms:
        for candidate in page.context.pages:
            if candidate.is_closed():
                continue
            try:
                frame = _frame_with(candidate, frame_selector, timeout_ms=0)
            except Exception:
                frame = None
            if frame is not None:
                return candidate, frame
        page.wait_for_timeout(step)
        waited += step
    return None, None


def scan_courses(page) -> list[dict[str, Any]]:
    """扫描个人空间的课程列表。

    若当前页面没有课程列表（例如停在登录页或章节页），会先回到个人空间再找。
    课程页在 iframe ``#frame_content`` 里，因此这里按 frame 轮询而不是直接
    ``page.locator``。

    Args:
        page: Playwright 的 Page 对象。

    Returns:
        list[dict[str, Any]]: 每项含 course_id、clazz_id、person_id、name、url。
        同一 ``course_id`` 只保留首次出现的一条——页面会把同一门课（不同班级 /
        不同分栏）渲染成多个条目，实测 44 条里有一门重复；不去重的话选课屏会出现
        两行同名课，而进度库按 courseid 唯一，屏幕上「有几门」和库里「有几门」
        会对不上。

    Raises:
        RuntimeError: 回到个人空间后仍然找不到课程列表，说明页面结构变了。
    """
    frame = _frame_with(page, COURSE_ITEM, timeout_ms=3000)
    if frame is None:
        page.goto(HOME_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        frame = _frame_with(page, COURSE_ITEM, timeout_ms=15000)
    if frame is None:
        raise RuntimeError("未找到课程列表，页面结构可能已变化（ul#courseList 未命中）")

    courses = frame.eval_on_selector_all(
        COURSE_ITEM,
        """els => els.map(li => {
            const nameEl = li.querySelector('.course-name');
            const link = li.querySelector('a[href*="stucoursemiddle"], a.color1');
            return {
                course_id: parseInt(li.getAttribute('courseid') || '0', 10),
                clazz_id: parseInt(li.getAttribute('clazzid') || '0', 10),
                person_id: parseInt(li.getAttribute('personid') || '0', 10),
                name: nameEl ? (nameEl.getAttribute('title') || nameEl.textContent.trim()) : '',
                url: link ? link.href : ''
            };
        })""",
    )
    unique: dict[str, dict[str, Any]] = {}
    for course in courses:
        key = str(course.get("course_id") or "")
        if not key:
            continue
        unique.setdefault(key, course)
    if len(unique) != len(courses):
        logger.info(
            "课程列表去重：%d 条 → %d 门（同一 courseid 被页面渲染了多次）",
            len(courses),
            len(unique),
        )
    logger.info("扫描到 %d 门课程", len(unique))
    return list(unique.values())


def open_course(page, course: dict[str, Any]) -> str:
    """打开课程主页，返回落地后的 URL。

    ``stucoursemiddle`` 会 302 到 ``mooc2-ans/mycourse/stu?...&enc=...``，
    那一跳正是 enc 令牌的来源，所以必须走这个入口而不是直接拼 stu 页。

    Args:
        page: Playwright 的 Page 对象。
        course: scan_courses 返回的课程字典。

    Returns:
        str: 落地后的 URL（含 enc）。
    """
    url = course.get("url") or COURSE_MIDDLE.format(
        course_id=course["course_id"],
        clazz_id=course["clazz_id"],
        person_id=course["person_id"],
    )
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(4000)
    landed = page.url

    # 新版课程主页（``/mycourse/stu``）打开的是「课程门户」：顶部虽然有「章节」
    # tab，但目录在 ``frame_content-zj`` 里、不点就不会加载，于是这里看到的
    # 是「一个 chapter_item 都没有」。同一套 query（含 enc）换成
    # ``/mycourse/studentcourse`` 会直接渲染目录（实测 68 个 ``div.chapter_item``）。
    # enc 原样保留，不涉及重新签发，因此不会触发校验失败。
    if STUDY_PAGE_MARK in landed:
        study_url = landed.replace(STUDY_PAGE_MARK, STUDY_PAGE_PATH, 1)
        page.goto(study_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        logger.info("课程门户不含目录，已切到章节页")

    logger.info("打开课程《%s》→ %s", course.get("name", ""), page.url)
    return page.url


def _click_chapter_tab(page, timeout_ms: int = 6000):
    """点顶部「章节」tab，等目录帧加载出来。

    只在 ``CHAPTER_ENTRY`` 直接找不到时兜底用：``/mycourse/stu`` 的目录在
    ``frame_content-zj`` 里，点了 tab 才会插入这个 iframe。文案按「章节 → 目录」
    依次试，避免某个版本改了标签名就完全走不通。

    Args:
        page: 停在课程主页的 Page。
        timeout_ms: 点击后等待目录出现的毫秒数。

    Returns:
        Any | None: 出现目录的 frame；都没出现返回 None。
    """
    for text in ("章节", "目录"):
        try:
            loc = page.get_by_text(text, exact=True)
            if loc.count() == 0:
                continue
            loc.first.click(timeout=5000)
        except Exception:
            # 元素被遮挡或页面正在导航，换下一个文案继续试
            continue
        frame = _frame_with(page, CHAPTER_ENTRY, timeout_ms=timeout_ms)
        if frame is not None:
            logger.info("已点击顶部「%s」，目录已加载", text)
            return frame
    return None


def enter_study_page(page) -> tuple[Any, Any]:
    """从课程主页点进章节学习页，拿到带 enc 的学习页与它的顶层 frame。

    已在学习页时直接复用；否则点课程主页目录里的第一个章节项。点完可能原地跳转
    也可能开新标签，两种都兼容。

    Args:
        page: 当前 Page（课程主页或已在学习页）。

    Returns:
        tuple[Any, Any]: (持有章节树的 page, 章节树所在 frame)。

    Raises:
        RuntimeError: 30 秒内章节树没出现，通常是 enc 失效或页面改版。
    """
    holder, frame = _page_with(CATALOG_ROOT, page, timeout_ms=1000)
    if holder is not None:
        return holder, frame

    entry_frame = _frame_with(page, CHAPTER_ENTRY, timeout_ms=8000)
    if entry_frame is None:
        # 兜底：落地页还是「课程门户」时，目录要点了顶部「章节」才会加载
        entry_frame = _click_chapter_tab(page)
    if entry_frame is None:
        raise RuntimeError(
            "课程主页未找到章节入口（div.chapter_item[id] 未命中，点「章节」也没出目录）"
        )
    entry_frame.locator(CHAPTER_ENTRY).first.click()
    logger.info("已点击课程主页第一个章节，等待学习页加载")

    holder, frame = _page_with(CATALOG_ROOT, page, timeout_ms=30000)
    if holder is None:
        raise RuntimeError("章节学习页未就绪（#coursetree 未命中），enc 可能已失效")
    holder.wait_for_timeout(1500)
    return holder, frame


def scan_chapters(page, force: bool = False) -> list[dict[str, Any]]:
    """扫描章节树，返回章与节两层结构。

    一级节点是「章」，二级节点是「节」，两者都要，因为任务点挂在节上：
    ``#cur{chapterId}`` 是节的点击目标。

    带一层短时缓存：跑一节课的过程中，同一棵树会被扫描 2-3 次（选节后一次、
    取本节位置一次、同步进度再一次），每次 2-8 秒。树的结构与完成标记在十几秒
    内不会变，因此 TTL 内直接复用；跨节时 TTL 早已过期，不会拿到上一节的旧标记。

    Args:
        page: 已经停在章节学习页的 Page；不在该页时返回空列表。
        force: 为 True 时跳过缓存强制重扫（提交后需要看到最新完成标记时用）。

    Returns:
        list[dict[str, Any]]: 每项含 chapter_id、title、level、parent_id、done。
    """
    now = time.monotonic()
    if not force:
        cached = _chapter_cache.get(id(page))
        if cached is not None and now - cached[0] < CHAPTER_CACHE_TTL_SEC:
            logger.debug("复用章节树缓存（%.1fs 前扫描）", now - cached[0])
            return [dict(item) for item in cached[2]]

    _, frame = _page_with(CATALOG_ROOT, page, timeout_ms=3000)
    if frame is None:
        logger.warning("当前页面没有章节树，跳过章节扫描")
        return []

    chapters = frame.eval_on_selector(
        CATALOG_ROOT,
        """root => {
            const out = [];
            const tops = root.querySelectorAll(':scope > ul > li');
            tops.forEach(li => {
                const head = li.querySelector(':scope > .posCatalog_select');
                if (!head) return;
                const titleEl = head.querySelector('.posCatalog_title, .posCatalog_name');
                const parentId = parseInt(head.id || '0', 10);
                out.push({
                    chapter_id: parentId,
                    title: titleEl ? (titleEl.getAttribute('title') || titleEl.textContent.trim()) : '',
                    level: 1,
                    parent_id: 0,
                    done: !!head.querySelector('.icon_Completed')
                });
                li.querySelectorAll(':scope > .posCatalog_level .posCatalog_select').forEach(sub => {
                    if (!sub.id || sub.id.indexOf('cur') !== 0) return;
                    const nameEl = sub.querySelector('.posCatalog_name');
                    out.push({
                        chapter_id: parseInt(sub.id.slice(3), 10),
                        title: nameEl ? (nameEl.getAttribute('title') || nameEl.textContent.trim()) : '',
                        level: 2,
                        parent_id: parentId,
                        done: !!sub.querySelector('.icon_Completed')
                    });
                });
            });
            return out;
        }""",
    )
    logger.info("扫描到 %d 个章节节点（含两级）", len(chapters))
    _chapter_cache[id(page)] = (time.monotonic(), page, chapters)
    return [dict(item) for item in chapters]


def section_context(chapters: list[dict[str, Any]], chapter_id: int | str) -> str:
    """从章节树列表里拼出本节的位置描述（章标题 + 有信息量的节标题）。

    只给节标题常常不够：真实节标题是「任务七 分布式采集」，看不出讲的是 Kafka
    还是 Azkaban；而讨论答疑节的标题压根就是「讨论答疑」四个字。带上所属章标题
    后模型才能把讨论题落到正确的技术栈上（实测在 Azkaban 那节写出过 Airflow 的
    例子）。因此节标题无信息量时只返回章标题。纯格式化函数，便于单测。

    Args:
        chapters: ``scan_chapters`` 的返回值（含 level=1 的章与 level=2 的节）。
        chapter_id: 目标节的 chapter_id。

    Returns:
        str: 形如「项目七 Azkaban任务调度实操 / 任务七 分布式采集」；
        节标题泛化时只返回章标题；找不到时返回空串。
    """
    cid = str(chapter_id)
    target = next((c for c in chapters if str(c.get("chapter_id")) == cid), None)
    if not target:
        return ""
    title = _clean_title(target.get("title"))
    parent_id = str(target.get("parent_id") or "")
    parent = None
    if parent_id and parent_id != "0":
        parent = next(
            (c for c in chapters if str(c.get("chapter_id")) == parent_id), None
        )
    parent_title = _clean_title(parent.get("title")) if parent else ""
    if title in GENERIC_SECTION_TITLES:
        return parent_title or title
    if parent_title and title and parent_title != title:
        return f"{parent_title} / {title}"
    return title or parent_title


def _clean_title(raw: Any) -> str:
    """清洗章节标题：去掉零宽字符与多余空白。

    章节树里的标题带零宽空格（``项目一 …Linux环境搭建准备\\u200b``），直接拼进
    提示词会变成不可见字符，既不美观也可能影响模型分词。

    Args:
        raw: 页面取到的原始标题。

    Returns:
        str: 清洗后的标题；无内容时返回空串。
    """
    text = str(raw or "")
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\xa0"):
        text = text.replace(ch, " ")
    return " ".join(text.split()).strip()


def section_title(page, chapter_id: int) -> str:
    """读取指定节在章节树里的标题（含所属章）。

    读取失败一律降级为空串：标题只用于给模型补上下文，取不到就退回原来的
    「只有课程名」的行为，绝不能因为读标题失败把整节中断。

    Args:
        page: 停在章节学习页的 Page。
        chapter_id: 目标节的 chapter_id。

    Returns:
        str: 章节位置描述；读不到时返回空串。
    """
    try:
        return section_context(scan_chapters(page), chapter_id)
    except Exception as exc:  # 页面结构变化或帧被替换
        logger.warning("读取节标题失败：%s: %s", type(exc).__name__, exc)
        return ""


def detect_task_type(src: str) -> Optional[TaskType]:
    """按 iframe 的 src 判定任务类型。

    类型只能从内层任务 iframe 的 src 看：外层的 ``knowledge/cards`` 对所有任务都
    一样，取它会一律判成未知（调研报告 D1 的结论，本次实测复核）。

    Args:
        src: 任务 iframe 的 src 属性值。

    Returns:
        Optional[TaskType]: 识别出的类型；未收录的模块返回 None，由调用方跳过。
    """
    text = (src or "").lower()
    for keyword, task_type in TYPE_KEYWORDS:
        if keyword in text:
            return task_type
    return None


def _read_task_blocks(holder) -> list[dict[str, Any]]:
    """读取当前卡片页上的所有任务点原始信息。

    一个章节的内容会被切成多张「卡片」，每次只渲染一张，所以必须由调用方翻页
    后反复调用本函数。

    Args:
        holder: 停在章节学习页的 Page。

    Returns:
        list[dict[str, Any]]: 含 jobid、src、title、done、order、data 的原始字典；
        data 是 iframe 上原样的 JSON 属性（文档任务点含 objectid 与 pagenum）。
    """
    frame = _frame_with(holder, TASK_ITEM, timeout_ms=8000)
    if frame is None:
        return []
    return frame.eval_on_selector_all(
        TASK_ITEM,
        """els => els.map((box, index) => {
            const iframe = box.querySelector('iframe');
            let data = {};
            try { data = JSON.parse(iframe ? iframe.getAttribute('data') || '{}' : '{}'); } catch (e) {}
            const icon = box.querySelector('.ans-job-icon');
            return {
                jobid: (iframe && iframe.getAttribute('jobid')) || data.jobid || '',
                src: iframe ? (iframe.getAttribute('src') || '') : '',
                title: data.name || data.title || (icon ? icon.getAttribute('aria-label') || '' : ''),
                done: box.classList.contains('ans-job-finished'),
                order: index,
                data: data
            };
        })""",
    )


def scan_tasks(page, chapter_id: int, max_cards: int = 0) -> list[dict[str, Any]]:
    """扫描指定章节下的任务点。

    做法是点章节树里的对应节点，让内容帧加载出来，再解析 ``.ans-attach-ct``。
    章节内容按「卡片」分页，视频/文档/作业可能落在不同卡片上（实测：同一节第一张
    卡片是视频+PPT，第二张才是作业），因此默认要翻完所有卡片再汇总，否则会漏掉
    作业，进而把未完成的章节误判为已完成。

    任务标题优先取 iframe ``data`` 属性里的 ``name``（真实文件名），拿不到时退化
    为「类型-序号」。

    Args:
        page: 停在章节学习页的 Page。
        chapter_id: 目标章节 id（一级或二级都可以，点击时会自动匹配两种 id 形式）。
        max_cards: 只读前几张卡片，0 表示全部。轻量判定用：讨论答疑节只有一张
            卡片，只读第一张就能判断有没有未回帖的话题，省掉翻卡片的等待。若
            用它当「有没有待办」的最终结论，必须再全量复核一次。

    Returns:
        list[dict[str, Any]]: 每项含 jobid、type、title、src、done、order、card、
        data。未识别的任务类型会被跳过并记日志。
    """
    holder, _ = _page_with(CATALOG_ROOT, page, timeout_ms=3000)
    if holder is None:
        logger.warning("不在章节学习页，无法扫描任务点（chapter=%s）", chapter_id)
        return []

    # 二级节点的 id 形如 cur<chapterId>，一级节点直接是纯数字 id。
    # 纯数字 id 不能写成 #123456，CSS 里以数字开头的 id 选择器非法，必须用属性选择器。
    clicked = False
    for selector in (f"#cur{chapter_id}", f'[id="{chapter_id}"]'):
        locator = holder.locator(selector)
        try:
            if locator.count() > 0:
                locator.first.click()
                clicked = True
                break
        except Exception as exc:
            logger.debug("点击 %s 失败：%s", selector, exc)
    if not clicked:
        logger.warning("章节树里找不到 chapter=%s 的节点", chapter_id)
        return []

    # 必须先等内容帧切到目标节，否则下面解析到的是上一节的任务点
    if not _wait_content_match(holder, chapter_id):
        logger.warning(
            "章节 %s 的内容帧未在超时内切到目标节，解析结果可能属于上一节", chapter_id
        )
    holder.wait_for_timeout(2000)

    cards = holder.locator(".prev_list li").count() or 1
    if max_cards and max_cards > 0:
        cards = min(cards, max_cards)
    collected: dict[str, dict[str, Any]] = {}
    for card in range(cards):
        if cards > 1:
            try:
                holder.locator(".prev_list li").nth(card).click()
            except Exception as exc:
                logger.warning("切换章节内卡片 %d 失败：%s", card, exc)
                continue
            holder.wait_for_timeout(3000)
        for item in _read_task_blocks(holder):
            task_type = detect_task_type(item.get("src", ""))
            if task_type is None:
                logger.warning(
                    "跳过未识别的任务类型：%s（src=%s）", item.get("title"), item.get("src")
                )
                continue
            key = item.get("jobid") or f"{card}-{item.get('order', 0)}-{item.get('title')}"
            if key in collected:
                continue
            collected[key] = {
                "jobid": item.get("jobid", ""),
                "type": task_type,
                "title": item.get("title") or f"{task_type.value}-{item.get('order', 0)}",
                "src": item.get("src", ""),
                "done": bool(item.get("done")),
                "order": int(item.get("order", 0)),
                "card": card,
                # 原样保留 iframe 的 data JSON：文档任务点在这里带 objectid 与页数，
                # 是拿讲义原文的唯一入口（预览帧本身不含内容，靠它去取页面图）
                "data": item.get("data") or {},
            }
    logger.info("章节 %s 扫描到 %d 个任务点（%d 张卡片）", chapter_id, len(collected), cards)
    return list(collected.values())
