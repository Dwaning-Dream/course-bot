"""并发作答的调度测试。

验证 :func:`quiz.solve_page` 的两阶段改造：查询与判定并发跑，页面回填仍在
主线程串行，且结果严格按题号顺序合并。重点覆盖四个容易出错的点——顺序、
真并发、单题异常隔离、额度耗尽熔断。

全部用例都用假帧与假查询，不打开浏览器、不调用任何模型。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import quiz  # noqa: E402
from config import AnswerConfig, Config, load_synonyms  # noqa: E402
from exceptions import QuotaExhaustedError  # noqa: E402
from models import QueryResult  # noqa: E402
from verifier import Verifier  # noqa: E402


@pytest.fixture
def verifier() -> Verifier:
    """构造与生产同源的答案归一化器。

    Returns:
        Verifier: 按项目同义词表构造的校验器。
    """
    return Verifier(load_synonyms(str(ROOT / "config" / "synonyms.yaml")), AnswerConfig())


class FakeFrame:
    """只实现抽题所需方法的假帧。

    Args:
        raw: ``eval_on_selector_all`` 返回的原始题目数据。
    """

    def __init__(self, raw):
        self._raw = raw

    def eval_on_selector_all(self, selector, script):
        """返回预置的题目原始数据。

        Args:
            selector: CSS 选择器（未使用）。
            script: 抽取脚本（未使用）。

        Returns:
            list[dict]: 预置数据。
        """
        return self._raw

    def evaluate(self, script, arg=None):
        """返回空串，模拟无需额外页面求值的场景。

        Args:
            script: 求值脚本（未使用）。
            arg: 参数（未使用）。

        Returns:
            str: 空串。
        """
        return ""


def _raw(count: int, qtype: int = 0) -> list[dict]:
    """构造 ``count`` 道单选题。

    Args:
        count: 题目数量。
        qtype: 题型代码，0 为单选。

    Returns:
        list[dict]: 原始 DOM 数据。
    """
    return [
        {
            "qid": str(i),
            "qtype": qtype,
            "index": i,
            "title": f"【单选题】第{i}题的题干",
            "options": [
                {"value": "A", "text": "选项甲"},
                {"value": "B", "text": "选项乙"},
            ],
        }
        for i in range(1, count + 1)
    ]


def _fake_answer_page(frame, plan, submit_after=True):
    """替身回填函数，记录实际回填顺序而不碰页面。

    Args:
        frame: 假帧（未使用）。
        plan: ``[(题目, 选项值)]``。
        submit_after: 是否提交（未使用）。

    Returns:
        dict: 模拟回填结果。
    """
    return {"filled": [q.qid for q, _ in plan], "failed": [], "submitted": False}


def _cfg(workers: int) -> Config:
    """构造关闭讲义、指定并发路数的配置。

    Args:
        workers: 并发路数。

    Returns:
        Config: 运行配置。
    """
    cfg = Config()
    cfg.answer.course_notes_enabled = False
    cfg.answer.answer_concurrency = workers
    return cfg


def _patch_query(monkeypatch, fn) -> None:
    """把作答查询替换成可注入行为的假函数。

    Args:
        monkeypatch: pytest 补丁器。
        fn: 替身 ``fn(question, cfg, api_key)`。
    """
    import answer_query

    monkeypatch.setattr(answer_query, "query", fn)
    monkeypatch.setattr(quiz, "answer_page", _fake_answer_page)


def test_results_keep_page_order(monkeypatch, verifier):
    """越靠前的题越慢时，结论与回填项仍按题号顺序排列。"""
    import answer_query

    def slow_first(text, cfg, api_key=None):
        """第 1 题最慢，第 4 题最快，故意打乱完成顺序。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 两票一致选 A。
        """
        number = int(text.split("第")[1].split("题")[0])
        time.sleep(0.02 * (5 - number))
        return QueryResult(
            question=text,
            llm_answer="A",
            llm_check_answer="A",
            llm_model_used="qwen4-max",
            llm_check_model_used="qwen4-max",
        )

    _patch_query(monkeypatch, slow_first)
    monkeypatch.setattr(answer_query, "query_arbiter", lambda *a, **k: ("A", 0.0, None, "kimi"))

    cfg = _cfg(4)
    outcomes, _ = quiz.solve_page(FakeFrame(_raw(4)), cfg, verifier, submit_after=False)

    assert [o.question.index for o in outcomes] == [1, 2, 3, 4]
    assert [o.values for o in outcomes] == [["A"]] * 4


def test_concurrent_is_faster_than_serial(monkeypatch, verifier):
    """同样的题量，并发 6 路应显著快于串行。"""
    import answer_query

    def sleepy(text, cfg, api_key=None):
        """每题固定睡 0.15 秒，模拟一次模型往返。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 两票一致选 A。
        """
        time.sleep(0.15)
        return QueryResult(
            question=text,
            llm_answer="A",
            llm_check_answer="A",
            llm_model_used="qwen4-max",
            llm_check_model_used="qwen4-max",
        )

    _patch_query(monkeypatch, sleepy)
    monkeypatch.setattr(answer_query, "query_arbiter", lambda *a, **k: ("A", 0.0, None, "kimi"))

    start = time.perf_counter()
    quiz.solve_page(FakeFrame(_raw(6)), _cfg(1), verifier, submit_after=False)
    serial = time.perf_counter() - start

    start = time.perf_counter()
    quiz.solve_page(FakeFrame(_raw(6)), _cfg(6), verifier, submit_after=False)
    concurrent = time.perf_counter() - start

    assert concurrent < serial * 0.7, f"串行 {serial:.2f}s，并发 {concurrent:.2f}s"


def test_one_failure_does_not_break_others(monkeypatch, verifier):
    """单题抛异常时，只该题标记 exception，其余题照常出结论。"""
    import answer_query

    def boom_on_second(text, cfg, api_key=None):
        """第 2 题抛异常，其余正常作答。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 两票一致选 A。

        Raises:
            ValueError: 命中第 2 题时抛出。
        """
        if "第2题" in text:
            raise ValueError("模拟解析失败")
        return QueryResult(
            question=text,
            llm_answer="A",
            llm_check_answer="A",
            llm_model_used="qwen4-max",
            llm_check_model_used="qwen4-max",
        )

    _patch_query(monkeypatch, boom_on_second)
    monkeypatch.setattr(answer_query, "query_arbiter", lambda *a, **k: ("A", 0.0, None, "kimi"))

    outcomes, info = quiz.solve_page(
        FakeFrame(_raw(3)), _cfg(3), verifier, submit_after=False
    )

    assert [o.reason for o in outcomes] == ["ok", "exception", "ok"]
    # 边算边填按完成顺序落笔，第 3 题可能先于第 1 题填上，只比内容
    assert sorted(info["filled"]) == ["1", "3"]


def test_quota_exhausted_falls_back_and_stops_querying(monkeypatch, verifier):
    """额度耗尽应立即熔断：其余题不再查询，全部按题型兜底填完。"""
    import answer_query

    calls = {"count": 0}

    def quota_dead(text, cfg, api_key=None):
        """第一次调用即抛额度耗尽。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 不会返回。

        Raises:
            QuotaExhaustedError: 始终抛出。
        """
        calls["count"] += 1
        raise QuotaExhaustedError("作答模型额度已全部耗尽", models=["qwen4-max"])

    _patch_query(monkeypatch, quota_dead)

    outcomes, info = quiz.solve_page(
        FakeFrame(_raw(4)), _cfg(1), verifier, submit_after=False
    )

    assert calls["count"] == 1, "熔断后不应再发请求"
    assert [o.reason for o in outcomes] == ["quota_fallback"] + ["quota_skipped"] * 3
    assert all(o.values for o in outcomes), "兜底也必须给出可点击选项"
    assert sorted(info["filled"]) == ["1", "2", "3", "4"]


def test_workers_one_matches_concurrent(monkeypatch, verifier):
    """workers=1 与 workers=4 的结论序列必须完全一致。"""
    import answer_query

    def stable(text, cfg, api_key=None):
        """所有题都给同一个答案，便于比较结果序列。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 两票一致选 B。
        """
        return QueryResult(
            question=text,
            llm_answer="B",
            llm_check_answer="B",
            llm_model_used="qwen4-max",
            llm_check_model_used="qwen4-max",
        )

    _patch_query(monkeypatch, stable)
    monkeypatch.setattr(answer_query, "query_arbiter", lambda *a, **k: ("B", 0.0, None, "kimi"))

    serial, _ = quiz.solve_page(FakeFrame(_raw(5)), _cfg(1), verifier, submit_after=False)
    concurrent, _ = quiz.solve_page(
        FakeFrame(_raw(5)), _cfg(4), verifier, submit_after=False
    )

    assert [(o.values, o.reason) for o in serial] == [
        (o.values, o.reason) for o in concurrent
    ]


def test_unsupported_question_not_in_plan(monkeypatch, verifier):
    """不支持的题型既不查询也不进回填计划。"""
    import answer_query

    calls = {"count": 0}

    def counting(text, cfg, api_key=None):
        """统计真正发起查询的次数。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 两票一致选 A。
        """
        calls["count"] += 1
        return QueryResult(
            question=text,
            llm_answer="A",
            llm_check_answer="A",
            llm_model_used="qwen4-max",
            llm_check_model_used="qwen4-max",
        )

    _patch_query(monkeypatch, counting)
    monkeypatch.setattr(answer_query, "query_arbiter", lambda *a, **k: ("A", 0.0, None, "kimi"))

    raw = _raw(2) + [
        {
            "qid": "99",
            "qtype": 9,
            "index": 3,
            "title": "【连线题】不支持的题型",
            "options": [],
        }
    ]
    outcomes, info = quiz.solve_page(FakeFrame(raw), _cfg(2), verifier, submit_after=False)

    assert calls["count"] == 2
    assert outcomes[2].reason == "unsupported"
    # 边算边填按完成顺序落笔，回填顺序不再等于题号顺序，只比内容
    assert sorted(info["filled"]) == ["1", "2"]
