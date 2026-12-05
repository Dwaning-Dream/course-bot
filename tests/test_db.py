"""数据库读写与断点续跑状态测试。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import db  # noqa: E402
from models import TaskStatus, TaskType  # noqa: E402


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(str(tmp_path / "progress.db"))
    db.init_schema(connection)
    yield connection
    connection.close()


def test_schema_and_task_flow(conn):
    course_id = db.upsert_course(conn, "计算机网络")
    chapter_id = db.upsert_chapter(conn, course_id, "第 3 章")
    task_id = db.upsert_task(conn, chapter_id, TaskType.QUIZ, "题目 1", 1)

    pending = db.get_pending_tasks(conn, chapter_id)
    assert len(pending) == 1
    assert pending[0].type == TaskType.QUIZ

    db.update_task_status(conn, task_id, TaskStatus.DONE)
    assert db.get_pending_tasks(conn, chapter_id) == []

    row = conn.execute("SELECT done_tasks FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
    assert row["done_tasks"] == 1


def test_upsert_idempotent(conn):
    course_id = db.upsert_course(conn, "数据结构")
    chapter_id = db.upsert_chapter(conn, course_id, "第 1 章")
    first = db.upsert_task(conn, chapter_id, TaskType.VIDEO, "视频 1")
    second = db.upsert_task(conn, chapter_id, TaskType.VIDEO, "视频 1")
    assert first == second


def test_pending_and_answer_records(conn):
    course_id = db.upsert_course(conn, "课程")
    chapter_id = db.upsert_chapter(conn, course_id, "章节")
    task_id = db.upsert_task(conn, chapter_id, TaskType.QUIZ, "题目")

    db.insert_pending(
        conn,
        {
            "task_id": task_id,
            "question": "题目",
            "search_answer": "A",
            "llm_answer": "B",
            "reason": "conflict",
        },
    )
    rows = db.get_pending_all(conn)
    assert len(rows) == 1
    assert rows[0]["course_name"] == "课程"
    assert rows[0]["chapter_title"] == "章节"

    db.insert_answer(
        conn,
        {
            "task_id": task_id,
            "question": "题目 2",
            "search_answer": "正确",
            "llm_answer": "对",
            "normalized_match": True,
            "chosen_answer": "正确",
            "submitted": True,
        },
    )
    answer = conn.execute("SELECT * FROM answers").fetchone()
    assert answer["submitted"] == 1


# ---------- 课程清单全量登记 ----------


def _last_seen(conn) -> dict[str, str | None]:
    """按课程 ext_id 取出 last_seen_at，便于断言哪些课被判为「已退课」。"""
    return {
        str(r["ext_id"]): r["last_seen_at"]
        for r in conn.execute("SELECT ext_id, last_seen_at FROM courses")
    }


def test_mark_courses_seen_registers_every_scanned_course(conn):
    """扫描结果里的课程全部登记，含从未同步过章节的课。"""
    written = db.mark_courses_seen(
        conn,
        [
            {"course_id": 900001, "name": "数据结构", "url": "u1"},
            {"course_id": 900002, "name": "操作系统", "url": "u2"},
        ],
    )

    assert written == 2
    assert set(_last_seen(conn)) == {"900001", "900002"}
    assert all(v for v in _last_seen(conn).values())


def test_mark_courses_seen_clears_courses_missing_from_scan(conn):
    """这次没扫到的课视为已退课，但它的章节与完成进度必须原样保留。"""
    db.mark_courses_seen(
        conn,
        [{"course_id": "1", "name": "旧课"}, {"course_id": "2", "name": "保留课"}],
    )
    course_id = db.upsert_course(conn, "旧课", ext_id="1")
    chapter_id = db.upsert_chapter(conn, course_id, "第 1 节", ext_id="s1")
    db.finish_chapter(conn, chapter_id)

    db.mark_courses_seen(conn, [{"course_id": "2", "name": "保留课"}])

    seen = _last_seen(conn)
    assert seen["1"] is None
    assert seen["2"]
    kept = conn.execute(
        "SELECT status FROM chapters WHERE course_id = ?", (course_id,)
    ).fetchone()
    assert kept["status"] == "done"


def test_mark_courses_seen_rolls_back_when_a_write_fails(conn, monkeypatch):
    """中途失败必须整体回滚：不能留下「清空了、只写了一半」的课程树。"""
    db.mark_courses_seen(conn, [{"course_id": "1", "name": "A"}])
    before = _last_seen(conn)

    real = db.upsert_course
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("写第二门课失败")
        return real(*args, **kwargs)

    monkeypatch.setattr(db, "upsert_course", flaky)
    with pytest.raises(RuntimeError):
        db.mark_courses_seen(
            conn,
            [{"course_id": "1", "name": "A"}, {"course_id": "2", "name": "B"}],
        )

    assert _last_seen(conn) == before
    assert conn.execute("SELECT COUNT(*) AS n FROM courses").fetchone()["n"] == 1


def test_upsert_without_seen_at_keeps_previous_last_seen(conn):
    """改名 / 补链接不应把自己伪装成「刚扫到」，否则退课判定会失效。"""
    db.mark_courses_seen(conn, [{"course_id": "1", "name": "原名"}])
    first = _last_seen(conn)["1"]

    db.upsert_course(conn, "改后的名字", url="new-url", ext_id="1")

    assert _last_seen(conn)["1"] == first
    row = conn.execute("SELECT name, url FROM courses WHERE ext_id = '1'").fetchone()
    assert (row["name"], row["url"]) == ("改后的名字", "new-url")


def test_mark_courses_seen_ignores_empty_scan(conn):
    """扫到 0 门课不能当成「全部退课」：那通常是页面没加载或登录失效。"""
    db.mark_courses_seen(conn, [{"course_id": "1", "name": "A"}])
    before = _last_seen(conn)

    written = db.mark_courses_seen(conn, [])

    assert written == 0
    assert _last_seen(conn) == before



def test_same_name_different_courses_are_not_merged(conn):
    """同名但 courseid 不同是两门课，全量登记时不能合成一条。"""
    written = db.mark_courses_seen(
        conn,
        [
            {"course_id": "100000001", "name": "示例课程"},
            {"course_id": "100000002", "name": "示例课程"},
        ],
    )

    assert written == 2
    assert conn.execute("SELECT COUNT(*) AS n FROM courses").fetchone()["n"] == 2


def test_legacy_course_without_ext_id_is_adopted_by_name(conn):
    """上一版本按名字建行的老课，遇到同名的扫描结果要认领而不是再插一条。"""
    conn.execute(
        "INSERT INTO courses (name, url, updated_at) VALUES ('旧课程', '', '2026-12-01 00:00:00')"
    )
    conn.commit()

    db.mark_courses_seen(conn, [{"course_id": "777", "name": "旧课程"}])

    rows = conn.execute("SELECT ext_id FROM courses").fetchall()
    assert [r["ext_id"] for r in rows] == ["777"]



