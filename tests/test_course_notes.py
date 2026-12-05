"""课程操作手册知识注入测试。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import answer_query as aq  # noqa: E402
import course_notes as cn  # noqa: E402
from config import AnswerConfig  # noqa: E402


@pytest.fixture
def notes() -> cn.CourseNotes:
    """构造一份最小的知识库，覆盖检索与冲突覆盖两类场景。"""
    return cn.CourseNotes(
        course="Flume 课程",
        notes=(
            cn.CourseNote(
                topic="安装版本与安装目录",
                keywords=("本次安装", "1.11.0", "软连接"),
                content="安装版本 1.11.0，建立软连接。",
            ),
            cn.CourseNote(
                topic="环境变量配置",
                keywords=("/etc/profile", "~/.bashrc", "source"),
                content="编辑 ~/.bashrc，执行 source 生效。",
            ),
            cn.CourseNote(
                topic="Channel 选型",
                keywords=("Memory Channel", "File Channel", "不丢数据"),
                content="核心业务用 File Channel。",
            ),
        ),
    )


def test_load_real_notes():
    """随项目分发的知识库能被加载，且条数不为零。"""
    loaded = cn.load(ROOT / "config" / "course_notes.yaml")
    assert loaded.course
    assert len(loaded.notes) >= 5
    assert all(note.keywords and note.content for note in loaded.notes)


def test_load_missing_returns_empty(tmp_path):
    """文件缺失时返回空库而不是抛错，避免阻断答题流程。"""
    loaded = cn.load(tmp_path / "not-exist.yaml")
    assert loaded.notes == ()
    assert loaded.course == ""


def test_load_broken_yaml_returns_empty(tmp_path):
    """YAML 损坏时同样降级为空库。"""
    bad = tmp_path / "bad.yaml"
    bad.write_text("notes: [unclosed", encoding="utf-8")
    assert cn.load(bad).notes == ()


def test_relevant_hits_by_keywords(notes):
    """题干命中某些关键词时只挑出相关条目，按命中数降序。"""
    picked = notes.relevant("本次安装的 Flume 版本是 1.11.0", top_k=3)
    assert [n.topic for n in picked] == ["安装版本与安装目录"]

    picked = notes.relevant("配置环境变量编辑的文件是 /etc/profile，需要 source", top_k=3)
    assert picked[0].topic == "环境变量配置"


def test_relevant_case_insensitive(notes):
    """英文关键词大小写不敏感，避免题干里 memory channel 小写时漏检。"""
    picked = notes.relevant("优先选择 memory channel 还是 file channel", top_k=3)
    assert picked[0].topic == "Channel 选型"


def test_relevant_no_hit(notes):
    """题干没有任何关键词命中时返回空列表。"""
    assert notes.relevant("今天天气怎么样") == []


def test_relevant_top_k_limits(notes):
    """top_k 限制注入条数，同一题每次结果稳定。"""
    question = "1.11.0 /etc/profile ~/.bashrc source Memory Channel File Channel 不丢数据"
    first = notes.relevant(question, top_k=2)
    second = notes.relevant(question, top_k=2)
    assert len(first) == 2
    assert [n.topic for n in first] == [n.topic for n in second]


def test_context_for_includes_hits_and_course(notes):
    """拼装结果含课程背景与命中条目，并声明课程约定优先。"""
    text = notes.context_for("本次安装的 Flume 版本是", course_hint="Flume")
    assert "【课程背景：Flume】" in text
    assert cn.HEADER in text and cn.FOOTER in text
    assert "安装版本与安装目录" in text
    assert "以课程约定为准" in text


def test_context_for_no_hit_falls_back_to_background(notes):
    """无条目命中时退化为只带课程背景，与原行为一致。"""
    text = notes.context_for("完全无关的题目", course_hint="Flume")
    assert text == "【课程背景：Flume】"
    assert cn.HEADER not in text


def test_strip_context_removes_background():
    """剥离旧格式：只含课程背景前缀。"""
    raw = "【课程背景：Flume】\n本次安装的 Flume 版本是\nA. 1.9.0"
    assert cn.strip_context(raw) == "本次安装的 Flume 版本是\nA. 1.9.0"


def test_strip_context_removes_notes_block(notes):
    """剥离新格式：课程背景 + 多行手册块，且保留裸题干与选项。"""
    raw = notes.context_for(
        "本次安装的 Flume 版本是\nA. 1.9.0\nB. 1.11.0",
        course_hint="Flume",
    )
    raw = raw + "\n本次安装的 Flume 版本是\nA. 1.9.0\nB. 1.11.0"
    stripped = cn.strip_context(raw)
    assert stripped == "本次安装的 Flume 版本是\nA. 1.9.0\nB. 1.11.0"
    assert cn.HEADER not in stripped
    assert "课程背景" not in stripped


def test_strip_context_keeps_text_mentioning_background():
    """题干正文里出现「课程背景」字样时不应被误删。"""
    raw = "【课程背景：Flume】\n题干里提到了课程背景这个词"
    assert cn.strip_context(raw) == "题干里提到了课程背景这个词"


def test_query_search_strips_injected_context(monkeypatch):
    """搜题接口收到的是裸题干：注入块与选项都不进入查询串。"""
    cfg = AnswerConfig(search_match_threshold=0.7)
    seen: list[str] = []

    def fake_get(url, params, headers, timeout):
        seen.append(params["q"])
        return {"code": 200, "data": {"answer": "#正确", "content": "题目"}}

    monkeypatch.setattr(aq.http_client, "get_json", fake_get)
    injected = (
        "【课程背景：Flume】\n"
        f"{cn.HEADER}\n- 【安装版本】版本 1.11.0\n{cn.FOOTER}\n"
        "本次安装的 Flume 版本是\nA. 1.9.0\nB. 1.11.0"
    )
    aq._query_search(injected, cfg)
    assert seen == ["本次安装的 Flume 版本是"]


def test_real_notes_cover_failed_questions():
    """随项目分发的知识库覆盖第三、四节失分题的课程约定。"""
    loaded = cn.load(ROOT / "config" / "course_notes.yaml")
    cases = [
        ("本次安装的 Flume 版本是", "安装版本与安装目录"),
        ("配置环境变量时编辑的文件是 /etc/profile。", "环境变量配置"),
        ("启动 Flume 必须替换 log4j2.xml 才能在控制台看到输出。", "启动命令与参数"),
        ("本次配置文件中 Channel 的最大 Event 数量是", "单节点配置实例（讲义原文）"),
        ("手动生成测试日志使用的命令是", "单节点配置实例（讲义原文）"),
    ]
    for question, expected_topic in cases:
        picked = loaded.relevant(question, top_k=len(loaded.notes))
        assert expected_topic in [n.topic for n in picked], question


def test_real_notes_state_exact_values():
    """讲义原文里的具体数值与命令必须一字不差，避免复查时照抄错值。"""
    loaded = cn.load(ROOT / "config" / "course_notes.yaml")
    picked = loaded.relevant("本次配置文件中 Channel 的最大 Event 数量是", top_k=1)
    body = picked[0].content
    assert "1000" in body
    log_note = loaded.relevant("手动生成测试日志使用的命令是", top_k=1)[0]
    assert "logger" in log_note.content


def test_load_many_merges_and_dedups(tmp_path):
    """手工库与自动库合并，重复条目只保留先出现的那份。"""
    manual = tmp_path / "manual.yaml"
    auto = tmp_path / "auto.yaml"
    manual.write_text(
        "course: Flume\nnotes:\n"
        '  - topic: 手工\n    keywords: ["版本"]\n    content: 安装 1.11.0\n',
        encoding="utf-8",
    )
    auto.write_text(
        "course: Flume\nnotes:\n"
        '  - topic: 手工\n    keywords: ["版本"]\n    content: 安装 1.11.0\n'
        '  - topic: 自动\n    keywords: ["capacity"]\n    content: capacity 为 1000\n',
        encoding="utf-8",
    )
    merged = cn.load_many([manual, auto])
    assert merged.course == "Flume"
    assert [n.topic for n in merged.notes] == ["手工", "自动"]


def test_load_many_skips_missing_file(tmp_path):
    """缺失文件被跳过，已有文件仍然生效。"""
    manual = tmp_path / "manual.yaml"
    manual.write_text(
        "course: Flume\nnotes:\n  - topic: A\n    keywords: [k]\n    content: 正文\n",
        encoding="utf-8",
    )
    merged = cn.load_many([manual, tmp_path / "none.yaml"])
    assert len(merged.notes) == 1


def test_match_options_prefers_assigned_value():
    """默认值与实际取值同时出现时，取赋值形式那个（capacity = 1000）。"""
    notes = cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(
                topic="单节点配置",
                keywords=("capacity", "最大 Event 数量"),
                content="a1.channels.c1.capacity = 1000（默认 100，此处调整为 1000）",
            ),
        ),
    )
    hit = notes.match_options(
        "本次配置文件中 Channel 的最大 Event 数量是",
        [("A", "100"), ("B", "1000")],
    )
    assert hit is not None and hit[0] == "B"


def test_match_options_multiple_assignments_gives_up():
    """讲义里有多处赋值命中时不做直判，避免猜错题目问的是哪一个。"""
    notes = cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(
                topic="配置",
                keywords=("capacity",),
                content="capacity = 1000，transactionCapacity = 100",
            ),
        ),
    )
    assert notes.match_options("容量是多少", [("A", "100"), ("B", "1000")]) is None


def test_match_options_reads_natural_language_adjustment():
    """讲义用自然语言写「默认 100，本课程调整为 1000」时，取调整后的 1000。"""
    notes = cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(
                topic="单节点配置",
                keywords=("capacity", "最大 Event 数量"),
                content="Channel 最大 Event 数量 capacity 默认 100，本课程调整为 1000。",
            ),
        ),
    )
    hit = notes.match_options(
        "本次配置文件中 Channel 的最大 Event 数量是",
        [("A", "100"), ("B", "1000")],
    )
    assert hit is not None and hit[0] == "B"


def test_match_options_asks_default_switches_evidence():
    """题干问「默认值」时应取默认的 100，而不是调整后的 1000。"""
    notes = cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(
                topic="单节点配置",
                keywords=("capacity", "默认"),
                content="Channel 最大 Event 数量 capacity 默认 100，本课程调整为 1000。",
            ),
        ),
    )
    hit = notes.match_options(
        "Channel 的 capacity 默认值是多少",
        [("A", "100"), ("B", "1000")],
    )
    assert hit is not None and hit[0] == "A"


def test_section_filter_excludes_other_sections():
    """别的节的条目不得参与本节检索——第 43 节被任务四 logger 带偏的回归点。"""
    notes = cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(
                topic="任务四",
                keywords=("日志",),
                content="手动生成测试日志用命令 logger",
                section="42",
            ),
            cn.CourseNote(
                topic="任务五",
                keywords=("日志",),
                content="用 while + echo 每隔 5 秒写日志",
                section="43",
            ),
            cn.CourseNote(
                topic="通用",
                keywords=("日志",),
                content="日志采集是 Flume 的典型场景",
            ),
        ),
    )
    topics = [n.topic for n in notes.relevant("模拟日志持续写入的命令是", top_k=5, section="43")]
    assert "任务四" not in topics
    assert "任务五" in topics
    assert "通用" in topics


def test_section_without_notes_injects_generic_only():
    """本节没采集过讲义时只用通用条目，绝不注入别的节的配置。

    别的节的条目即便关键词命中，描述的也是另一套实验环境，注入进去只会误导。
    """
    notes = cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(topic="任务四", keywords=("日志",), content="logger", section="42"),
            cn.CourseNote(topic="任务五", keywords=("日志",), content="echo", section="43"),
            cn.CourseNote(topic="通用", keywords=("日志",), content="日志采集是典型场景"),
        ),
    )
    topics = [n.topic for n in notes.relevant("日志命令", top_k=5, section="99")]
    assert topics == ["通用"]


def test_section_without_notes_and_no_generic_injects_nothing():
    """本节无专属条目且知识库没有通用条目时，宁可不注入也不拿别节凑数。"""
    notes = cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(topic="任务四", keywords=("日志",), content="logger", section="42"),
            cn.CourseNote(topic="任务五", keywords=("日志",), content="echo", section="43"),
        ),
    )
    assert notes.relevant("日志命令", top_k=5, section="99") == []
    assert notes.match_options("日志命令", [("A", "logger"), ("B", "echo")], section="99") is None


def test_match_options_respects_section():
    """直判同样按节过滤：别的节的 logger 不能把本节的题改成 B。"""
    notes = cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(
                topic="任务四",
                keywords=("日志",),
                content="手动生成测试日志用命令 logger",
                section="42",
            ),
            cn.CourseNote(
                topic="任务五",
                keywords=("日志",),
                content="用 while + echo 每隔 5 秒写日志",
                section="43",
            ),
        ),
    )
    options = [("A", "echo"), ("B", "logger"), ("C", "while+echo"), ("D", "cat")]
    assert notes.match_options("模拟日志持续写入使用的命令是", options, section="42")[0] == "B"
    got = notes.match_options("模拟日志持续写入使用的命令是", options, section="43")
    assert got is None or got[0] != "B"


def _scene_notes() -> cn.CourseNotes:
    """构造一节课里「测试场景」与「本地归档场景」两套配置的知识库。"""
    return cn.CourseNotes(
        course="Flume",
        notes=(
            cn.CourseNote(
                topic="场景与组件组合对应",
                keywords=("测试场景", "归档场景", "使用的 Channel", "组件组合"),
                content=(
                    "本任务分两个场景。"
                    "测试场景的 a2.channels.c2.type = memory，"
                    "测试场景的 a2.sinks.k2.type = logger。"
                    "本地归档场景的 a3.channels.c3.type = file，"
                    "本地归档场景的 a3.sinks.k3.type = file_roll。"
                ),
            ),
            cn.CourseNote(
                topic="Channel 选型",
                keywords=("Memory Channel", "File Channel"),
                content=(
                    "追求速度用 Memory Channel；"
                    "生产核心业务为保证不丢数据优先用 File Channel。"
                ),
            ),
        ),
    )


def test_scope_corpus_drops_other_scene_clauses():
    """题干锁定归档场景时，测试场景的分句要被剔掉。"""
    filtered = cn._scope_corpus(
        "本地归档场景使用的 Channel 是",
        "测试场景的 c2.type = memory；本地归档场景的 c3.type = file",
    )
    assert "memory" not in filtered
    assert "file" in filtered


def test_scope_corpus_keeps_all_without_scene_word():
    """题干没有场景词时不过滤，保持原有匹配行为。"""
    corpus = "测试场景用 memory；归档场景用 file"
    assert cn._scope_corpus("容量参数是多少", corpus) == corpus


def test_match_options_uses_scene_word_for_archive():
    """第 43 节第 4 题：问归档场景的 Channel 必须答 file，不能被 memory 顶掉。"""
    options = [("A", "memory"), ("B", "file"), ("C", "jdbc"), ("D", "kafka")]
    got = _scene_notes().match_options("本地归档场景使用的 Channel 是", options)
    assert got is not None
    assert got[0] == "B"


def test_match_options_uses_scene_word_for_test():
    """同一份知识库问测试场景的 Sink 仍答 logger，说明场景词是双向生效的。"""
    options = [("A", "logger"), ("B", "hdfs"), ("C", "kafka"), ("D", "file_roll")]
    got = _scene_notes().match_options("测试场景使用的 Sink 是", options)
    assert got is not None
    assert got[0] == "A"


def test_load_reads_section_field(tmp_path):
    """YAML 里的 section 字段要能读进来，否则节过滤形同虚设。"""
    path = tmp_path / "notes.yaml"
    path.write_text(
        "course: Flume\n"
        "notes:\n"
        "  - topic: 任务四\n"
        '    keywords: ["logger"]\n'
        "    content: 手动生成测试日志用 logger\n"
        '    section: "42"\n',
        encoding="utf-8",
    )
    loaded = cn.load(path)
    assert loaded.notes[0].section == "42"
