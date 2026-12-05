"""多选题不接受单选项直判的回归测试。

实测事故：第一节 3 道多选题被讲义直判从「A#B#C#D」收缩成「A」，三题全 0 分，
该节总分被压到 85.4。根因是直判只会命中一个选项，而它命中在投票集合内时原
逻辑允许覆盖——「讲义提到了 A」被误当成「讲义否定了 B/C/D」。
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
    """构造与真实链路同源的答案校验器。

    Returns:
        Verifier: 按项目同义词表初始化的校验器。
    """
    return Verifier(load_synonyms(str(ROOT / "config" / "synonyms.yaml")), AnswerConfig())


class FakeFrame:
    """只实现抽题所需两个方法的假帧。

    Args:
        raw: ``eval_on_selector_all`` 返回的原始题目数据。
    """

    def __init__(self, raw):
        self._raw = raw

    def eval_on_selector_all(self, selector, script):
        """返回预置题目数据。

        Args:
            selector: CSS 选择器（未使用）。
            script: 抽取脚本（未使用）。

        Returns:
            list[dict]: 预置数据。
        """
        return self._raw

    def evaluate(self, script, arg=None):
        """返回空串，模拟无需额外求值。

        Args:
            script: 求值脚本（未使用）。
            arg: 参数（未使用）。

        Returns:
            str: 空串。
        """
        return ""


def _multi_choice_raw():
    """构造一道四选项多选题，让直判命中的是强证据（赋值形式）。

    Returns:
        list[dict]: 「容量取值」多选题的原始 DOM 数据。
    """
    return [
        {
            "qid": "11",
            "qtype": 1,
            "index": 1,
            "title": "【多选题】本次配置涉及的 Channel 容量有",
            "options": [
                {"value": "A", "text": "1000"},
                {"value": "B", "text": "2000"},
                {"value": "C", "text": "3000"},
                {"value": "D", "text": "4000"},
            ],
        }
    ]


def _fake_page(frame, plan, submit_after=True):
    """记录回填计划但不点击。

    Args:
        frame: 作业页帧（未使用）。
        plan: [(题目, 选项值)]。
        submit_after: 是否提交（未使用）。

    Returns:
        dict: 模拟回填结果。
    """
    return {"filled": [], "failed": [], "submitted": False}


def test_multi_choice_keeps_all_options_when_override_inside_vote(
    monkeypatch, verifier, tmp_path
):
    """直判命中 A、投票是 A#B#C#D 时，必须保留四个选项而不是收缩成 A。"""
    import answer_query
    import config as config_mod

    notes_file = tmp_path / "notes.yaml"
    notes_file.write_text(
        "course: Flume\n"
        "notes:\n"
        "  - topic: 容量约定\n"
        '    keywords: ["capacity", "容量"]\n'
        "    content: 本课程单节点 capacity = 1000，其它环境另有容量 2000 与 3000\n",
        encoding="utf-8",
    )

    def fake_query(text, cfg, api_key=None):
        """模拟两路模型都答 A#B#C#D，且同为主模型。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 四选全中的答案。
        """
        from models import QueryResult

        return QueryResult(
            question=text,
            llm_answer="A#B#C#D",
            llm_check_answer="A#B#C#D",
            llm_model_used="qwen4-max",
            llm_check_model_used="qwen4-max",
        )

    def fake_arbiter(text, cfg, api_key=None):
        """模拟第三票同样四选全中。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            tuple: (答案, 耗时, 错误, 模型名)。
        """
        return "A#B#C#D", 0.1, None, "kimi-k3.1-pro"

    monkeypatch.setattr(quiz, "answer_page", _fake_page)
    monkeypatch.setattr(answer_query, "query", fake_query)
    monkeypatch.setattr(answer_query, "query_arbiter", fake_arbiter)

    cfg = config_mod.Config()
    cfg.answer.course_notes_file = str(notes_file)

    outcomes, _ = quiz.solve_page(
        FakeFrame(_multi_choice_raw()), cfg, verifier, submit_after=False
    )
    out = outcomes[0]
    assert out.notes_override is None
    assert out.values == ["A", "B", "C", "D"]
    assert out.reason == "ok"
