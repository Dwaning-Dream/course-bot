"""课程资料采集：把章节里的 PDF / 文档讲义转成可检索的知识条目。

学习通的文档任务点是「图片型预览」：服务端把 doc/pdf 逐页渲染成 png，前端用
pdf.js 展示，DOM 里没有文字层。可用的信息入口是任务点 iframe 的 ``data`` JSON，
里面带 ``objectid`` 与 ``pagenum``；拿 objectid 打开 ``screen/file`` 预览页，
HTML 里会列出全部页面图的直链（``s3.cldisk.com/.../thumb/N.png``），再逐页 OCR
即可拿到讲义原文（实测 1023×1447 的页面图识别质量足以还原配置项与表格）。

OCR 与文本抽取都是增强项：任何一页失败只丢这一页，不中断整体采集。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Optional

import course_notes
import http_client
import model_pool
import ocr
from course_notes import CourseNote
from exceptions import AppError, HttpStatusError, QuotaExhaustedError
from logger import get

logger = get(__name__)

# 讲义逐页 OCR 的并发路数。页与页完全独立（各下一张图、各调一次视觉模型），
# 串行识别 14 页要 50 秒上下，是单节准备阶段的主要开销；4 路并发后约 15 秒。
# 峰值同时 4 个请求，实测未触发限流。设 1 可退回逐页串行。
OCR_CONCURRENCY = 4

# 文档预览页：会 302 到 pan-yz.chaoxing.com/screen/v2/file_<objectid>，
# 最终 HTML 里包含该文档每一页的图片直链
PREVIEW_URL = "https://mooc1.chaoxing.com/mooc-ans/screen/file?objectid={objectid}"
# 页面图直链形如 https://s3.cldisk.com/sv-w9/doc/a8/b6/39/<objectid>/thumb/3.png
# 整段 URL 与页码都要捕获：拿页码排序，拿 URL 下载
PAGE_IMAGE_RE = re.compile(r'(https?://[^\s"\'<>]+?/thumb/(\d+)\.png)')
# 文档类任务的模块路径
DOC_MODULE_HINTS = ("modules/pdf", "modules/document", "modules/insertbook")

# 单页预估成本（元）：输入约 2.8k tokens（1023×1447 页面图）、输出约 1.5k
# tokens，按 OCR 类模型输入 ¥0.5/M、输出 ¥2/M 估算。只用于事先告知量级，
# 实际以平台账单为准；调用方必须先向用户报出这个量级再执行。
COST_PER_PAGE = 0.005

# 采集断点：额度耗尽时把「哪份文档、到第几页、已识别的页文本」写下来，
# 用户换模型后重跑可以从这一页继续，不必重头再花一遍钱。
CHECKPOINT_NAME = "collect_checkpoint.json"

EXTRACT_PROMPT = (
    "你是课程助教。下面是课程讲义《{title}》的 OCR 文本。请抽取其中「可能被考试"
    "问到、且答案取决于本课程讲义」的事实，输出 JSON 数组，不要输出任何解释。\n"
    "每条格式：{{\"topic\": \"简短主题\", \"keywords\": [\"题干里可能原样出现的区分性词\"], "
    "\"content\": \"一条完整事实\"}}\n"
    "要求：\n"
    "1. 只抽讲义原文明确写出的内容，严禁补充通用知识或推断；\n"
    "2. 优先抽具体数值、命令、文件名、路径、版本号、配置项取值，这些是通用模型"
    "最容易答错的地方；\n"
    "3. content 每条 40-200 字，独立可读，保留原文的具体数值与写法；\n"
    "4. keywords 3-8 个，必须是题干里可能出现的词；不要用课程名、「Flume」这类"
    "每题都出现的通用词；\n"
    "5. 最多 20 条，宁少勿滥；与答题无关的封面、目录、考核方式不要抽。\n"
    "只输出 JSON 数组。"
)


@dataclass(frozen=True)
class DocText:
    """一份已 OCR 的课程文档。

    Attributes:
        chapter_id: 所在节 id。
        chapter: 节标题。
        objectid: 学习通文档对象 id，用于去重与追溯。
        title: 文档文件名。
        page_count: 预览页声明的总页数。
        text: 逐页 OCR 合并后的正文。
        page_urls: 各页图片直链，便于复查某一页的识别质量。
    """

    chapter_id: int
    chapter: str
    objectid: str
    title: str
    page_count: int
    text: str
    page_urls: tuple[str, ...] = ()


@dataclass
class KnowledgeStore:
    """一门课的自动知识库。

    Attributes:
        course: 课程名。
        course_id: 课程 id。
        notes: 知识条目，答题时按题干检索注入。
        docs: 已采集的文档清单，用于判断哪些文档已经处理过。
    """

    course: str = ""
    course_id: int = 0
    notes: list[CourseNote] = field(default_factory=list)
    docs: list[DocText] = field(default_factory=list)


def is_doc_task(task: dict[str, Any]) -> bool:
    """判断任务点是否为文档类（PDF / 文档）。

    Args:
        task: ``scanner.scan_tasks`` 返回的任务点字典。

    Returns:
        bool: iframe 模块路径或文件后缀表明是文档时返回 True。
    """
    src = str(task.get("src") or "").lower()
    if any(hint in src for hint in DOC_MODULE_HINTS):
        return True
    data = task.get("data") or {}
    suffix = str(data.get("type") or "").lower()
    return suffix in (".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx")


def doc_meta(task: dict[str, Any]) -> dict[str, Any]:
    """从任务点的 ``data`` JSON 里取出文档标识信息。

    预览帧 ``ananas/modules/pdf/index.html`` 自身不含内容，objectid 与页数只在
    任务点 iframe 的 ``data`` 属性里，因此这里集中解析，避免各处重复取值。

    Args:
        task: 任务点字典。

    Returns:
        dict[str, Any]: 含 objectid/title/suffix/pagenum；缺 objectid 时该字段为空串。
    """
    data = task.get("data") or {}
    try:
        pages = int(str(data.get("pagenum") or 0))
    except (TypeError, ValueError):
        pages = 0
    return {
        "objectid": str(data.get("objectid") or "").strip(),
        "title": str(data.get("name") or data.get("title") or task.get("title") or "").strip(),
        "suffix": str(data.get("type") or "").strip(),
        "pagenum": pages,
    }


def checkpoint_path() -> Path:
    """返回讲义采集断点文件路径。

    与知识库同目录（``data/knowledge/``），可用环境变量 ``COLLECT_CHECKPOINT``
    覆盖（测试用它隔离）。

    Returns:
        Path: 断点文件绝对路径。
    """
    override = os.environ.get("COLLECT_CHECKPOINT", "")
    if override:
        return Path(override)
    return (
        Path(__file__).resolve().parent.parent / "data" / "knowledge" / CHECKPOINT_NAME
    )


def save_checkpoint(payload: dict[str, Any]) -> bool:
    """把采集进度写进断点文件（原子替换，中断不会留下半个 JSON）。

    Args:
        payload: 至少包含 objectid / next_page / chunks；其余字段原样保留。

    Returns:
        bool: 写入成功为 True。
    """
    target = checkpoint_path()
    data = dict(payload or {})
    data["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return True
    except OSError as exc:
        logger.warning("断点写入失败：%s", exc)
        return False


def load_checkpoint() -> dict[str, Any]:
    """读取断点；文件缺失或损坏时返回空字典。

    Returns:
        dict[str, Any]: 断点内容；没有有效断点时为空字典。
    """
    try:
        raw = checkpoint_path().read_text(encoding="utf-8")
        data = json.loads(raw or "{}")
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def clear_checkpoint(objectid: str = "") -> None:
    """删除断点。

    指定 objectid 时只在断点确实属于该文档时才删，避免把另一份文档的进度误清。

    Args:
        objectid: 文档对象 id；为空时无条件删除。

    Returns:
        None
    """
    target = checkpoint_path()
    if objectid:
        current = load_checkpoint()
        if current and str(current.get("objectid") or "") != str(objectid):
            return
    try:
        target.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning("断点删除失败：%s", exc)


def fetch_page_urls(page, objectid: str, timeout_ms: int = 60000) -> list[str]:
    """打开文档预览页，取出所有页面图的直链（按页码升序）。

    必须新开标签页：直接用章节页导航会丢掉章节树状态，后面就没法继续扫任务点。

    Args:
        page: 停在章节学习页的 Page，仅用于取 BrowserContext。
        objectid: 学习通文档对象 id。
        timeout_ms: 打开预览页的超时毫秒数。

    Returns:
        list[str]: 页面图直链列表；取不到时返回空列表。
    """
    url = PREVIEW_URL.format(objectid=objectid)
    tab = page.context.new_page()
    try:
        tab.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        # 预览页是前端渲染，图片节点在脚本执行后才插入，立刻取 HTML 会是空的
        tab.wait_for_timeout(2500)
        html = tab.content()
    except Exception as exc:  # noqa: BLE001
        logger.warning("打开文档预览页失败（objectid=%s）：%s", objectid, exc)
        return []
    finally:
        try:
            tab.close()
        except Exception:  # noqa: BLE001
            pass

    found: dict[int, str] = {}
    for href, num in PAGE_IMAGE_RE.findall(html):
        try:
            index = int(num)
        except ValueError:
            continue
        found.setdefault(index, href)
    if not found:
        logger.warning("预览页里没有找到页面图（objectid=%s，HTML %d 字节）", objectid, len(html))
        return []
    return [found[k] for k in sorted(found)]


def read_document(
    page,
    task: dict[str, Any],
    chapter_id: int = 0,
    chapter: str = "",
    max_pages: int = 0,
    ocr_model: str = "",
    course_id: int = 0,
    start_page: int = 1,
    resume_chunks: Optional[list[str]] = None,
) -> Optional[DocText]:
    """把一份文档任务点读成文本，支持从断点续页。

    逐页 OCR 而不是整份拼接后再识别：页面图是一页一张，分开识别能保留页边界，
    某一页失败也不会污染其它页的内容。

    每识别完一页就把页码与已得文本写进断点文件，因此额度中途耗尽、进程被中断
    都能从下一页接上，不必重头再花一遍钱。断点按 objectid 匹配，不会串到别的
    讲义。

    Args:
        page: 停在章节学习页的 Page。
        task: 文档任务点字典。
        chapter_id: 所在节 id。
        chapter: 节标题。
        max_pages: 最多识别几页；0 表示不限。
        ocr_model: OCR 模型名；为空时按模型池顺序自动选择。
        course_id: 课程 id，仅写入断点便于追溯。
        start_page: 从第几页开始；断点里记录的页码比它更靠后时以断点为准。
        resume_chunks: 已有的页文本；传入时不再读断点。

    Returns:
        Optional[DocText]: 识别结果；拿不到页面图或全部页识别失败时返回 None。

    Raises:
        QuotaExhaustedError: 识别途中所有模型免费额度耗尽；断点已写入。
    """
    meta = doc_meta(task)
    objectid = meta["objectid"]
    if not objectid:
        logger.warning("文档任务点缺少 objectid：%s", task.get("title"))
        return None

    urls = fetch_page_urls(page, objectid)
    if not urls:
        return None
    declared = meta["pagenum"] or len(urls)
    if max_pages > 0:
        urls = urls[:max_pages]

    chunks = [str(c) for c in (resume_chunks or []) if str(c or "").strip()]
    begin = max(1, int(start_page or 1))
    if not resume_chunks:
        saved = load_checkpoint()
        if saved and str(saved.get("objectid") or "") == objectid:
            begin = max(begin, int(saved.get("next_page") or 1))
            chunks = [str(c) for c in (saved.get("chunks") or []) if str(c or "").strip()]
            logger.info(
                "发现未完成断点：《%s》已识别 %d 页，从第 %d 页继续",
                meta["title"] or objectid,
                len(chunks),
                begin,
            )

    total = len(urls)
    logger.info(
        "文档《%s》共 %d 页（实际取到 %d 页图），从第 %d 页开始 OCR",
        meta["title"] or objectid,
        declared,
        total,
        min(begin, total + 1),
    )

    # 并发识别：页与页之间没有依赖（各下一张图、各调一次视觉模型），串行 14 页
    # 要 50 秒，是准备阶段的主要开销。断点语义随之从「打到第几页」改成「已连续
    # 完成到第几页」——并发完成顺序是乱的，只有连续前缀才能安全续跑，否则会跳过
    # 中间失败的那一页。
    texts: dict[int, str] = {i: text for i, text in enumerate(chunks, 1)}
    finished: set[int] = set(texts)
    abort = threading.Event()
    quota_error: list[QuotaExhaustedError] = []

    def _checkpoint(reason: str = "in_progress") -> int:
        """把「连续完成到的页码」与已完成页文本写进断点。

        Args:
            reason: 断点原因，``in_progress`` 或 ``quota_exhausted``。

        Returns:
            int: 第一个尚未连续完成的页码，即下次续跑应从哪一页开始。
        """
        next_page = begin
        while next_page in finished:
            next_page += 1
        save_checkpoint(
            {
                "course_id": course_id,
                "chapter_id": chapter_id,
                "objectid": objectid,
                "title": meta["title"] or objectid,
                "next_page": next_page,
                "page_total": total,
                "chunks": [texts[i] for i in sorted(texts) if i < next_page],
                "reason": reason,
            }
        )
        return next_page

    def _ocr_page(
        index: int, url: str
    ) -> tuple[int, Optional[str], Optional[Exception]]:
        """识别一页；异常随结果返回而不抛出，避免单个 future 中断整批。

        Args:
            index: 页码（从 1 开始）。
            url: 页面图直链。

        Returns:
            tuple: ``(页码, 文本或 None, 异常或 None)``；熔断后返回
            ``(页码, None, None)``，表示该页没跑过、不应推进断点。
        """
        if abort.is_set():
            return index, None, None
        try:
            text = ocr.ocr_url(url, model=ocr_model) if ocr_model else ocr.ocr_url(url)
            return index, text or "", None
        except QuotaExhaustedError as exc:
            abort.set()
            return index, None, exc
        except Exception as exc:  # noqa: BLE001 - 单页失败只丢这一页，不中断整份采集
            logger.warning("第 %d/%d 页 OCR 异常：%s", index, total, exc)
            return index, "", None

    todo = [(index, url) for index, url in enumerate(urls, 1) if index >= begin]
    with ThreadPoolExecutor(max_workers=max(1, OCR_CONCURRENCY)) as pool:
        futures = [pool.submit(_ocr_page, index, url) for index, url in todo]
        for future in as_completed(futures):
            index, text, error = future.result()
            if error is not None:
                quota_error.append(error)
                continue
            if text is None:
                # 熔断后未开跑的页：不推进断点，下次从这里续
                continue
            finished.add(index)
            if text:
                texts[index] = text
                logger.info("第 %d/%d 页识别完成（%d 字）", index, total, len(text))
            else:
                logger.warning("第 %d/%d 页 OCR 失败，跳过", index, total)
            # 每完成一页就落一次断点，中断后仍能续跑
            _checkpoint()

    next_page = _checkpoint("quota_exhausted" if quota_error else "in_progress")
    if quota_error:
        first = quota_error[0]
        raise QuotaExhaustedError(
            "《%s》第 %d/%d 页时免费额度耗尽：%s"
            % (meta["title"] or objectid, next_page, total, first.message),
            models=list(getattr(first, "models", []) or []),
        ) from first

    chunks = [texts[i] for i in sorted(texts)]
    if not chunks:
        return None
    body = "\n\n".join(chunks)
    return DocText(
        chapter_id=chapter_id,
        chapter=chapter,
        objectid=objectid,
        title=meta["title"] or objectid,
        page_count=declared,
        text=body,
        page_urls=tuple(urls),
    )


def _salvage_objects(raw: str) -> list[dict[str, Any]]:
    """从损坏的 JSON 文本里逐个抢救完整的对象。

    模型的输出经常整体不合法：被 max_tokens 截断、某条内容里混进未转义的引号。
    整体 ``json.loads`` 会一次性失败，但前面那些对象本身是完整可用的。这里用括号
    深度扫描（并跳过字符串内的括号），把每个 ``{...}`` 单独解析，坏了就丢那一条。

    Args:
        raw: 模型返回的原始文本。

    Returns:
        list[dict[str, Any]]: 抢救出的对象列表，可能为空。
    """
    items: list[dict[str, Any]] = []
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for index, char in enumerate(str(raw or "")):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start >= 0:
                chunk = raw[start : index + 1]
                try:
                    obj = json.loads(chunk)
                except ValueError:
                    pass
                else:
                    if isinstance(obj, dict):
                        items.append(obj)
                start = -1
    return items


def _parse_notes_json(raw: str) -> list[dict[str, Any]]:
    """从模型输出里解析出知识条目数组。

    模型可能把 JSON 包在 ```json 代码块里，或在前后带解释文字，因此先截取第一个
    方括号到最后一个方括号之间的内容再解析。整体解析失败时不直接放弃——模型输出
    被截断或某条混进非法字符时，前面的对象往往仍然完整，逐个抢救能拿回大部分。

    Args:
        raw: 模型返回的原始文本。

    Returns:
        list[dict[str, Any]]: 解析出的条目字典列表；完全无法解析时为空列表。
    """
    text = str(raw or "").strip()
    if not text:
        return []
    start = text.find("[")
    end = text.rfind("]")
    if start >= 0 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except ValueError as exc:
            logger.warning("知识条目整体解析失败（%s），改为逐条抢救", exc)
        else:
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
    salvaged = _salvage_objects(text)
    if salvaged:
        logger.info("逐条抢救出 %d 条知识条目", len(salvaged))
    return salvaged


def _split_by_rule(title: str, text: str, max_items: int = 12) -> list[CourseNote]:
    """按段落规则切分文本，作为模型抽取失败时的兜底。

    规则路径拿不到好的中文关键词（没有分词器，硬切会造出大量垃圾词），因此
    keywords 只取段落里的配置项名、英文标识与数值——这些恰好是题干里最容易
    原样出现、也最容易检索命中的部分。

    Args:
        title: 文档标题，用于给条目加上来源前缀。
        text: 讲义正文。
        max_items: 最多产出几条。

    Returns:
        list[CourseNote]: 按段落顺序切出的条目。
    """
    blocks: list[str] = []
    buffer: list[str] = []
    size = 0
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            if buffer:
                blocks.append("\n".join(buffer))
                buffer, size = [], 0
            continue
        buffer.append(line)
        size += len(line)
        # 每 300 字切一段：太长会稀释题干相似度，太短会丢上下文
        if size >= 300:
            blocks.append("\n".join(buffer))
            buffer, size = [], 0
    if buffer:
        blocks.append("\n".join(buffer))

    notes: list[CourseNote] = []
    for block in blocks:
        if len(notes) >= max_items:
            break
        content = re.sub(r"\s+", " ", block).strip()
        if len(content) < 20:
            continue
        tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_.\-]{2,}|\d+(?:\.\d+)+", content)
        keywords = tuple(dict.fromkeys(tokens))[:8]
        if not keywords:
            # 纯中文段落没有可用的区分词，用前 12 字当关键词，至少能靠标题命中
            keywords = (content[:12],)
        notes.append(
            CourseNote(
                topic=f"{title}-{len(notes) + 1}",
                keywords=keywords,
                content=content,
            )
        )
    return notes


def _tag_section(notes: list[CourseNote], doc: DocText) -> list[CourseNote]:
    """给条目补上所属节 id，供答题时按节过滤。

    讲义只描述本节的操作，混进别的节会直接改错答案（实测任务四的「logger」
    条目把任务五的题改错），因此采集时就把节归属写进条目，而不是靠主题名猜。

    Args:
        notes: 待打标的条目。
        doc: 条目来源文档，取其中的 chapter_id。

    Returns:
        list[CourseNote]: 打了 section 的新列表；章节 id 缺失时原样返回。
    """
    sec = str(doc.chapter_id or "").strip()
    if not sec or sec == "0":
        return notes
    return [replace(note, section=sec) for note in notes]


def build_notes(
    doc: DocText,
    cfg=None,
    api_key: Optional[str] = None,
    max_items: int = 20,
) -> list[CourseNote]:
    """把一份讲义文本抽成知识条目，优先走模型，失败退回规则切分。

    模型抽取能识别「哪句是可能考的结论」，规则切分只能按段落硬切，质量差一截，
    因此把模型路径作为主路。主模型额度耗尽会自动换备用模型；**整条链都耗尽才抛
    异常**，因为此时讲义已 OCR 完成、只差抽条目，中断后换模型重跑不花 OCR 的钱。

    Args:
        doc: 已 OCR 的文档。
        cfg: 查询配置，用于取模型名与输出上限；为 None 时用默认值。
        api_key: API Key；为 None 时读环境变量。
        max_items: 单份文档最多产出几条。

    Returns:
        list[CourseNote]: 知识条目；文本过短时返回空列表。

    Raises:
        QuotaExhaustedError: 抽取模型的免费额度全部耗尽。
    """
    text = str(doc.text or "").strip()
    if len(text) < 60:
        logger.info("文档《%s》文本过短，跳过知识抽取", doc.title)
        return []
    # 纵深防护：OCR 阶段已有坐标哨兵，但历史库里可能存着旧版采到的坐标文本，
    # ``--rebuild-notes`` 会复用这些文本。若不在这里拦住，抽条目会把版面框当成
    # 正文再产出一批垃圾条目（第 51 节已有 10 条这样的条目）。
    if ocr.looks_like_layout(text):
        logger.warning(
            "文档《%s》的文本是版面坐标而非正文（%d 字），跳过知识抽取，请重新采集",
            doc.title,
            len(text),
        )
        return []

    model = str(getattr(cfg, "llm_model", "") or "qwen4-max")
    fallback = str(getattr(cfg, "llm_fallback_model", "") or "")
    # 抽条目属于生成任务：长文输入 + 最多 20 条输出，默认 800 的上限会被截断，
    # 截断后 JSON 不完整只能退回规则切分，等于白花一次调用。实测 9 页讲义
    # （5.5k 字）抽 20 条需要约 3.5k tokens，留到 4000 才稳。
    max_tokens = 4000
    prompt = EXTRACT_PROMPT.format(title=doc.title)
    content = ""
    models = model_pool.pick_models(
        [model, fallback], state=model_pool.load_state()
    )
    if not models:
        raise QuotaExhaustedError(
            "知识抽取模型的免费额度已耗尽，讲义已 OCR 完成，换模型后重跑可只补抽条目",
            models=[model, fallback],
        )
    for name in models:
        payload = {
            "model": name,
            "messages": [
                {"role": "user", "content": f"{prompt}\n\n讲义原文：\n{text}"}
            ],
            "max_tokens": max_tokens,
            "temperature": 0.1,
        }
        try:
            data = http_client.post_json(
                ocr.chat_url(),
                payload,
                headers={
                    "Authorization": f"Bearer {api_key or os.environ.get('ALIYUN_API_KEY', '')}",
                    "Content-Type": "application/json",
                },
                timeout=180,
            )
            content = (
                data.get("choices", [{}])[0].get("message", {}).get("content") or ""
            ).strip()
        except HttpStatusError as exc:
            kind = model_pool.classify_error(exc.status_code, str(exc))
            if kind == "quota":
                model_pool.mark_exhausted(name, str(exc)[:200])
                continue
            logger.warning("知识抽取请求失败（%s），改用规则切分", exc)
            break
        except (AppError, IndexError, AttributeError) as exc:
            logger.warning("知识抽取请求失败（%s），改用规则切分", exc)
            break
        if content:
            break
    else:
        # 每个模型都因额度耗尽被跳过，才走到这里
        latest = model_pool.load_state()
        raise QuotaExhaustedError(
            "知识抽取模型的免费额度已耗尽，讲义已 OCR 完成，换模型后重跑可只补抽条目",
            models=list(latest.exhausted),
        )
    if not content:
        logger.info("知识抽取无输出，改用规则切分")
        return _tag_section(_split_by_rule(doc.title, text, max_items=max_items), doc)

    notes: list[CourseNote] = []
    for item in _parse_notes_json(content)[:max_items]:
        topic = str(item.get("topic") or "").strip()
        body = str(item.get("content") or "").strip()
        if not topic or not body:
            continue
        raw_kw = item.get("keywords") or []
        if isinstance(raw_kw, str):
            raw_kw = re.split(r"[,，、;；]\s*", raw_kw)
        keywords = tuple(
            str(k).strip() for k in raw_kw if str(k).strip()
        )
        notes.append(CourseNote(topic=topic, keywords=keywords, content=body))
    if not notes:
        logger.info("模型未产出可用条目（输出 %d 字），改用规则切分", len(content))
        return _tag_section(_split_by_rule(doc.title, text, max_items=max_items), doc)
    logger.info("文档《%s》抽取出 %d 条知识", doc.title, len(notes))
    return _tag_section(notes, doc)


def load_store(path: str | Path) -> KnowledgeStore:
    """加载一门课的自动知识库，文件不存在或损坏时返回空库。

    Args:
        path: YAML 文件路径。

    Returns:
        KnowledgeStore: 解析后的知识库。
    """
    import yaml

    p = Path(path)
    store = KnowledgeStore()
    if not p.exists():
        return store
    try:
        with p.open("r", encoding="utf-8") as f:
            data: dict[str, Any] = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("自动知识库读取失败（%s）", exc)
        return store

    store.course = str(data.get("course") or "").strip()
    store.course_id = int(data.get("course_id") or 0)
    for item in data.get("notes") or []:
        if not isinstance(item, dict):
            continue
        topic = str(item.get("topic") or "").strip()
        body = str(item.get("content") or "").strip()
        if not topic or not body:
            continue
        store.notes.append(
            CourseNote(
                topic=topic,
                keywords=tuple(str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()),
                content=body,
                section=str(item.get("section") or "").strip(),
            )
        )
    for item in data.get("docs") or []:
        if not isinstance(item, dict) or not item.get("objectid"):
            continue
        store.docs.append(
            DocText(
                chapter_id=int(item.get("chapter_id") or 0),
                chapter=str(item.get("chapter") or ""),
                objectid=str(item.get("objectid")),
                title=str(item.get("title") or ""),
                page_count=int(item.get("page_count") or 0),
                text=str(item.get("text") or ""),
                page_urls=tuple(item.get("page_urls") or ()),
            )
        )
    logger.info(
        "自动知识库加载：%s（%d 条知识，%d 份文档）", p.name, len(store.notes), len(store.docs)
    )
    return store


def save_store(path: str | Path, store: KnowledgeStore) -> None:
    """把自动知识库写回 YAML。

    先写临时文件再 ``os.replace`` 覆盖：采集往往跑几十分钟，中途被 Ctrl+C 打断
    时不能留下半截 YAML 把下次加载搞挂。

    Args:
        path: 目标 YAML 路径。
        store: 待保存的知识库。

    Returns:
        None
    """
    import os
    import tempfile

    import yaml

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "course": store.course,
        "course_id": store.course_id,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "notes": [
            {
                "topic": n.topic,
                "keywords": list(n.keywords),
                "content": n.content,
                "section": n.section,
            }
            for n in store.notes
        ],
        "docs": [
            {
                "chapter_id": d.chapter_id,
                "chapter": d.chapter,
                "objectid": d.objectid,
                "title": d.title,
                "page_count": d.page_count,
                "ocr_chars": len(d.text),
                "text": d.text,
            }
            for d in store.docs
        ],
    }
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(payload, f, allow_unicode=True, sort_keys=False)
        os.replace(tmp, p)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def merge_doc(store: KnowledgeStore, doc: DocText, notes: list[CourseNote]) -> int:
    """把一份文档及其条目并入知识库，按 objectid 幂等去重。

    同一份讲义被重复采集时不重复追加条目，否则知识库会随运行次数膨胀，
    注入时同一条内容占满 top_k 反而挤掉真正相关的条目。

    Args:
        store: 目标知识库。
        doc: 新采集的文档。
        notes: 该文档产出的知识条目。

    Returns:
        int: 实际新增的条目数；文档已采集过时返回 0。
    """
    if any(d.objectid == doc.objectid for d in store.docs):
        logger.info("文档已采集过，跳过：%s", doc.title)
        return 0
    store.docs.append(doc)
    existing = {n.content for n in store.notes}
    added = 0
    for note in notes:
        if note.content in existing:
            continue
        store.notes.append(note)
        existing.add(note.content)
        added += 1
    return added
