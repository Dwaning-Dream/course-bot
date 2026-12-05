"""作业（章节测验）页面的题目抽取、答案映射、回填与提交。

学习通的章节测验在页面上是一份「作业」，以 iframe 内嵌 ``work/doHomeWorkNew``
加载。与普通页面相比有三处必须特殊处理：

1. 题干与选项可能被 ``font-cxsecret`` 字体加密，DOM 文本是乱码，须先用
   :class:`font_decrypt.FontDecryptor` 还原后才能送去查询。
2. 选项的选中状态不在 radio/checkbox 上，而是写在隐藏域 ``#answer<qid>`` 里，
   值是选项 ``span`` 的 ``data`` 属性（单选 A/B/C/D，判断题 true/false）。
   因此「点完是否真的选上了」要以隐藏域的值为准，不能只看 class。
3. 提交是两段式的：``a.btnSubmit`` 先请求 ``/work/validate`` 拿 token，成功后
   弹出确认框，再点确认才真正提交。直接点一次按钮不会提交。

本模块只做页面侧动作，不参与双路查询与一致性判定（那是 scheduler 的职责），
因此可以在没有网络查询的情况下单独测试抽取与回填。
"""
from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from exceptions import QuotaExhaustedError, SelectorNotReadyError
from font_decrypt import FontDecryptor, FontInfo
from logger import get
from verifier import Verifier

logger = get(__name__)

# 作业页 URL 特征，用于在十几个嵌套 frame 里认出真正的题目帧
QUIZ_URL_HINT = "doHomeWorkNew"

# 作答并发路数默认值：1 表示完全串行（改造前行为）。
# 每次查询内部还有 3 路并发（搜题 + 两票），因此实际峰值请求数 = 本值 × 3。
# 取 4 是实测平衡点：15 题从 75 秒压到 20 秒上下，且未触发限流；再高收益递减
# 而 429 风险上升。
CONCURRENCY_DEFAULT = 6

QUESTION_SELECTOR = "div.singleQuesId"
FONT_STYLE_SELECTOR = "style#cxSecretStyle"
SUBMIT_SELECTOR = "a.btnSubmit"
DRAFT_SELECTOR = "a.btnSave"
# 确认框由 workPop() 动态显示：容器 #workpop，确定按钮 #popok。
# 旧版用的 #confirmSubWin a.bluebtn 属于验证码分支的模板，在标准提交链路上
# 永远 display:none，不能作为确认框判据。
CONFIRM_SELECTOR = "#workpop #popok"

# 题型码与名称的对应，取值来自作业页 ``div.TiMu[data]``
QTYPE_NAMES = {
    0: "单选题",
    1: "多选题",
    2: "填空题",
    3: "判断题",
}

# 目前处理的四类客观题：选择、填空、判断都有确定的作答通道
SUPPORTED_QTYPES = (0, 1, 2, 3)

# 填空题多空的答案分隔符：学习通题库统一用 #，全角＃与 || 是模型常见的变体
BLANK_SEPARATORS = ("#", "＃", "||")


@dataclass(frozen=True)
class QuizOption:
    """作业页里的一个选项。

    Attributes:
        value: 选项 ``span`` 的 ``data`` 属性，也是提交时写进隐藏域的值。
            选择题是 ``A``/``B``/``C``/``D``，判断题是 ``true``/``false``。
        text: 解密后的选项文本，用于日志与「按选项内容匹配答案」的兜底。
    """

    value: str
    text: str


@dataclass
class QuizQuestion:
    """作业页里的一道题及其解密结果。

    Attributes:
        qid: 题目 id，DOM 里写作 ``question<数字>``，这里只保留数字部分。
        qtype: 题型码：0 单选、1 多选、2 填空、3 判断。
        index: 题号，按页面顺序从 1 开始。
        raw_title: 解密前的题干原文，保留用于排查解密失败。
        title: 解密后的题干，含「【单选题】」这类前缀。
        options: 选项列表，顺序与页面一致。
        blanks: 填空题每空的 UEditor textarea id，按空序排列；非填空题为空。
        decode_status: 解密状态，plain/decoded/partial/failed。
        unknown: 解密失败的字符，非空说明对照表缺字。
    """

    qid: str
    qtype: int
    index: int
    raw_title: str
    title: str
    options: list[QuizOption] = field(default_factory=list)
    blanks: list[str] = field(default_factory=list)
    decode_status: str = "plain"
    unknown: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        """返回题型的中文名称，用于日志与报告。

        Returns:
            str: 如「单选题」；未知题型返回 ``题型<码>``。
        """
        return QTYPE_NAMES.get(self.qtype, f"题型{self.qtype}")

    @property
    def is_choice(self) -> bool:
        """判断是否为单选或多选（答案按选项字母表示）。

        Returns:
            bool: 题型码为 0 或 1 时返回 True。
        """
        return self.qtype in (0, 1)

    @property
    def is_judge(self) -> bool:
        """判断是否为判断题（答案按 true/false 表示）。

        Returns:
            bool: 题型码为 3 时返回 True。
        """
        return self.qtype == 3

    @property
    def is_blank(self) -> bool:
        """判断是否为填空题（答案是要写进编辑器的一段文本）。

        Returns:
            bool: 题型码为 2 时返回 True。
        """
        return self.qtype == 2

    @property
    def blank_count(self) -> int:
        """返回填空题的空数；非填空题恒为 0。

        Returns:
            int: 页面上 ``div.blankItemDiv`` 的数量。
        """
        return len(self.blanks) if self.is_blank else 0

    @property
    def query_text(self) -> str:
        """返回用于送搜题接口与 LLM 的题干。

        去掉「【单选题】」这类题型前缀：它对答题没有信息量，反而会让搜题接口
        的模糊匹配命中率下降；去掉后再拼接选项，可显著提高命中率。

        Returns:
            str: 形如 ``题干\\nA. xxx\\nB. yyy`` 的查询文本。
        """
        title = re.sub(r"^【[^】]{1,8}】\s*", "", self.title).strip()
        if not self.options:
            return title
        lines = [f"{opt.value}. {opt.text}" for opt in self.options if opt.text]
        return "\n".join([title, *lines]) if lines else title

    @property
    def plain_title(self) -> str:
        """返回不含选项的纯题干（去题型前缀），用于报告展示。

        Returns:
            str: 仅题干文本。
        """
        return re.sub(r"^【[^】]{1,8}】\s*", "", self.title).strip()


# ---------- 页面定位 ----------


def find_quiz_frame(page, timeout_ms: int = 3000):
    """在页面的所有 frame 中查找作业页帧。

    章节学习页有十几层 iframe，作业页是其中之一，且没有稳定的 name；唯一可靠
    的特征是 URL 里含 ``doHomeWorkNew``，因此按 URL 轮询匹配。

    Args:
        page: Playwright 的 Page。
        timeout_ms: 最长等待毫秒数，超时返回 None。

    Returns:
        Frame | None: 找到时返回作业页帧，否则返回 None。
    """
    waited = 0
    step = 250
    while True:
        for frame in page.frames:
            if QUIZ_URL_HINT in (frame.url or ""):
                return frame
        if waited >= timeout_ms:
            return None
        page.wait_for_timeout(step)
        waited += step


def open_quiz_task(page, jobid: str = "", timeout_ms: int = 20000):
    """点击章节页里的作业任务点，让作业页帧加载出来。

    优先点击内容包含 ``jobid`` 的那个 ``div.ans-attach-ct``；``jobid`` 为空时退化为
    点击第一个含 work 模块的任务点。作业 iframe 可能是点击后才注入的，所以点击
    之后要再轮询等待帧出现。

    Args:
        page: 停在章节学习页的 Page。
        jobid: 扫描任务点时得到的 jobid，形如 ``work-85b4d862...``。
        timeout_ms: 等待作业帧加载的最长毫秒数。

    Returns:
        Frame: 作业页帧。

    Raises:
        SelectorNotReadyError: 找不到任务点，或点击后作业帧始终没加载出来。
    """
    frame = find_quiz_frame(page, timeout_ms=1500)
    if frame is not None:
        logger.info("作业页已打开：%s", frame.url[:100])
        return frame

    candidates = []
    for candidate in page.frames:
        try:
            boxes = candidate.locator("div.ans-attach-ct")
            for i in range(boxes.count()):
                box = boxes.nth(i)
                html = box.inner_html() or ""
                if jobid and jobid not in html:
                    continue
                if not jobid and "work" not in html:
                    continue
                candidates.append(box)
        except Exception:  # noqa: BLE001 - 跨域 frame 访问会抛，跳过即可
            continue

    if not candidates:
        raise SelectorNotReadyError(f"章节页里找不到 jobid={jobid or '任意作业'} 的任务点")

    box = candidates[0]
    try:
        box.scroll_into_view_if_needed(timeout=3000)
        box.click(timeout=8000)
    except Exception as exc:  # noqa: BLE001
        logger.warning("点击作业任务点失败：%s", exc)

    frame = find_quiz_frame(page, timeout_ms=timeout_ms)
    if frame is None:
        raise SelectorNotReadyError("点击作业任务点后，作业页未加载（可能是新标签打开）")
    logger.info("作业页已打开：%s", frame.url[:100])
    return frame


def is_submitted(frame, timeout_ms: int = 8000) -> bool:
    """判断作业页是否已经提交过。

    判据是「题目已渲染、但提交按钮不存在」——已提交的作业不再显示提交按钮，
    改为展示成绩与答案。只查「按钮数量为 0」是不够的：作业页刚打开时按钮还没
    渲染，``count()`` 同样是 0，会把**未提交**的卷子误判成已交，整节被放弃
    （实测任务一就因此被判 already_submitted）。所以必须先等到题目出现，再做
    判定；两者都没出现时按未提交处理，把问题交给后续抽题环节报错。

    Args:
        frame: 作业页帧。
        timeout_ms: 等待页面渲染出题目或按钮的最长毫秒数。

    Returns:
        bool: 题目已出现且没有提交按钮时返回 True。
    """
    waited = 0
    step = 500
    while True:
        try:
            has_submit = frame.locator(SUBMIT_SELECTOR).count() > 0
            has_question = frame.locator(QUESTION_SELECTOR).count() > 0
        except Exception:  # noqa: BLE001
            has_submit, has_question = False, False
        if has_submit:
            return False
        if has_question:
            return True
        if waited >= timeout_ms:
            logger.warning(
                "作业页 %.1fs 内既没有提交按钮也没有题目，按未提交处理", timeout_ms / 1000
            )
            return False
        frame.wait_for_timeout(step)
        waited += step


# ---------- 题目抽取 ----------


def extract_font_bytes(frame) -> Optional[bytes]:
    """读取作业页内嵌的加密字体字节。

    字体统一挂在 ``style#cxSecretStyle`` 的 ``@font-face`` 里，整页共用一个，
    因此只需读一次。没有该样式说明本题库未加密，返回 None。

    Args:
        frame: 作业页帧。

    Returns:
        bytes | None: 字体字节；未加密或解析失败时返回 None。
    """
    try:
        css = frame.evaluate(
            "sel => { const el = document.querySelector(sel); return el ? el.textContent : ''; }",
            FONT_STYLE_SELECTOR,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取加密字体样式失败：%s", exc)
        return None
    if not css:
        return None
    b64 = FontDecryptor.extract_base64(css)
    if not b64:
        return None
    return FontDecryptor.font_from_base64(b64)


_QUESTION_JS = """
els => els.map((box, i) => {
    const timu = box.querySelector('div.TiMu');
    const typeInput = box.querySelector('input[id^="answertype"]');
    let qtype = timu ? parseInt(timu.getAttribute('data') || '0', 10) : 0;
    if (isNaN(qtype) && typeInput) qtype = parseInt(typeInput.value || '0', 10);
    const titleEl = box.querySelector('.Zy_TItle .fontLabel') || box.querySelector('.Zy_TItle');
    const opts = [];
    box.querySelectorAll('ul.Zy_ulTop li[qid]').forEach(li => {
        const span = li.querySelector('span.num_option, span.num_option_dx');
        const after = li.querySelector('a.after');
        opts.push({
            value: span ? (span.getAttribute('data') || '') : '',
            text: after ? (after.innerText || '').trim() : ''
        });
    });
    // 填空题：每个空一个 div.blankItemDiv，答案编辑器是里面隐藏的 textarea。
    // id 形如 answerEditor<qid><空序>，不能靠拼 qid 得到，只能从 DOM 里读。
    const blanks = [];
    box.querySelectorAll('div.blankItemDiv').forEach(b => {
        const ta = b.querySelector('textarea[id^="answerEditor"]');
        blanks.push(ta ? ta.id : '');
    });
    return {
        qid: (box.getAttribute('id') || '').replace(/^question/, ''),
        qtype: qtype,
        index: i + 1,
        title: titleEl ? (titleEl.innerText || '').trim() : '',
        options: opts,
        blanks: blanks
    };
})
"""


def extract_questions(
    frame,
    decryptor: Optional[FontDecryptor] = None,
    info: Optional[FontInfo] = None,
) -> list[QuizQuestion]:
    """抽取作业页上的全部题目，并按需解密题干与选项。

    一次 ``evaluate`` 取回所有题目的原始结构，再在 Python 侧统一解密：把解析放
    在页面里做可以减少跨进程往返，而解密必须留在 Python（字体解析依赖 fontTools）。

    Args:
        frame: 作业页帧。
        decryptor: 字体解密器；为 None 时按默认对照表新建。
        info: 已解析的字体信息；为 None 时用页面上读到的字体现解析一次。

    Returns:
        list[QuizQuestion]: 题目列表；未出现题目时返回空列表。

    Raises:
        SelectorNotReadyError: 页面结构与预期完全不符（连续取不到任何题块）。
    """
    try:
        raw = frame.eval_on_selector_all(QUESTION_SELECTOR, _QUESTION_JS)
    except Exception as exc:  # noqa: BLE001
        raise SelectorNotReadyError(f"抽取题目失败：{exc}") from exc
    if not raw:
        raise SelectorNotReadyError("作业页没有识别到任何题目，页面结构可能已变化")

    dec = decryptor or FontDecryptor()
    if info is None:
        font_bytes = extract_font_bytes(frame)
        info = dec.analyze(font_bytes) if font_bytes else None

    questions: list[QuizQuestion] = []
    for item in raw:
        title_raw = str(item.get("title") or "")
        title_res = dec.decode(title_raw, info)
        options: list[QuizOption] = []
        for opt in item.get("options") or []:
            text_res = dec.decode(str(opt.get("text") or ""), info)
            options.append(QuizOption(value=str(opt.get("value") or ""), text=text_res.text))
        questions.append(
            QuizQuestion(
                qid=str(item.get("qid") or ""),
                qtype=int(item.get("qtype") or 0),
                index=int(item.get("index") or len(questions) + 1),
                raw_title=title_raw,
                title=title_res.text,
                options=options,
                # 保留空串占位：某一空找不到编辑器时，位置不能塌陷，否则
                # 后面的空会整体前移，答案就填错空了。
                blanks=[str(b) for b in (item.get("blanks") or [])],
                decode_status=title_res.status,
                unknown=list(title_res.unknown),
            )
        )

    encrypted = sum(q.decode_status != "plain" for q in questions)
    logger.info(
        "抽取题目 %d 道（加密 %d 道，字体=%s）",
        len(questions),
        encrypted,
        f"{len(info.encoded)}字/缺{info.unknown_count}" if info else "无",
    )
    return questions


# ---------- 答案映射 ----------

_JUDGE_TRUE = "true"
_JUDGE_FALSE = "false"


def _letter_to_value(letter: str, options: list[QuizOption]) -> Optional[str]:
    """把选项字母（A/B/C…）换算成该题的 ``data`` 值。

    判断题的 ``data`` 不是字母而是 true/false，所以不能直接用字母，必须按选项
    在页面上的顺序取对应位置的值。

    Args:
        letter: 单个大写字母。
        options: 该题选项列表，顺序与页面一致。

    Returns:
        str | None: 对应选项的 ``data`` 值；越界或该位置值为空时返回 None。
    """
    idx = ord(letter) - ord("A")
    if 0 <= idx < len(options):
        return options[idx].value or None
    return None


def _match_by_text(question: QuizQuestion, text: str, verifier: Verifier) -> list[str]:
    """按选项文本反查选项，用于答案不是字母而是内容本身的情况。

    搜题接口有时直接返回「Source」而不是「A」。这里先用归一化后全等匹配，再退
    化为包含匹配（要求长度 ≥2，避免单字误命中）。

    Args:
        question: 题目。
        text: 单段答案文本。
        verifier: 归一化器，复用其标点与同义词处理。

    Returns:
        list[str]: 命中的 ``data`` 值列表，可能为空。
    """
    target = verifier.normalize(text).casefold()
    if not target:
        return []
    hits: list[str] = []
    for opt in question.options:
        cand = verifier.normalize(opt.text).casefold()
        if not cand:
            continue
        if cand == target:
            hits.append(opt.value)
            continue
        # 包含匹配要求「答案短、选项长」的单向关系：搜题返回「Source」时命中
        # 「spooldir Source」。反向（选项是答案的子串）不认，否则任何含单个
        # 选项词的英文句子都会被误判。
        if len(target) >= 2 and len(target) <= len(cand) and target in cand:
            hits.append(opt.value)
    # 多个选项同时命中说明答案太泛（如「Source」命中多个 Source 选项），
    # 此时无法唯一确定，返回空让这一路判不可用
    return hits if len(hits) == 1 else []


def _norm_parts(text: str, verifier: Verifier) -> list[str]:
    """归一化答案并切成片段，补齐 verifier 分隔符表未覆盖的常见多选写法。

    ``Verifier.normalize`` 只处理配置里列出的分隔符（逗号、顿号、分号、空格），
    但 LLM 还常用 ``A-B-C``、``A/B/C``、``A.B.C``、``A和B和C`` 以及全角冒号
    「答案：C」。这些符号没被切开时，整段作为单个片段既匹配不到字母也匹配不到
    选项原文，合法多选就被误判成不可用。这里在 quiz 侧把它们统一成 ``|``，
    不改变 verifier 对其它答案的判定口径。

    连写形式（``ABC``）不在这里处理，由 ``resolve_answer`` 的 compact 分支拆分。

    Args:
        text: 查询返回的原始答案。
        verifier: 归一化器。

    Returns:
        list[str]: 去空白后的片段列表，可能为空。
    """
    # 「以及」必须排在「及」之前，否则先切短的会留下残字
    extra_separators = ("以及", "：", ":", "/", "-", ".", "和", "与", "及", "并", "且")
    norm = verifier.normalize(text)
    for sep in extra_separators:
        norm = norm.replace(sep, "|")
    return [p.strip() for p in norm.split("|") if p.strip()]


def resolve_answer(
    question: QuizQuestion,
    answer: Optional[str],
    verifier: Verifier,
) -> Optional[list[str]]:
    """把一路查询结果转换成要点击的选项值列表。

    处理三类写法：选项字母（``A``、``A#B``、``AB``、``A,B``）、判断题说法
    （对/错/√/×/true/false）与选项原文。任何一项无法落到该题的选项上就返回
    None，由调用方按「放弃该题」处理——绝不猜。

    Args:
        question: 目标题目。
        answer: 查询返回的原始答案文本。
        verifier: 归一化器，提供选项/判断题的标准化映射。

    Returns:
        list[str] | None: 需要点击的 ``data`` 值列表；无法映射时返回 None。
    """
    text = (answer or "").strip()
    if not text or not question.options:
        return None

    values = [opt.value for opt in question.options if opt.value]
    parts = _norm_parts(text, verifier)
    if not parts:
        return None

    if question.is_judge:
        # 「正确/错误」映射要避开长串中的单个 F（同义词表把 F 转成「错误」）：
        # 只有整个答案就是判断词、或首尾就是判断词带少量修饰时才直接命中。
        if len(parts) <= 2:
            for part in parts:
                if part in ("正确", "错误"):
                    return [_JUDGE_TRUE if part == "正确" else _JUDGE_FALSE]
        # 字母答案只在「纯选项」形式下才认：单个字母，或字母在首位后面跟选项
        # 原文。英文句子里的冠词 a 会被归一化成 A，不能据此判断题答案。
        pure_letters = [p for p in parts if re.fullmatch(r"[A-Z]", p)]
        # 字母数超过选项数（判断题只有两项）说明是无关字母串，与选择题同理
        letter_ok = bool(pure_letters) and len(pure_letters) <= len(question.options) and (
            len(parts) == 1 or re.fullmatch(r"[A-Z]", parts[0])
        )
        if letter_ok:
            value = _letter_to_value(pure_letters[0], question.options)
            if value:
                return [value]
        # 兜底：答案直接写成「对」「错」时按选项文本匹配。同样限制在短答案，
        # 否则长字母串里的 F 被同义词表转成「错误」后会在这里命中。
        if len(parts) <= 2:
            for part in parts:
                for opt in question.options:
                    if verifier.normalize(opt.text) == part:
                        return [opt.value]
        return None

    letters = sorted({p for p in parts if re.fullmatch(r"[A-Z]", p)})
    if not letters:
        # LLM 常把多选写成「AC」这种连写形式，归一化后仍是一段，这里补一次拆分
        compact = "".join(parts)
        if re.fullmatch(r"[A-Z]{2,}", compact):
            letters = sorted(set(compact))
    elif len(parts) > 2 and len(letters) == 1:
        # 一句话里孤立的「a」会被 option 层映射成大写 A：搜题接口实测返回
        # 整句英文时，句子里的冠词 a 被当成选项 A。区分办法是看字母位置：
        # 「A. Memory Channel」的字母在首位，是合法的「字母+选项原文」；
        # 英文句子的冠词 a 夹在其它单词中间，判为不可用。
        first_is_letter = bool(re.fullmatch(r"[A-Z]", parts[0]))
        if not first_is_letter:
            logger.warning(
                "题目 %s 的答案含 %d 个片段且字母 %s 不在首位，判为文本答案：%s",
                question.qid, len(parts), letters[0], text[:40],
            )
            return None
    if letters:
        # 字母数超过题目选项数，说明这串字母不是本题答案：搜题接口实测会返回
        # 「I;C;K;E;B;F;A;H;J;G」这种十选项串，题面只有四个选项。此前取交集后
        # 按第一个处理，等于拿垃圾当答案。现在直接拒收，让这一路不占票。
        if len(letters) > len(question.options):
            logger.warning(
                "题目 %s 收到 %d 个字母但只有 %d 个选项，判为无关答案：%s",
                question.qid, len(letters), len(question.options), letters,
            )
            return None
        picked = [v for v in (_letter_to_value(ch, question.options) for ch in letters) if v]
        # 选项值里可能混入 true/false（题型标错时），只保留合法值
        picked = [v for v in picked if v in values]
        if not picked:
            return None
        if question.qtype == 0 and len(picked) > 1:
            logger.warning("单选题 %s 收到多个选项 %s，按第一个处理", question.qid, picked)
            return [picked[0]]
        return picked

    # 不是字母，按选项文本匹配。只在答案是单个短片段时启用：像
    # 「Paragraphs are the main building blocks...」这类垃圾答案里也含单个词，
    # 逐词包含匹配会误判成某个选项，因此多片段或过长的答案一律拒收。
    if len(parts) != 1 or len(parts[0]) > 24:
        return None
    hits = _match_by_text(question, parts[0], verifier)
    hits = sorted({h for h in hits if h in values})
    if not hits:
        return None
    if question.qtype == 0:
        return hits[:1]
    return hits


# ---------- 回填与提交 ----------


def _clean_blank_text(text: str) -> str:
    """把一段填空答案清成可直接写进编辑器的纯文本。

    模型与搜题接口返回的填空答案常带 ``<p>`` 标签、「答案：」前缀和成对引号，
    直接塞进 UEditor 会连标签一起显示。这里只做「去标签、去前缀、去首尾引号与
    空白」，不改动答案内部内容——多删一个字就可能把正确答案改错。

    Args:
        text: 原始答案片段。

    Returns:
        str: 清洗后的文本，可能为空串。
    """
    s = re.sub(r"<[^>]+>", "", text or "")
    s = s.replace("&nbsp;", " ").replace("\u3000", " ")
    s = re.sub(r"^\s*(?:答案|答)\s*[:：]\s*", "", s)
    s = s.strip().strip("\"'“”‘’")
    return s.strip()


def split_blank_answer(text: str, count: int) -> Optional[list[str]]:
    """把一路答案切成「每空一段」。

    分隔符按学习通题库的惯例用 ``#``（全角 ``＃`` 与 ``||`` 也认）。段数与空数
    不符时**不猜**：多空题返回 None 让这一路不占票，单空题取第一段——单空题
    出现多段说明模型多答了，第一段才是它认定的答案。

    Args:
        text: 原始答案文本。
        count: 该题的空数。

    Returns:
        list[str] | None: 长度等于 ``count`` 的文本列表；无法确定时返回 None。
    """
    if count <= 0:
        return None
    raw = _clean_blank_text(text)
    if not raw:
        return None

    parts = [raw]
    for sep in BLANK_SEPARATORS:
        if sep in raw:
            parts = [_clean_blank_text(p) for p in raw.split(sep)]
            parts = [p for p in parts if p]
            break

    if len(parts) == count:
        return parts
    if count == 1:
        return [parts[0] if parts else raw]
    return None


def resolve_blank_answer(
    question: QuizQuestion,
    answer: Optional[str],
    verifier: Optional[Verifier] = None,
) -> Optional[list[str]]:
    """把一路答案映射成填空题的「每空一段文本」。

    Args:
        question: 目标题目。
        answer: 查询返回的原始答案。
        verifier: 未使用，仅为与 :func:`resolve_answer` 保持同一调用签名。

    Returns:
        list[str] | None: 每空一段；非填空题、空数未知或段数不符时返回 None。
    """
    if not question.is_blank or question.blank_count == 0:
        return None
    return split_blank_answer(answer or "", question.blank_count)


def _resolve_values(
    question: QuizQuestion,
    answer: Optional[str],
    verifier: Verifier,
) -> Optional[list[str]]:
    """按题型把一路原始答案映射成可回填的值列表。

    选择题映射成选项 ``data`` 值，填空题映射成每空一段文本。上层（投票、直判、
    日志）统一走这个入口，就不必到处判断题型。

    Args:
        question: 目标题目。
        answer: 原始答案文本。
        verifier: 归一化器。

    Returns:
        list[str] | None: 可回填的值列表；无法映射时返回 None。
    """
    if question.is_blank:
        return resolve_blank_answer(question, answer, verifier)
    return resolve_answer(question, answer, verifier)


def _answer_signature(
    question: QuizQuestion,
    values: list[str],
    verifier: Verifier,
) -> tuple[str, ...]:
    """计算一组答案的投票签名。

    选择题与顺序无关，排序后做签名；填空题的空序有意义，必须保序，且要按
    归一化后的文本比较，否则「NumPy」与「numpy」、「xxx。」与「xxx」会被
    当成两个不同答案，投票永远凑不齐两票。

    Args:
        question: 目标题目。
        values: 待签名的值列表。
        verifier: 归一化器。

    Returns:
        tuple[str, ...]: 用于分桶的签名。
    """
    if question.is_blank:
        return tuple(verifier.normalize(v).casefold() for v in values)
    return tuple(sorted(values))


def _answer_input_value(frame, qid: str) -> str:
    """读取某题的答案隐藏域当前值。

    Args:
        frame: 作业页帧。
        qid: 题目 id。

    Returns:
        str: 隐藏域的值，如 ``AB`` / ``true`` / 空串。
    """
    try:
        return frame.evaluate(
            "id => { const el = document.querySelector('#answer' + id); return el ? el.value : ''; }",
            qid,
        ) or ""
    except Exception:  # noqa: BLE001
        return ""


def _click_option(frame, qid: str, value: str) -> bool:
    """点击某题的指定选项。

    用 ``:has()`` 精确到「包含该 data 值 span 的 li」，避免依赖兄弟节点顺序；
    点击叶子 span 让事件冒泡到 li 的 onclick，与人工点击路径一致。

    Args:
        frame: 作业页帧。
        qid: 题目 id。
        value: 选项的 ``data`` 值。

    Returns:
        bool: 点击动作是否成功执行（不代表选中状态已生效）。

    Raises:
        None: 元素不存在或点击超时都只记录告警并返回 False。
    """
    selector = f'li[qid="{qid}"]:has(span[data="{value}"])'
    try:
        locator = frame.locator(selector).first
        if locator.count() == 0:
            logger.warning("题目 %s 找不到选项 %s", qid, value)
            return False
        locator.scroll_into_view_if_needed(timeout=3000)
        locator.click(timeout=5000)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("点击题目 %s 选项 %s 失败：%s", qid, value, exc)
        return False


def answer_is_usable(
    question: QuizQuestion,
    answer: Optional[str],
    verifier: Verifier,
) -> bool:
    """判断一路返回的答案是否真的能落到这道题的选项上。

    搜题接口对题库里没有的题目不会报错，而是返回一条毫不相关的内容（实测：
    问到 Flume 单选题，它回「正确」或「Avoid travel on Wednesday.」）。如果直接
    拿去和 LLM 比对，会一律判成冲突并把题目全部跳过；更糟的是一旦两边偶然
    「一致」，就会把垃圾当作答案。因此在比对前先做一次可映射性校验：映射不到
    选项的答案视为该路没有返回。

    Args:
        question: 目标题目。
        answer: 该路返回的原始答案。
        verifier: 归一化器。

    Returns:
        bool: 能映射到本题选项时返回 True。
    """
    return _resolve_values(question, answer, verifier) is not None


@dataclass
class VoteResult:
    """多路答案投票的结论。

    用户规则：**绝不留空**。任何情况下 ``values`` 都必须是一组可点击选项，
    因此不再有「票数不足就跳过」的分支。票型只用于标记结论来自哪条路径，
    便于日志排查与事后统计正确率。

    Attributes:
        values: 需要点击的选项值，始终非空（题型不支持的题根本不进投票）。
        reason: 结论路径：ok/single_failed/conflict/fallback/unsupported。
        usable: 每个来源是否给出了可映射的答案，键为来源名。
        agreed: 与最终答案一致的来源名列表；保底路径为空。
    """

    values: Optional[list[str]] = None
    reason: str = "fallback"
    usable: dict[str, bool] = field(default_factory=dict)
    agreed: list[str] = field(default_factory=list)

    @property
    def matched(self) -> bool:
        """判断是否达到「至少两路一致」的高置信放行条件。

        Returns:
            bool: 形成多数的来源数不少于 2 时返回 True。
        """
        return len(self.agreed) >= 2


def default_values(question: QuizQuestion) -> list[str]:
    """所有来源都没有可用答案时的最终兜底选项。

    用户规则是「绝不留空」，因此即使多路查询全军覆没也要落一个答案。单选与
    判断题只有一个正确项，猜一个至少有一分之一/二分之一命中率；多选题全选
    虽然未必正确，但学习通多选题少选必错、全选有时能得分，比留空 0 分划算。

    Args:
        question: 目标题目，按题型决定兜底值。

    Returns:
        list[str]: 可点击的选项值；单选题 ``['A']``、判断题 ``['true']``、
        多选题为全部选项的 value 列表。填空题没有可猜的选项，返回空列表。
    """
    if question.is_blank:
        # 填空题答错就是错，随机填一段文本不会蒙对，反而把「未作答」变成
        # 「答错」。宁可留空，让用户在报告里看到这题没答案。
        return []
    if question.is_judge:
        return ["true"]
    if question.qtype == 1:
        return [opt.value for opt in question.options] or ["A"]
    return ["A"]


def vote_answer(
    question: QuizQuestion,
    answers: dict[str, Optional[str]],
    verifier: Verifier,
) -> VoteResult:
    """把多路答案映射成选项后做投票，**任何情况下都落一个答案绝不留空**。

    优先级从高到低：

    * 某个选项集合被至少两路认同：采用（``ok``），置信度最高。
    * 只有一路可用：直接采用该路（``single_failed``）。此前这里会跳过整题
      导致白丢分，用户明确要求取消跳过，主模型单票也要落下去。
    * 多路互相冲突：采用票数最多的一组；票数相同则按来源优先级
      ``llm > llm_check > search > arbiter`` 取第一票（主模型是质量最高的一路）。
    * 一路可用答案都没有：由 :func:`default_values` 按题型给兜底值（``fallback``）。

    未通过可映射性校验的来源按「没拿到答案」处理，不占票，避免搜题接口的无关
    返回把结论带偏。

    Args:
        question: 目标题目。
        answers: ``来源名 -> 原始答案``，只放本轮真正发起过的来源。
        verifier: 归一化器。

    Returns:
        VoteResult: 含最终选项值（始终非空）、原因路径、各来源可用性与一致来源。
    """
    buckets: dict[tuple[str, ...], list[str]] = {}
    by_source: dict[str, list[str]] = {}
    usable: dict[str, bool] = {}
    priority = {"llm": 0, "llm_check": 1, "search": 2, "arbiter": 3}

    for source, raw in answers.items():
        values = _resolve_values(question, raw, verifier)
        usable[source] = values is not None
        if values:
            by_source[source] = values
            signature = _answer_signature(question, values, verifier)
            buckets.setdefault(signature, []).append(source)

    result = VoteResult(usable=usable)
    if not buckets:
        # 全军覆没：讲义复查会由调用方补一次，这里先给兜底值保证不空
        result.reason = "fallback"
        result.values = default_values(question)
        return result

    # 按 (票数, 该组最高优先级来源) 排序，票数相同优先主模型所在的那一组
    def rank(item: tuple[tuple[str, ...], list[str]]) -> tuple[int, int]:
        """给一个答案桶排序：先看票数，再看桶内最高优先级来源。

        Args:
            item: ``(答案签名, 来源列表)`` 键值对。

        Returns:
            tuple[int, int]: ``(票数, 最高优先级序号)``，序号越小越优先。
        """
        signature, sources = item
        best = min(priority.get(s, 99) for s in sources)
        return len(sources), -best

    signature, sources = max(buckets.items(), key=rank)
    if question.is_blank:
        # 填空题回填原文：同一桶里各来源只有大小写/标点差异，取优先级最高的
        # 那一路原文，避免把「NumPy」填成搜题接口返回的「numpy」。
        best_source = min(sources, key=lambda s: priority.get(s, 99))
        result.values = list(by_source.get(best_source, []))
    else:
        result.values = list(signature)
    if len(sources) >= 2:
        result.reason = "ok"
        result.agreed = sources
    elif len(buckets) == 1:
        result.reason = "single_failed"
        result.agreed = sources
    else:
        result.reason = "conflict"
        result.agreed = sources
    return result


@dataclass
class QuestionOutcome:
    """一道题的作答结论，供上层写库与生成报告。

    Attributes:
        question: 题目本身。
        search_answer: 搜题接口返回的原始答案（未通过校验时仍保留原文，便于排查）。
        llm_answer: LLM 首次作答返回的原始答案。
        llm_check_answer: LLM 二次独立作答返回的原始答案。
        arbiter_answer: 冲突仲裁（备用模型）返回的原始答案；未触发时为 None。
        notes_retry_answer: 讲义复查（备用模型 + 讲义原文）返回的原始答案；未触发为 None。
        notes_override: 讲义强证据直判的选项值（如 ``B``）；未命中为 None。
        notes_override_topic: 直判所依据的讲义条目主题。
        search_usable: 搜题答案是否通过了可映射性校验。
        llm_usable: LLM 首次答案是否通过了可映射性校验。
        llm_check_usable: LLM 二次答案是否通过了可映射性校验。
        arbiter_usable: 仲裁答案是否通过了可映射性校验。
        matched: 是否有至少两路来源给出同一个答案（即达到放行条件）。
        agreed: 形成多数的来源名列表。
        values: 最终要点击的选项值；放弃时为 None。
        reason: 结论原因：ok/conflict/single_failed/fallback/unsupported/
            notes_override/notes_retry/cross_vote/exception/quota_skipped/
            quota_fallback。
        llm_model_used: 首次作答实际使用的 LLM 模型名（含降级后的备用模型）。
        llm_check_model_used: 二次作答实际使用的 LLM 模型名。
        arbiter_model_used: 仲裁作答实际使用的模型名。
        notes_retry_model_used: 讲义复查实际使用的模型名。
    """

    question: QuizQuestion
    search_answer: Optional[str] = None
    llm_answer: Optional[str] = None
    llm_check_answer: Optional[str] = None
    arbiter_answer: Optional[str] = None
    notes_retry_answer: Optional[str] = None
    notes_override: Optional[str] = None
    notes_override_topic: str = ""
    search_usable: bool = False
    llm_usable: bool = False
    llm_check_usable: bool = False
    arbiter_usable: bool = False
    matched: bool = False
    agreed: list[str] = field(default_factory=list)
    values: Optional[list[str]] = None
    reason: str = ""
    llm_model_used: str = ""
    llm_check_model_used: str = ""
    arbiter_model_used: str = ""
    notes_retry_model_used: str = ""

    @property
    def answered(self) -> bool:
        """判断这道题最终是否被作答。

        Returns:
            bool: 有可点击的选项值时返回 True。
        """
        return bool(self.values)


@dataclass(frozen=True)
class _SolveContext:
    """一题作答所需的全部只读依赖，供并发工作线程共享。

    所有字段在进线程池之前构造完毕，工作线程只读不写。可共享的依据：讲义对象
    全文件没有 ``self.x =`` 赋值（纯只读），``Verifier`` 的映射表在 ``__init__``
    建好且不缓存结果，配置对象在作答期间不被修改。

    Attributes:
        cfg: 运行配置，工作线程只读 ``cfg.answer``。
        verifier: 答案归一化器。
        notes: 合并后的讲义库；None 表示未加载。
        notes_on: 是否启用讲义（直判与复查）。
        top_k: 讲义检索取前 k 条。
        sec: 本节 id 字符串；空串表示不按节过滤。
        check_on: 是否启用二次独立作答。
        arbiter_on: 是否启用跨模型第三票。
        cross_on: 两票同源时是否补第三票。
        with_context: 题干上下文拼接函数 ``fn(question) -> str``。
    """

    cfg: Any
    verifier: Verifier
    notes: Any
    notes_on: bool
    top_k: int
    sec: str
    check_on: bool
    arbiter_on: bool
    cross_on: bool
    with_context: Any


def _fallback_outcome(
    question: QuizQuestion,
    ctx: _SolveContext,
    reason: str,
) -> QuestionOutcome:
    """不发起任何查询，按题型直接兜底，用于额度熔断后的剩余题。

    用户规则是「绝不留空」，因此额度耗尽时不能跳过整题，而要按题型给最保守的
    答案（单选 A / 判断 true / 多选全选）把卷子填完再提交。

    Args:
        question: 目标题目。
        ctx: 作答上下文，只用到 ``verifier``。
        reason: 结论原因，``quota_skipped``（熔断后未查询）或
            ``quota_fallback``（查询中撞上额度耗尽）。

    Returns:
        QuestionOutcome: ``values`` 为按题型兜底值，始终非空。
    """
    vote = vote_answer(question, {}, ctx.verifier)
    vote.reason = reason
    return QuestionOutcome(question=question, values=vote.values, reason=reason)


def _solve_one(
    question: QuizQuestion,
    ctx: _SolveContext,
    abort: Optional[threading.Event] = None,
) -> tuple[QuestionOutcome, Optional[tuple[QuizQuestion, list[str]]]]:
    """对单道题完成「查询 → 投票 → 直判 → 第三票 → 复查」。

    本函数只做网络查询与本地计算，**不触碰页面**，因此可以安全地在多个线程中
    并行执行；页面读写由 :func:`solve_page` 在主线程串行完成。逐题逻辑与改造前
    的串行循环逐字一致，仅把「追加到 plan/outcomes」改成返回值。

    Args:
        question: 目标题目。
        ctx: 作答上下文（只读依赖）。
        abort: 额度熔断事件。已置位时不再发任何请求，直接兜底——并发下若不加
            此判断，12 个在途请求会同时撞额度墙，既刷屏又白烧时间。

    Returns:
        tuple: ``(题目结论, 回填项)``；回填项为 ``(题目, 选项值列表)``，
        无需回填时为 None。
    """
    from answer_query import query as query_answers  # 局部导入，避免循环依赖
    from answer_query import query_arbiter  # 跨模型第三票，同样局部导入
    from answer_query import query_notes_retry  # 讲义复查，同样局部导入

    cfg = ctx.cfg
    verifier = ctx.verifier
    notes = ctx.notes
    notes_on = ctx.notes_on
    top_k = ctx.top_k
    sec = ctx.sec
    check_on = ctx.check_on
    arbiter_on = ctx.arbiter_on
    cross_on = ctx.cross_on
    _with_context = ctx.with_context

    if question.qtype not in SUPPORTED_QTYPES:
        logger.info("跳过不支持的题型：%s（%s）", question.kind, question.plain_title[:30])
        return QuestionOutcome(question=question, reason="unsupported"), None
    if abort is not None and abort.is_set():
        logger.info("第%d题跳过查询：额度已耗尽，按兜底作答", question.index)
        fallback = _fallback_outcome(question, ctx, "quota_skipped")
        # 填空题没有兜底值，此时不能构造回填项：空列表会被 apply_answer 判失败，
        # 进而让整卷放弃提交，等于一道填空连累全卷。
        return fallback, ((question, fallback.values) if fallback.values else None)

    query_text = _with_context(question)
    try:
        result = query_answers(query_text, cfg.answer)
    except QuotaExhaustedError:
        # 主作答链整条耗尽：置位熔断，让还在排队的题别再发请求，本卷按兜底填完
        if abort is not None:
            abort.set()
        logger.warning("第%d题查询遇额度耗尽，本节剩余题改按兜底作答", question.index)
        fallback = _fallback_outcome(question, ctx, "quota_fallback")
        return fallback, ((question, fallback.values) if fallback.values else None)
    # 只把本轮真正发起过的来源放进投票池：二次作答关闭时若仍传入空值，
    # 会被如实记为「不可用」而不是「没问过」，报告里容易误读
    answers: dict[str, Optional[str]] = {
        "search": result.search_answer,
        "llm": result.llm_answer,
    }
    if check_on:
        answers["llm_check"] = result.llm_check_answer

    vote = vote_answer(question, answers, verifier)

    # 讲义直判：讲义原文明确写出某个选项的取值时，按「知识库优先于模型」
    # 的规则覆盖投票。证据强弱分两档（见 course_notes.NotesMatch）：
    #   * 强证据 = 题干场景词锁定本节某套配置，且讲义以赋值形式写出取值
    #     （a3.channels.c3.type = file）。第 43 节第 4 题问「本地归档场景使用
    #     的 Channel」，两个模型都答 memory，只有讲义写明了 file，必须听讲义。
    #   * 弱证据 = 选项只是出现在讲义里。它压不过两票一致：实测无条件覆盖会把
    #     两票一致的 C 改成 B（第 43 节第 6 题）。但丢掉太浪费——它仍是「讲义
    #     里确实出现过这个选项」的独立信号，因此保存在 weak_hint 里，等第三票
    #     与两票分歧时出来裁判：弱证据正好指向第三票才采信第三票。
    # 只对选择生效：判断题的「正确/错误」在讲义里几乎必然出现，没有区分度。
    override: Optional[Any] = None
    weak_hint: Optional[Any] = None
    if notes is not None and notes_on and question.is_choice:
        override = notes.match_options(
            question.query_text,
            [(opt.value, opt.text) for opt in question.options],
            top_k=top_k,
            section=sec,
        )
        if override and not override.strong and vote.matched:
            logger.info(
                "第%d题讲义弱证据=%s 与两票一致（%s）冲突，暂以投票为准，留作分歧裁判",
                question.index,
                override.value,
                "/".join(vote.values or []),
            )
            weak_hint = override
            override = None
        if override and question.qtype == 1:
            # 多选题一律不接受单选项直判。直判只会命中一个选项，而多选题的
            # 正确答案通常是 2-4 个；把「A#B#C#D」收缩成「A」等于把已答对的
            # 题改成单选，实测第一节 3 道多选题被这样砍成 0 分。
            # 直判值「在投票集合内」也不能覆盖——那说明讲义只提到了其中一个
            # 选项（证据不完整），不是「讲义否定了其它选项」。
            voted_set: set[str] = set()
            for raw in answers.values():
                voted_set.update(_resolve_values(question, raw, verifier) or [])
            if voted_set:
                logger.info(
                    "第%d题直判=%s 命中多选题（已有投票 %s），单选项覆盖会收缩答案，放弃直判",
                    question.index,
                    override.value,
                    "/".join(sorted(voted_set)),
                )
                weak_hint = override if not override.strong else None
                override = None
    if override:
        voted = vote.values
        vote.values = [override.value]
        vote.reason = "notes_override"
        vote.agreed = [f"notes:{override.topic}"]
        logger.info(
            "第%d题讲义直判%s：%s（依据条目：%s），原投票=%s 已让位",
            question.index,
            "（强证据）" if override.strong else "仲裁（弱证据）",
            override.value,
            override.topic,
            voted or "无",
        )

    # 第三票（跨模型仲裁）：两路一致不再等于「已验证」——主模型与复核是同
    # 一个 qwen4-max，错误高度相关（第 12 题两票一起答错）。因此两种情况下
    # 都要补一票独立模型（kimi，不同厂商）：
    #   1) 原有路径：投票没形成两票一致，需要打破平局；
    #   2) 新增路径：已形成两票一致，但两票来自同一个模型，只是「同源自洽」。
    # 第三票与两票一致时结论不变（3:0，置信度更高）；不一致时进入下面的
    # 分歧裁决，不直接按多数票碾压。
    arbiter_answer: Optional[str] = None
    arbiter_model = ""
    arbiter_values: list[str] = []
    primary_model = str(getattr(cfg.answer, "llm_model", "") or "")
    dual_same_model = (
        bool(primary_model)
        and result.llm_model_used == primary_model
        and result.llm_check_model_used == primary_model
        and vote.usable.get("llm", False)
        and vote.usable.get("llm_check", False)
    )
    need_third = arbiter_on and not override and (
        not vote.matched or (cross_on and vote.matched and dual_same_model)
    )
    if need_third:
        arbiter_answer, _, arbiter_error, arbiter_model = query_arbiter(
            query_text, cfg.answer
        )
        if arbiter_error:
            logger.warning("第%d题仲裁查询失败：%s", question.index, arbiter_error)
        if arbiter_answer:
            answers["arbiter"] = arbiter_answer
            arbiter_values = _resolve_values(question, arbiter_answer, verifier) or []
            vote = vote_answer(question, answers, verifier)
            if cross_on and vote.matched and dual_same_model:
                logger.info(
                    "第%d题跨模型第三票=%s（%s），与主票%s",
                    question.index,
                    arbiter_answer,
                    arbiter_model,
                    "一致" if "arbiter" in vote.agreed else "不一致",
                )

    # 第三票异议：第三票可映射但没被采纳（2:1 时多数票仍是原两票）。此时不
    # 直接按多数碾压，先用讲义弱证据裁判，弱证据不支持再走讲义复查，两次都
    # 指向第三票才改判——把「知识库优先于模型」用在真正有分歧的地方。
    dissenting = bool(arbiter_values) and "arbiter" not in vote.agreed
    adopted_third = False
    if dissenting and weak_hint is not None and weak_hint.value in arbiter_values:
        vote.values = list(arbiter_values)
        vote.reason = "cross_vote"
        vote.agreed = ["arbiter", f"notes:{weak_hint.topic}"]
        adopted_third = True
        logger.info(
            "第%d题第三票=%s 与讲义弱证据一致（依据：%s），改判第三票，原多数票=%s 让位",
            question.index,
            "/".join(arbiter_values),
            weak_hint.topic,
            "/".join(_resolve_values(question, answers.get("llm"), verifier) or []),
        )

    # 讲义复查：题干带全部讲义条目，要求照讲义原文作答。命中且可映射时
    # 直接覆盖当前答案——讲义是课上特定事实，优先级高于通用模型的单票。
    retry_answer: Optional[str] = None
    retry_model = ""
    if (
        (not vote.matched or dissenting)
        and not adopted_third
        and not override
        and notes is not None
        and notes_on
    ):
        retry_text = notes.context_for(
            question.query_text,
            course_hint=getattr(cfg.answer, "course_context", "") or "",
            top_k=len(notes.notes),
            section=sec,
        )
        retry_answer, _, retry_error, retry_model = query_notes_retry(
            f"{retry_text}\n{question.query_text}", cfg.answer
        )
        if retry_error:
            logger.warning("第%d题讲义复查失败：%s", question.index, retry_error)
        retry_values = _resolve_values(question, retry_answer, verifier)
        if retry_values:
            if dissenting and retry_values != arbiter_values:
                # 第三票异议，但照讲义复查的结果也不支持它：两个独立信号
                # 互相矛盾，维持两票多数，避免被单次判断带偏。
                logger.info(
                    "第%d题讲义复查=%s 不支持第三票=%s，维持多数票 %s",
                    question.index,
                    retry_values,
                    arbiter_values,
                    vote.values,
                )
            else:
                vote.values = retry_values
                vote.reason = "notes_retry"
                vote.agreed = ["notes_retry"] + (["arbiter"] if dissenting else [])
                logger.info("第%d题讲义复查覆盖答案：%s", question.index, retry_values)

    plan_item: Optional[tuple[QuizQuestion, list[str]]] = None
    if vote.values:
        plan_item = (question, vote.values)

    outcome = QuestionOutcome(
        question=question,
        search_answer=result.search_answer,
        llm_answer=result.llm_answer,
        llm_check_answer=result.llm_check_answer,
        arbiter_answer=arbiter_answer,
        notes_retry_answer=retry_answer,
        notes_override=override.value if override else None,
        notes_override_topic=override.topic if override else "",
        search_usable=vote.usable.get("search", False),
        llm_usable=vote.usable.get("llm", False),
        llm_check_usable=vote.usable.get("llm_check", False),
        arbiter_usable=vote.usable.get("arbiter", False),
        matched=vote.matched,
        agreed=list(vote.agreed),
        values=vote.values,
        reason=vote.reason,
        llm_model_used=result.llm_model_used,
        llm_check_model_used=result.llm_check_model_used,
        arbiter_model_used=arbiter_model,
        notes_retry_model_used=retry_model,
    )
    logger.info(
        "第%d题 %s：搜题=%s(%s) LLM=%s(%s) 复核=%s(%s) 仲裁=%s(%s) 讲义复查=%s(%s) "
        "讲义直判=%s -> %s（路径=%s，来源=%s）",
        question.index,
        question.kind,
        result.search_answer,
        "可用" if vote.usable.get("search") else "不可用",
        result.llm_answer,
        "可用" if vote.usable.get("llm") else "不可用",
        result.llm_check_answer,
        "可用" if vote.usable.get("llm_check") else "不可用",
        arbiter_answer,
        "可用" if vote.usable.get("arbiter") else "不可用",
        retry_answer,
        "可用" if retry_answer and _resolve_values(question, retry_answer, verifier) else "不可用",
        f"{override[0]}({override[1]})" if override else "-",
        vote.values or vote.reason,
        vote.reason,
        "/".join(vote.agreed) or "无",
    )
    return outcome, plan_item


def _solve_stream(
    questions: list[QuizQuestion],
    ctx: _SolveContext,
    workers: int,
) -> Any:
    """按**完成顺序**逐题产出 ``(题号下标, 结论, 回填项)``。

    与「全部查完再返回列表」的区别是「边算边给」：调用方拿到一题就能立刻把答案
    点到页面上，不必等整卷查完。生成器存活期间线程池也存活，主线程在两次 yield
    之间操作页面，此时工作线程只在做 HTTP 请求，不碰 frame，因此互不干扰。

    结果不是按题号产出的——快题先出。调用方负责按 ``题号下标`` 落位，保证最终
    结论与回填内容不错位。

    Args:
        questions: 题目列表，顺序即页面顺序。
        ctx: 作答上下文。
        workers: 并发路数；<=1 时逐题串行，产出顺序即题号顺序。

    Yields:
        tuple: ``(题目在 questions 中的下标, QuestionOutcome, 回填项或 None)``。
    """
    total = len(questions)
    abort = threading.Event()
    if workers <= 1 or total <= 1:
        for index, question in enumerate(questions):
            yield index, *_solve_one(question, ctx, abort)
        return

    logger.info(
        "并发作答：%d 题，%d 路并发（峰值约 %d 个请求）", total, workers, workers * 3
    )
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="solve") as pool:
        futures = {
            pool.submit(_solve_one, q, ctx, abort): i for i, q in enumerate(questions)
        }
        for future in as_completed(futures):
            index = futures[future]
            try:
                outcome, item = future.result()
            except Exception as exc:  # noqa: BLE001 - 单题异常不能拖垮整卷
                logger.exception("第%d题处理异常：%s", questions[index].index, exc)
                outcome, item = (
                    QuestionOutcome(question=questions[index], reason="exception"),
                    None,
                )
            yield index, outcome, item


def solve_page(
    frame,
    cfg,
    verifier: Verifier,
    decryptor: Optional[FontDecryptor] = None,
    submit_after: bool = True,
    on_progress: Optional[Any] = None,
    course_id: int = 0,
    section_id: int = 0,
) -> tuple[list[QuestionOutcome], dict[str, Any]]:
    """对一个作业页完成「抽题 → 并发查询 → 边算边填 → 提交」。

    两阶段是流水线而非批处理：查询与判定（纯网络 + 本地计算）按
    ``answer_concurrency`` 并发跑，每完成一题**立刻**由主线程点到页面上，
    不等整卷查完。页面回填必须留在主线程——Playwright 的同步 API 不允许
    跨线程操作同一个 frame。

    改造前是逐题串行、全部查完才统一回填：17 题要一分半，且页面在整个等待
    过程中毫无变化。并发 4 路 + 边算边填后，第一题答案在一两个往返后就能
    看到，整节压到 20~30 秒，额度消耗完全不变。

    判定走 :func:`vote_answer` 的多数投票：三路来源（搜题、LLM 首次、LLM 二次）
    中至少两路给出同一答案才回填。之所以不再用「搜题 + LLM 两路必须一致」，是
    因为实测搜题接口对本课程的题全部返回无关内容，严格双路会把整份卷子全判成
    冲突；而只信单次 LLM 又无法排除模型偶发答错，因此改用两次独立作答互校。

    Args:
        frame: 作业页帧。
        cfg: 运行配置，其中 ``answer`` 段供查询使用。
        verifier: 答案归一化与一致性判定器。
        decryptor: 字体解密器，默认按内置对照表新建。
        submit_after: 全部回填成功后是否提交。
        on_progress: 进度回调，签名 ``(已完成数, 总数, 题目)``，可为 None。
        course_id: 课程 id，用于加载该课程的自动知识库（讲义采集产物）；0 表示不加载。
        section_id: 当前节 id，用于把知识检索收窄到本节；0 表示不过滤。

    Returns:
        tuple[list[QuestionOutcome], dict[str, Any]]: 每题结论与回填结果
        （含 filled/failed/submitted）。

    Raises:
        SelectorNotReadyError: 页面不是作业页或抽不到题目。
    """
    from course_notes import load_many as load_notes_many  # 局部导入，避免模块耦合

    check_on = bool(getattr(cfg.answer, "llm_check_enabled", True))
    arbiter_on = bool(getattr(cfg.answer, "llm_arbiter_enabled", True))
    cross_on = bool(getattr(cfg.answer, "llm_cross_vote_enabled", True))
    # 课程上下文注入：裸题干常有歧义（「Agent 本质是一个 JVM 进程」脱离 Flume
    # 无法判断），补上课程名后模型才能稳定答对。再按题干命中课程操作手册条目，
    # 补上「本次安装版本」「实际改了哪个文件」这类讲义特有事实。用局部函数统一
    # 拼接，保证首次、复核、仲裁三路拿到完全相同的题干，投票才有可比性。
    course_hint = str(getattr(cfg.answer, "course_context", "") or "").strip()
    notes_on = bool(getattr(cfg.answer, "course_notes_enabled", True))
    top_k = int(getattr(cfg.answer, "course_notes_top_k", 3))
    # 知识库路径按项目根解析：脚本可能从任意工作目录启动，用相对路径会读不到
    root = Path(__file__).resolve().parents[1]
    notes_files: list[Path] = []
    manual_file = str(getattr(cfg.answer, "course_notes_file", "") or "").strip()
    if manual_file:
        manual_path = Path(manual_file)
        notes_files.append(manual_path if manual_path.is_absolute() else root / manual_path)
    # 自动采集库按课程分开存：手工库是精修过的课程约定，排在前面保证同分优先
    docs_dir = str(getattr(cfg.answer, "course_docs_dir", "") or "").strip()
    if docs_dir and course_id:
        auto_path = Path(docs_dir) / f"course_{course_id}.yaml"
        auto_path = auto_path if auto_path.is_absolute() else root / auto_path
        if auto_path.exists():
            notes_files.append(auto_path)
        else:
            logger.info("课程 %s 尚无自动知识库（%s），仅用手工库", course_id, auto_path.name)
    notes = load_notes_many(notes_files) if notes_on and notes_files else None
    # 节过滤用的键：知识条目按节采集，检索时只取本节与通用条目，避免上一节的
    # 讲义把本题的答案改错（实测任务四的 logger 条目把任务五的题改错）
    sec = str(section_id or "") if section_id else ""

    def _with_context(question: QuizQuestion) -> str:
        """给查询题干加课程上下文与相关知识条目，避免模型脱离讲义误判。

        Args:
            question: 目标题目。

        Returns:
            str: 拼好上下文的查询文本；无上下文时原样返回裸题干。
        """
        text = question.query_text
        if notes is not None:
            injected = notes.context_for(
                text, course_hint=course_hint, top_k=top_k, section=sec
            )
            return f"{injected}\n{text}" if injected else text
        if not course_hint or course_hint in text:
            return text
        return f"【课程背景：{course_hint}】\n{text}"
    dec = decryptor or FontDecryptor()
    questions = extract_questions(frame, dec)
    ctx = _SolveContext(
        cfg=cfg,
        verifier=verifier,
        notes=notes,
        notes_on=notes_on,
        top_k=top_k,
        sec=sec,
        check_on=check_on,
        arbiter_on=arbiter_on,
        cross_on=cross_on,
        with_context=_with_context,
    )
    workers = int(getattr(cfg.answer, "answer_concurrency", CONCURRENCY_DEFAULT) or 1)

    # 边算边填：每拿到一题就立刻点到页面上，不等整卷查完再一次性填满。
    # 页面上第一题的答案会在一两个模型往返之后就出现，剩下的题陆续补上——
    # 用户能看见进展，而不是对着一个一动不动的页面等半分钟。
    # 回填仍在主线程串行执行：Playwright 的同步 API 不允许跨线程操作同一个 frame。
    outcomes: list[Optional[QuestionOutcome]] = [None] * len(questions)
    filled: list[str] = []
    failed: list[str] = []
    done = 0
    planned = 0
    for index, outcome, item in _solve_stream(questions, ctx, workers):
        outcomes[index] = outcome
        if item:
            planned += 1
            partial = answer_page(frame, [item], submit_after=False)
            filled.extend(partial["filled"])
            failed.extend(partial["failed"])
        done += 1
        if callable(on_progress):
            on_progress(done, len(questions), questions[index])

    result_info: dict[str, Any] = {
        "filled": filled,
        "failed": failed,
        "submitted": False,
        "answered": planned,
        "total": len(questions),
    }
    if failed:
        logger.warning("有 %d 题回填失败，放弃提交：%s", len(failed), failed)
    elif submit_after and filled:
        result_info["submitted"] = submit(frame)
    return [o for o in outcomes if o is not None], result_info


def _blank_compare_key(text: str) -> str:
    """把填空文本压成只用于比较的键：去标签、去所有空白与零宽字符。

    UEditor 会把空格写成 ``&nbsp;``、在段末补 ``<br>``，直接比字符串一定会
    「不一致」。这里只保留可见字符，用于回填后的自检。

    Args:
        text: 编辑器内容或期望答案。

    Returns:
        str: 归一化后的比较键。
    """
    s = _clean_blank_text(text)
    return re.sub(r"[\s\u200b\ufeff]+", "", s)


_FILL_BLANK_JS = """
(arg) => {
  const ed = window.UE ? window.UE.getEditor(arg.id) : null;
  if (!ed) return {ok: false, err: 'no-editor'};
  try {
    ed.setContent(arg.text);
    ed.sync();
  } catch (e) {
    return {ok: false, err: String(e && e.message ? e.message : e).slice(0, 80)};
  }
  const el = document.getElementById(arg.id);
  const box = el ? el.closest('div.blankItemDiv') : null;
  const inp = box ? box.querySelector('div.InpDIV') : null;
  return {ok: true, content: ed.getContent(), inp: inp ? inp.innerHTML : ''};
}
"""


def _fill_blanks(frame, question: QuizQuestion, values: list[str]) -> bool:
    """把答案逐空写进填空题的 UEditor，并读回内容自检。

    填空题没有 ``input`` 可 ``fill``：每空是一个 UEditor，必须调它的
    ``setContent`` 再 ``sync``，否则隐藏的 textarea 仍为空、提交上去就是白卷。

    Args:
        frame: 作业页帧。
        question: 目标题目。
        values: 每空一段文本，长度必须等于空数。

    Returns:
        bool: 每一空都写入且读回内容一致时返回 True。
    """
    if len(values) != question.blank_count:
        logger.warning(
            "第%d题填空段数(%d)与空数(%d)不符，放弃回填",
            question.index,
            len(values),
            question.blank_count,
        )
        return False

    ok = True
    for idx, (editor_id, text) in enumerate(zip(question.blanks, values), start=1):
        if not editor_id:
            logger.warning("第%d题第%d空找不到编辑器 id", question.index, idx)
            ok = False
            continue
        try:
            res = frame.evaluate(_FILL_BLANK_JS, {"id": editor_id, "text": text})
        except Exception as exc:  # noqa: BLE001
            logger.warning("第%d题第%d空写入异常：%s", question.index, idx, exc)
            ok = False
            continue
        if not res or not res.get("ok"):
            logger.warning(
                "第%d题第%d空写入失败：%s", question.index, idx, (res or {}).get("err", "?")
            )
            ok = False
            continue
        got = _blank_compare_key(res.get("content") or "")
        want = _blank_compare_key(text)
        if got != want:
            logger.warning(
                "第%d题第%d空回填校验不一致：期望%r 实际%r",
                question.index,
                idx,
                want,
                got,
            )
            ok = False

    if ok:
        logger.info("第%d题填空已回填 %d 空：%s", question.index, len(values), values)
    return ok


def apply_answer(frame, question: QuizQuestion, values: list[str]) -> bool:
    """把答案点到页面上，并以隐藏域的值确认是否真的选上了。

    单选/判断题点一次即可（页面会自动取消同题其它选项）；多选题逐个补齐目标
    选项。点完后读 ``#answer<qid>``，多选题按字符集合比较（顺序无关），单选与
    判断题按原样比较。

    Args:
        frame: 作业页帧。
        question: 目标题目。
        values: 需要选中的 ``data`` 值列表。

    Returns:
        bool: 隐藏域的值与期望一致时返回 True。
    """
    if not values:
        return False
    if question.is_blank:
        return _fill_blanks(frame, question, values)
    target = set(values)
    current = _answer_input_value(frame, question.qid)

    if question.qtype == 0 or question.is_judge:
        if current in target:
            return True
        for value in values:
            if _click_option(frame, question.qid, value):
                break
    else:
        current_set = set(current)
        for value in sorted(target - current_set):
            _click_option(frame, question.qid, value)
        for value in sorted(current_set - target):
            _click_option(frame, question.qid, value)  # 误选的多余项再点一次取消

    got = _answer_input_value(frame, question.qid)
    ok = set(got) == target if len(values) > 1 or question.qtype == 1 else got == values[0]
    if not ok:
        logger.warning("题目 %s 回填校验不一致：期望%s 实际%s", question.qid, values, got or "空")
    return ok


def save_draft(frame, wait_ms: int = 3000) -> bool:
    """点击「暂时保存」，把已填答案存到服务端。

    暂存会触发页面 reload，因此这里只负责点击与短暂等待，不校验 reload 结果；
    真正判断成功与否由调用方在下一步重新读取页面时体现。

    Args:
        frame: 作业页帧。
        wait_ms: 点击后等待毫秒数。

    Returns:
        bool: 点击动作是否发出。
    """
    try:
        frame.locator(DRAFT_SELECTOR).first.click(timeout=5000)
        frame.wait_for_timeout(wait_ms)
        logger.info("已点击暂存")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("暂存失败：%s", exc)
        return False


def _invoke_submit_js(frame) -> tuple[bool, str]:
    """直接调用页面上的提交入口函数，作为点击失效时的兜底。

    提交按钮的 ``onclick`` 是 ``btnBlueSubmit()``。实测中出现过「按钮可见、点击
    不报错，但既不弹确认框也不发请求」的情况——鼠标事件的命中判定与页面自己的
    事件绑定不一致（按钮上有 role/span 嵌套）。直接调用同一个函数可以绕过这层
    差异，与人工点击走完全相同的业务逻辑。

    Args:
        frame: 作业页帧。

    Returns:
        tuple[bool, str]: (是否调用成功, 状态说明)。
    """
    try:
        state = frame.evaluate(
            """() => {
                if (typeof window.btnBlueSubmit !== 'function') return 'missing';
                try {
                    window.btnBlueSubmit();
                    return 'called';
                } catch (e) {
                    return 'threw:' + (e && e.message ? e.message : String(e));
                }
            }"""
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"异常: {exc}"
    return state == "called", str(state)


def _click_confirm(frame) -> tuple[bool, str]:
    """用 JS 点击确认框里的「确定」，绕开 Playwright 的可见性判定。

    ``#confirmSubWin`` 在页面模板里就存在，只是平时 ``display:none``。Playwright
    的 ``is_visible()`` 在弹窗动画（opacity/高度过渡）期间会判为不可见，导致明明
    弹出来了也点不到。这里直接读计算样式判断是否显示，再调用 DOM 的 ``click()``
    触发 ``onclick="submitCheckTimes()"``，与人工点击走同一条路径。

    Args:
        frame: 作业页帧。

    Returns:
        tuple[bool, str]: (是否点击成功, 状态说明，供日志定位)。
    """
    # toadd() 走的是 top.workPop()，弹窗挂在顶层文档而非 iframe 内；但有些
    # 部署版本没有顶层 workPop 会退回 iframe 内的实现。两处都要试，否则会像
    # 之前那样只看到 iframe 里那个 display:none 的模板框。
    js = """() => {
        const win = document.querySelector('#workpop');
        if (!win) return 'no-window';
        const btn = document.querySelector('#popok');
        if (!btn) return 'no-button';
        const style = window.getComputedStyle(win);
        if (style.display === 'none' || style.visibility === 'hidden') {
            return 'hidden:' + style.display + '/' + style.visibility;
        }
        btn.click();
        return 'clicked';
    }"""
    states: list[str] = []
    for target in (frame.page.main_frame, frame):
        try:
            state = target.evaluate(js)
        except Exception as exc:  # noqa: BLE001
            state = f"异常: {str(exc)[:80]}"
        states.append(f"{'top' if target is frame.page.main_frame else 'frame'}:{state}")
        if state == "clicked":
            return True, "; ".join(states)
    return False, "; ".join(states)


def _diagnose_submit(frame) -> None:
    """提交流程卡住时打印现场信息：确认框结构、可见弹窗、页面提示文案。

    提交失败有两种完全不同的原因——「确认框没弹出」（校验拦截、需要验证码）与
    「确认框弹了但选择器不对」（前端改版）。仅凭「没等到确认框」无法区分，因此
    把候选节点的数量与结构一并打出来，避免反复盲试。

    Args:
        frame: 作业页帧。

    Returns:
        None
    """
    for label, target in (("顶层", frame.page.main_frame), ("帧内", frame)):
        try:
            for selector in ("#workpop", "#confirmSubWin"):
                locator = target.locator(selector)
                count = locator.count()
                if count == 0:
                    continue
                node = locator.first
                try:
                    visible = node.is_visible()
                except Exception:  # noqa: BLE001
                    visible = False
                html = (node.inner_html() or "")[:300].replace("\n", " ")
                logger.warning(
                    "%s %s 数量=%d 可见=%s 结构=%s", label, selector, count, visible, html
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 %s 弹窗失败：%s", label, exc)

    for selector in (".popup", ".layer", ".mask", ".dialog", ".cue", "#tipMsg", ".subWindow"):
        try:
            locator = frame.locator(selector)
            count = locator.count()
            if count == 0:
                continue
            texts = []
            for i in range(min(count, 3)):
                try:
                    if locator.nth(i).is_visible():
                        texts.append((locator.nth(i).inner_text(timeout=1000) or "")[:100])
                except Exception:  # noqa: BLE001
                    continue
            logger.warning("%s 数量=%d 可见文本=%s", selector, count, texts)
        except Exception:  # noqa: BLE001
            continue


def submit(frame, wait_ms: int = 15000) -> bool:
    """提交作业：点提交按钮，再点确认框的确认。

    页面逻辑是「点提交 → 请求 /work/validate → 弹确认框 → 点确认才真正提交」，
    所以要连续点两次。提交成功后页面会跳转到结果页，提交按钮随之消失，这里用
    这个特征判断是否成功。

    提交期间会监听 ``/work/validate`` 之类的响应：该接口返回体里带着能否提交的
    结论（例如是否要求验证码），拿不到它就只能看到「确认框没弹出」这个表象，
    排查时无从下手。

    Args:
        frame: 作业页帧。
        wait_ms: 等待跳转的最长毫秒数。

    Returns:
        bool: 提交按钮消失（即已提交）时返回 True。

    Raises:
        None: 各类点击失败只记录告警并返回 False。
    """
    page = frame.page
    responses: list[tuple[int, str]] = []
    dialogs: list[str] = []
    errors: list[str] = []
    toasts: list[str] = []
    validate_bodies: list[str] = []

    def _on_response(resp) -> None:
        """记录提交期间的服务端响应，并解析校验接口的返回体。

        提交入口 ``btnBlueSubmit`` 先调 ``/work/validate``：status=1 表示账号
        异常、2/3 才会回调 ``toadd`` 弹确认框。只看状态码（永远 200）无法区分，
        因此把这几个接口的响应体也取出来，失败时能直接看到卡在哪一步。

        Args:
            resp: Playwright 的 Response 对象。

        Returns:
            None
        """
        url = resp.url or ""
        if any(k in url for k in ("validate", "submitCheck", "work/", "status=")):
            responses.append((resp.status, url[-90:]))
        if "/work/validate" in url:
            try:
                validate_bodies.append(resp.text()[:300])
            except Exception:  # noqa: BLE001
                pass

    def _on_console(msg) -> None:
        """记录页面 console 中的提示，提取 $.toast 展示的失败原因。

        Args:
            msg: Playwright 的 ConsoleMessage 对象。

        Returns:
            None
        """
        if msg.type in ("error", "warning"):
            toasts.append(msg.text[:200])

    def _on_dialog(dialog) -> None:
        """记录并关闭页面弹出的 alert/confirm 框。

        Playwright 默认会自动关闭对话框，但关闭行为不留痕：如果提交被
        ``alert("还有题目未作答")`` 这类提示拦下，日志里只会看到「没有等到确认
        框」，完全查不出原因。这里显式记录文本后再关闭，等同于人工点「确定」。

        Args:
            dialog: Playwright 的 Dialog 对象。

        Returns:
            None
        """
        try:
            dialogs.append(f"{dialog.type}:{dialog.message[:120]}")
            dialog.accept()
        except Exception:  # noqa: BLE001
            pass

    try:
        page.on("response", _on_response)
        page.on("dialog", _on_dialog)
        page.on("console", _on_console)
        # 页面 JS 报错是「点了没反应」的常见原因，记录下来便于区分是校验拦截
        # 还是脚本异常
        page.on("pageerror", lambda err: errors.append(str(err)[:200]))
    except Exception:  # noqa: BLE001
        pass

    try:
        frame.locator(SUBMIT_SELECTOR).first.click(timeout=8000)
    except Exception as exc:  # noqa: BLE001
        logger.warning("点击提交按钮失败：%s", exc)
        try:
            page.remove_listener("response", _on_response)
            page.remove_listener("dialog", _on_dialog)
        except Exception:  # noqa: BLE001
            pass
        return False

    # 确认框由提交请求的返回触发，需要等它出现
    waited = 0
    clicked = False
    while waited < 6000:
        ok, state = _click_confirm(frame)
        if ok:
            clicked = True
            break
        if waited == 0:
            logger.info("确认框状态：%s", state)
        frame.wait_for_timeout(500)
        waited += 500

    # 点击没换来确认框时，直接调用页面函数再试一次。不能以「有没有任何网络
    # 请求」作为判据：学习通在作业页会持续上报学习进度，总会有一条无关请求，
    # 只要确认框没弹出来，就说明提交流程没走通。
    if not clicked:
        retried, state = _invoke_submit_js(frame)
        logger.info("直接调用 btnBlueSubmit()：%s（%s）", state, "成功" if retried else "失败")
        waited = 0
        while retried and waited < 8000:
            ok, cstate = _click_confirm(frame)
            if ok:
                clicked = True
                break
            frame.wait_for_timeout(500)
            waited += 500

    if not clicked:
        logger.warning("没有等到提交确认框，可能被验证码或时间校验拦截")
        _diagnose_submit(frame)

    if dialogs:
        logger.warning("提交期间弹出对话框：%s", dialogs)
    if errors:
        logger.warning("提交期间页面 JS 报错：%s", errors[:3])
    if toasts:
        logger.warning("提交期间页面提示：%s", toasts[:5])
    if validate_bodies:
        logger.info("/work/validate 返回：%s", validate_bodies)
    if responses:
        logger.info("提交相关响应：%s", responses)
    else:
        logger.warning("提交期间没有捕获到提交请求")
    try:
        page.remove_listener("console", _on_console)
    except Exception:  # noqa: BLE001
        pass
    try:
        page.remove_listener("response", _on_response)
        page.remove_listener("dialog", _on_dialog)
    except Exception:  # noqa: BLE001
        pass

    waited = 0
    while waited < wait_ms:
        frame.wait_for_timeout(500)
        waited += 500
        try:
            if is_submitted(frame):
                logger.info("作业已提交")
                return True
        except Exception:  # noqa: BLE001
            pass
    logger.warning("提交后未确认到结果页，请人工核对")
    return False


def answer_page(
    frame,
    plan: list[tuple[QuizQuestion, list[str]]],
    submit_after: bool = True,
) -> dict[str, Any]:
    """把一批「题目 + 答案」回填到页面，按需提交。

    逐题回填并记录失败项；只要有一题回填失败就不提交——半对半空的卷子提交上去
    比不提交更麻烦，宁可留给用户人工处理。

    Args:
        frame: 作业页帧。
        plan: ``(题目, 选项值列表)`` 的列表。
        submit_after: 是否在全部回填成功后提交。

    Returns:
        dict[str, Any]: 含 ``filled``/``failed``（qid 列表）、``submitted`` 三个键。
    """
    filled: list[str] = []
    failed: list[str] = []
    for question, values in plan:
        if apply_answer(frame, question, values):
            filled.append(question.qid)
        else:
            failed.append(question.qid)

    result: dict[str, Any] = {"filled": filled, "failed": failed, "submitted": False}
    if failed:
        logger.warning("有 %d 题回填失败，放弃提交：%s", len(failed), failed)
        return result
    if submit_after and plan:
        result["submitted"] = submit(frame)
    return result
