"""双路查询与 LLM 降级重试测试（HTTP 全部 mock）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import answer_query as aq  # noqa: E402
from config import AnswerConfig  # noqa: E402
from exceptions import ContentEmptyError, HttpStatusError, NetworkTimeoutError  # noqa: E402

PROMPT = "{question}"


def test_clean_search_answer():
    assert aq._clean_search_answer("#具有记忆能力 #能自动运行") == "具有记忆能力#能自动运行"


def test_llm_fallback_succeeds_on_second_attempt(monkeypatch):
    cfg = AnswerConfig(llm_fallback_retries=3, llm_fallback_backoff_sec=0)
    calls = []

    def fake_post(url, payload, headers, timeout):
        calls.append(payload["model"])
        if len(calls) == 1:
            raise ContentEmptyError("content 为空")
        return {"choices": [{"message": {"content": "传输层"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    answer, _, error, model, count = aq._query_llm("题目", cfg, "fake-key", PROMPT)

    assert answer == "传输层"
    assert error is None
    assert model == "kimi-k3.1-pro"
    assert count == 1
    assert calls == ["qwen4-max", "kimi-k3.1-pro"]


def test_llm_all_attempts_failed(monkeypatch):
    cfg = AnswerConfig(llm_fallback_retries=3, llm_fallback_backoff_sec=0)
    calls = []

    def fake_post(url, payload, headers, timeout):
        calls.append(payload["model"])
        raise HttpStatusError(500, "服务错误")

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    answer, _, error, model, count = aq._query_llm("题目", cfg, "fake-key", PROMPT)

    assert answer is None
    assert error is not None
    assert len(calls) == 4
    assert calls[0] == "qwen4-max"
    assert all(m == "kimi-k3.1-pro" for m in calls[1:])
    assert count == 3


def test_timeout_triggers_fallback(monkeypatch):
    cfg = AnswerConfig(llm_fallback_retries=1, llm_fallback_backoff_sec=0)

    def fake_post(url, payload, headers, timeout):
        if payload["model"] == "qwen4-max":
            raise NetworkTimeoutError("超时")
        return {"choices": [{"message": {"content": "正确"}}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    answer, _, _, model, _ = aq._query_llm("题目", cfg, "fake-key", PROMPT)
    assert answer == "正确"
    assert model == "kimi-k3.1-pro"


def test_query_notes_retry_uses_fallback_model_and_notes_prompt(monkeypatch):
    """讲义复查强制走备用模型，避免主模型同一处知识盲区重复出现。"""
    cfg = AnswerConfig(llm_fallback_model="kimi-k3.1-pro", llm_fallback_retries=3)
    calls = []

    def fake_post(url, payload, headers, timeout):
        calls.append(payload)
        return {"choices": [{"message": {"content": "B"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    answer, _, error, model = aq.query_notes_retry(
        "【课程操作手册】capacity=1000\n本次配置文件中 Channel 的最大 Event 数量是", cfg, "fake-key"
    )
    assert answer == "B"
    assert error is None
    assert model == "kimi-k3.1-pro"
    assert len(calls) == 1  # 禁止降级，只查一次
    assert "讲义原文" in calls[0]["messages"][0]["content"]


def test_query_parallel_returns_both(monkeypatch):
    cfg = AnswerConfig(parallel_query=True, llm_fallback_retries=0)

    def fake_get(url, params, headers, timeout):
        # 必须带 content：搜题接口用它做命中校验，防止无关题答案污染投票
        return {"code": 200, "data": {"answer": "#传输层", "content": "题目"}}

    def fake_post(url, payload, headers, timeout):
        return {"choices": [{"message": {"content": "传输层"}}]}

    monkeypatch.setattr(aq.http_client, "get_json", fake_get)
    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    result = aq.query("题目", cfg, api_key="fake")
    assert result.both_ok
    assert result.search_answer == "传输层"
    assert result.llm_answer == "传输层"
    assert result.llm_fallback_count == 0


def test_match_score_distinguishes_hit_from_unrelated():
    """命中判据必须能区分精确命中、相似但不同、完全无关三种情况。"""
    question = "采集持续更新的本地日志文件，实时性强、配置最简单的 Source 是"
    exact = aq._match_score(question, question)
    unrelated = aq._match_score(question, "T31网管的时钟源闭锁的功能表示将此时钟源设置为不可用")
    assert exact == 1.0
    assert unrelated < 0.5


def test_query_search_rejects_unrelated_match(monkeypatch):
    """接口返回无关题的答案时必须判为未命中，不能污染投票。"""
    cfg = AnswerConfig()

    def fake_get(url, params, headers, timeout):
        # 接口实际匹配到的是另一道题，answer 是那道题的答案
        return {
            "code": 200,
            "data": {
                "answer": "正确",
                "content": "T31网管的时钟源闭锁的功能表示将此时钟源设置为不可用",
            },
        }

    monkeypatch.setattr(aq.http_client, "get_json", fake_get)
    ans, _, err = aq._query_search(
        "采集持续更新的本地日志文件，实时性强、配置最简单的 Source 是", cfg
    )
    assert ans is None
    assert "未命中" in err


def test_query_search_strips_context_prefix(monkeypatch):
    """课程上下文前缀必须在查询前剥掉，否则接口拿前缀去搜会返回无关题。"""
    cfg = AnswerConfig()
    captured = {}

    def fake_get(url, params, headers, timeout):
        captured["q"] = params["q"]
        return {"code": 200, "data": {"answer": "正确", "content": captured["q"]}}

    monkeypatch.setattr(aq.http_client, "get_json", fake_get)
    aq._query_search("【课程背景：Flume】\n计算机的特点是（ ）。\nA. 选项一", cfg)
    assert captured["q"] == "计算机的特点是（ ）。"


def test_discussion_prompt_carries_course_and_section(monkeypatch):
    """讨论题必须带上课程名与本节位置，否则模型会拿别家框架举例。"""
    seen = {}

    def fake_post(url, payload, headers, timeout):
        seen["prompt"] = payload["messages"][0]["content"]
        return {"choices": [{"message": {"content": "回答正文"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    cfg = AnswerConfig(course_context="Flume")
    out = aq.compose_discussion_answer(
        "Flume 的 Channel 怎么选？",
        cfg,
        "fake-key",
        section_title="第7章 分布式采集 / 任务七 分布式采集",
    )

    assert out == "回答正文"
    assert "【课程背景：Flume】" in seen["prompt"]
    assert "【本节：第7章 分布式采集 / 任务七 分布式采集】" in seen["prompt"]
    # 背景块必须排在题干之后，避免占掉「讨论题：」这一行
    assert seen["prompt"].index("Channel 怎么选") < seen["prompt"].index("【本节：")


def test_discussion_prompt_without_section_title_has_no_section_block(monkeypatch):
    """读不到节标题时退回原行为，不能凭空造一个【本节】块。"""
    seen = {}

    def fake_post(url, payload, headers, timeout):
        seen["prompt"] = payload["messages"][0]["content"]
        return {"choices": [{"message": {"content": "回答正文"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    cfg = AnswerConfig(course_context="Flume")
    aq.compose_discussion_answer("题目", cfg, "fake-key", section_title="")

    assert "【本节：" not in seen["prompt"]
    assert "【课程背景：Flume】" in seen["prompt"]


# ---------- temperature 按模型跳过 ----------


@pytest.fixture()
def fresh_temp_cache():
    """每个用例前后清空运行时名单，避免全局状态在测试间串味。"""
    aq.reset_temperature_cache()
    yield
    aq.reset_temperature_cache()


def test_supports_temperature_by_prefix_and_case(fresh_temp_cache):
    """静态名单按前缀且忽略大小写匹配，空模型名保持放行。"""
    assert aq.supports_temperature("Kimi-K3") is False
    assert aq.supports_temperature("kimi-k3.1-pro") is False
    assert aq.supports_temperature("qwen4-max") is True
    assert aq.supports_temperature("") is True


def test_kimi_never_receives_temperature(monkeypatch, fresh_temp_cache):
    """kimi 命中静态名单时，第一发请求就不该带 temperature。"""
    cfg = AnswerConfig(llm_fallback_retries=1, llm_fallback_backoff_sec=0)
    seen = []

    def fake_post(url, payload, headers, timeout):
        seen.append((payload["model"], "temperature" in payload))
        if payload["model"] == "qwen4-max":
            raise ContentEmptyError("content 为空")
        return {"choices": [{"message": {"content": "Anaconda"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    answer, _, _, model, _ = aq._query_llm("题目", cfg, "fake-key", PROMPT, temperature=0.2)

    assert answer == "Anaconda"
    assert model == "kimi-k3.1-pro"
    assert seen == [("qwen4-max", True), ("kimi-k3.1-pro", False)]


def test_unknown_model_400_drops_field_and_is_remembered(monkeypatch, fresh_temp_cache):
    """名单没覆盖的模型：撞一次 400 后补试成功，并且后续不再带该字段。"""
    cfg = AnswerConfig(
        llm_model="mystery-9",
        llm_fallback_model="mystery-9",
        llm_fallback_retries=0,
        llm_fallback_backoff_sec=0,
    )
    seen = []

    def fake_post(url, payload, headers, timeout):
        seen.append("temperature" in payload)
        if "temperature" in payload:
            raise HttpStatusError(400, "Parameter 'temperature' is not supported")
        return {"choices": [{"message": {"content": "描述性分析"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)

    first, _, error, _, _ = aq._query_llm("题目", cfg, "fake-key", PROMPT, temperature=0.2)
    assert first == "描述性分析"
    assert error is None
    assert seen == [True, False]
    assert aq.supports_temperature("mystery-9") is False

    # 第二次调用：已记住，直接不带字段，不再产生那个 400
    second, _, error2, _, _ = aq._query_llm("题目", cfg, "fake-key", PROMPT, temperature=0.2)
    assert second == "描述性分析"
    assert error2 is None
    assert seen == [True, False, False]


def test_non_temperature_400_still_falls_back(monkeypatch, fresh_temp_cache):
    """400 与 temperature 无关时不能吞掉，仍按原逻辑降级到备用模型。"""
    cfg = AnswerConfig(llm_fallback_retries=1, llm_fallback_backoff_sec=0)
    calls = []

    def fake_post(url, payload, headers, timeout):
        calls.append(payload["model"])
        if payload["model"] == "qwen4-max":
            raise HttpStatusError(400, "max_tokens 超出范围")
        return {"choices": [{"message": {"content": "备用答案"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    answer, _, _, model, _ = aq._query_llm("题目", cfg, "fake-key", PROMPT, temperature=0.2)

    assert answer == "备用答案"
    assert model == "kimi-k3.1-pro"
    assert calls == ["qwen4-max", "kimi-k3.1-pro"]
