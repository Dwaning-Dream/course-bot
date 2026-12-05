"""图片文字识别：把课程讲义 / 思维导图的页面图片转成纯文本。

学习通文档任务点是「图片型预览」——服务端把 doc/pdf 每页渲染成 png，前端用
pdf.js 逐页展示，DOM 里没有文字层。要拿到讲义原文只能对页面图做 OCR。本地
没有可用 OCR 引擎（该环境 pip 源不可用），因此走云端多模态模型。

模型按「免费额度池」顺序使用：``qwen3.8-omni-flash`` → ``qwen3.5-ocr`` →
``qwen-vl-ocr``。某个模型返回额度耗尽就永久标记并换下一个；整条链都耗尽时抛
:class:`QuotaExhaustedError`，由采集流程中断并写断点，**不再静默返回空串**——
静默会让「额度用完了」表现成「讲义是空的」，误导排查。

普通失败（单页超时、5xx、返回空内容）仍然返回空串：讲义是增强项，缺一页不该
中断答题流程。

**输出合法性哨兵**：``qwen-vl-ocr`` 是文本检测 / 版面分析专用模型，对 PPT 页面
图经常返回 ``896,66,31,151,90`` 这类文本框坐标而不是正文（实测第 51 节 13 页
全部如此，1999 字全是数字）。这种结果字数不为零、不报错，会被当成「识别成功」
写进知识库，属于静默污染。因此每次识别后都过 :func:`looks_like_layout`，判为
版面坐标就当作该模型失败，换下一个。
"""
from __future__ import annotations

import base64
import html
import os
import re
import time
from typing import Optional

import requests

import model_pool
from exceptions import HttpStatusError, QuotaExhaustedError
from logger import get

logger = get(__name__)

DEFAULT_LLM_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def chat_url() -> str:
    """返回多模态模型端点（与作答侧共用同一套覆盖规则）。

    Returns:
        str: 形如 ``<base>/chat/completions``；base 优先取环境变量
        ``ALIYUN_BASE_URL``，未设置时用百炼公共端点。
    """
    base = (os.environ.get("ALIYUN_BASE_URL") or "").strip() or DEFAULT_LLM_BASE_URL
    return base.rstrip("/") + "/chat/completions"

# 识别模型：多模态模型能稳定输出正文，额度用完由 model_pool 自动切到下一个。
# ``qwen-vl-ocr`` 排在末位而不是首位——它默认走文本检测模式，返回版面坐标而非
# 正文，详见模块 docstring 的「输出合法性哨兵」。
OCR_MODEL = "qwen3.8-omni-flash"
OCR_FALLBACK_MODEL = "qwen3.5-ocr"
OCR_PROMPT = (
    "请逐字转录这张图片里的全部文字，保持原有换行与配置项/命令的缩进格式，"
    "不要总结、不要解释、不要补全看不清的内容。只输出文字本身，"
    "不要输出坐标、边界框、版面信息或任何标记。"
)
OCR_MAX_TOKENS = 2000
OCR_TIMEOUT_SEC = 120

# 下载失败重试：CDN 偶发 SSL EOF（实测一页 13 张图丢 3 张），单次失败就跳过
# 会静默丢页，必须退避重试。
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_BACKOFF_SEC = (0.5, 1.5, 3.0)

# 版面坐标输出的两种形态：纯数字行（x1,y1,x2,y2,angle）与模型自带的检测标记。
_COORD_LINE_RE = re.compile(r"^\s*\d{1,5}(?:\s*[,，]\s*\d{1,5}){2,5}\s*$")
_COORD_MARK_RE = re.compile(r"<\|det\|>|<\|\/?ref\|>|\"bbox\"|\"poly\"|\[\[\s*\d+\s*,\s*\d+", re.I)
# 一行里非文字字符（数字/逗号/空格/标点）占比超过这个值就基本不是正文
_COORD_CHAR_RATIO = 0.85


def _data_url(data: bytes, mime: str = "image/png") -> str:
    """把图片字节编码成 data URL，供视觉模型接口直接读取。

    Args:
        data: 图片原始字节。
        mime: MIME 类型，默认 png。

    Returns:
        str: 形如 ``data:image/png;base64,....`` 的字符串。
    """
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def looks_like_layout(text: str) -> bool:
    """判断识别结果是不是版面坐标（而不是正文）。

    三种命中任一即判为坐标输出：

    1. 带模型自己的检测标记（``<|det|>``、``<|ref|>``、``bbox``、``poly``）；
    2. 纯坐标行占比 ≥ 40%（一行至少 3 个逗号分隔的数字）；
    3. 数字与标点合计占比 ≥ 85%，且至少有一行纯坐标行。

    第 3 条是兜底：有的模型会把整页压成一行 ``[100,200,300,400]``，按行判断会
    漏掉，只能看字符构成。

    Args:
        text: 模型返回的文本。

    Returns:
        bool: True 表示这是坐标 / 版面信息，应判为识别失败。
    """
    body = str(text or "").strip()
    if not body:
        return False
    if _COORD_MARK_RE.search(body):
        return True

    lines = [ln for ln in body.splitlines() if ln.strip()]
    if not lines:
        return False
    coord_lines = sum(1 for ln in lines if _COORD_LINE_RE.match(ln))
    if coord_lines and coord_lines / len(lines) >= 0.4:
        return True

    total = len(body)
    digit_like = sum(1 for ch in body if ch.isdigit() or ch in ",，[]() ")
    return bool(coord_lines) and digit_like / total >= _COORD_CHAR_RATIO


def _html_to_text(raw: str) -> str:
    """把备用模型返回的 HTML 片段还原成带换行的纯文本。

    ``qwen-vl-ocr`` 会把整页包进 ``<html><body>`` 并用 ``<p>/<li>`` 分段。直接
    去标签会把所有行粘成一段，导致后续按行切分知识条目失效，因此先把块级标签
    换成换行再剥标签。

    Args:
        raw: 模型返回的原始文本。

    Returns:
        str: 去标签后的纯文本，空行已压缩。
    """
    text = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", raw)
    text = re.sub(r"(?i)</\s*(p|div|li|tr|h[1-6])\s*>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [ln.strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def ocr_image(
    data: bytes,
    model: str = "",
    fallback_model: str = "",
    api_key: Optional[str] = None,
    prompt: str = OCR_PROMPT,
    max_tokens: int = OCR_MAX_TOKENS,
    timeout: int = OCR_TIMEOUT_SEC,
    mime: str = "image/png",
) -> str:
    """识别单张图片里的文字，按免费额度池顺序自动切换模型。

    每个候选模型的失败原因分三类处理：额度耗尽则永久标记并换下一个；鉴权失败
    直接中断（换模型没用）；其余失败（超时、5xx、空内容）跳过该模型继续试。
    只有「整条链都耗尽」才抛异常，普通失败仍返回空串。

    Args:
        data: 图片字节。
        model: 首选模型；为空时用 :data:`OCR_MODEL`。
        fallback_model: 次选模型；为空时用 :data:`OCR_FALLBACK_MODEL`。
        api_key: API Key；为 None 时读环境变量 ``ALIYUN_API_KEY``。
        prompt: 识别提示词。
        max_tokens: 输出上限；一页讲义约 1200 字，留 2000 足够且能拦住异常长输出。
        timeout: 单次请求超时秒数。
        mime: 图片 MIME 类型。

    Returns:
        str: 识别出的纯文本；所有候选都普通失败时返回空串。

    Raises:
        QuotaExhaustedError: 所有候选模型的免费额度都已耗尽。
        HttpStatusError: API Key 无效或无权限。
    """
    key = api_key if api_key is not None else os.environ.get("ALIYUN_API_KEY", "")
    if not key:
        logger.warning("未设置 ALIYUN_API_KEY，跳过图片识别")
        return ""
    if not data:
        return ""

    url = _data_url(data, mime=mime)
    state = model_pool.load_state()
    candidates = model_pool.pick_models(
        [model or OCR_MODEL, fallback_model or OCR_FALLBACK_MODEL], state=state
    )
    if not candidates:
        raise QuotaExhaustedError(
            "所有 OCR 模型的免费额度都已耗尽（%s）" % (state.summary() or "无可用模型"),
            models=list(state.exhausted),
        )

    quota_hit = False
    for idx, name in enumerate(candidates):
        payload = {
            "model": name,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": url}},
                    ],
                }
            ],
            "max_tokens": max_tokens,
        }
        start = time.perf_counter()
        try:
            resp = requests.post(
                chat_url(),
                json=payload,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                timeout=timeout,
            )
        except requests.RequestException as exc:
            logger.warning("OCR(%s) 请求失败：%s", name, exc)
            continue
        if resp.status_code != 200:
            kind = model_pool.classify_error(resp.status_code, resp.text)
            if kind == "quota":
                quota_hit = True
                state = model_pool.mark_exhausted(name, resp.text[:200])
                continue
            if kind == "auth":
                raise HttpStatusError(
                    resp.status_code,
                    f"OCR 鉴权失败（{name}）：{resp.text[:160]}",
                )
            logger.warning("OCR(%s) HTTP %s：%s", name, resp.status_code, resp.text[:160])
            continue
        try:
            body = resp.json()
            content = (
                body.get("choices", [{}])[0].get("message", {}).get("content") or ""
            ).strip()
        except (ValueError, IndexError, AttributeError) as exc:
            logger.warning("OCR(%s) 响应解析失败：%s", name, exc)
            continue
        if not content:
            logger.warning("OCR(%s) 返回空内容（可能被 max_tokens 截断）", name)
            continue
        # 备用模型返回 HTML，主模型返回纯文本；统一成纯文本便于后续切分
        if "<" in content and ">" in content:
            content = _html_to_text(content)
        # 坐标哨兵：字数不为零、无报错、但内容是版面框，必须当失败处理，否则会
        # 被当成「识别成功」写进知识库（第 51 节泰 10 条垃圾条目即此）。
        if looks_like_layout(content):
            logger.warning(
                "OCR(%s) 返回的是版面坐标而非正文（%d 字，样例：%s），视为失败并换下一个模型",
                name,
                len(content),
                content[:60].replace("\n", " / "),
            )
            continue
        logger.info(
            "OCR(%s) 完成：%d 字，%.1fs%s",
            name,
            len(content),
            time.perf_counter() - start,
            "" if idx == 0 else "（降级）",
        )
        return content

    # 走到这里说明没拿到任何内容。若本轮有额度命中且链路已空，就是真的用完了；
    # 否则只是这一页运气差（超时/空内容），返回空串让调用方跳过该页。
    remaining = model_pool.pick_models(None, state=model_pool.load_state())
    if not remaining:
        latest = model_pool.load_state()
        raise QuotaExhaustedError(
            "所有 OCR 模型的免费额度都已耗尽（%s）" % (latest.summary() or "无可用模型"),
            models=list(latest.exhausted),
        )
    if quota_hit:
        logger.warning("部分模型额度耗尽，本页改用剩余模型仍失败，跳过该页")
    return ""


def ocr_url(url: str, api_key: Optional[str] = None, **kwargs) -> str:
    """下载图片后识别文字。

    讲义页面图放在独立的 CDN（s3.cldisk.com）上，直链无需登录 Cookie，因此用
    普通 requests 下载即可，不必把浏览器上下文传进来。

    下载走 :data:`DOWNLOAD_ATTEMPTS` 次退避重试：CDN 偶发 ``SSL:
    UNEXPECTED_EOF_WHILE_READING``（实测 13 页丢 3 页），单次失败就跳过会静默
    丢页，而丢页不会有任何报错，只是讲义内容少一块。

    Args:
        url: 图片直链。
        api_key: API Key；为 None 时读环境变量。
        **kwargs: 透传给 :func:`ocr_image` 的参数（模型、超时等）。

    Returns:
        str: 识别出的纯文本；下载或识别失败时返回空串。
    """
    content = b""
    mime = "image/png"
    last = "未知原因"
    for attempt in range(DOWNLOAD_ATTEMPTS):
        try:
            resp = requests.get(url, timeout=60)
        except requests.RequestException as exc:
            last = str(exc)
        else:
            if resp.status_code == 200 and resp.content:
                content = resp.content
                mime = (
                    resp.headers.get("Content-Type", "image/png").split(";")[0].strip()
                    or "image/png"
                )
                break
            last = f"HTTP {resp.status_code}"
        if attempt < DOWNLOAD_ATTEMPTS - 1:
            delay = DOWNLOAD_BACKOFF_SEC[min(attempt, len(DOWNLOAD_BACKOFF_SEC) - 1)]
            logger.info(
                "讲义图片下载失败（第 %d/%d 次：%s），%.1fs 后重试",
                attempt + 1,
                DOWNLOAD_ATTEMPTS,
                last[:120],
                delay,
            )
            time.sleep(delay)

    if not content:
        logger.warning(
            "讲义图片下载失败（已重试 %d 次）：%s（%s）", DOWNLOAD_ATTEMPTS, url[:80], last
        )
        return ""
    return ocr_image(content, api_key=api_key, mime=mime, **kwargs)
