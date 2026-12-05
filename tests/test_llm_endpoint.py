"""LLM 端点的来源与覆盖规则。

端点是「公共默认 + 环境变量覆盖」，目的是两件事：

- **不写死私有工作区端点**：那是个人基础设施标识，公开仓库不该带；
- **可移植**：他人克隆后用自己的 Key 打公共端点能直接跑通，不必改源码。

这几条一旦回退成硬编码，症状很隐蔽——本机一切正常，别人拿到的仓库第一次调用
就 401。因此单独用测试把「默认值」和「覆盖生效」都钉住。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import answer_query as aq  # noqa: E402
import ocr  # noqa: E402
from config import AnswerConfig  # noqa: E402

PUBLIC_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"


@pytest.fixture
def clean_env(monkeypatch):
    """清掉环境变量，保证默认值分支可测。"""
    monkeypatch.delenv("ALIYUN_BASE_URL", raising=False)
    return monkeypatch


def test_answer_query_defaults_to_public_endpoint(clean_env):
    assert aq.chat_url() == PUBLIC_BASE + "/chat/completions"


def test_ocr_defaults_to_public_endpoint(clean_env):
    assert ocr.chat_url() == PUBLIC_BASE + "/chat/completions"


def test_env_override_applies_to_both_modules(clean_env):
    clean_env.setenv("ALIYUN_BASE_URL", "https://ws-example.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")

    assert aq.chat_url() == (
        "https://ws-example.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions"
    )
    # 作答侧与 OCR 侧必须同一套规则，否则改了环境变量只生效一半
    assert ocr.chat_url() == aq.chat_url()


def test_trailing_slash_is_collapsed(clean_env):
    clean_env.setenv("ALIYUN_BASE_URL", "https://example.com/v1//")

    assert aq.chat_url() == "https://example.com/v1/chat/completions"
    assert ocr.chat_url() == "https://example.com/v1/chat/completions"


def test_blank_env_falls_back_to_public(clean_env):
    """空串（常见于 `.env` 里留了个空键）不能拼出 ``/chat/completions`` 这种相对路径。"""
    clean_env.setenv("ALIYUN_BASE_URL", "   ")

    assert aq.chat_url() == PUBLIC_BASE + "/chat/completions"
    assert ocr.chat_url() == PUBLIC_BASE + "/chat/completions"


def test_query_llm_actually_sends_to_overridden_endpoint(clean_env):
    """光有个函数不够，要确认调用链真的用了它。"""
    clean_env.setenv("ALIYUN_BASE_URL", "https://example.com/proxy")
    seen = {}

    def fake_post(url, payload, headers, timeout):
        seen["url"] = url
        return {"choices": [{"message": {"content": "答案"}, "finish_reason": "stop"}]}

    clean_env.setattr(aq.http_client, "post_json", fake_post)
    cfg = AnswerConfig(llm_fallback_retries=0)
    aq._query_llm("题目", cfg, "fake-key", "{question}", temperature=None)

    assert seen["url"] == "https://example.com/proxy/chat/completions"
