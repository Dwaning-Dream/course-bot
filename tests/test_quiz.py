"""quiz 模块的答案映射与题干清洗测试（不依赖浏览器）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from config import AnswerConfig, load_synonyms  # noqa: E402
import quiz  # noqa: E402
from quiz import QuizOption, QuizQuestion, resolve_answer  # noqa: E402
from verifier import Verifier  # noqa: E402


@pytest.fixture(scope="module")
def verifier() -> Verifier:
    return Verifier(load_synonyms(str(ROOT / "config" / "synonyms.yaml")), AnswerConfig())


def make_choice(qtype: int = 0) -> QuizQuestion:
    """构造一道标准四选一题目，选项取值 A-D。"""
    return QuizQuestion(
        qid="1001",
        qtype=qtype,
        index=1,
        raw_title="【单选题】Flume 中最小的独立运行单元是",
        title="【单选题】Flume 中最小的独立运行单元是",
        options=[
            QuizOption("A", "Source"),
            QuizOption("B", "Agent"),
            QuizOption("C", "Channel"),
            QuizOption("D", "Sink"),
        ],
    )


def make_judge() -> QuizQuestion:
    """构造一道判断题，选项取值为 true/false。"""
    return QuizQuestion(
        qid="1002",
        qtype=3,
        index=2,
        raw_title="【判断题】Flume 是 Apache 旗下的分布式日志采集系统。",
        title="【判断题】Flume 是 Apache 旗下的分布式日志采集系统。",
        options=[QuizOption("true", "对"), QuizOption("false", "错")],
    )


def test_query_text_strips_type_prefix():
    q = make_choice()
    text = q.query_text
    assert "【单选题】" not in text
    assert text.startswith("Flume 中最小的独立运行单元是")
    assert "A. Source" in text and "D. Sink" in text


def test_single_choice_letter(verifier):
    assert resolve_answer(make_choice(), "A", verifier) == ["A"]
    assert resolve_answer(make_choice(), "b", verifier) == ["B"]


def test_single_choice_strips_prefix(verifier):
    assert resolve_answer(make_choice(), "答案：C", verifier) == ["C"]
    assert resolve_answer(make_choice(), "正确答案为 B。", verifier) == ["B"]


def test_single_choice_by_option_text(verifier):
    assert resolve_answer(make_choice(), "Agent", verifier) == ["B"]
    assert resolve_answer(make_choice(), "agent", verifier) == ["B"]


def test_multi_choice_separators(verifier):
    q = make_choice(qtype=1)
    assert resolve_answer(q, "A#C", verifier) == ["A", "C"]
    assert resolve_answer(q, "A、C", verifier) == ["A", "C"]
    assert resolve_answer(q, "C,A", verifier) == ["A", "C"]
    assert resolve_answer(q, "AC", verifier) == ["A", "C"]


@pytest.mark.parametrize(
    "answer",
    ["A-B-C", "A/B/C", "A.B.C", "A和B和C", "选项A、选项B、选项C", "A B C"],
)
def test_multi_choice_extra_separators(verifier, answer):
    """LLM 还常用斜杠、连字符、点号、连词和多片段选项名表示多选，都不能漏。"""
    q = make_choice(qtype=1)
    assert resolve_answer(q, answer, verifier) == ["A", "B", "C"]


def test_multi_choice_drops_unknown_letter(verifier):
    q = make_choice(qtype=1)
    assert resolve_answer(q, "A#Z", verifier) == ["A"]


def test_single_choice_with_two_letters_takes_first(verifier):
    assert resolve_answer(make_choice(), "AB", verifier) == ["A"]


@pytest.mark.parametrize(
    "answer,expected",
    [
        ("对", ["true"]),
        ("正确", ["true"]),
        ("√", ["true"]),
        ("true", ["true"]),
        ("T", ["true"]),
        ("错", ["false"]),
        ("错误", ["false"]),
        ("×", ["false"]),
        ("false", ["false"]),
        ("不对", ["false"]),
        ("A", ["true"]),
        ("B", ["false"]),
    ],
)
def test_judge_variants(verifier, answer, expected):
    assert resolve_answer(make_judge(), answer, verifier) == expected


@pytest.mark.parametrize("answer", ["", None, "不知道", "以上都不对", "Z"])
def test_unmappable_returns_none(verifier, answer):
    assert resolve_answer(make_choice(), answer, verifier) is None


def test_question_kind_and_flags():
    single = make_choice()
    assert single.kind == "单选题"
    assert single.is_choice and not single.is_judge
    judge = make_judge()
    assert judge.kind == "判断题"
    assert judge.is_judge and not judge.is_choice


def test_plain_title_has_no_options():
    assert make_choice().plain_title == "Flume 中最小的独立运行单元是"


def test_answer_is_usable_rejects_garbage(verifier):
    # 搜题接口对未收录题目会返回这类无关内容，必须判为不可用
    q = make_choice()
    assert quiz.answer_is_usable(q, "A", verifier) is True
    assert quiz.answer_is_usable(q, "Agent", verifier) is True
    assert quiz.answer_is_usable(q, "正确", verifier) is False
    assert quiz.answer_is_usable(q, "Avoid travel on Wednesday.", verifier) is False
    assert quiz.answer_is_usable(q, "Avro sinkThrift sink", verifier) is False
    # 字母数远超选项数的串、夹在英文句子中间的冠词 a，都不能被当成选项
    assert quiz.answer_is_usable(q, "I;C;K;E;B;F;A;H;J;G", verifier) is False
    assert quiz.answer_is_usable(
        q, "Paragraphs are the main building blocks in academic writing", verifier
    ) is False
    assert quiz.answer_is_usable(
        make_judge(), "I;C;K;E;B;F;A;H;J;G", verifier
    ) is False


class FakeFrame:
    """只实现抽取题目所需两个方法的假帧，用于验证 solve_page 的判定逻辑。"""

    def __init__(self, raw):
        self._raw = raw

    def eval_on_selector_all(self, selector, script):
        return self._raw

    def evaluate(self, script, arg=None):
        return ""


def test_solve_page_discards_unusable_search(monkeypatch, verifier):
    """搜题返回垃圾、LLM 正确时，记为单路路径且仍要落一个答案（绝不留空）。"""
    import answer_query
    import config as config_mod

    raw = [
        {
            "qid": "1",
            "qtype": 3,
            "index": 1,
            "title": "【判断题】Flume 是 Apache 旗下的分布式日志采集系统。",
            "options": [{"value": "true", "text": "对"}, {"value": "false", "text": "错"}],
        }
    ]
    captured = {}

    def fake_answer_page(frame, plan, submit_after=True):
        captured["plan"] = plan
        return {"filled": [], "failed": [], "submitted": False}

    def fake_query(text, cfg, api_key=None):
        from models import QueryResult

        return QueryResult(question=text, search_answer="乘积", llm_answer="正确")

    monkeypatch.setattr(quiz, "answer_page", fake_answer_page)
    monkeypatch.setattr(answer_query, "query", fake_query)
    # 此用例只验证投票路径，关掉仲裁与讲义复查避免外部查询干扰断言
    cfg = config_mod.Config()
    cfg.answer.llm_arbiter_enabled = False
    cfg.answer.course_notes_enabled = False

    outcomes, info = quiz.solve_page(
        FakeFrame(raw), cfg, verifier, submit_after=False
    )
    assert len(outcomes) == 1
    out = outcomes[0]
    assert out.search_usable is False
    assert out.llm_usable is True
    # 搜题被判不可用，因此是单路路径；不再跳过，仍回填 LLM 的答案
    assert out.reason == "single_failed"
    assert out.values == ["true"]
    assert captured["plan"][0][1] == ["true"]
    assert info["answered"] == 1


def test_solve_page_answers_when_both_agree(monkeypatch, verifier):
    """两路都能映射且一致时应回填。"""
    import answer_query
    import config as config_mod

    raw = [
        {
            "qid": "2",
            "qtype": 0,
            "index": 1,
            "title": "【单选题】Flume 中最小的独立运行单元是",
            "options": [
                {"value": "A", "text": "Source"},
                {"value": "B", "text": "Agent"},
                {"value": "C", "text": "Channel"},
                {"value": "D", "text": "Sink"},
            ],
        }
    ]
    captured = {}

    def fake_answer_page(frame, plan, submit_after=True):
        captured["plan"] = plan
        return {"filled": ["2"], "failed": [], "submitted": False}

    def fake_query(text, cfg, api_key=None):
        from models import QueryResult

        return QueryResult(question=text, search_answer="B", llm_answer="答案：B")

    monkeypatch.setattr(quiz, "answer_page", fake_answer_page)
    monkeypatch.setattr(answer_query, "query", fake_query)

    outcomes, info = quiz.solve_page(
        FakeFrame(raw), config_mod.Config(), verifier, submit_after=False
    )
    out = outcomes[0]
    assert out.matched is True
    assert out.values == ["B"]
    assert captured["plan"][0][1] == ["B"]
    assert info["answered"] == 1


# ---------- 三路投票 ----------


def test_vote_accepts_two_llm_agreeing(verifier):
    """A 方案主路径：搜题返回垃圾、LLM 两次独立作答一致时应作答。"""
    vote = quiz.vote_answer(
        make_choice(),
        {"search": "Avro sinkThrift sink", "llm": "B", "llm_check": "答案：B"},
        verifier,
    )
    assert vote.values == ["B"]
    assert vote.reason == "ok"
    assert vote.matched is True
    assert vote.agreed == ["llm", "llm_check"]
    assert vote.usable["search"] is False


def test_vote_rejects_when_llm_disagree(verifier):
    """LLM 两次冲突时按来源优先级取主模型那一票，绝不留空。"""
    vote = quiz.vote_answer(
        make_choice(),
        {"search": "乘积", "llm": "A", "llm_check": "C"},
        verifier,
    )
    assert vote.values == ["A"]  # 主模型优先级高于复核
    assert vote.reason == "conflict"
    assert vote.agreed == ["llm"]


def test_vote_accepts_majority_of_three(verifier):
    """三路中两路一致即可作答，少数派不影响结论。"""
    vote = quiz.vote_answer(
        make_choice(),
        {"search": "C", "llm": "C", "llm_check": "D"},
        verifier,
    )
    assert vote.values == ["C"]
    assert vote.agreed == ["search", "llm"]


def test_vote_falls_back_when_check_disabled(verifier):
    """二次作答关闭时只有两路，两路一致仍应作答（保持原双路行为）。"""
    vote = quiz.vote_answer(
        make_choice(),
        {"search": "B", "llm": "B"},
        verifier,
    )
    assert vote.values == ["B"]
    assert vote.matched is True


def test_vote_single_usable_is_not_enough(verifier):
    """只有一路拿到可用答案时也直接采用，不再跳过（用户规则：绝不留空）。"""
    vote = quiz.vote_answer(
        make_choice(),
        {"search": "Avoid travel on Wednesday.", "llm": "B", "llm_check": None},
        verifier,
    )
    assert vote.values == ["B"]
    assert vote.reason == "single_failed"
    assert vote.agreed == ["llm"]


def test_vote_both_failed_when_all_garbage(verifier):
    """三路都没映射到选项时按题型兜底，绝不留空。"""
    vote = quiz.vote_answer(
        make_choice(),
        {"search": "乘积", "llm": "无法确定", "llm_check": ""},
        verifier,
    )
    assert vote.values == ["A"]  # 单选默认 A
    assert vote.reason == "fallback"
    assert vote.agreed == []


def test_solve_page_lecture_evidence_does_not_beat_two_votes(
    monkeypatch, verifier, tmp_path
):
    """弱证据（选项只是出现在讲义里）不得覆盖两路一致——第 43 节连续改错两题的回归点。

    这里刻意不写成 ``= 1000``：赋值形式属于强证据，可以把两票压下去；只出现
    过选项文本的弱证据没有这个资格。
    """
    import answer_query
    import config as config_mod

    notes_file = tmp_path / "notes.yaml"
    notes_file.write_text(
        "course: Flume\n"
        "notes:\n"
        "  - topic: 单节点配置\n"
        '    keywords: ["capacity", "最大 Event 数量"]\n'
        "    content: 本课程单节点配置里 Channel 容量为 1000，与默认值不同\n",
        encoding="utf-8",
    )
    raw = [
        {
            "qid": "4",
            "qtype": 0,
            "index": 1,
            "title": "【单选题】本次配置文件中 Channel 的最大 Event 数量是",
            "options": [
                {"value": "A", "text": "100"},
                {"value": "B", "text": "1000"},
            ],
        }
    ]
    captured = {}

    def fake_answer_page(frame, plan, submit_after=True):
        """记录最终回填计划。

        Args:
            frame: 作业页帧（未使用）。
            plan: [(题目, 选项值)]。
            submit_after: 是否提交（未使用）。

        Returns:
            dict: 模拟回填结果。
        """
        captured["plan"] = plan
        return {"filled": [], "failed": [], "submitted": False}

    def fake_query(text, cfg, api_key=None):
        """模拟模型两路都答了默认值 100。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 两路一致答 A。
        """
        from models import QueryResult

        return QueryResult(question=text, llm_answer="A", llm_check_answer="A")

    monkeypatch.setattr(quiz, "answer_page", fake_answer_page)
    monkeypatch.setattr(answer_query, "query", fake_query)

    cfg = config_mod.Config()
    cfg.answer.llm_arbiter_enabled = False
    cfg.answer.course_notes_file = str(notes_file)

    outcomes, _ = quiz.solve_page(FakeFrame(raw), cfg, verifier, submit_after=False)
    out = outcomes[0]
    assert out.reason == "ok"
    assert out.values == ["A"]
    assert out.notes_override is None
    assert captured["plan"][0][1] == ["A"]


def test_solve_page_scene_evidence_beats_two_votes(monkeypatch, verifier, tmp_path):
    """场景词锁定 + 赋值形式属于强证据，可以对两票一致行使否决权。

    第 43 节第 4 题问「本地归档场景使用的 Channel」，两路模型都答 memory，
    讲义却写着归档场景 ``c3.type = file``——这时必须听讲义。
    """
    import answer_query
    import config as config_mod

    notes_file = tmp_path / "notes.yaml"
    notes_file.write_text(
        "course: Flume\n"
        "notes:\n"
        "  - topic: 场景与组件组合对应\n"
        '    keywords: ["本地归档场景", "使用的 Channel"]\n'
        "    content: "
        "测试场景的 a2.channels.c2.type = memory。"
        "本地归档场景的 a3.channels.c3.type = file。\n",
        encoding="utf-8",
    )
    raw = [
        {
            "qid": "5",
            "qtype": 0,
            "index": 1,
            "title": "【单选题】本地归档场景使用的 Channel 是",
            "options": [
                {"value": "A", "text": "memory"},
                {"value": "B", "text": "file"},
            ],
        }
    ]
    captured = {}

    def fake_answer_page(frame, plan, submit_after=True):
        """记录最终回填计划。

        Args:
            frame: 作业页帧（未使用）。
            plan: [(题目, 选项值)]。
            submit_after: 是否提交（未使用）。

        Returns:
            dict: 模拟回填结果。
        """
        captured["plan"] = plan
        return {"filled": [], "failed": [], "submitted": False}

    def fake_query(text, cfg, api_key=None):
        """模拟两路模型都被通用选型常识带偏，一致答 memory。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 两路一致答 A。
        """
        from models import QueryResult

        return QueryResult(question=text, llm_answer="A", llm_check_answer="A")

    monkeypatch.setattr(quiz, "answer_page", fake_answer_page)
    monkeypatch.setattr(answer_query, "query", fake_query)

    cfg = config_mod.Config()
    cfg.answer.llm_arbiter_enabled = False
    cfg.answer.course_notes_file = str(notes_file)

    outcomes, _ = quiz.solve_page(FakeFrame(raw), cfg, verifier, submit_after=False)
    out = outcomes[0]
    assert out.reason == "notes_override"
    assert out.values == ["B"]
    assert captured["plan"][0][1] == ["B"]


def test_solve_page_lecture_evidence_arbitrates_single_vote(
    monkeypatch, verifier, tmp_path
):
    """只有一路可用时，讲义赋值证据才作为仲裁改答案。"""
    import answer_query
    import config as config_mod

    notes_file = tmp_path / "notes.yaml"
    notes_file.write_text(
        "course: Flume\n"
        "notes:\n"
        "  - topic: 单节点配置\n"
        '    keywords: ["capacity", "最大 Event 数量"]\n'
        "    content: a1.channels.c1.capacity = 1000（默认 100，此处调整为 1000）\n",
        encoding="utf-8",
    )
    raw = [
        {
            "qid": "4",
            "qtype": 0,
            "index": 1,
            "title": "【单选题】本次配置文件中 Channel 的最大 Event 数量是",
            "options": [
                {"value": "A", "text": "100"},
                {"value": "B", "text": "1000"},
            ],
        }
    ]
    captured = {}

    def fake_answer_page(frame, plan, submit_after=True):
        """记录最终回填计划。

        Args:
            frame: 作业页帧（未使用）。
            plan: [(题目, 选项值)]。
            submit_after: 是否提交（未使用）。

        Returns:
            dict: 模拟回填结果。
        """
        captured["plan"] = plan
        return {"filled": [], "failed": [], "submitted": False}

    def fake_query(text, cfg, api_key=None):
        """模拟主模型误答默认值 100、复核没给出答案。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 只有一路可用。
        """
        from models import QueryResult

        return QueryResult(question=text, llm_answer="A", llm_check_answer=None)

    monkeypatch.setattr(quiz, "answer_page", fake_answer_page)
    monkeypatch.setattr(answer_query, "query", fake_query)

    cfg = config_mod.Config()
    cfg.answer.llm_arbiter_enabled = False
    cfg.answer.course_notes_file = str(notes_file)

    outcomes, _ = quiz.solve_page(FakeFrame(raw), cfg, verifier, submit_after=False)
    out = outcomes[0]
    assert out.reason == "notes_override"
    assert out.values == ["B"]
    assert out.notes_override == "B"
    assert captured["plan"][0][1] == ["B"]


def test_solve_page_notes_retry_overrides_single_vote(monkeypatch, verifier, tmp_path):
    """直判无证据时，讲义复查仍能覆盖主模型的单票答案。

    选项文本刻意不含讲义里的数值，避免走「强证据直判」那条更快的路——
    这里要验证的是复查这条兜底路径本身。
    """
    import answer_query
    import config as config_mod

    notes_file = tmp_path / "notes.yaml"
    notes_file.write_text(
        "course: Flume\n"
        "notes:\n"
        "  - topic: 单节点配置\n"
        '    keywords: ["Channel 最大 Event 数量"]\n'
        "    content: Channel 容量按任务四的配置文件设置，具体值见讲义原文。\n",
        encoding="utf-8",
    )
    raw = [
        {
            "qid": "4",
            "qtype": 0,
            "index": 1,
            "title": "【单选题】本次配置文件中 Channel 的最大 Event 数量是",
            "options": [
                {"value": "A", "text": "需查阅任务四讲义"},
                {"value": "B", "text": "按任务四配置文件取值"},
            ],
        }
    ]
    captured = {}

    def fake_answer_page(frame, plan, submit_after=True):
        """记录回填计划。

        Args:
            frame: 作业页帧（未使用）。
            plan: [(题目, 选项值)]。
            submit_after: 是否提交（未使用）。

        Returns:
            dict: 模拟回填结果。
        """
        captured["plan"] = plan
        return {"filled": [], "failed": [], "submitted": False}

    def fake_query(text, cfg, api_key=None):
        """模拟主模型只给单票。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 只有首次作答 A。
        """
        from models import QueryResult

        return QueryResult(question=text, llm_answer="A")

    def fake_retry(text, cfg, api_key=None):
        """模拟讲义复查给出 B。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            tuple: (答案, 耗时, 错误, 模型名)。
        """
        return "B", 0.1, None, "kimi-k3.1-pro"

    monkeypatch.setattr(quiz, "answer_page", fake_answer_page)
    monkeypatch.setattr(answer_query, "query", fake_query)
    monkeypatch.setattr(answer_query, "query_notes_retry", fake_retry)
    # solve_page 是局部 import，需同时替换 answer_query 模块的符号
    cfg = config_mod.Config()
    cfg.answer.llm_arbiter_enabled = False
    cfg.answer.course_notes_file = str(notes_file)

    outcomes, _ = quiz.solve_page(
        FakeFrame(raw), cfg, verifier, submit_after=False
    )
    out = outcomes[0]
    assert out.reason == "notes_retry"
    assert out.values == ["B"]
    assert out.notes_retry_answer == "B"
    assert captured["plan"][0][1] == ["B"]


def test_vote_fallback_by_question_type(verifier):
    """全失败时判断题默认「对」，多选题全选，确保任何题型都不空。"""
    from quiz import QuizOption

    judge = quiz.QuizQuestion(
        qid="1", qtype=3, index=1, raw_title="", title="",
        options=[QuizOption("true", "对"), QuizOption("false", "错")],
    )
    vote = quiz.vote_answer(judge, {"llm": "无法确定"}, verifier)
    assert vote.values == ["true"]

    multi = quiz.QuizQuestion(
        qid="2", qtype=1, index=2, raw_title="", title="",
        options=[
            QuizOption("A", "甲"), QuizOption("B", "乙"),
            QuizOption("C", "丙"), QuizOption("D", "丁"),
        ],
    )
    vote = quiz.vote_answer(multi, {"llm": "无法确定"}, verifier)
    assert vote.values == ["A", "B", "C", "D"]


def test_vote_multiselect_order_insensitive(verifier):
    """多选题两路用不同写法给出同一集合，也应算一致。"""
    vote = quiz.vote_answer(
        make_choice(qtype=1),
        {"llm": "A#C", "llm_check": "CA"},
        verifier,
    )
    assert vote.values == ["A", "C"]
    assert vote.matched is True


def test_solve_page_uses_second_opinion(monkeypatch, verifier):
    """端到端：搜题不可用、LLM 两次一致的题目应进入回填计划。"""
    import answer_query
    import config as config_mod

    raw = [
        {
            "qid": "3",
            "qtype": 0,
            "index": 1,
            "title": "【单选题】Flume 中最小的独立运行单元是",
            "options": [
                {"value": "A", "text": "Source"},
                {"value": "B", "text": "Agent"},
                {"value": "C", "text": "Channel"},
                {"value": "D", "text": "Sink"},
            ],
        }
    ]
    captured = {}

    def fake_answer_page(frame, plan, submit_after=True):
        """拦截回填，只记录计划，避免真去点页面。"""
        captured["plan"] = plan
        return {"filled": ["3"], "failed": [], "submitted": False}

    def fake_query(text, cfg, api_key=None):
        """模拟搜题失效、LLM 两次都给 B 的返回。"""
        from models import QueryResult

        return QueryResult(
            question=text,
            search_answer="Avro sinkThrift sink",
            llm_answer="B",
            llm_check_answer="B",
        )

    monkeypatch.setattr(quiz, "answer_page", fake_answer_page)
    monkeypatch.setattr(answer_query, "query", fake_query)

    outcomes, info = quiz.solve_page(
        FakeFrame(raw), config_mod.Config(), verifier, submit_after=False
    )
    out = outcomes[0]
    assert out.values == ["B"]
    assert out.agreed == ["llm", "llm_check"]
    assert out.matched is True
    assert captured["plan"][0][1] == ["B"]
    assert info["answered"] == 1



def test_solve_page_multi_choice_rejects_single_option_override(
    monkeypatch, verifier, tmp_path
):
    """多选题里直判只命中一个选项、且不在已有投票内时，不得覆盖。

    第 43 节第 10 题两路模型答 A#B#C，被知识库里一条 capacity 证据改成了单个
    D，直接 0 分。多选题少选必错，凭空加一个选项风险更高，因此一律放弃。
    """
    import answer_query
    import config as config_mod

    notes_file = tmp_path / "notes.yaml"
    notes_file.write_text(
        "course: Flume\n"
        "notes:/n"
        "  - topic: 归档场景\n"
        '    keywords: ["滚动策略"]\n'
        "    content: a1.channels.c1.capacity = 1000\n",
        encoding="utf-8",
    )
    raw = [
        {
            "qid": "10",
            "qtype": 1,
            "index": 1,
            "title": "【多选题】file_roll Sink 的滚动策略参数有",
            "options": [
                {"value": "A", "text": "rollInterval"},
                {"value": "B", "text": "rollSize"},
                {"value": "C", "text": "rollCount"},
                {"value": "D", "text": "capacity"},
            ],
        }
    ]

    def fake_answer_page(frame, plan, submit_after=True):
        """记录最终回填计划。

        Args:
            frame: 作业页帧（未使用）。
            plan: [(题目, 选项值)]。
            submit_after: 是否提交（未使用）。

        Returns:
            dict: 模拟回填结果。
        """
        return {"filled": [], "failed": [], "submitted": False}

    def fake_query(text, cfg, api_key=None):
        """模拟主模型答 A#B#C、复核没给出答案。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            QueryResult: 只有一路可用。
        """
        from models import QueryResult

        return QueryResult(question=text, llm_answer="A#B#C", llm_check_answer=None)

    def fake_retry(text, cfg, api_key=None):
        """模拟讲义复查没给答案。

        Args:
            text: 题干。
            cfg: 查询配置。
            api_key: API Key。

        Returns:
            tuple: (答案, 耗时, 错误, 模型名)。
        """
        return None, 0.0, "跳过", ""

    monkeypatch.setattr(quiz, "answer_page", fake_answer_page)
    monkeypatch.setattr(answer_query, "query", fake_query)
    monkeypatch.setattr(answer_query, "query_notes_retry", fake_retry)

    cfg = config_mod.Config()
    cfg.answer.llm_arbiter_enabled = False
    cfg.answer.course_notes_file = str(notes_file)

    outcomes, _ = quiz.solve_page(FakeFrame(raw), cfg, verifier, submit_after=False)
    out = outcomes[0]
    assert out.notes_override is None
    assert out.values == ["A", "B", "C"]
