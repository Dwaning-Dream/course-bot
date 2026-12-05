"""课程操作手册知识注入。

学习通的章节测验常考「本次安装的版本」「课程实际改了哪个文件」这类只在本课
讲义里成立的约定，通用大模型与搜题接口都拿不到，只能靠课程资料补足。本模块
把资料拆成若干带关键词的知识条目，按题干命中情况动态挑选相关条目，拼进送
给 LLM 的题干；与通用知识冲突时明确要求以课程约定为准。

搜题接口对题干很敏感，注入的上下文会显著降低它的匹配度，因此这里同时提供
:func:`strip_context`，供查询层在调用搜题前把注入块整段剥掉。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, Optional

import yaml

from logger import get

logger = get(__name__)

# 注入块的边界标记。用成对标记而不是单前缀，是为了让剥离函数在正文里出现
# 「课程背景」等字样时也不会误删题干内容。
HEADER = "【课程操作手册】"
FOOTER = "【/课程操作手册】"
# 与 quiz.py 共用同一套课程背景前缀格式
COURSE_PREFIX_RE = re.compile(r"^【课程背景：[^】]*】\s*")
BLOCK_RE = re.compile(
    re.escape(HEADER) + r"[\s\S]*?" + re.escape(FOOTER) + r"\s*"
)

# 选项强证据匹配时的「词边界」字符集：选项两侧紧邻这些字符说明它只是更长
# 标识符的一部分（如 1000 出现在 10000 里、log 出现在 log4j2 里），不算命中
_TOKEN_EDGE = "0-9A-Za-z_.\\-"


# 一级证据的「赋值」触发词：配置文件里的 `= 1000`，以及讲义叙述里的
# 「本课程调整为 1000」。手工知识库是自然语言写的，只认等号会全部判不中。
_ASSIGN_HINTS = "调整为|设置为|改为|实际为|配置为|取值为|设为|写为"
# 「默认值」触发词：题干问默认值时，结论要反过来取这一档
_DEFAULT_HINTS = "默认|缺省"

# 场景词：同一节讲义里常有「测试场景」「本地归档场景」两套组件组合，取值完全
# 不同。题干锁定某个场景时，讲义里别的场景的取值不能当证据——实测第 43 节
# 「本地归档场景使用的 Channel」被通用选型常识判成 memory，正解是 file。
# 只收真正用于区分实验场景的词，像「本地」「实时」这类几乎每题都出现，加进来
# 会把正常证据误删。
_SCENE_WORDS = ("测试", "归档", "生产", "单节点")
# 分句分隔符：先按句号/分号切句，再按逗号切子句，让每个分句只承载一个场景
_CLAUSE_SPLIT_RE = re.compile(r"[。；;！!？?\n，,]+")


def _assigned_value(corpus: str, token: str) -> bool:
    """判断 token 是否以「赋值 / 调整后取值」的形式出现。

    讲义里同一个数常同时出现两次：``capacity 默认 100，本课程调整为 1000``。
    只看「是否出现」会让 100 与 1000 同时命中而无法判定；``= 1000`` 或
    ``调整为 1000`` 才是这份配置真正采用的值，用它做一级证据。

    Args:
        corpus: 命中条目正文。
        token: 选项文本。

    Returns:
        bool: 紧跟等号/冒号或调整类动词出现时返回 True。
    """
    compact_token = re.sub(r"\s+", "", str(token or ""))
    if len(compact_token) < 1:
        return False
    compact = re.sub(r"\s+", "", str(corpus or ""))
    pattern = (
        rf"(?:[=＝:：]|{_ASSIGN_HINTS})"
        + re.escape(compact_token)
        + f"(?![{_TOKEN_EDGE}])"
    )
    return re.search(pattern, compact, re.IGNORECASE) is not None


def _default_value(corpus: str, token: str) -> bool:
    """判断 token 是否以「默认值」的形式出现。

    题干问「默认是多少」时，讲义里「调整为 1000」那半句反而不能用，必须取
    「默认 100」。这一档证据只在题干本身提到默认/缺省时启用。

    Args:
        corpus: 命中条目正文。
        token: 选项文本。

    Returns:
        bool: 紧跟「默认/缺省」出现时返回 True。
    """
    compact_token = re.sub(r"\s+", "", str(token or ""))
    if len(compact_token) < 1:
        return False
    compact = re.sub(r"\s+", "", str(corpus or ""))
    pattern = (
        rf"(?:{_DEFAULT_HINTS})"
        + re.escape(compact_token)
        + f"(?![{_TOKEN_EDGE}])"
    )
    return re.search(pattern, compact, re.IGNORECASE) is not None


def _squash(text: str) -> str:
    """把连续空白压成单个空格并去首尾空白。

    讲义 OCR 结果的缩进与换行不稳定，匹配前统一空白形态，避免同一句话因为
    多个空格或换行而匹配失败。

    Args:
        text: 原始文本。

    Returns:
        str: 归一化后的文本。
    """
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _scene_words(text: str) -> set[str]:
    """提取文本中出现的场景词。

    场景词是讲义里用来区分实验场景的少数几个词（测试 / 归档 / 生产 / 单节点）。
    题干有场景词说明这道题锁定在某套配置上，讲义里另一套配置的取值不能拿来
    当证据。

    Args:
        text: 题干或讲义正文。

    Returns:
        set[str]: 命中的场景词集合；没有场景词时为空集。
    """
    low = str(text or "")
    return {word for word in _SCENE_WORDS if word in low}


def _scope_corpus(question: str, corpus: str) -> str:
    """按题干场景词剔除讲义里属于其它场景的分句。

    同一节讲义常把两套配置写在一起（``测试场景用 memory``、
    ``本地归档场景用 file``）。只按「选项是否出现」匹配时，两套配置会同时
    命中，题目问归档却判成 memory——第 43 节第 4 题就是这样丢掉 5.8 分。

    因此把正文切成子句，逐个看子句自带哪些场景词：子句有场景词且与题干场景
    没有交集，说明它描述的是另一套配置，直接剔除。没有场景词的子句（通用
    选型说明、命令、参数）保留——它们不含场景归属，剔除会丢证据。

    Args:
        question: 裸题干，用于提取场景词。
        corpus: 已拼好的讲义正文。

    Returns:
        str: 过滤后的正文；题干没有场景词时原样返回。
    """
    wanted = _scene_words(question)
    if not wanted or not corpus:
        return corpus
    kept: list[str] = []
    for raw in _CLAUSE_SPLIT_RE.split(str(corpus)):
        clause = raw.strip()
        if not clause:
            continue
        scenes = _scene_words(clause)
        if scenes and not (scenes & wanted):
            continue
        kept.append(clause)
    return _squash("；".join(kept))


def _contains_token(corpus: str, token: str) -> bool:
    """判断 token 是否作为独立词出现在 corpus 里。

    先去掉所有空白再匹配（OCR 常在中文与英文之间插入空格），并用词边界排除
    「只是更长标识符的一部分」的情况。宁可漏判也不误判：漏判会退回投票，
    误判会直接写错答案。

    Args:
        corpus: 被检索的文本（通常是命中的讲义条目正文）。
        token: 待查的选项文本。

    Returns:
        bool: 作为独立词出现时返回 True。
    """
    compact_token = re.sub(r"\s+", "", str(token or ""))
    if len(compact_token) < 2:
        return False
    compact = re.sub(r"\s+", "", str(corpus or ""))
    if not compact:
        return False
    pattern = (
        f"(?<![{_TOKEN_EDGE}])" + re.escape(compact_token) + f"(?![{_TOKEN_EDGE}])"
    )
    return re.search(pattern, compact, re.IGNORECASE) is not None


class NotesMatch(NamedTuple):
    """讲义直判的结论。

    证据分强弱两档，调用方据此决定它能否压过模型投票：

    * 强证据 = 题干场景词锁定了本节某一套配置，且讲义以「赋值 / 调整」形式
      写出了该取值（``a3.channels.c3.type = file``）。这等于讲义原文明确
      给了答案，按「知识库优先于模型」的规则可以直接覆盖投票。
    * 弱证据 = 选项只是在讲义里出现过（``用 logger Sink 测试``）。单靠它压过
      两个模型的一致结论会连错题——第 43 节曾把两票一致的 C 改成 B。

    Attributes:
        value: 命中的选项值，如 ``"B"``。
        topic: 依据条目主题，写日志与报告用。
        strong: 是否为强证据。
    """

    value: str
    topic: str
    strong: bool


@dataclass(frozen=True)
class CourseNote:
    """一条课程操作手册知识。

    Attributes:
        topic: 主题名，仅用于日志与拼装后的小标题。
        keywords: 区分性关键词；只用本题库特有的说法，避免「Flume」这种每题
            都出现的通用词把无关条目全部检索出来。
        content: 知识正文，描述本课程的实际约定。
        section: 所属节的 id；空串表示全课程通用的条目。讲义采集产物按节写入，
            手工库里的操作细节也应当标注所属节——实测不标会把任务四的
            「logger」注入到任务五的题里，直接把正确答案改错。
    """

    topic: str
    keywords: tuple[str, ...]
    content: str
    section: str = ""


@dataclass(frozen=True)
class CourseNotes:
    """一份课程知识库。

    Attributes:
        course: 课程名，用于注入时的背景提示。
        notes: 知识条目列表，保持 YAML 中的顺序（同分时的稳定次序）。
    """

    course: str
    notes: tuple[CourseNote, ...]

    def _pool(self, section: str = "") -> tuple[CourseNote, ...]:
        """按节筛选候选条目，避免别的任务的讲义污染本题。

        学习通每一节的讲义只描述本节的操作，拿别的节的条目来作答几乎必然出错：
        实测第 43 节的「模拟日志用什么命令」被任务四的「手动生成测试日志用
        logger」命中，两路模型一致的正确答案反而被覆盖成错的。

        因此当前节有专属条目时，只用「本节条目 + 无节归属的通用条目」；本节还
        没采集过讲义（无专属条目）时只用通用条目——别的节的条目哪怕关键词命中
        得再好，描述的都是另一套实验配置，拿来注入只会把模型往错的方向推。宁
        可少注入，不可注错。

        Args:
            section: 当前节 id；为空串表示不做节过滤。

        Returns:
            tuple[CourseNote, ...]: 参与检索的条目，本节条目排在前面以保证同分优先；
            本节无专属条目时只返回通用条目，可能为空。
        """
        sec = str(section or "").strip()
        if not sec or not self.notes:
            return self.notes
        generic = tuple(n for n in self.notes if not str(n.section or "").strip())
        scoped = tuple(n for n in self.notes if str(n.section or "").strip() == sec)
        if not scoped:
            return generic
        return scoped + generic

    def relevant(
        self, question: str, top_k: int = 3, section: str = ""
    ) -> list[CourseNote]:
        """按题干命中关键词的条目数挑选最相关的知识。

        评分用「命中的不同关键词个数」而不是覆盖率：条目里的关键词长度差异
        很大（既有「版本」也有「flume-ng: command not found」），按覆盖率会让
        关键词写得多的条目吃亏。命中数相同则保持 YAML 顺序，保证同一题每次
        注入的内容一致——三路查询必须拿到完全相同的题干才可比。

        Args:
            question: 裸题干（可含选项），用于与关键词做子串匹配。
            top_k: 最多返回几条；小于等于 0 时返回空列表。
            section: 当前节 id，用于把检索范围收窄到本节；空串不过滤。

        Returns:
            list[CourseNote]: 按命中数降序排列的相关条目；无命中时返回空列表。
        """
        if top_k <= 0:
            return []
        pool = self._pool(section)
        if not pool:
            return []
        low = str(question or "").casefold()
        scored: list[tuple[int, int, CourseNote]] = []
        for idx, note in enumerate(pool):
            hits = sum(
                1
                for kw in note.keywords
                if kw and str(kw).casefold() in low
            )
            if hits:
                scored.append((hits, idx, note))
        scored.sort(key=lambda item: (-item[0], item[1]))
        picked = [item[2] for item in scored[:top_k]]
        if scored:
            logger.info(
                "课程知识命中 %d 条（取 %d 条）：%s",
                len(scored),
                len(picked),
                "/".join(n.topic for n in picked),
            )
        return picked

    def context_for(
        self,
        question: str,
        course_hint: str = "",
        top_k: int = 3,
        section: str = "",
    ) -> str:
        """拼装注入块：课程背景 + 相关手册条目。

        没有命中任何条目时只保留课程背景（与改造前行为一致），避免把整个知识
        库塞进每道题里既浪费 token 又干扰模型判断。

        块内声明必须写得足够硬：课程讲义是唯一事实来源，模型凭通用知识（或凭
        训练语料里别家公司的安装版本）覆盖讲义值是实测中最常见的失分原因。

        Args:
            question: 裸题干。
            course_hint: 课程名；为空时用知识库自带的 course 字段。
            top_k: 最多注入几条知识。
            section: 当前节 id，用于把检索范围收窄到本节；空串不过滤。

        Returns:
            str: 拼好的上下文文本；无任何上下文时返回空串。
        """
        picked = self.relevant(question, top_k=top_k, section=section)
        parts: list[str] = []
        hint = str(course_hint or self.course or "").strip()
        if hint:
            parts.append(f"【课程背景：{hint}】")
        if picked:
            lines = [f"- 【{n.topic}】{n.content.strip()}" for n in picked]
            parts.append(
                HEADER
                + "\n（以下为本课程讲义原文要点。它与通用知识不一致时，"
                + "必须以课程约定为准；凡涉及具体数值、命令、文件名、版本号，"
                + "只采用讲义里的写法，不得用通用知识替换）\n"
                + "\n".join(lines)
                + "\n"
                + FOOTER
            )
        return "\n".join(parts)

    def match_options(
        self,
        question: str,
        options: list[tuple[str, str]],
        top_k: int = 3,
        min_len: int = 2,
        section: str = "",
    ) -> Optional[tuple[str, str]]:
        """用命中的讲义条目对选项做「唯一强匹配」，命中则直接判定答案。

        这是「模型答案与知识库冲突时以知识库为准」的落地方式，但它的可信度只
        相当于「一条关键词证据」，低于两个独立模型的一致结论。因此调用方必须
        只在投票没形成两票时用它仲裁——实测让它凌驾于两票之上会连续改错题。

        证据分两级，因为讲义里同一个数值常出现两次——一次是默认值，一次是实际
        写入配置的值（``capacity 默认 100，本课程调整为 1000``）。一级证据是
        「赋值 / 调整」形式（``= 1000``、``调整为 1000``）；题干本身问「默认值」
        时两档对调，改为认「默认 100」。二级证据是选项以独立词出现在正文里。

        一级恰好命中一个就用它；一级命中多个说明讲义里有多处取值，无法判断题目
        问的是哪一个，退回投票；一级没有命中时才看二级，且同样要求唯一。

        匹配前先做场景消歧：题干出现「测试 / 归档 / 生产 / 单节点」这类场景词时，
        剔除讲义里明确属于其它场景的分句，避免同一节的两套配置互相污染（问归档
        却被测试场景的 memory 命中）。

        判断题不走这条路：它的选项文本是「正确/错误」，在讲义里几乎必然出现，
        没有区分度。

        Args:
            question: 裸题干（用于检索相关条目）。
            options: ``[(选项值, 选项文本)]``，如 ``[("A", "1.9.0"), ("B", "1.11.0")]``。
            top_k: 参与匹配的条目数。
            min_len: 选项文本最短长度；过短的选项（如「1」「A」）不参与匹配。
            section: 当前节 id，用于把匹配范围收窄到本节；空串不过滤。

        Returns:
            Optional[NotesMatch]: 命中的选项、依据条目与证据强弱；无唯一命中时返回 None。
        """
        picked = self.relevant(question, top_k=top_k, section=section)
        if not picked or not options:
            return None
        corpus = _squash(" ".join(n.content for n in picked))
        if not corpus:
            return None
        # 同一节常写两套配置（测试场景 memory、归档场景 file）。题干带场景词时
        # 先把别套配置的分句剔掉，否则两套取值会同时命中，归档题被判成 memory。
        corpus = _scope_corpus(question, corpus)
        if not corpus:
            logger.info("按场景词过滤后讲义没有可用分句，不做直判，交投票")
            return None

        # 分两级收集证据：赋值/调整形式（capacity = 1000、本课程调整为 1000）是
        # 一级，普通出现是二级。讲义里同一个数常出现两次（默认值 + 实际取值），
        # 只有一级证据能区分；题干问「默认值」时把两档对调。
        asks_default = any(hint in str(question or "") for hint in _DEFAULT_HINTS)
        primary_hits: list[tuple[str, str]] = []
        weak_hits: list[tuple[str, str]] = []
        for value, text in options:
            norm = _squash(str(text or "")).strip("。，,.;；:：、")
            if len(norm) < min_len:
                continue
            if not _contains_token(corpus, norm):
                continue
            topic = ""
            for note in picked:
                if _contains_token(_squash(note.content), norm):
                    topic = note.topic
                    break
            primary = (
                _default_value(corpus, norm) if asks_default else _assigned_value(corpus, norm)
            )
            if primary:
                primary_hits.append((value, topic))
            else:
                weak_hits.append((value, topic))

        if len(primary_hits) == 1:
            value, topic = primary_hits[0]
            logger.info("讲义强证据命中选项 %s（赋值形式，依据：%s）", value, topic)
            return NotesMatch(value=value, topic=topic, strong=True)
        if len(primary_hits) > 1:
            logger.info(
                "讲义有多个赋值命中（%s），不做直判，交投票",
                "/".join(v for v, _ in primary_hits),
            )
            return None
        if len(weak_hits) == 1:
            value, topic = weak_hits[0]
            logger.info("讲义弱证据命中选项 %s（依据：%s）", value, topic)
            return NotesMatch(value=value, topic=topic, strong=False)
        if weak_hits:
            logger.info(
                "讲义命中多个选项（%s），不做直判，交投票",
                "/".join(v for v, _ in weak_hits),
            )
        return None


def load(path: str | Path) -> CourseNotes:
    """加载课程知识库 YAML。

    文件不存在或格式损坏时返回空库而不是抛异常：知识注入是增强项，不该因为
    一份可选的 Markdown/YAML 写错就阻断整套答题流程。

    Args:
        path: YAML 文件路径。

    Returns:
        CourseNotes: 解析后的知识库；不可用时返回空的 CourseNotes。
    """
    p = Path(path)
    if not p.exists():
        logger.warning("课程知识库不存在：%s，跳过知识注入", path)
        return CourseNotes(course="", notes=())
    try:
        with p.open("r", encoding="utf-8") as f:
            data: dict[str, Any] = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("课程知识库读取失败（%s），跳过知识注入", exc)
        return CourseNotes(course="", notes=())

    notes: list[CourseNote] = []
    for item in data.get("notes") or []:
        if not isinstance(item, dict):
            continue
        topic = str(item.get("topic") or "").strip()
        content = str(item.get("content") or "").strip()
        if not topic or not content:
            continue
        raw_kw = item.get("keywords") or []
        keywords = tuple(
            str(k).strip() for k in raw_kw if str(k).strip()
        )
        notes.append(
            CourseNote(
                topic=topic,
                keywords=keywords,
                content=content,
                section=str(item.get("section") or "").strip(),
            )
        )
    logger.info("课程知识库加载完成：%s，%d 条", p.name, len(notes))
    return CourseNotes(course=str(data.get("course") or "").strip(), notes=tuple(notes))


def load_many(paths: list[str | Path]) -> CourseNotes:
    """按顺序合并多个知识库文件。

    典型用法是「手工维护的课程约定 + 自动采集的讲义要点」两份：手工库在前，
    因为它是针对失分题精修过的，命中数相同时应当优先被选中。按 content 去重，
    避免同一事实被重复注入占满 top_k。

    Args:
        paths: 知识库文件路径列表，顺序决定同分时的优先级。

    Returns:
        CourseNotes: 合并后的知识库；全部不可用时返回空库。
    """
    course = ""
    merged: list[CourseNote] = []
    seen: set[str] = set()
    for path in paths:
        kb = load(path)
        if not course and kb.course:
            course = kb.course
        for note in kb.notes:
            if note.content in seen:
                continue
            seen.add(note.content)
            merged.append(note)
    if len(merged) > 1:
        logger.info("知识库合并完成：%d 条（来自 %d 个文件）", len(merged), len(paths))
    return CourseNotes(course=course, notes=tuple(merged))


def strip_context(text: str) -> str:
    """剥掉注入的课程上下文，只留裸题干。

    搜题接口对带前缀或带选项的题干会返回无关题（实测匹配度 0.09–0.50），因此
    必须还原成裸题干再查。这里同时剥掉课程背景行与手册块；用成对标记定位手册
    块，正文里出现「课程背景」字样时不会误删。

    Args:
        text: 含注入上下文的题干。

    Returns:
        str: 去空白后的裸题干；没有上下文时原样返回。
    """
    cleaned = str(text or "").strip()
    cleaned = BLOCK_RE.sub("", cleaned)
    cleaned = COURSE_PREFIX_RE.sub("", cleaned)
    return cleaned.strip()
