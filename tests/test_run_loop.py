"""连跑（章节遍历）控制测试。

只覆盖 ``tools/run_quiz_once.py`` 里的两个纯函数：``should_continue_loop`` 决定
循环去留，``exit_code_for`` 决定进程退出码。真正的翻页、点击、提交要真实页面，
放在实跑链路验证。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import run_quiz_once as rq  # noqa: E402


def test_loop_continuable_only_counts_real_completion():
    """只有「作业已提交 / 讨论已回帖 / 媒体任务已完成」算真完成。

    ``media_ok`` 是后加的第三种：只有视频 / 文档被平台确认完成时才会返回它，
    因此同样会写进度库、同样可以继续连跑。
    """
    assert rq.LOOP_CONTINUABLE == (
        rq.RESULT_SUBMITTED,
        rq.RESULT_DISCUSS,
        rq.RESULT_MEDIA_DONE,
    )


def test_media_failed_is_not_continuable():
    """媒体任务没被平台确认时不能继续连跑，更不能计入完成数。"""
    assert rq.RESULT_MEDIA_FAILED not in rq.LOOP_CONTINUABLE
    assert rq.should_continue_loop(rq.RESULT_MEDIA_FAILED, 1, 0, False, True) is False
    assert rq.exit_code_for(rq.RESULT_MEDIA_FAILED) == 1


@pytest.mark.parametrize("result", [rq.RESULT_SUBMITTED, rq.RESULT_DISCUSS])
def test_continue_when_section_completed(result):
    """开启连跑且本节确实完成时，继续下一节。"""
    assert rq.should_continue_loop(result, 1, 0, False, True) is True


def test_continue_when_media_completed():
    """媒体任务全部通过时同样继续。"""
    assert rq.should_continue_loop(rq.RESULT_MEDIA_DONE, 1, 0, False, True) is True
    assert rq.exit_code_for(rq.RESULT_MEDIA_DONE) == 0


@pytest.mark.parametrize(
    "result",
    [
        rq.RESULT_DRY_RUN,
        rq.RESULT_ALREADY,
        rq.RESULT_NO_TASK,
        rq.RESULT_DIAGNOSTIC,
        rq.RESULT_QUOTA,
        rq.RESULT_ERROR,
    ],
)
def test_stop_on_any_non_completion(result):
    """干跑 / 已提交 / 无任务 / 诊断 / 额度耗尽 / 出错，一律不继续。"""
    assert rq.should_continue_loop(result, 1, 0, False, True) is False


def test_stop_when_loop_not_enabled():
    """没加 --loop 时保持原来的单节行为。"""
    assert rq.should_continue_loop(rq.RESULT_SUBMITTED, 1, 0, False, False) is False


def test_stop_when_chapter_fixed():
    """用 --chapter 指定了具体节，重复跑同一节只会撞上「已提交」。"""
    assert rq.should_continue_loop(rq.RESULT_SUBMITTED, 1, 0, True, True) is False


def test_max_sections_zero_means_unlimited():
    """--max-sections 为 0 表示不限节数。"""
    assert rq.should_continue_loop(rq.RESULT_SUBMITTED, 99, 0, False, True) is True


def test_max_sections_stops_at_cap():
    """触到节数上限即停，且刚好等于上限时也停。"""
    assert rq.should_continue_loop(rq.RESULT_SUBMITTED, 2, 3, False, True) is True
    assert rq.should_continue_loop(rq.RESULT_SUBMITTED, 3, 3, False, True) is False
    assert rq.should_continue_loop(rq.RESULT_SUBMITTED, 4, 3, False, True) is False


@pytest.mark.parametrize(
    "result",
    [rq.RESULT_SUBMITTED, rq.RESULT_DISCUSS, rq.RESULT_DRY_RUN, rq.RESULT_DIAGNOSTIC],
)
def test_exit_code_zero_for_success_and_diagnostic(result):
    """正常完成与只读诊断都算成功退出。"""
    assert rq.exit_code_for(result) == 0


def test_exit_code_two_for_quota_exhausted():
    """额度全耗尽沿用 2，与采集中断分支一致。"""
    assert rq.exit_code_for(rq.RESULT_QUOTA) == 2


@pytest.mark.parametrize(
    "result",
    [rq.RESULT_ALREADY, rq.RESULT_NO_TASK, rq.RESULT_ERROR],
)
def test_exit_code_one_for_failure(result):
    """其余情况返回 1。"""
    assert rq.exit_code_for(result) == 1


# ---------- 选节跳过规则（章节树图标 + 进度文件双证据） ----------


def _section(cid: int = 1, title: str = "任务一 采集", done: bool = True) -> dict:
    """构造一个章节树节点，字段与 ``scanner.scan_chapters`` 输出一致。"""
    return {"chapter_id": cid, "title": title, "done": done, "level": 2, "parent_id": 0}


def test_scan_mode_progress_file_wins():
    """进度文件记录过的节，不管树上图标怎么说都先跳过。"""
    assert rq.section_scan_mode(_section(done=True), {"1"}) == rq.MODE_SKIP_DONE
    assert rq.section_scan_mode(_section(done=False), {"1"}) == rq.MODE_SKIP_DONE


def test_scan_mode_tree_unfinished_needs_full_scan():
    """树上没标完成的节必须全量扫描。"""
    assert rq.section_scan_mode(_section(done=False), set()) == rq.MODE_SCAN


def test_scan_mode_tree_done_skips_when_icon_trusted():
    """普通节图标已绿就直接跳过，不再点开。"""
    assert rq.section_scan_mode(_section(title="任务七 数据规约操作"), set()) == rq.MODE_SKIP_ICON


@pytest.mark.parametrize("title", ["讨论答疑", "讨论", "  讨论答疑  "])
def test_scan_mode_discussion_with_done_icon_still_probes(title):
    """讨论答疑节的完成图标不可信，图标已绿也要轻量判定一次。"""
    assert rq.section_scan_mode(_section(title=title), set()) == rq.MODE_PROBE


def test_pending_tasks_counts_quiz_and_discuss_only():
    """只有未完成的作业 / 讨论答疑算待办，视频文档不计。"""
    tasks = [
        {"type": rq.TaskType.QUIZ, "done": False},
        {"type": rq.TaskType.DISCUSS, "done": False},
        {"type": rq.TaskType.QUIZ, "done": True},
        {"type": rq.TaskType.VIDEO, "done": False},
        {"type": rq.TaskType.DOCUMENT, "done": False},
    ]
    assert len(rq.pending_section_tasks(tasks)) == 2


def test_pick_section_never_touches_icon_done_sections(monkeypatch):
    """图标已绿的普通节不能被 scan_tasks 点开。"""
    calls: list[tuple[int, int]] = []

    def fake_scan_tasks(holder, chapter_id, max_cards=0):
        calls.append((chapter_id, max_cards))
        if chapter_id == 3:
            return [{"type": rq.TaskType.QUIZ, "done": False, "jobid": "w1", "card": 0}]
        return []

    monkeypatch.setattr(rq.scanner, "scan_tasks", fake_scan_tasks)
    sections = [
        _section(cid=1, title="任务一 采集", done=True),
        _section(cid=2, title="任务二 清洗", done=False),
        _section(cid=3, title="任务三 分析", done=False),
    ]
    cid, tasks = rq.pick_section(None, None, sections=sections, done=set())
    assert cid == 3
    assert [c[0] for c in calls] == [2, 3]


def test_pick_section_skips_discussion_when_probe_finds_nothing(monkeypatch):
    """讨论节轻量判定没命中就跳过，不再全量扫描。"""
    calls: list[tuple[int, int]] = []

    def fake_scan_tasks(holder, chapter_id, max_cards=0):
        calls.append((chapter_id, max_cards))
        return []

    monkeypatch.setattr(rq.scanner, "scan_tasks", fake_scan_tasks)
    sections = [
        _section(cid=5, title="讨论答疑", done=True),
        _section(cid=6, title="任务五 汇总", done=False),
    ]

    def still_nothing(holder, chapter_id, max_cards=0):
        calls.append((chapter_id, max_cards))
        if chapter_id == 6:
            return [{"type": rq.TaskType.QUIZ, "done": False, "jobid": "w6", "card": 0}]
        return []

    monkeypatch.setattr(rq.scanner, "scan_tasks", still_nothing)
    cid, _ = rq.pick_section(None, None, sections=sections, done=set())
    assert cid == 6
    # 讨论节只被轻量读了一次（max_cards=1），没有全量复核
    assert calls == [(5, 1), (6, 0)]


def test_pick_section_probe_hit_triggers_full_rescan(monkeypatch):
    """轻量判定命中后必须全量复核，避免只读了首卡就下结论。"""
    calls: list[tuple[int, int]] = []

    def fake_scan_tasks(holder, chapter_id, max_cards=0):
        calls.append((chapter_id, max_cards))
        if chapter_id != 9:
            return []
        if max_cards == 1:
            return [{"type": rq.TaskType.DISCUSS, "done": False, "jobid": "b9", "card": 0}]
        return [
            {"type": rq.TaskType.DOCUMENT, "done": True, "jobid": "d9", "card": 0},
            {"type": rq.TaskType.DISCUSS, "done": False, "jobid": "b9", "card": 1},
        ]

    monkeypatch.setattr(rq.scanner, "scan_tasks", fake_scan_tasks)
    cid, tasks = rq.pick_section(None, None, sections=[_section(cid=9, title="讨论答疑")], done=set())
    assert cid == 9
    assert calls == [(9, 1), (9, 0)]
    assert len(tasks) == 2


# ---------- 课程选择：源码不写死课程 id ----------


def test_course_required_when_not_listing(monkeypatch):
    """不给 --course 也没有 --list-courses 时必须报错，不能落到某个默认课程。"""
    with pytest.raises(ValueError) as exc:
        rq.ensure_course_selected(None, False)
    assert "--list-courses" in str(exc.value)


def test_course_id_passed_through():
    """给了 --course 就原样返回，且是 int。"""
    assert rq.ensure_course_selected(900001, False) == 900001
    assert isinstance(rq.ensure_course_selected(900001, True), int)


def test_list_courses_mode_needs_no_course_id():
    """只列课程时不需要课程 id，返回 0 表示「本次不跑任何课」。"""
    assert rq.ensure_course_selected(None, True) == 0


def test_format_course_list_keeps_order_and_index():
    """课程清单按扫描顺序输出，序号从 1 开始，id 与课名都在行内。"""
    courses = [
        {"course_id": 111, "name": "A 课"},
        {"course_id": 222, "name": "B 课"},
    ]
    lines = rq.format_course_list(courses)
    assert len(lines) == 2
    assert lines[0].strip().startswith("1.")
    assert "111" in lines[0] and "A 课" in lines[0]
    assert "222" in lines[1] and "B 课" in lines[1]


def test_format_course_list_tolerates_missing_fields():
    """课名取不到时留占位符，整行不丢，避免列表少一条对不上序号。"""
    lines = rq.format_course_list([{"course_id": 333}, {}])
    assert len(lines) == 2
    assert "333" in lines[0] and "未取到课程名" in lines[0]
    assert "?" in lines[1]


def test_format_course_list_empty():
    """空课程列表返回空列表，由调用方打印「共 0 门」。"""
    assert rq.format_course_list([]) == []
