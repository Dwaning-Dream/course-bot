"""选课屏纯逻辑测试：课程与进度库合并、筛选、进度文案。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import course_picker  # noqa: E402


def _lib(ext_id: str, chapters: list[tuple[str, str]]) -> dict:
    """造一条 ``progress.all_courses`` 结构的库记录。"""
    return {
        "id": 1,
        "ext_id": ext_id,
        "name": "库里的名字",
        "chapters": [
            {"ext_id": cid, "title": f"第 {i} 节", "status": status}
            for i, (cid, status) in enumerate(chapters, start=1)
        ],
    }


def test_merge_without_library_record_marks_unsynced():
    rows = course_picker.merge_courses([{"course_id": 900001, "name": "数据结构"}])

    assert len(rows) == 1
    assert rows[0]["total"] == 0
    assert rows[0]["done"] == 0
    assert course_picker.progress_text(rows[0]) == course_picker.NO_OUTLINE_TEXT


def test_merge_counts_done_sections_from_library():
    lib = [_lib("900001", [("901", "done"), ("902", "pending"), ("903", "done")])]
    rows = course_picker.merge_courses(
        [{"course_id": 900001, "name": "数据结构"}], lib
    )

    assert rows[0]["total"] == 3
    assert rows[0]["done"] == 2
    assert course_picker.progress_text(rows[0]) == "2/3 节"


def test_merge_keeps_page_order_and_uses_page_name():
    """课程来自页面：库里改了名字也不该覆盖页面上的当前名。"""
    lib = [_lib("900001", [("901", "done")])]
    rows = course_picker.merge_courses(
        [
            {"course_id": 900002, "name": "操作系统"},
            {"course_id": 900001, "name": "数据结构"},
        ],
        lib,
    )

    assert [r["course_id"] for r in rows] == [900002, 900001]
    assert rows[1]["name"] == "数据结构"
    assert rows[0]["total"] == 0


def test_merge_falls_back_to_placeholder_name():
    rows = course_picker.merge_courses([{"course_id": 900003, "name": "   "}])

    assert rows[0]["name"] == "课程 900003"


def test_merge_ignores_library_courses_not_on_page():
    """库里多出来的课（换号、退课）不该出现在列表里，否则用户能选到不存在的课。"""
    lib = [_lib("900009", [("901", "done")])]
    rows = course_picker.merge_courses([{"course_id": 900001, "name": "数据结构"}], lib)

    assert [r["course_id"] for r in rows] == [900001]


def test_filter_by_name_is_case_insensitive():
    rows = course_picker.merge_courses(
        [
            {"course_id": 1, "name": "Data Mining"},
            {"course_id": 2, "name": "操作系统"},
        ]
    )

    assert [r["course_id"] for r in course_picker.filter_rows(rows, "data")] == [1]
    assert [r["course_id"] for r in course_picker.filter_rows(rows, "  操作 ")] == [2]


def test_filter_by_exact_course_id():
    rows = course_picker.merge_courses(
        [{"course_id": 123456, "name": "A"}, {"course_id": 1234567, "name": "B"}]
    )

    assert [r["course_id"] for r in course_picker.filter_rows(rows, "123456")] == [123456]


def test_filter_empty_keyword_returns_all():
    rows = course_picker.merge_courses(
        [{"course_id": 1, "name": "A"}, {"course_id": 2, "name": "B"}]
    )

    assert len(course_picker.filter_rows(rows, "")) == 2
    assert len(course_picker.filter_rows(rows, "   ")) == 2


def test_filter_no_match_returns_empty():
    rows = course_picker.merge_courses([{"course_id": 1, "name": "数据结构"}])

    assert course_picker.filter_rows(rows, "不存在的课") == []


def test_find_row_matches_string_and_int_id():
    rows = course_picker.merge_courses([{"course_id": 900001, "name": "数据结构"}])

    assert course_picker.find_row(rows, "900001") is rows[0]
    assert course_picker.find_row(rows, 900001) is rows[0]
    assert course_picker.find_row(rows, "") is None
    assert course_picker.find_row(rows, "1") is None
