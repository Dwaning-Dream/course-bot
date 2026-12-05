"""填空题作答链路的单元测试：答案切分、投票、回填与已提交判定。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from config import AnswerConfig, load_synonyms  # noqa: E402
import quiz  # noqa: E402
from quiz import QuizQuestion  # noqa: E402
from verifier import Verifier  # noqa: E402


@pytest.fixture(scope="module")
def verifier() -> Verifier:
    return Verifier(load_synonyms(str(ROOT / "config" / "synonyms.yaml")), AnswerConfig())


def make_blank(count: int = 1, index: int = 1) -> QuizQuestion:
    """构造一道填空题，blanks 里放假的编辑器 id。"""
    return QuizQuestion(
        qid="100000001",
        qtype=2,
        index=index,
        raw_title="【填空题】数据分析按照复杂度和深度可以分为____共4个层次。",
        title="【填空题】数据分析按照复杂度和深度可以分为____共4个层次。",
        blanks=[f"answerEditor100000001{i}" for i in range(1, count + 1)],
    )


def test_split_single_blank_keeps_whole_answer():
    assert quiz.split_blank_answer("描述性分析", 1) == ["描述性分析"]


def test_split_strips_html_and_prefix():
    assert quiz.split_blank_answer("<p>答案：Anaconda</p>", 1) == ["Anaconda"]


def test_split_multi_blank_by_hash():
    assert quiz.split_blank_answer("数据#分析#方法", 3) == ["数据", "分析", "方法"]
    assert quiz.split_blank_answer("数据＃分析", 2) == ["数据", "分析"]


def test_split_multi_blank_refuses_guessing():
    """多空题段数不符时不猜，让这一路不占票。"""
    assert quiz.split_blank_answer("只有一个答案", 2) is None
    assert quiz.split_blank_answer("", 2) is None


def test_split_single_blank_takes_first_when_model_overanswers():
    assert quiz.split_blank_answer("描述性分析#诊断性分析", 1) == ["描述性分析"]


def test_resolve_blank_answer_rejects_non_blank():
    choice = QuizQuestion(
        qid="1", qtype=0, index=1, raw_title="", title="", options=[]
    )
    assert quiz.resolve_blank_answer(choice, "A", None) is None
    assert quiz.resolve_blank_answer(make_blank(count=0), "A", None) is None


def test_blank_vote_matches_case_insensitively_but_keeps_original(verifier):
    """两路只差大小写时算一致；回填用原文，不能填成归一化后的小写。"""
    question = make_blank()
    vote = quiz.vote_answer(
        question, {"search": "numpy", "llm": "NumPy"}, verifier
    )
    assert vote.reason == "ok"
    assert vote.values == ["NumPy"]


def test_blank_vote_conflict_picks_majority(verifier):
    question = make_blank()
    vote = quiz.vote_answer(
        question,
        {"search": "Anaconda", "llm": "Conda", "llm_check": "Conda"},
        verifier,
    )
    assert vote.values == ["Conda"]
    assert set(vote.agreed) == {"llm", "llm_check"}


def test_blank_has_no_fallback_value():
    """填空题不猜：没有可用答案时返回空，绝不随机填一段文本。"""
    assert quiz.default_values(make_blank()) == []


def test_fill_blanks_writes_every_editor_and_verifies():
    question = make_blank(count=2)
    frame = RecordingFrame()

    assert quiz.apply_answer(frame, question, ["数据", "分析"]) is True
    assert [c["id"] for c in frame.calls] == question.blanks
    assert [c["text"] for c in frame.calls] == ["数据", "分析"]


def test_fill_blanks_rejects_count_mismatch():
    question = make_blank(count=2)
    frame = RecordingFrame()

    assert quiz.apply_answer(frame, question, ["只有一个"]) is False
    assert frame.calls == []


def test_fill_blanks_fails_when_editor_missing():
    question = make_blank()
    frame = RecordingFrame(ok=False)

    assert quiz.apply_answer(frame, question, ["数据"]) is False


class RecordingFrame:
    """记录 evaluate 入参的假帧；内容原样回显，模拟写入成功。"""

    def __init__(self, ok: bool = True):
        self.calls: list[dict] = []
        self._ok = ok

    def evaluate(self, script, arg=None):
        if isinstance(arg, dict) and "id" in arg:
            self.calls.append(arg)
            if not self._ok:
                return {"ok": False, "err": "no-editor"}
            return {"ok": True, "content": f"<p>{arg['text']}</p>", "inp": ""}
        return ""


class _Loc:
    def __init__(self, count: int):
        self._count = count

    def count(self) -> int:
        return self._count


class StateFrame:
    """按轮次返回「有没有提交按钮 / 有没有题目」的假帧。"""

    def __init__(self, rounds: list[tuple[int, int]]):
        self.rounds = rounds
        self.i = 0

    def locator(self, selector):
        has_submit, has_question = self.rounds[self.i]
        return _Loc(has_submit if selector == quiz.SUBMIT_SELECTOR else has_question)

    def wait_for_timeout(self, ms):
        self.i = min(self.i + 1, len(self.rounds) - 1)


def test_is_submitted_waits_for_render_before_judging():
    """先空页后出按钮：必须判未提交，不能在第一帧就误判成已交。"""
    frame = StateFrame([(0, 0), (1, 1)])
    assert quiz.is_submitted(frame, timeout_ms=3000) is False


def test_is_submitted_true_when_questions_without_submit_button():
    frame = StateFrame([(0, 1)])
    assert quiz.is_submitted(frame, timeout_ms=3000) is True


def test_is_submitted_false_when_page_never_renders():
    frame = StateFrame([(0, 0)])
    assert quiz.is_submitted(frame, timeout_ms=500) is False


def test_quota_abort_does_not_plan_a_blank_fill():
    """额度熔断时填空没有兜底值，不能构造回填项，否则一遍空填让整卷不提交。"""
    import threading

    from config import Config

    question = make_blank()
    cfg = Config()
    ctx = quiz._SolveContext(
        cfg=cfg,
        verifier=Verifier(load_synonyms(str(ROOT / "config" / "synonyms.yaml")), AnswerConfig()),
        notes=None,
        notes_on=False,
        top_k=3,
        sec="",
        check_on=False,
        arbiter_on=False,
        cross_on=False,
        with_context=lambda q: q.query_text,
    )
    abort = threading.Event()
    abort.set()

    outcome, item = quiz._solve_one(question, ctx, abort)
    assert item is None
    assert outcome.values == []
    assert outcome.reason == "quota_skipped"


def test_extract_questions_reads_blank_editor_ids():
    raw = [
        {
            "qid": "100000001",
            "qtype": 2,
            "index": 1,
            "title": "【填空题】数据分析按照复杂度和深度可以分为____共4个层次。",
            "options": [],
            "blanks": ["answerEditor1000000011"],
        }
    ]
    questions = quiz.extract_questions(_ExtractFrame(raw))
    assert questions[0].is_blank is True
    assert questions[0].blank_count == 1
    assert questions[0].blanks == ["answerEditor1000000011"]


class _ExtractFrame:
    """抽取题目只需 eval_on_selector_all；返回给定结构，无加密字体。"""

    def __init__(self, raw):
        self._raw = raw

    def eval_on_selector_all(self, selector, script):
        return self._raw

    def evaluate(self, script, arg=None):
        return ""
