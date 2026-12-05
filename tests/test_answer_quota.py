"""作答模型额度池测试：耗尽即切、写额度文件、全耗尽中断。

只覆盖 ``answer_query`` 的模型序列与 HTTP 分支，全部 mock，不发真实请求、不写
真实 ``data/model_quota.json``。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import answer_query as aq  # noqa: E402
import model_pool  # noqa: E402
from config import AnswerConfig  # noqa: E402
from exceptions import HttpStatusError, QuotaExhaustedError  # noqa: E402

PROMPT = "{question}"

# 阿里云额度耗尽的真实形态：403 + 响应体里的 AllocationQuota.FreeTierOnly
QUOTA_MESSAGE = (
    "HTTP 403：https://example/v1/chat/completions | "
    '{"error":{"code":"AllocationQuota.FreeTierOnly",'
    '"message":"free allocated quota exceeded"}}'
)


def _cfg(retries: int = 3) -> AnswerConfig:
    """构造测试用配置，重试不等待。"""
    return AnswerConfig(llm_fallback_retries=retries, llm_fallback_backoff_sec=0)


def _patch_state(monkeypatch, exhausted: dict | None = None) -> list[str]:
    """把额度读写换成内存实现，返回记录被标记的模型列表。"""
    state = model_pool.QuotaState(exhausted=dict(exhausted or {}))
    marked: list[str] = []

    monkeypatch.setattr(aq.model_pool, "load_state", lambda *a, **k: state)

    def fake_mark(model, reason="", *a, **k):
        marked.append(model)
        state.mark(model, reason)
        return state

    monkeypatch.setattr(aq.model_pool, "mark_exhausted", fake_mark)
    return marked


def test_plan_keeps_retry_slots_for_fallback_model():
    """重试预算落在备用模型上，不能去重，否则重试次数会被吃掉。"""
    plan = aq.plan_llm_attempts(_cfg(retries=2), state=model_pool.QuotaState())
    assert plan == ["qwen4-max", "kimi-k3.1-pro", "kimi-k3.1-pro"]


def test_plan_drops_exhausted_primary():
    """主模型耗尽后序列从备用模型开始。"""
    state = model_pool.QuotaState(exhausted={"qwen4-max": {"reason": "quota"}})
    plan = aq.plan_llm_attempts(_cfg(retries=2), state=state)
    assert plan == ["kimi-k3.1-pro", "kimi-k3.1-pro"]


def test_plan_empty_when_whole_chain_exhausted():
    """两个模型都耗尽时序列为空。"""
    state = model_pool.QuotaState(
        exhausted={"qwen4-max": {}, "kimi-k3.1-pro": {}}
    )
    assert aq.plan_llm_attempts(_cfg(), state=state) == []


def test_quota_error_marks_model_and_switches_immediately(monkeypatch):
    """403+额度文案 → 写额度文件、作废该模型剩余重试、直接换备用模型。"""
    marked = _patch_state(monkeypatch)
    calls: list[str] = []

    def fake_post(url, payload, headers, timeout):
        calls.append(payload["model"])
        if len(calls) == 1:
            raise HttpStatusError(403, QUOTA_MESSAGE)
        return {"choices": [{"message": {"content": "B"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    answer, _, error, model, _ = aq._query_llm("题目", _cfg(retries=3), "k", PROMPT)

    assert answer == "B"
    assert error is None
    assert model == "kimi-k3.1-pro"
    assert marked == ["qwen4-max"]
    # 主模型的 3 次重试全部作废，只留下备用模型那一次
    assert calls == ["qwen4-max", "kimi-k3.1-pro"]


def test_rate_limit_is_not_treated_as_exhausted(monkeypatch):
    """429 是「现在太忙」，不能拉黑模型，仍按普通失败重试。"""
    marked = _patch_state(monkeypatch)
    calls: list[str] = []

    def fake_post(url, payload, headers, timeout):
        calls.append(payload["model"])
        raise HttpStatusError(429, "HTTP 429：too many requests")

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)
    answer, _, error, _, _ = aq._query_llm("题目", _cfg(retries=3), "k", PROMPT)

    assert answer is None
    assert marked == []
    assert len(calls) == 4


def test_all_exhausted_at_entry_raises(monkeypatch):
    """进函数前两个模型就都耗尽了：直接抛，不再发请求。"""
    _patch_state(monkeypatch, {"qwen4-max": {}, "kimi-k3.1-pro": {}})
    calls: list[str] = []
    monkeypatch.setattr(
        aq.http_client,
        "post_json",
        lambda *a, **k: calls.append("x") or {},
    )

    with pytest.raises(QuotaExhaustedError) as err:
        aq._query_llm("题目", _cfg(), "k", PROMPT)
    assert calls == []
    assert "qwen4-max" in (err.value.models or [])


def test_quota_mid_run_exhausts_whole_chain(monkeypatch):
    """跑着跑着两个模型都报额度耗尽 → 中断，而不是继续撞墙。"""
    marked = _patch_state(monkeypatch)
    calls: list[str] = []

    def fake_post(url, payload, headers, timeout):
        calls.append(payload["model"])
        raise HttpStatusError(403, QUOTA_MESSAGE)

    monkeypatch.setattr(aq.http_client, "post_json", fake_post)

    with pytest.raises(QuotaExhaustedError):
        aq._query_llm("题目", _cfg(retries=1), "k", PROMPT)
    assert calls == ["qwen4-max", "kimi-k3.1-pro"]
    assert marked == ["qwen4-max", "kimi-k3.1-pro"]


def test_optional_helper_degrades_instead_of_raising(monkeypatch):
    """讲义复查 / 冲突仲裁这类可选辅助拿不到答案就降级，不拖垮整题。"""
    _patch_state(monkeypatch, {"qwen4-max": {}, "kimi-k3.1-pro": {}})
    answer, elapsed, error, model, count = aq._query_llm(
        "题目", _cfg(), "k", PROMPT, raise_on_exhausted=False
    )
    assert answer is None
    assert elapsed == 0.0
    assert "额度" in error
    assert model == ""
    assert count == 0
