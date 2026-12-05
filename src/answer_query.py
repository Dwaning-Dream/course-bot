"""双路答案查询：搜题接口 + LLM（含主备模型降级重试）。"""
from __future__ import annotations

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Optional

import course_notes
import http_client
import model_pool
from config import AnswerConfig
from exceptions import AppError, ContentEmptyError, HttpStatusError, QuotaExhaustedError
from logger import get
from models import QueryResult

logger = get(__name__)

SEEK_URL = "https://study.jszkk.com/api/open/seek"

# 百炼 OpenAI 兼容端点。这里只写公共端点，不写私有工作区端点
# （ws-xxxx.maas.aliyuncs.com）：写死会暴露自己的工作区标识，且他人克隆后用
# 自己的 Key 打这个端点必然 401 —— 也就是仓库对别人完全跑不起来。
# 走私有部署时用 ALIYUN_BASE_URL 覆盖（写到 /compatible-mode/v1 为止）。
DEFAULT_LLM_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def chat_url() -> str:
    """返回 LLM 对话补全端点。

    Returns:
        str: 形如 ``<base>/chat/completions``；base 优先取环境变量
        ``ALIYUN_BASE_URL``（尾部斜杠会被去掉），未设置时用百炼公共端点。
    """
    base = (os.environ.get("ALIYUN_BASE_URL") or "").strip() or DEFAULT_LLM_BASE_URL
    return base.rstrip("/") + "/chat/completions"

# 已知不接受 temperature 的模型前缀（小写匹配）。kimi-k3 系列直接回 400：
# 「Parameter 'temperature' is not supported」，先发一次再补试纯属白烧配额，
# 因此按模型名提前跳过该字段。名单只写「已确认」的模型，不靠猜。
NO_TEMPERATURE_PREFIXES = ("kimi-k3",)

# 运行时发现的不支持 temperature 的模型（全名，小写）。与上面的静态名单互补：
# 静态名单覆盖已知模型，这里兜住「名单没写、但实际回 400」的新模型，
# 保证每个模型在一次进程内最多只吃一次这个 400。
_no_temperature_models: set[str] = set()
_no_temperature_lock = threading.Lock()


def supports_temperature(model: str) -> bool:
    """判断某模型是否接受 temperature 参数。

    静态名单按前缀匹配（``kimi-k3`` 能覆盖 ``kimi-k3.1-pro`` 这类子版本），
    运行时记忆按全名精确匹配。两者任一命中即视为不支持。

    Args:
        model: 请求体里的模型名。

    Returns:
        bool: 可下发 temperature 时返回 True；模型名为空时也返回 True，
        交由服务端自行判断。
    """
    name = (model or "").strip().lower()
    if not name:
        return True
    with _no_temperature_lock:
        if name in _no_temperature_models:
            return False
    return not any(name.startswith(p) for p in NO_TEMPERATURE_PREFIXES)


def remember_no_temperature(model: str) -> None:
    """记住某模型不接受 temperature，后续调用不再下发该字段。

    并发下多个线程可能同时撞上同一个 400，这里按「是否首次记录」决定要不要
    打日志，避免同一条警告刷多遍。

    Args:
        model: 请求体里的模型名。
    """
    name = (model or "").strip().lower()
    if not name:
        return
    with _no_temperature_lock:
        first = name not in _no_temperature_models
        _no_temperature_models.add(name)
    if first:
        logger.info("已记住 %s 不接受 temperature，后续调用不再下发该字段", model)


def reset_temperature_cache() -> None:
    """清空运行时记忆的模型名单，仅供测试使用。"""
    with _no_temperature_lock:
        _no_temperature_models.clear()


DEFAULT_PROMPT = (
    "题目：{question}\n"
    "请直接给出最终答案，不要解释。"
    "多选题用 # 分隔各选项。判断题只回答正确或错误。"
    "填空题每个空用 # 分隔，一题只有一个空时直接写答案本身。"
)

# 二次作答提示词：与 DEFAULT_PROMPT 的差别不只是措辞，还加入了「复核易错点」
# 的动作要求。同一模型在两种不同引导下走不同的推理路径，两次答案一致才说明
# 结论稳定；若两次只差温度、提示词完全相同，模型往往原样复述，校验就失效了。
CHECK_PROMPT = (
    "题目：{question}\n"
    "请独立作答：先在心里核对题干的关键限定词（如「不是」「最少」「错误」），"
    "确认没有看反题意，然后只输出最终答案，不要解释，不要写推理过程。"
    "多选题用 # 分隔各选项。判断题只回答正确或错误。"
    "填空题每个空用 # 分隔，一题只有一个空时直接写答案本身。"
    "若题目信息不足以判断，回答「无法确定」。"
)

# 讲义复查提示词：题干里已拼入课程讲义原文要点。专治「复核答无法确定、
# 主模型凭常识乱猜」的题型——明确要求照讲义里的具体数值/命令作答，不要用
# 通用知识替换。仍然保留「无法确定」出口，因为讲义没写的题不该硬编答案。
NOTES_RETRY_PROMPT = (
    "题目：{question}\n"
    "上面的【课程操作手册】里是本课程讲义原文要点。请严格依据讲义原文作答，"
    "尤其是里面的具体数值、命令和文件名，不要用通用知识替换。"
    "只输出最终答案，不要解释，不要写推理过程。"
    "多选题用 # 分隔各选项。判断题只回答正确或错误。"
    "填空题每个空用 # 分隔，一题只有一个空时直接写答案本身。"
    "若讲义原文确实没有相关信息，回答「无法确定」。"
)


# 讨论答疑提示词：讨论题没有选项、也没有标准答案，要的是「一段能直接发出去的回答」。
# 因此不要求「只输出答案」，反而要结构化的论证；同时禁止元话语和 Markdown 标记，
# 因为内容是直接填进网页 textarea 的，带标题符号看起来很不像学生写的。
DISCUSSION_PROMPT = (
    "讨论题：{question}\n"
    "你在上一门大数据课程，需要就上面这道讨论题在班级讨论区发一段回答。要求：\n"
    "1. 200 到 300 字，分点作答，先给结论再给理由；\n"
    "2. 尽量用课程里的具体事实说话（组件名、配置项、命令、参数），不要空泛表态；\n"
    "3. 回答必须落在题目后面【本节】所讲的技术栈与场景内，"
    "不要拿本节没讲过的框架当例子（例如本节讲 Azkaban 时不要举 Airflow）；\n"
    "4. 不要出现「作为 AI」「以下是我的回答」「综上所述」这类套话；\n"
    "5. 不要用 Markdown 标记（#、*、-）和序号缩进，分段用换行即可；\n"
    "6. 只输出回答正文，不要重复题目。"
)
# 讨论回答的输出上限与超时：200–300 字正文，加上模型的 reasoning_content，
# 800 tokens 会被推理吃光导致正文为空（实测 qwen4-max / kimi 都是如此）
DISCUSSION_MAX_TOKENS = 3000
DISCUSSION_TIMEOUT_SEC = 120


def build_prompt(question: str) -> str:
    """用默认提示词模板包装题干。

    Args:
        question: 题干文本（已解密、已去噪）。

    Returns:
        str: 可直接作为 LLM 单条 user 消息的提示词。
    """
    return DEFAULT_PROMPT.format(question=question)


def _clean_search_answer(raw: str) -> str:
    """清洗搜题接口返回的答案文本。

    该接口的多选题答案以 ``#`` 开头并可能带空片段（如 ``#A##B``），直接拿去做
    归一化会把空串当成一个答案项，因此这里统一去首尾 ``#``、按 ``#`` 切分后
    丢弃空项再重新拼接。

    Args:
        raw: 接口返回的 answer 字段原始值。

    Returns:
        str: 去空白与空片段后的答案，多选仍以 ``#`` 分隔。
    """
    cleaned = str(raw).strip().strip("#").strip()
    parts = [p.strip() for p in cleaned.split("#") if p.strip()]
    return "#".join(parts)


def _keywords(text: str) -> list[str]:
    """从题干提取用于命中校验的实词。

    中英文混排的题干要分别切词：英文按单词（≥2 字母），中文按连续汉字（≥2 字）。
    停用词（「的」「是」等）信息量低且高频出现在各种题里，留着会虚高覆盖率，
    因此剔除。

    Args:
        text: 题干文本。

    Returns:
        list[str]: 小写化的实词列表，可能为空。
    """
    tokens = re.findall(r"[A-Za-z]{2,}|[\u4e00-\u9fa5]{2,}", text)
    stop = {"the", "and", "for", "是", "的", "在", "有", "一个", "以下", "哪个"}
    return [t.lower() for t in tokens if t.lower() not in stop]


def _match_score(question: str, matched_content: str) -> float:
    """计算接口返回的题目与我们提问的题干之间的命中度。

    搜题接口对题库里没有的题目不会返回空，而是模糊匹配返回最相似的一道题及
    其答案。实测问「采集持续更新的本地日志文件...Source」，它返回「T31网管
    的时钟源闭锁...」及答案「正确」。如果只取 answer 就会把无关题的答案当成
    一路有效来源污染投票。这里用题干实词在返回题目里的覆盖率作为命中判据。

    Args:
        question: 我们发出的查询题干。
        matched_content: 接口返回的 ``data.content``，即它实际匹配到的题目。

    Returns:
        float: 覆盖率 0.0-1.0；题干没有实词时返回 0.0。
    """
    keys = _keywords(question)
    if not keys or not matched_content:
        return 0.0
    low = matched_content.lower()
    hit = sum(1 for k in keys if k in low)
    return hit / len(keys)


def _query_search(question: str, cfg: AnswerConfig) -> tuple[Optional[str], float, Optional[str]]:
    """调用搜题垂链接口查询单题答案。

    所有异常都在此转为错误字符串返回，不向上抛：双路查询要求单路失败不影响
    另一路，抛异常会破坏并行等待。

    Args:
        question: 题干文本。
        cfg: 查询配置，取超时时间。

    Returns:
        tuple: ``(答案, 耗时秒, 错误信息)``。成功时错误信息为 None，失败时答案
        为 None 且错误信息说明原因（接口码、空答案、异常类型）。
    """
    start = time.perf_counter()
    try:
        # 先剥掉注入的课程上下文（课程背景行 + 操作手册块），再取第一行题干：
        # 上下文是给 LLM 理解学科用的，对搜题接口的模糊匹配纯属干扰。上下文
        # 独占多行时若先取第一行会只剩标记、剥完变成空串，因此顺序不能颠倒。
        # 实测带选项时接口返回「I;C;K;E;...」拼凑串，带上下文时会匹配无关题。
        full_text = course_notes.strip_context(question)
        query_text = full_text.splitlines()[0].strip() if full_text else ""
        data = http_client.get_json(
            SEEK_URL,
            params={"q": query_text},
            headers={"Content-Type": "application/json; charset=utf-8"},
            timeout=cfg.query_timeout_sec,
        )
        if data.get("code") != 200:
            msg = str(data.get("msg") or "未知错误")
            return None, time.perf_counter() - start, f"接口返回 code={data.get('code')}: {msg}"
        payload = data.get("data") or {}
        answer = payload.get("answer")
        if not answer or not str(answer).strip():
            return None, time.perf_counter() - start, "答案字段为空"

        # 命中校验：接口对未收录的题会返回最相似的一道无关题及其答案，必须用
        # 它实际匹配到的题目（content）与题干核对，避免把无关答案当有效来源。
        score = _match_score(query_text, str(payload.get("content") or ""))
        if score < cfg.search_match_threshold:
            logger.info(
                "搜题未命中：匹配度 %.2f，题干=%s，接口返回题=%s",
                score, query_text[:40], str(payload.get("content"))[:40],
            )
            return None, time.perf_counter() - start, f"题库未命中（匹配度{score:.2f}）"
        return _clean_search_answer(answer), time.perf_counter() - start, None
    except AppError as exc:
        return None, time.perf_counter() - start, f"{type(exc).__name__}: {exc.message}"
    except Exception as exc:
        return None, time.perf_counter() - start, f"未预期错误: {exc}"


def _extract_content(data: dict) -> str:
    """从 OpenAI 兼容响应体中取出并校验正文。

    ``content`` 为空是通义千问的常见失败形态之一：模型把配额全花在
    reasoning_content 上、正文被 max_tokens 截断，此时 HTTP 仍是 200。把它与
    网络错误同等对待，触发备用模型降级，而不是当成「模型答不上来」。

    Args:
        data: 接口返回的 JSON 字典。

    Returns:
        str: 去除首尾空白的正文。

    Raises:
        ContentEmptyError: 缺少 choices/message，或 content 为空时抛出。
    """
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ContentEmptyError("响应缺少 choices[0].message") from exc
    finish = ""
    try:
        finish = str(data["choices"][0].get("finish_reason") or "")
    except (KeyError, IndexError, TypeError):
        pass
    content = message.get("content")
    if content is None or not str(content).strip():
        raise ContentEmptyError(f"content 为空（finish_reason={finish or '未知'}）")
    return str(content).strip()


def plan_llm_attempts(cfg: AnswerConfig, state=None) -> list[str]:
    """生成本次作答的模型尝试顺序，已剔除额度耗尽的模型。

    主模型排第 1 次，其后是备用模型按 ``llm_fallback_retries`` 重复——重试的语义
    本来就是「同一个模型再试几次」，所以这里刻意保留重复项，不做去重。「额度耗尽」
    与「本次失败」是两件事：前者要换模型并写进额度文件，后者只占一次重试预算。

    Args:
        cfg: 查询配置，取 ``llm_model`` / ``llm_fallback_model`` / ``llm_fallback_retries``。
        state: 额度状态；为 None 时现读 ``data/model_quota.json``。

    Returns:
        list[str]: 可尝试的模型序列；空列表表示整条链都已被标记耗尽。
    """
    st = state if state is not None else model_pool.load_state()
    primary = str(getattr(cfg, "llm_model", "") or "").strip()
    fallback = str(getattr(cfg, "llm_fallback_model", "") or "").strip() or primary
    retries = max(0, int(getattr(cfg, "llm_fallback_retries", 0) or 0))
    return [m for m in [primary] + [fallback] * retries if m and m not in st.exhausted]


def _query_llm(
    question: str,
    cfg: AnswerConfig,
    api_key: str,
    prompt_template: str = DEFAULT_PROMPT,
    temperature: Optional[float] = None,
    raise_on_exhausted: bool = True,
) -> tuple[Optional[str], float, Optional[str], str, int]:
    """调用 LLM 查询答案，主模型失败时自动降级到备用模型。

    第 0 次用 ``cfg.llm_model``，之后每次换 ``cfg.llm_fallback_model`` 并间隔
    ``llm_fallback_backoff_sec`` 秒；网络超时、HTTP 非 200、content 为空、抛异常
    这四类都算失败并同样处理，因为对上层而言它们的结论都是「没拿到可用答案」。

    「额度耗尽」单独处理：``model_pool.classify_error`` 判为 ``quota`` 时把该模型
    写进 ``data/model_quota.json``（下次启动仍然生效），作废它在本次序列里的剩余
    重试，直接换下一个模型。其余失败（含 429 限流）只占一次重试预算，不写额度
    文件——429 是「现在太忙」，不代表额度没了，拉黑会让还有额度的模型白白失效。

    ``temperature`` 是二次独立作答用来拉开差异的参数。部分模型/部署不接受该
    字段并直接回 400，这种情况不该算作「模型不可用」去触发备用模型。处理分两层：
    调用前用 ``supports_temperature`` 按模型名判断，已知不接受的模型（如 kimi-k3
    系列）直接不下发；万一名单没覆盖，撞到 400 时去掉该字段在同一模型上补试一次，
    并把该模型记进运行时名单，后续请求不再重复踩同一个 400。

    Args:
        question: 题干文本。
        cfg: 查询配置，含模型名、重试次数、间隔、max_tokens 与超时。
        api_key: 通义千问 API Key，取自环境变量 ALIYUN_API_KEY。
        prompt_template: 提示词模板，需含 ``{question}`` 占位符。
        temperature: 采样温度；为 None 时不下发该字段，沿用服务端默认值。
        raise_on_exhausted: 整条链都耗尽时是否抛 ``QuotaExhaustedError``。主答题
            与讨论题传 True（继续跑没有意义，中断并保留断点）；讲义复查、冲突仲裁
            这类可选辅助传 False（拿不到就当这一路不可用，不拖垮整题）。

    Returns:
        tuple: ``(答案, 耗时秒, 错误信息, 最终使用模型, 降级次数)``。全部失败时
        答案为 None、错误信息为最后一次失败原因。

    Raises:
        QuotaExhaustedError: 链上模型全部额度耗尽且 ``raise_on_exhausted`` 为 True。
    """
    start = time.perf_counter()
    queue = plan_llm_attempts(cfg)
    if not queue:
        exhausted = [
            str(getattr(cfg, "llm_model", "") or ""),
            str(getattr(cfg, "llm_fallback_model", "") or ""),
        ]
        if raise_on_exhausted:
            raise QuotaExhaustedError("作答模型额度已全部耗尽", models=exhausted)
        return None, 0.0, "作答模型额度已全部耗尽", "", 0

    last_error = "未执行"
    used_model = queue[0]
    fallback_count = 0
    tries = 0

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    def _post(payload_body: dict) -> dict:
        """按当前 payload 发起一次请求，仅在参数兼容重试时复用。

        Args:
            payload_body: 完整请求体。

        Returns:
            dict: 接口返回的 JSON 对象。
        """
        return http_client.post_json(
            chat_url(),
            payload=payload_body,
            headers=headers,
            timeout=cfg.query_timeout_sec,
        )

    while queue:
        model = queue.pop(0)
        attempt = tries
        tries += 1
        used_model = model
        fallback_count = attempt

        if attempt > 0:
            time.sleep(max(0, cfg.llm_fallback_backoff_sec))

        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt_template.format(question=question)}],
            "max_tokens": cfg.llm_max_tokens,
        }
        if temperature is not None and supports_temperature(model):
            payload["temperature"] = temperature
        try:
            try:
                data = _post(payload)
            except HttpStatusError as exc:
                # 只在报错确指 temperature 时才去字段补试，不消耗降级名额，
                # 避免把「参数不兼容」误判成「模型不可用」。若 400 是别的参数
                # （如 max_tokens 超限）引起的，去掉 temperature 也救不回来，
                # 反而白烧一次请求、并把这个模型错记进「不支持 temperature」，
                # 所以这里必须校验报错文案，不能只看状态码。
                if (
                    exc.status_code in (400, 422)
                    and "temperature" in payload
                    and "temperature" in str(exc.message).lower()
                ):
                    remember_no_temperature(model)
                    payload.pop("temperature")
                    logger.warning("模型 %s 不接受 temperature 参数，去掉后重试：%s", model, exc.message)
                    data = _post(payload)
                else:
                    raise
            content = _extract_content(data)
            logger.info(
                "LLM 调用成功：model=%s，第 %d 次尝试，耗时 %.2fs",
                model, attempt, time.perf_counter() - start,
            )
            return content, time.perf_counter() - start, None, model, fallback_count
        except HttpStatusError as exc:
            last_error = f"{type(exc).__name__}: {exc.message}"
            if model_pool.classify_error(exc.status_code, exc.message) == "quota":
                # 额度耗尽：写额度文件（永久跳过）+ 作废该模型剩余重试，换下一个
                model_pool.mark_exhausted(
                    model, f"HTTP {exc.status_code}：{exc.message[:120]}"
                )
                queue = [m for m in queue if m != model]
                logger.warning(
                    "模型 %s 额度耗尽，已写入额度文件；本次剩余可尝试 %d 次",
                    model, len(queue),
                )
                if not queue:
                    if raise_on_exhausted:
                        raise QuotaExhaustedError(
                            "作答模型额度已全部耗尽", models=[model]
                        ) from exc
                    return (
                        None,
                        time.perf_counter() - start,
                        last_error,
                        model,
                        fallback_count,
                    )
                continue
        except AppError as exc:
            last_error = f"{type(exc).__name__}: {exc.message}"
        except Exception as exc:
            last_error = f"未预期错误: {exc}"

        logger.warning(
            "LLM 调用失败：model=%s，第 %d 次尝试，原因=%s（降级切换）",
            model, attempt, last_error,
        )

    logger.error("LLM 全部尝试失败：%s（共 %d 次）", last_error, tries)
    return None, time.perf_counter() - start, last_error, used_model, fallback_count


def query_notes_retry(
    question: str,
    cfg: AnswerConfig,
    api_key: Optional[str] = None,
) -> tuple[Optional[str], float, Optional[str], str]:
    """讲义复查：题干已拼入讲义原文，要求严格照讲义再答一次。

    与仲裁的区别是提示词：仲裁用 ``CHECK_PROMPT`` 让备用模型独立复核，复查用
    :data:`NOTES_RETRY_PROMPT` 明确要求照讲义里的具体数值作答。主模型与复核
    给出「无法确定」或互相冲突时，讲义里往往写着课上的特定取值，这是在放弃
    之前值得再试的一次。仍用备用模型，避免主模型的同一处知识盲区再次出现。

    Args:
        question: 已拼好讲义上下文的题干。
        cfg: 查询配置，取备用模型、max_tokens 与超时。
        api_key: 显式传入的 API Key；为 None 时读环境变量 ALIYUN_API_KEY。

    Returns:
        tuple: ``(答案, 耗时秒, 错误信息, 使用模型)``。失败时答案为 None。
    """
    key = api_key if api_key is not None else os.environ.get("ALIYUN_API_KEY", "")
    temperature = getattr(cfg, "llm_arbiter_temperature", 0.2)
    # 与仲裁同理：强制主模型指向备用、禁止降级，保证复查来源独立。
    retry_cfg = AnswerConfig(
        llm_model=cfg.llm_fallback_model,
        llm_fallback_model=cfg.llm_fallback_model,
        llm_fallback_retries=0,
        llm_fallback_backoff_sec=0,
        llm_max_tokens=cfg.llm_max_tokens,
        llm_check_enabled=False,
        llm_arbiter_enabled=False,
        llm_arbiter_temperature=temperature,
        query_timeout_sec=cfg.query_timeout_sec,
        parallel_query=cfg.parallel_query,
        synonyms_file=cfg.synonyms_file,
        match_mode=cfg.match_mode,
    )
    answer, elapsed, error, model, _ = _query_llm(
        question, retry_cfg, key, NOTES_RETRY_PROMPT, temperature, raise_on_exhausted=False
    )
    logger.info("讲义复查：model=%s，答案=%s，耗时 %.2fs", model, answer, elapsed)
    return answer, elapsed, error, model


def query_arbiter(
    question: str,
    cfg: AnswerConfig,
    api_key: Optional[str] = None,
) -> tuple[Optional[str], float, Optional[str], str]:
    """跨模型第三票：强制用备用模型再答一次，作为独立一票参与投票。

    触发时机有两处（见 ``quiz.solve_page``）：投票没形成两票一致时的平局仲裁，
    以及两票一致但**同源**（主模型与复核都是 ``qwen4-max``）时补的独立校验。
    后者是实测逼出来的：同模型两票一致只证明自洽，17 题里有两票一起答错的案例。

    主模型与复核是同一个 ``qwen4-max``，实测两者错误高度相关（同一题两次可能
    一起答错），因此需要换一个**不同厂商/不同权重**的模型来打破平局。这里用
    ``cfg.llm_fallback_model``（kimi-k3.1-pro），并把重试次数设为 0——仲裁的
    意义就在于来源独立，若它失败后降级回主模型就失去意义了，宁可返回失败让
    上层维持原票。温度取 ``llm_arbiter_temperature``（默认 0.2），
    比复核的 0.8 更收敛，减少仲裁本身的抖动。

    Args:
        question: 题干文本。
        cfg: 查询配置，取备用模型名、温度、max_tokens 与超时。
        api_key: 显式传入的 API Key；为 None 时读环境变量 ALIYUN_API_KEY。

    Returns:
        tuple: ``(答案, 耗时秒, 错误信息, 使用模型)``。失败时答案为 None。
    """
    key = api_key if api_key is not None else os.environ.get("ALIYUN_API_KEY", "")
    temperature = getattr(cfg, "llm_arbiter_temperature", 0.2)

    # 构造一份临时配置：主模型指向备用模型、禁止降级，这样 _query_llm 第一次
    # 调用就是 kimi，且失败时不会退回 qwen4-max。
    arbiter_cfg = AnswerConfig(
        llm_model=cfg.llm_fallback_model,
        llm_fallback_model=cfg.llm_fallback_model,
        llm_fallback_retries=0,
        llm_fallback_backoff_sec=0,
        llm_max_tokens=cfg.llm_max_tokens,
        llm_check_enabled=False,
        llm_arbiter_enabled=False,
        llm_arbiter_temperature=temperature,
        query_timeout_sec=cfg.query_timeout_sec,
        parallel_query=cfg.parallel_query,
        synonyms_file=cfg.synonyms_file,
        match_mode=cfg.match_mode,
    )
    answer, elapsed, error, model, _ = _query_llm(
        question, arbiter_cfg, key, CHECK_PROMPT, temperature, raise_on_exhausted=False
    )
    logger.info("冲突仲裁：model=%s，答案=%s，耗时 %.2fs", model, answer, elapsed)
    return answer, elapsed, error, model


def _discussion_context(cfg: AnswerConfig, section_title: str = "") -> str:
    """拼讨论题要附带的课程背景块（课程名 + 本节在章节树里的位置）。

    讨论题没有选项、没有讲义条目可检索，模型唯一的线索就是题干本身，很容易
    漂到训练语料里「最像」的框架上（在 Azkaban 那节写出 Airflow 的例子）。
    因此这里补两块最便宜也最稳的信息：课程名与「章 / 节」标题。

    Args:
        cfg: 查询配置，取 ``course_context`` 作为课程名。
        section_title: 本节位置描述，形如「第7章 分布式采集 / 任务七 分布式采集」。

    Returns:
        str: 可直接附在题干后的背景文本；两块都缺时返回空串。
    """
    parts: list[str] = []
    hint = str(getattr(cfg, "course_context", "") or "").strip()
    if hint:
        parts.append(f"【课程背景：{hint}】")
    title = str(section_title or "").strip()
    if title:
        parts.append(f"【本节：{title}】")
    return "\n".join(parts)


def compose_discussion_answer(
    question: str,
    cfg: AnswerConfig,
    api_key: Optional[str] = None,
    temperature: float = 0.7,
    section_title: str = "",
) -> Optional[str]:
    """就一道讨论题生成一段可直接发帖的回答。

    与选择题链路完全分离：这里不需要投票，也不需要搜题（讨论题没有标准答案，
    搜题接口只会返回无关题目）。温度取 0.7 而不是 0.2，讨论题要的是可读的论证
    而不是唯一解，过低温度会让回答干瘪且千篇一律。

    Args:
        question: 讨论题题目文本。
        cfg: 查询配置，取模型名、重试与 max_tokens，以及 ``course_context``。
        api_key: 显式传入的 API Key；为 None 时读环境变量 ALIYUN_API_KEY。
        temperature: 采样温度，默认 0.7。
        section_title: 本节位置描述（章 / 节标题），附在题干后限定回答范围。

    Returns:
        Optional[str]: 回答正文；模型全部失败时返回 None。
    """
    key = api_key if api_key is not None else os.environ.get("ALIYUN_API_KEY", "")
    # 讨论回答比选择题长得多（要求 200–300 字，还要容纳模型的 reasoning_content），
    # 沿用选择题的 llm_max_tokens=800 会在推理阶段就把额度用完，最终 content 为空
    # （finish_reason=length），一次都发不出去。这里单独放大并对齐超时。
    try:
        run_cfg = replace(
            cfg,
            llm_max_tokens=DISCUSSION_MAX_TOKENS,
            query_timeout_sec=DISCUSSION_TIMEOUT_SEC,
            llm_fallback_retries=min(int(getattr(cfg, "llm_fallback_retries", 1)), 1),
        )
    except (TypeError, ValueError):
        run_cfg = cfg
    context = _discussion_context(cfg, section_title)
    prompt_question = f"{question}\n\n{context}" if context else question
    answer, elapsed, error, model, _ = _query_llm(
        prompt_question, run_cfg, key, DISCUSSION_PROMPT, temperature
    )
    if not answer:
        logger.warning("讨论题生成失败：%s", error)
        return None
    logger.info("讨论题生成完成：model=%s，%d 字，耗时 %.2fs", model, len(answer), elapsed)
    return answer


def query(question: str, cfg: AnswerConfig, api_key: Optional[str] = None) -> QueryResult:
    """并行发起搜题与两次独立 LLM 作答；单路失败不阻塞其它路。

    三路互不依赖，并行执行可把单题耗时压到「最慢那一路」。第二次 LLM 作答用
    不同提示词与较高温度，与首次形成「同模型不同路径」的交叉校验：两次都对才
    说明结论稳定，只对一次说明模型自己都没把握，交给上层按「跳过」处理。

    若 ``cfg.parallel_query`` 关闭则顺序执行，便于在受限网络下定位是哪个接口慢。

    Args:
        question: 题干文本。
        cfg: 查询配置。
        api_key: 显式传入的 API Key；为 None 时读环境变量 ALIYUN_API_KEY。

    Returns:
        QueryResult: 含三路答案、耗时、错误信息、实际模型与降级次数。
    """
    key = api_key if api_key is not None else os.environ.get("ALIYUN_API_KEY", "")
    check_on = bool(getattr(cfg, "llm_check_enabled", True))
    check_temp = getattr(cfg, "llm_check_temperature", 0.8)

    if cfg.parallel_query:
        with ThreadPoolExecutor(max_workers=3 if check_on else 2) as pool:
            search_future = pool.submit(_query_search, question, cfg)
            llm_future = pool.submit(_query_llm, question, cfg, key)
            check_future = (
                pool.submit(_query_llm, question, cfg, key, CHECK_PROMPT, check_temp)
                if check_on
                else None
            )
            search_answer, search_elapsed, search_error = search_future.result()
            llm_answer, llm_elapsed, llm_error, model, fallback_count = llm_future.result()
            if check_future is not None:
                (
                    check_answer,
                    check_elapsed,
                    check_error,
                    check_model,
                    check_fallback,
                ) = check_future.result()
            else:
                check_answer, check_elapsed, check_error = None, 0.0, "二次作答已关闭"
                check_model, check_fallback = "", 0
    else:
        search_answer, search_elapsed, search_error = _query_search(question, cfg)
        llm_answer, llm_elapsed, llm_error, model, fallback_count = _query_llm(question, cfg, key)
        if check_on:
            (
                check_answer,
                check_elapsed,
                check_error,
                check_model,
                check_fallback,
            ) = _query_llm(question, cfg, key, CHECK_PROMPT, check_temp)
        else:
            check_answer, check_elapsed, check_error = None, 0.0, "二次作答已关闭"
            check_model, check_fallback = "", 0

    return QueryResult(
        question=question,
        search_answer=search_answer,
        llm_answer=llm_answer,
        llm_check_answer=check_answer,
        search_elapsed=search_elapsed,
        llm_elapsed=llm_elapsed,
        llm_check_elapsed=check_elapsed,
        llm_model_used=model,
        llm_check_model_used=check_model,
        llm_fallback_count=fallback_count,
        llm_check_fallback_count=check_fallback,
        llm_error=llm_error,
        llm_check_error=check_error,
        search_error=search_error,
    )
