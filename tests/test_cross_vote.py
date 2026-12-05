"""跨模型第三票的判定测试。

验证「两票同源一致」不再被当成独立验证：主模型与复核都是 qwen4-max 时，
再多问一次备用模型；第三票一致则加固结论，第三票异议时交给讲义弱证据与
讲义复查裁决，两次都指向第三票才改判。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import quiz  # noqa: E402
from config import AnswerConfig, load_synonyms  # noqa: E402
from verifier import Verifier  # noqa: E402


@pytest.fixture
def verifier() -> Verifier:
    """复用答题目录归一化器，与 test_quiz 的模块级 fixture 同源。

    Returns:
        Verifier: 按项目同义词表构造的校验器。
    """
    return Verifier(load_synonyms(str(ROOT / "config" / "synonyms.yaml")), AnswerConfig())


class FakeFrame:
    """只实现抽取题目所需两个方法的假帧，用于验证判定逻辑。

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



def _cross_raw():
    """构造一道两选项单选题，供跨模型第三票用例共用。

    Returns:
        list[dict]: 一道「Channel 容量」单选题的原始 DOM 数据。
    """
    return [
        {
            "qid": "9",
            "qtype": 0,
            "index": 1,
            "title": "【单选题】本次配置中 Channel 的容量是",
            "options": [
                {"value": "A", "text": "100"},
                {"value": "B", "text": "1000"},
            ],
        }
    ]


def _dual_same_model_query(text, cfg, api_key=None):
    """模拟主模型与复核同源一致（都是 qwen4-max）。

    必须显式写模型名：真实链路里两票的 ``*_model_used`` 都是 ``qwen4-max``，
    这正是「同源自洽」的判定依据；不写就退化成两路独立的旧路径。

    Args:
        text: 题干。
        cfg: 查询配置。
        api_key: API Key。

    Returns:
        QueryResult: 两票都答 A，模型名相同。
    """
    from models import QueryResult

    return QueryResult(
        question=text,
        llm_answer="A",
        llm_check_answer="A",
        llm_model_used="qwen4-max",
        llm_check_model_used="qwen4-max",
    )


def _fake_answer_page(frame, plan, submit_after=True):
    """记录最终回填计划但不真正点击。

    Args:
        frame: 作业页帧（未使用）。
        plan: [(题目, 选项值)]。
        submit_after: 是否提交（未使用）。

    Returns:
        dict: 模拟回填结果。
    """
    return {"filled": [], "failed": [], "submitted": False}


def test_cross_vote_runs_when_dual_same_model(monkeypatch, verifier):
    """两票同源一致也要补一票：同模型自洽不等于独立验证。"""
    import answer_query
    import config as config_mod

    calls = {"count": 0}

    def fake_arbiter(text, cfg, api_key=None):
        """模拟备用模型独立作答。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            tuple: (答案, 耗时, 错误, 模型名)。
        """
        calls["count"] += 1
        return "A", 0.1, None, "kimi-k3.1-pro"

    monkeypatch.setattr(quiz, "answer_page", _fake_answer_page)
    monkeypatch.setattr(answer_query, "query", _dual_same_model_query)
    monkeypatch.setattr(answer_query, "query_arbiter", fake_arbiter)

    cfg = config_mod.Config()
    cfg.answer.course_notes_enabled = False

    outcomes, _ = quiz.solve_page(
        FakeFrame(_cross_raw()), cfg, verifier, submit_after=False
    )
    out = outcomes[0]
    assert calls["count"] == 1
    assert out.arbiter_answer == "A"
    assert out.values == ["A"]
    assert out.reason == "ok"


def test_cross_vote_dissent_keeps_majority(monkeypatch, verifier):
    """第三票与两票不同且无讲义依据时，维持原多数票，不按单票翻案。"""
    import answer_query
    import config as config_mod

    def fake_arbiter(text, cfg, api_key=None):
        """模拟备用模型给出不同答案 B。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            tuple: (答案, 耗时, 错误, 模型名)。
        """
        return "B", 0.1, None, "kimi-k3.1-pro"

    def fake_retry(text, cfg, api_key=None):
        """模拟讲义复查没有给出答案。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            tuple: (答案, 耗时, 错误, 模型名)。
        """
        return None, 0.0, "跳过", ""

    monkeypatch.setattr(quiz, "answer_page", _fake_answer_page)
    monkeypatch.setattr(answer_query, "query", _dual_same_model_query)
    monkeypatch.setattr(answer_query, "query_arbiter", fake_arbiter)
    monkeypatch.setattr(answer_query, "query_notes_retry", fake_retry)

    cfg = config_mod.Config()
    cfg.answer.course_notes_enabled = False

    outcomes, _ = quiz.solve_page(
        FakeFrame(_cross_raw()), cfg, verifier, submit_after=False
    )
    out = outcomes[0]
    assert out.arbiter_answer == "B"
    assert out.values == ["A"]
    assert out.reason == "ok"


def test_cross_vote_weak_hint_adopts_third(monkeypatch, verifier, tmp_path):
    """第三票异议时，讲义弱证据若正好指向第三票，则改判第三票。"""
    import answer_query
    import config as config_mod

    notes_file = tmp_path / "notes.yaml"
    notes_file.write_text(
        "course: Flume\n"
        "notes:\n"
        "  - topic: 容量约定\n"
        '    keywords: ["capacity", "容量"]\n'
        "    content: 本课程单节点配置的 Channel 容量使用 1000\n",
        encoding="utf-8",
    )

    def fake_arbiter(text, cfg, api_key=None):
        """模拟备用模型给出 B（1000）。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            tuple: (答案, 耗时, 错误, 模型名)。
        """
        return "B", 0.1, None, "kimi-k3.1-pro"

    monkeypatch.setattr(quiz, "answer_page", _fake_answer_page)
    monkeypatch.setattr(answer_query, "query", _dual_same_model_query)
    monkeypatch.setattr(answer_query, "query_arbiter", fake_arbiter)

    cfg = config_mod.Config()
    cfg.answer.course_notes_file = str(notes_file)

    outcomes, _ = quiz.solve_page(
        FakeFrame(_cross_raw()), cfg, verifier, submit_after=False
    )
    out = outcomes[0]
    assert out.notes_override is None  # 弱证据不直接覆盖，只在分歧时裁判
    assert out.values == ["B"]
    assert out.reason == "cross_vote"


def test_cross_vote_disabled_skips_third(monkeypatch, verifier):
    """关闭跨模型第三票后，两票同源一致不再触发备用模型调用。"""
    import answer_query
    import config as config_mod

    calls = {"count": 0}

    def fake_arbiter(text, cfg, api_key=None):
        """统计被调用次数。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            tuple: (答案, 耗时, 错误, 模型名)。
        """
        calls["count"] += 1
        return "A", 0.1, None, "kimi-k3.1-pro"

    monkeypatch.setattr(quiz, "answer_page", _fake_answer_page)
    monkeypatch.setattr(answer_query, "query", _dual_same_model_query)
    monkeypatch.setattr(answer_query, "query_arbiter", fake_arbiter)

    cfg = config_mod.Config()
    cfg.answer.course_notes_enabled = False
    cfg.answer.llm_cross_vote_enabled = False

    quiz.solve_page(FakeFrame(_cross_raw()), cfg, verifier, submit_after=False)
    assert calls["count"] == 0
