"""HTTP 请求封装：超时、非 200、JSON 解析失败统一转为业务异常。

上层（搜题、LLM）只关心「拿到字典」或「拿到明确的失败类型」，不希望各自写一遍
try/except requests。统一收口后，降级逻辑只需判断异常类型即可。
"""
from __future__ import annotations

from typing import Any, Optional

import requests

from exceptions import HttpStatusError, NetworkTimeoutError, ResponseParseError
from logger import get

logger = get(__name__)

DEFAULT_TIMEOUT = 30


def _request(
    method: str,
    url: str,
    *,
    params: Optional[dict[str, Any]] = None,
    payload: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """统一的请求执行与异常归一化入口。

    连接错误与超时都归为 NetworkTimeoutError：对降级逻辑而言两者都是「网络侧
    没拿到结果」，无需区分。响应顶层不是对象也视为解析失败，因为后续代码一律
    按字典取值，放行会变成难查的 TypeError。

    Args:
        method: HTTP 方法，GET / POST。
        url: 完整请求地址。
        params: 查询参数（仅 GET 常用）。
        payload: 请求体，会以 JSON 序列化并自动带 Content-Type。
        headers: 额外请求头，如 Authorization。
        timeout: 超时秒数，作用于连接与读取。

    Returns:
        dict[str, Any]: 解析后的 JSON 对象。

    Raises:
        NetworkTimeoutError: 连接失败或超时。
        HttpStatusError: 状态码非 200。
        ResponseParseError: 响应不是合法 JSON，或顶层不是对象。
    """
    try:
        resp = requests.request(
            method,
            url,
            params=params,
            json=payload,
            headers=headers,
            timeout=timeout,
        )
    except requests.Timeout as exc:
        raise NetworkTimeoutError(f"请求超时：{url}") from exc
    except requests.RequestException as exc:
        raise NetworkTimeoutError(f"网络错误：{exc}") from exc

    if resp.status_code != 200:
        # 带上响应体片段：额度耗尽与参数错误同为 4xx，只能靠错误码/文案区分，
        # 调用方据此决定「换模型」还是「直接降级」。
        raise HttpStatusError(
            resp.status_code,
            f"HTTP {resp.status_code}：{url} | {resp.text[:300]}",
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise ResponseParseError(f"响应不是合法 JSON：{url}") from exc
    if not isinstance(data, dict):
        raise ResponseParseError(f"响应 JSON 顶层不是对象：{url}")
    return data


def get_json(
    url: str,
    params: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """发起 GET 请求并返回 JSON 对象。

    Args:
        url: 请求地址。
        params: 查询参数，会被 requests 自动编码。
        headers: 额外请求头；搜题接口要求 Content-Type 为 json。
        timeout: 超时秒数。

    Returns:
        dict[str, Any]: 解析后的 JSON 对象。

    Raises:
        NetworkTimeoutError: 网络异常或超时。
        HttpStatusError: 状态码非 200。
        ResponseParseError: 响应无法解析为 JSON 对象。
    """
    return _request("GET", url, params=params, headers=headers, timeout=timeout)


def post_json(
    url: str,
    payload: dict[str, Any],
    headers: Optional[dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """发起 POST 请求（JSON 体）并返回 JSON 对象。

    Args:
        url: 请求地址，如 LLM 的 chat/completions。
        payload: 请求体字典，会自动序列化。
        headers: 额外请求头，通常需带 Authorization。
        timeout: 超时秒数。

    Returns:
        dict[str, Any]: 解析后的 JSON 对象。

    Raises:
        NetworkTimeoutError: 网络异常或超时。
        HttpStatusError: 状态码非 200。
        ResponseParseError: 响应无法解析为 JSON 对象。
    """
    return _request("POST", url, payload=payload, headers=headers, timeout=timeout)
