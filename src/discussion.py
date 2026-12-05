"""讨论答疑（insertbbs 讨论卡）的自动回帖。

「讨论答疑」节里的任务点不是作业：它的 iframe 是 ``/ananas/modules/insertbbs/
index.html`` 外壳，里面再套一层 ``bbscircle/chapter`` 卡片，卡片上的
``#topicMainDiv`` 把真正的话题地址放在 ``data`` 属性里，点它会在新窗口打开
``groupweb.chaoxing.com`` 的「话题详情」页。**只有在该页面回帖**，任务点才会被
标记完成——页面里 ``isFinished`` 为 true 时向父窗口 postMessage
``completeTopic``，外层卡片才会加上 ``ans-job-finished``。

因此这条链路和作业链路没有一处可复用：没有选项、没有交卷按钮、也没有成绩页。
它需要的是「生成一段议论文字 → 填进 textarea → 点回复」。

安全边界：回帖会以账号真实身份公开发布，且无法撤回。所以本模块只在调用方明确
要求时执行，且每一步失败都只影响该话题，不向上抛（避免一个话题把整节打断）。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

import answer_query
from exceptions import QuotaExhaustedError
from logger import get

logger = get(__name__)

# 讨论卡 iframe 的模块路径特征，与 scanner.TYPE_KEYWORDS 里的映射保持一致
DISCUSS_MODULE = "modules/insertbbs"
# 真正承载话题卡片的帧地址特征
TOPIC_FRAME_HINT = "bbscircle"
# 回帖编辑框与提交按钮：提交按钮必须限定在 .replyEdit 里，页面顶部还有一个
# 同名的 .replyBtn（只是滚动到编辑区），点错了不会发帖
EDITOR_SELECTOR = 'textarea[placeholder="回复话题"]'
SUBMIT_SELECTOR = ".replyEdit .addReply"
TITLE_SELECTOR = ".topicDetail_title"
REPLY_COUNT_RE = re.compile(r"共\s*(\d+)\s*条回复")
# 题干短于这个长度就认为没读到（真实讨论题都是完整问句，不可能这么短）
MIN_QUESTION_LEN = 8
# 回答里出现这些片段说明模型在「追问 / 拒答」，不是在作答；长度也会异常短。
# 这类内容一旦发出去就是公开的废帖，必须拦住。
META_HINTS = (
    "把题目内容",
    "请把题目",
    "题目发我",
    "没有贴出来",
    "无法确定",
    "作为 AI",
    "作为AI",
)
MIN_ANSWER_LEN = 80


class DiscussionError(RuntimeError):
    """讨论答疑链路的可预期失败（找不到话题、编辑框未就绪等）。"""


def is_discussion_task(task: Optional[dict[str, Any]]) -> bool:
    """判断任务点是否为讨论答疑。

    同时兼容 ``TaskType.DISCUSS`` 枚举与字符串 ``"discuss"``，因为扫描结果在
    序列化/透传时类型会变。

    Args:
        task: 任务点字典。

    Returns:
        bool: 是讨论类任务时返回 True。
    """
    if not task:
        return False
    qtype = task.get("type")
    return getattr(qtype, "value", qtype) == "discuss"


def find_topic_url(holder, jobid: str = "") -> str:
    """从讨论卡里取出话题详情页地址。

    讨论卡嵌在三层 frame 里，因此只能遍历 frame。带 jobid 时按 ``jobid=`` 精确
    匹配，避免同一节的两个话题串页——第 47 节就有两个，一个是任务点、一个不是。

    Args:
        holder: 停在章节学习页的 Page。
        jobid: 任务点的 jobid；为空时不按 jobid 过滤（仅用于调试）。

    Returns:
        str: 话题地址；找不到时返回空串。
    """
    try:
        frames = list(holder.frames)
    except Exception as exc:  # 章节页已关闭或 holder 不是 Page
        logger.debug("读取 frame 列表失败：%s", exc)
        return ""
    for frame in frames:
        url = frame.url or ""
        if TOPIC_FRAME_HINT not in url:
            continue
        if jobid and f"jobid={jobid}" not in url:
            continue
        try:
            if frame.locator("#topicMainDiv").count() == 0:
                continue
            return frame.get_attribute("#topicMainDiv", "data") or ""
        except Exception as exc:  # 帧可能在遍历途中被替换
            logger.debug("读取话题卡片失败：%s", exc)
    return ""


def read_topic(page, timeout_ms: int = 15000) -> str:
    """读取话题标题作为讨论题题目。

    必须**等标题渲染出来**再读：话题页是先出骨架再填内容，回帖编辑框（textarea）
    往往比标题更早就绪，只等编辑框会读到空标题。这里吃过一次亏——标题读成空后
    退回页面标题「话题详情」，模型拿到这种无效题干，发出去的回帖是「请把题目
    内容发我」，只能在页面上手工删除。

    因此本函数不再退回 ``document.title``：宁可返回空串让上层放弃，也不拿占位
    标题去生成内容。

    Args:
        page: 话题详情页。
        timeout_ms: 等待标题出现的最长时间。

    Returns:
        str: 题目文本；取不到时返回空串。
    """
    title = ""
    try:
        page.wait_for_selector(TITLE_SELECTOR, timeout=timeout_ms)
        title = (page.locator(TITLE_SELECTOR).first.inner_text() or "").strip()
    except Exception as exc:
        logger.warning("话题标题未取到：%s", type(exc).__name__)
        return ""
    # 标题末尾会带「置顶」这类状态字，混进题干会干扰生成
    return re.sub(r"\s*(置顶|精华|已结帖)\s*$", "", title).strip()


def reply_count(page) -> int:
    """读取「共 N 条回复」里的 N，用于确认回帖是否真的生效。

    Args:
        page: 话题详情页。

    Returns:
        int: 回复数；取不到时返回 -1。
    """
    try:
        text = page.evaluate("() => (document.body.innerText || '')")
    except Exception:
        return -1
    hit = REPLY_COUNT_RE.search(text or "")
    return int(hit.group(1)) if hit else -1


def looks_like_meta(answer: str) -> bool:
    """判断生成内容是不是「追问 / 拒答」而不是一段真正作答。

    实测过一次：题干读成「话题详情」时，模型回的是「讨论题的正文没有贴出来，
    把题目内容发我」，这段文字被原样发到了班级讨论区。此类内容一旦发出就是
    公开废帖，且需要到页面上手工删除，因此发帖前必须拦一道。

    Args:
        answer: 模型生成的回答正文。

    Returns:
        bool: True 表示这段内容不该发出去。
    """
    body = str(answer or "").strip()
    if len(body) < MIN_ANSWER_LEN:
        return True
    return any(hint in body for hint in META_HINTS)


def open_topic(context, holder, jobid: str, timeout_ms: int = 60000, url: str = ""):
    """打开话题并返回 (page, 题目)。

    新开标签而不是复用章节页：回帖页和被调起的窗口共用同一登录态，新标签更干净，
    关掉也不影响后续重新扫描任务点。

    ``url`` 允许调用方预先解析好地址：同一节有多个话题时，发完第一个帖会让外层
    卡片刷新、旧的讨论帧失效，此时再按 jobid 去找第二个话题会取不到（第 85 节
    实测第二个话题因此跳过）。所以 ``answer_tasks`` 会先一次性把地址全解析完。

    Args:
        context: Playwright 的 BrowserContext。
        holder: 停在章节学习页的 Page。
        jobid: 任务点 jobid。
        timeout_ms: 打开与等待编辑框的总超时。
        url: 预先解析好的话题地址；为空时现查。

    Returns:
        tuple[Any, str]: (话题页, 题目文本)。

    Raises:
        DiscussionError: 找不到话题地址、编辑框没加载出来，或标题读不到。
    """
    target = url or find_topic_url(holder, jobid)
    if not target:
        raise DiscussionError(f"未找到讨论话题（jobid={jobid}）")

    page = context.new_page()
    # 站点在成功/失败时会弹 alert，不挂 dialog 处理器会把脚本卡死
    page.on("dialog", lambda d: d.accept())
    page.goto(target, wait_until="domcontentloaded", timeout=timeout_ms)
    try:
        page.wait_for_selector(EDITOR_SELECTOR, timeout=timeout_ms // 2)
    except Exception as exc:
        raise DiscussionError(f"回帖编辑框未就绪：{type(exc).__name__}") from exc

    question = read_topic(page)
    if len(question) < MIN_QUESTION_LEN:
        # 题干为空时生成的内容必然离题，而回帖是公开发布且需要手工删除的，
        # 宁可放弃这个话题也不能发出去。
        raise DiscussionError(f"话题标题读取失败（{question!r}），放弃回帖")
    return page, question


def post_reply(page, text: str, timeout_ms: int = 20000) -> bool:
    """把回答填进编辑框并提交。

    提交成功与否用回复数变化判断，而不是看有没有 alert：站点在部分分支下不发
    提示，只看弹窗会把成功当失败，进而重复回帖。

    Args:
        page: 话题详情页。
        text: 回答正文。
        timeout_ms: 等待回复数变化的最长时间。

    Returns:
        bool: 回复数确实增加时返回 True。
    """
    body = str(text or "").strip()
    if not body:
        return False

    before = reply_count(page)
    editor = page.locator(EDITOR_SELECTOR).first
    editor.click()
    editor.fill(body)
    submit = page.locator(SUBMIT_SELECTOR).first
    submit.scroll_into_view_if_needed()
    submit.click()

    # 回帖要走一次请求，给到 1s 起步的轮询；每轮 500ms，总时长不超过 timeout_ms
    elapsed = 0
    while elapsed < timeout_ms:
        page.wait_for_timeout(500)
        elapsed += 500
        now = reply_count(page)
        if before >= 0 and now > before:
            logger.info("回帖成功：回复数 %d → %d", before, now)
            return True
        if before < 0 and not editor.input_value():
            # 拿不到计数时退化为「编辑框被清空」，站点提交成功后都会清空
            logger.info("回帖疑似成功：编辑框已清空（未能读到回复数）")
            return True
    logger.warning(
        "回帖未确认成功：回复数仍为 %s（可能被限流或需要审核）", reply_count(page)
    )
    return False


def answer_tasks(
    context,
    holder,
    tasks: list[dict[str, Any]],
    cfg,
    api_key: Optional[str] = None,
    on_log: Optional[Callable[[str], None]] = None,
    section_title: str = "",
) -> tuple[int, int]:
    """逐个完成一节里的讨论任务点。

    单个话题失败只记日志并继续下一个：讨论答疑往往是「两个话题一组」，一个失败
    不该让另一个也不做。

    Args:
        context: Playwright 的 BrowserContext。
        holder: 停在章节学习页的 Page。
        tasks: 该节的任务点列表。
        cfg: 查询配置，供生成回答时取模型与参数。
        api_key: 显式传入的 API Key；为 None 时读环境变量。
        on_log: 进度回调；为 None 时只写日志。
        section_title: 本节位置描述（章 / 节标题），注入生成提示词限定回答范围。

    Returns:
        tuple[int, int]: (成功数, 待做总数)。
    """

    def say(msg: str, *args: Any) -> None:
        """输出一行进度，同时写日志。

        Args:
            msg: 格式串。
            *args: 格式化参数。

        Returns:
            None
        """
        text = msg % args if args else msg
        logger.info("%s", text)
        if on_log is not None:
            on_log(text)

    pending = [t for t in tasks if is_discussion_task(t) and not t.get("done")]
    if not pending:
        return 0, 0

    # 先在不改动页面的情况下把所有话题地址解析完：发帖会让外层卡片刷新、讨论帧
    # 重建，之后再按 jobid 找下一个话题就取不到了（第 85 节实测第二个话题失败）。
    resolved: list[tuple[dict[str, Any], str]] = []
    for task in pending:
        jobid = str(task.get("jobid") or "")
        url = find_topic_url(holder, jobid)
        if not url:
            holder.wait_for_timeout(1500)
            url = find_topic_url(holder, jobid)
        resolved.append((task, url))

    ok = 0
    for index, (task, url) in enumerate(resolved, 1):
        title = str(task.get("title") or "").strip()
        jobid = str(task.get("jobid") or "")
        say("[%d/%d] 讨论题：%s", index, len(resolved), title[:60])
        if not url:
            say("    跳过：未找到话题地址（jobid=%s），可稍后重跑该节", jobid)
            continue
        page = None
        try:
            page, question = open_topic(context, holder, jobid, url=url)
            say("    已打开话题页，题目：%s", question[:60])
            answer = answer_query.compose_discussion_answer(
                question, cfg, api_key, section_title=section_title
            )
            if not answer:
                say("    回答生成失败，跳过该话题")
                continue
            if looks_like_meta(answer):
                say("    生成内容不合格（%d 字，疑似追问/拒答），放弃发帖：%s", len(answer), answer[:60])
                continue
            say("    回答已生成（%d 字），提交中", len(answer))
            if post_reply(page, answer):
                ok += 1
                say("    回帖成功")
            else:
                say("    回帖未确认成功，请人工检查该话题")
        except DiscussionError as exc:
            say("    跳过：%s", exc)
        except QuotaExhaustedError:
            # 额度全部耗尽不是「这个话题的故障」：后面每个话题都会同样失败，
            # 继续跑只会把整节拖成一片「异常跳过」，必须往上层抛让主流程中断。
            raise
        except Exception as exc:  # 浏览器异常也不能中断整节
            say("    异常跳过：%s: %s", type(exc).__name__, exc)
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
    return ok, len(pending)
