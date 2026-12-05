"""进度统一模块测试。

重点覆盖三类风险：
1. 老库升级（没有 ext_id 列的库能补列并建索引）；
2. 同名节不被合并（同一门课有多个「讨论答疑」节，按标题去重会少算）；
3. 旧 JSON 迁移（数据不丢、幂等、源文件改名留档）。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import db  # noqa: E402
import progress  # noqa: E402


@pytest.fixture
def conn(tmp_path):
    connection = progress.connect(tmp_path)
    yield connection
    connection.close()


def _write_json(path: Path, payload: dict) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_record_section_done_is_idempotent(conn):
    first = progress.record_section_done(
        conn, "900001", "900101", course_name="计算机网络", title="第 1 节"
    )
    second = progress.record_section_done(conn, "900001", "900101")

    assert first is True
    assert second is False
    assert progress.load_done_sections(conn, "900001") == {"900101"}
    assert progress.summary(conn, "900001") == {"done": 1, "total": 1}


def test_empty_title_does_not_overwrite_real_title(conn):
    progress.record_section_done(conn, "c1", "s1", title="第 1 节 绪论")
    progress.record_section_done(conn, "c1", "s1")  # 不传标题，应保留原值

    assert progress.course_tree(conn, "c1")[0]["title"] == "第 1 节 绪论"


def test_empty_course_name_does_not_overwrite(conn):
    progress.record_course(conn, "c1", name="计算机网络")
    progress.record_course(conn, "c1", name="")

    row = conn.execute("SELECT name FROM courses WHERE ext_id = 'c1'").fetchone()
    assert row["name"] == "计算机网络"


def test_same_title_sections_are_kept_separate(conn):
    """多个「讨论答疑」节必须各自成行，否则总节数会少算。"""
    progress.record_section_done(conn, "c1", "s1", title="讨论答疑")
    progress.record_section_done(conn, "c1", "s2", title="讨论答疑")

    tree = progress.course_tree(conn, "c1")
    assert len(tree) == 2
    assert {s["ext_id"] for s in tree} == {"s1", "s2"}


def test_courses_are_isolated(conn):
    progress.record_section_done(conn, "c1", "s1")
    progress.record_section_done(conn, "c2", "s2")

    assert progress.load_done_sections(conn, "c1") == {"s1"}
    assert progress.load_done_sections(conn, "c2") == {"s2"}
    assert progress.load_done_sections(conn, "missing") == set()


def test_is_section_done(conn):
    progress.record_section_done(conn, "c1", "s1")

    assert progress.is_section_done(conn, "c1", "s1") is True
    assert progress.is_section_done(conn, "c1", "s9") is False
    assert progress.is_section_done(conn, "nope", "s1") is False


def test_unfinished_section_not_counted(conn):
    """只登记不标记完成时，不应出现在「已完成」集合里。"""
    db.upsert_course(conn, "课程", ext_id="c1")
    course_id = progress.resolve_course_id(conn, "c1")
    db.upsert_chapter(conn, course_id, "第 1 节", ext_id="s1")

    assert progress.load_done_sections(conn, "c1") == set()
    assert progress.summary(conn, "c1") == {"done": 0, "total": 1}


def test_import_json_progress(conn, tmp_path):
    payload = {
        "c1": {"done": ["s1", "s2"], "updated_at": "2026-12-03 21:03:44"},
        "c2": {"done": ["s3"]},
    }
    path = _write_json(tmp_path / "progress.json", payload)

    stats = progress.import_json_progress(conn, path)

    assert stats["courses"] == 2
    assert stats["sections"] == 3
    assert stats["skipped"] == 0
    assert progress.load_done_sections(conn, "c1") == {"s1", "s2"}
    assert progress.load_done_sections(conn, "c2") == {"s3"}


def test_ensure_migrated_renames_source_and_is_idempotent(conn, tmp_path):
    path = _write_json(tmp_path / "progress.json", {"c1": {"done": ["s1"]}})

    stats = progress.ensure_migrated(conn, path)
    assert stats["sections"] == 1
    assert not path.exists()
    assert (tmp_path / "progress.json.imported").exists()

    # 第二次调用：源文件已改名，应直接返回空统计且不影响已有数据
    again = progress.ensure_migrated(conn, path)
    assert again["sections"] == 0
    assert again["ok"] is False
    assert progress.load_done_sections(conn, "c1") == {"s1"}


def test_ensure_migrated_missing_file_is_noop(conn, tmp_path):
    stats = progress.ensure_migrated(conn, tmp_path / "nope.json")
    assert stats["sections"] == 0
    assert stats["ok"] is False


def test_ensure_migrated_broken_json_is_noop(conn, tmp_path):
    path = tmp_path / "progress.json"
    path.write_text("{not json", encoding="utf-8")

    assert progress.ensure_migrated(conn, path)["sections"] == 0
    assert path.exists()  # 解析失败时不要把源文件改走


def test_import_skips_empty_entries(conn, tmp_path):
    payload = {"": {"done": ["s1"]}, "c1": {"done": ["", "s2"]}, "c2": "invalid"}
    path = _write_json(tmp_path / "progress.json", payload)

    stats = progress.import_json_progress(conn, path)

    assert stats["skipped"] == 3
    assert stats["sections"] == 1


def test_sync_sections_registers_titles(conn):
    sections = [
        {"chapter_id": 1001, "title": "1.1 课程介绍", "level": 2},
        {"chapter_id": 1002, "title": "1.2 环境准备", "level": 2},
    ]
    stats = progress.sync_sections(conn, "c1", sections)

    assert stats == {"added": 2, "updated": 0, "skipped": 0}
    tree = progress.course_tree(conn, "c1")
    assert [s["title"] for s in tree] == ["1.1 课程介绍", "1.2 环境准备"]
    assert all(s["status"] != "done" for s in tree)


def test_sync_sections_never_resets_done(conn):
    """同步标题只补展示信息，不能把已完成的节改回未完成。"""
    progress.record_section_done(conn, "c1", "1001", title="节 1001")
    stats = progress.sync_sections(
        conn, "c1", [{"chapter_id": 1001, "title": "1.1 课程介绍", "level": 2}]
    )

    assert stats["updated"] == 1
    tree = progress.course_tree(conn, "c1")
    assert tree[0]["status"] == "done"
    assert tree[0]["title"] == "1.1 课程介绍"
    assert progress.load_done_sections(conn, "c1") == {"1001"}


def test_sync_sections_is_repeatable(conn):
    sections = [{"chapter_id": 1001, "title": "1.1 课程介绍", "level": 2}]
    progress.sync_sections(conn, "c1", sections)
    progress.sync_sections(conn, "c1", sections)

    assert len(progress.course_tree(conn, "c1")) == 1


def test_sync_sections_skips_entries_without_id(conn):
    stats = progress.sync_sections(
        conn, "c1", [{"title": "一级章", "level": 1}, {"chapter_id": "", "title": "空"}]
    )

    assert stats["skipped"] == 2
    assert stats["added"] == 0


def test_all_courses_shape_matches_gui(conn):
    progress.record_section_done(conn, "c1", "1001", title="1.1 课程介绍")
    progress.sync_sections(conn, "c1", [{"chapter_id": 1002, "title": "1.2 环境准备"}])

    courses = progress.all_courses(conn)

    assert len(courses) == 1
    assert courses[0]["name"]
    assert [c["title"] for c in courses[0]["chapters"]] == ["1.1 课程介绍", "1.2 环境准备"]
    assert all(isinstance(c["id"], int) for c in courses[0]["chapters"])


def test_old_database_gets_new_columns(tmp_path):
    """模拟上个版本的库：没有 ext_id / finished_at，升级后应自动补齐。"""
    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(str(path))
    legacy.executescript(
        """
        CREATE TABLE courses (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            url TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE chapters (id INTEGER PRIMARY KEY AUTOINCREMENT, course_id INTEGER NOT NULL,
            title TEXT NOT NULL, total_tasks INTEGER DEFAULT 0, done_tasks INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending');
        """
    )
    legacy.commit()
    legacy.close()

    conn = db.connect(str(path))
    db.init_schema(conn)
    try:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(chapters)")}
        assert {"ext_id", "finished_at"} <= columns
        course_id = db.upsert_course(conn, "旧课程", ext_id="c9")
        chapter_id = db.upsert_chapter(conn, course_id, "旧节", ext_id="s9")
        db.finish_chapter(conn, chapter_id)
        assert progress.load_done_sections(conn, "c9") == {"s9"}
    finally:
        conn.close()


def test_init_schema_is_repeatable(conn):
    db.init_schema(conn)
    db.init_schema(conn)

    columns = [r["name"] for r in conn.execute("PRAGMA table_info(chapters)")]
    assert columns.count("ext_id") == 1


# ---------- 课程清单以「最近一次扫描」为准 ----------


def test_all_courses_hides_courses_without_chapters(conn):
    """扫到但还没同步章节的课不进章节树：树里一行空节点没有任何可执行内容。"""
    progress.record_course(conn, "900001", name="有章节的课")
    progress.record_section_done(conn, "900001", "s1", title="第 1 节")
    progress.sync_course_list(
        conn,
        [
            {"course_id": "900001", "name": "有章节的课"},
            {"course_id": "900002", "name": "只登记没同步"},
        ],
    )

    courses = progress.all_courses(conn)

    assert [c["ext_id"] for c in courses] == ["900001"]
    # 但清单本身是登记过的：选课屏按「页面结果 + 库内进度」合并，仍能看到这门课
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM courses"
    ).fetchone()["n"] == 2


def test_all_courses_hides_course_missing_from_latest_scan(conn):
    """换号 / 退课后旧课不再上树，但它的章节数据不能被删。"""
    for ext in ("1", "2"):
        progress.record_section_done(conn, ext, f"{ext}-s1", title="第 1 节")

    progress.sync_course_list(conn, [{"course_id": "2", "name": "还在的课"}])

    assert [c["ext_id"] for c in progress.all_courses(conn)] == ["2"]
    assert progress.course_tree(conn, "1"), "章节记录应保留，重新选上还能续跑"


def test_all_courses_can_include_unsynced_when_asked(conn):
    """显式要求时能拿到含未同步课程的完整清单，供需要全量的调用方使用。"""
    progress.sync_course_list(
        conn,
        [
            {"course_id": "1", "name": "有章节"},
            {"course_id": "2", "name": "没章节"},
        ],
    )
    progress.record_section_done(conn, "1", "s1", title="第 1 节")
    progress.sync_course_list(
        conn,
        [
            {"course_id": "1", "name": "有章节"},
            {"course_id": "2", "name": "没章节"},
        ],
    )

    assert len(progress.all_courses(conn, only_synced=False)) == 2
    assert len(progress.all_courses(conn)) == 1


def test_legacy_course_gets_last_seen_backfilled_only_once(tmp_path):
    """老库升级时用 updated_at 回填 last_seen_at，避免升级后课程树突然变空。

    回填只能发生在新补列那一次：如果每次启动都回填，被扫描判定为已退课的课程
    （last_seen_at 置 NULL）会在重启后自己「复活」。
    """
    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(str(path))
    legacy.executescript(
        """
        CREATE TABLE courses (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            url TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE chapters (id INTEGER PRIMARY KEY AUTOINCREMENT, course_id INTEGER NOT NULL,
            title TEXT NOT NULL, total_tasks INTEGER DEFAULT 0, done_tasks INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending');
        """
    )
    legacy.execute(
        "INSERT INTO courses (name, updated_at) VALUES ('旧课程', '2026-12-01 10:00:00')"
    )
    legacy.commit()
    legacy.close()

    conn = db.connect(str(path))
    try:
        db.init_schema(conn)
        assert progress.all_courses(conn, only_synced=False)[0]["name"] == "旧课程"
        conn.execute("UPDATE courses SET last_seen_at = NULL")
        conn.commit()

        db.init_schema(conn)

        row = conn.execute("SELECT last_seen_at FROM courses").fetchone()
        assert row["last_seen_at"] is None
    finally:
        conn.close()
