"""进度统一门面：SQLite 是唯一真相源。

历史上进度存在两处，互不相通：

- ``data/progress.json``：命令行脚本 ``tools/run_quiz_once.py`` 顺手写的，结构是
  ``{"<课程id>": {"done": ["<节id>", ...], "updated_at": "..."}}``，只记「这一节
  整体提交成功」，没有课程名、章节标题、任务明细。
- ``data/progress.db``：GUI 与 scheduler 用，课程 / 章节 / 任务 / 答案 / 待定五表。

两套并存的结果是 GUI 永远看不到命令行跑出来的进度（tasks 表恒为 0 行），而命令行
也不认识 GUI 写入的记录。本模块把前者收敛进后者：

- 读：``load_done_sections`` / ``is_section_done`` 查 DB。
- 写：``record_section_done`` 幂等标记一节的完成状态。
- 迁移：``ensure_migrated`` 在首次调用时把旧 JSON 导入 DB，成功后把文件改名为
  ``progress.json.imported``，天然幂等——文件不在了就不再迁移，原始数据也留着。

约定：本模块只接受「学习通侧的 ext_id」（courseid / 节 id），内部再映射成 DB 自增
主键。调用方不需要知道数据库 id。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import db

# 章节状态里表示「整节任务点已处理完」的值，与 models.ChapterStatus.DONE 对齐。
# 这里用字面量而不是 import models，是为了让本模块不依赖任务模型，迁移时更轻。
STATUS_DONE = "done"


def connect(root: Path | str, database: str = "data/progress.db"):
    """按项目根目录打开已建表的数据库连接。

    迁移与读写都需要一个 schema 已就绪的连接；把「连 + 建表」合成一步，避免调用
    方忘记调 ``init_schema`` 后遇到 "no such column: ext_id"。

    Args:
        root: 项目根目录。
        database: 相对根目录的数据库路径。

    Returns:
        sqlite3.Connection: 可直接使用的连接，调用方负责关闭。
    """
    path = Path(database)
    if not path.is_absolute():
        path = Path(root) / path
    conn = db.connect(str(path))
    db.init_schema(conn)
    return conn


def import_json_progress(conn, json_path: Path) -> dict[str, int]:
    """把旧 ``progress.json`` 的全部记录导入数据库。

    只导入「已完成」这一个事实，课程名与节标题用占位值（``课程 <id>`` / ``节 <id>``）
    填充；后续真实扫描同一门课时会按 ext_id 命中同一行，把标题更新成页面上看到
    的真实值。这样迁移本身不依赖网络，也不会卡在「没有课程名」上。

    Args:
        conn: 已建表的数据库连接。
        json_path: 旧进度文件路径。

    Returns:
        dict[str, int]: 统计，含 courses / sections / skipped 三个计数；
        文件不存在或解析失败时各项均为 0，且 ``ok`` 为 False。
    """
    empty = {"courses": 0, "sections": 0, "skipped": 0, "ok": False}
    if not json_path.exists():
        return empty
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return empty
    if not isinstance(data, dict):
        return empty

    stats = {**empty, "ok": True}
    for course_ext, entry in data.items():
        course_ext = str(course_ext).strip()
        if not course_ext or not isinstance(entry, dict):
            stats["skipped"] += 1
            continue
        course_id = db.upsert_course(conn, f"课程 {course_ext}", ext_id=course_ext)
        stats["courses"] += 1
        for section_ext in entry.get("done") or []:
            section_ext = str(section_ext).strip()
            if not section_ext:
                stats["skipped"] += 1
                continue
            chapter_id = db.upsert_chapter(
                conn, course_id, f"节 {section_ext}", ext_id=section_ext
            )
            db.finish_chapter(conn, chapter_id)
            stats["sections"] += 1
    return stats


def ensure_migrated(conn, json_path: Path) -> dict[str, int]:
    """确保旧进度文件已导入数据库，导入后把源文件改名以标记完成。

    改名而非删除：迁移是一次性不可逆操作，保留 ``progress.json.imported`` 让用户
    在出问题时还能手工核对或回滚。

    Args:
        conn: 已建表的数据库连接。
        json_path: 旧进度文件路径。

    Returns:
        dict[str, int]: 实际导入的统计；无需迁移时各项为 0。
    """
    if not json_path.exists():
        return {"courses": 0, "sections": 0, "skipped": 0, "ok": False}
    stats = import_json_progress(conn, json_path)
    if not stats["ok"]:
        # 解析失败时保留原文件不动，等用户修好或人工核对后再导入
        return stats
    target = json_path.parent / (json_path.name + ".imported")
    try:
        json_path.replace(target)
    except OSError:
        # 改名失败（如文件被占用）不算致命：数据已进库，下次启动会再导入一遍，
        # 因为 upsert 与 finish_chapter 都是幂等的。
        pass
    return stats


def resolve_course_id(conn, course_ext_id: str | int) -> int | None:
    """把学习通 courseid 换成数据库课程主键。

    Args:
        conn: 数据库连接。
        course_ext_id: 学习通 courseid。

    Returns:
        int | None: 对应的课程 id；库里没有这门课时返回 None。
    """
    key = str(course_ext_id).strip()
    if not key:
        return None
    row = conn.execute("SELECT id FROM courses WHERE ext_id = ?", (key,)).fetchone()
    return int(row["id"]) if row else None


def record_course(
    conn,
    course_ext_id: str | int,
    *,
    name: str = "",
    url: str = "",
    seen_at: str | None = None,
) -> int | None:
    """登记一门课程，供 GUI 的课程列表显示真实名称。

    迁移阶段只能拿到课程 id，名字是占位符；扫描到课程列表后调用本函数把真实名字
    补上。名字为空时保留原值，不会把已有的真实名字冲掉。

    Args:
        conn: 数据库连接。
        course_ext_id: 学习通 courseid。
        name: 课程显示名。
        url: 课程链接。
        seen_at: 「最近一次在课程列表里见到它」的时间；为空表示不改写原值。

    Returns:
        int | None: 数据库课程 id；courseid 为空时返回 None。
    """
    key = str(course_ext_id).strip()
    if not key:
        return None
    return db.upsert_course(conn, name, url=url, ext_id=key, seen_at=seen_at)


def sync_course_list(conn, courses: list[dict[str, Any]]) -> int:
    """把一次扫描到的课程清单整体写入进度库。

    选课屏扫全之后调用：扫到的全部登记（哪怕还没同步章节），没扫到的视为已退课。
    主界面据此只展示「最近一次扫描见过、且已有章节」的课程，不会积累一堆再也
    打不开的旧课。

    Args:
        conn: 数据库连接。
        courses: ``scanner.scan_courses`` 的返回值。

    Returns:
        int: 实际登记的课程数。
    """
    return db.mark_courses_seen(conn, list(courses or []))


def record_section_done(
    conn,
    course_ext_id: str | int,
    section_ext_id: str | int,
    *,
    course_name: str = "",
    title: str = "",
    total_tasks: int = 0,
) -> bool:
    """把一节标记为已完成（幂等）。

    判据是「这一节的整份作业已提交成功」——与命令行脚本原来的语义保持一致，因此
    迁移前后「已做」的集合不会变。重复调用不会产生重复行，也不会把已完成改回未完成。

    Args:
        conn: 数据库连接。
        course_ext_id: 学习通 courseid。
        section_ext_id: 学习通节 id。
        course_name: 课程名；为空时沿用库里已有名字，新建则用占位名。
        title: 节标题；为空时沿用库里已有标题。
        total_tasks: 本节任务点总数，仅在新建时写入。

    Returns:
        bool: True 表示本次是新标记，False 表示此前已完成（无变化）。
    """
    course_key = str(course_ext_id).strip()
    section_key = str(section_ext_id).strip()
    if not course_key or not section_key:
        return False

    existing_course = resolve_course_id(conn, course_key)
    if existing_course is None:
        course_id = db.upsert_course(conn, course_name or f"课程 {course_key}", ext_id=course_key)
    else:
        course_id = existing_course
        if course_name:
            db.upsert_course(conn, course_name, ext_id=course_key)

    row = conn.execute(
        "SELECT id, status FROM chapters WHERE course_id = ? AND ext_id = ?",
        (course_id, section_key),
    ).fetchone()
    already = bool(row) and row["status"] == STATUS_DONE
    # 新建时标题必须有值（NOT NULL）；已存在时只在拿到真实标题才更新，避免用占位名
    # 把迁移后补上的真实标题又盖回去。
    chapter_id = db.upsert_chapter(
        conn,
        course_id,
        title if row else (title or f"节 {section_key}"),
        ext_id=section_key,
        total_tasks=total_tasks,
    )
    db.finish_chapter(conn, chapter_id, total_tasks=total_tasks or None)
    return not already


def load_done_sections(conn, course_ext_id: str | int) -> set[str]:
    """读取某门课已完成节的 id 集合。

    返回 ``set[str]`` 而非行对象，是为了直接替换命令行脚本原来的 JSON 版本，让
    ``--loop`` 的跳过判定一行都不用改。

    Args:
        conn: 数据库连接。
        course_ext_id: 学习通 courseid。

    Returns:
        set[str]: 已完成节的学习通 id 字符串集合；课程不存在时为空集合。
    """
    course_id = resolve_course_id(conn, course_ext_id)
    if course_id is None:
        return set()
    rows = conn.execute(
        "SELECT ext_id FROM chapters WHERE course_id = ? AND status = ? AND ext_id IS NOT NULL",
        (course_id, STATUS_DONE),
    ).fetchall()
    return {str(r["ext_id"]) for r in rows}


def is_section_done(conn, course_ext_id: str | int, section_ext_id: str | int) -> bool:
    """判断单节是否已完成。

    Args:
        conn: 数据库连接。
        course_ext_id: 学习通 courseid。
        section_ext_id: 学习通节 id。

    Returns:
        bool: 已完成返回 True。
    """
    return str(section_ext_id).strip() in load_done_sections(conn, course_ext_id)


def sync_sections(
    conn, course_ext_id: str | int, sections: list[dict[str, Any]]
) -> dict[str, int]:
    """把一次章节树扫描的结果登记进库，只补标题与结构，不改完成状态。

    扫描章节树是「看到」而不是「做完」，因此这里绝不写 status / finished_at。作用
    是让 GUI 能显示完整的节列表与真实标题——否则迁移来的记录只有「节 <id>」这种
    占位名，界面上完全看不出是哪一节。

    Args:
        conn: 数据库连接。
        course_ext_id: 学习通 courseid。
        sections: ``scanner.scan_chapters`` 的返回值（内部只取有 chapter_id 的项）。

    Returns:
        dict[str, int]: 新增 / 更新 / 跳过 三个计数。
    """
    stats = {"added": 0, "updated": 0, "skipped": 0}
    key = str(course_ext_id).strip()
    if not key:
        return stats
    course_id = resolve_course_id(conn, key)
    if course_id is None:
        course_id = db.upsert_course(conn, f"课程 {key}", ext_id=key)

    for item in sections or []:
        section_ext = str(item.get("chapter_id") or "").strip()
        if not section_ext:
            stats["skipped"] += 1
            continue
        title = str(item.get("title") or "").strip()
        existed = conn.execute(
            "SELECT id FROM chapters WHERE course_id = ? AND ext_id = ?", (course_id, section_ext)
        ).fetchone()
        db.upsert_chapter(conn, course_id, title or f"节 {section_ext}", ext_id=section_ext)
        stats["updated" if existed else "added"] += 1
    return stats


def course_tree(conn, course_ext_id: str | int) -> list[dict[str, Any]]:
    """取出一门课的全部节及其状态，供 GUI 章节树渲染。

    只返回节级记录（数据库里 chapters 表本身就只存节），按插入顺序排列，与学习通
    目录顺序一致。

    Args:
        conn: 数据库连接。
        course_ext_id: 学习通 courseid。

    Returns:
        list[dict[str, Any]]: 每项含 ext_id / title / status / total_tasks /
        done_tasks；课程不存在时为空列表。
    """
    course_id = resolve_course_id(conn, course_ext_id)
    if course_id is None:
        return []
    rows = conn.execute(
        "SELECT id, ext_id, title, status, total_tasks, done_tasks, finished_at"
        " FROM chapters WHERE course_id = ? ORDER BY id",
        (course_id,),
    ).fetchall()
    return [
        {
            # db_id 是 scheduler.run_chapter() 需要的数据库主键；ext_id 是学习通节 id，
            # 两者都留着，避免上层反复按 ext_id 反查。
            "db_id": int(r["id"]),
            "ext_id": r["ext_id"],
            "title": r["title"],
            "status": r["status"],
            "total_tasks": int(r["total_tasks"] or 0),
            "done_tasks": int(r["done_tasks"] or 0),
            "finished_at": r["finished_at"],
        }
        for r in rows
    ]


def all_courses(conn, only_synced: bool = True) -> list[dict[str, Any]]:
    """列出库里所有课程及其章节，供 GUI 直接渲染章节树。

    返回结构对齐 ``ui.main_window.load_chapters(courses)`` 的入参：每门课含 name 与
    chapters，章节里的 id 是数据库主键（调度器用），同时保留 ext_id 便于回写学习通。

    只返回「最近一次扫描见过」的课程：选课屏每次全量扫描都会刷新这个标记，退课
    的课程因此不再出现在树里，但它已有的章节与完成进度仍留在库中，重新选上就能
    继续用。

    Args:
        conn: 数据库连接。
        only_synced: 是否只返回已有章节的课程。默认 True——选课屏扫描时会登记全部
            课程，但没同步章节的课在左侧树里只是一行空节点，没有可执行内容；这些
            课程在选课屏上仍会以「未同步」显示（那条路径取的是页面扫描结果）。

    Returns:
        list[dict[str, Any]]: 课程列表，按创建顺序排列。
    """
    sql = "SELECT id, name, ext_id FROM courses WHERE last_seen_at IS NOT NULL"
    if only_synced:
        sql += " AND EXISTS (SELECT 1 FROM chapters ch WHERE ch.course_id = courses.id)"
    sql += " ORDER BY id"
    rows = conn.execute(sql).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        sections = conn.execute(
            "SELECT id, ext_id, title, status, total_tasks, done_tasks"
            " FROM chapters WHERE course_id = ? ORDER BY id",
            (int(r["id"]),),
        ).fetchall()
        result.append(
            {
                "db_id": int(r["id"]),
                "ext_id": r["ext_id"],
                "name": r["name"],
                "chapters": [
                    {
                        "id": int(s["id"]),
                        "ext_id": s["ext_id"],
                        "title": s["title"],
                        "status": s["status"],
                        "total_tasks": int(s["total_tasks"] or 0),
                        "done_tasks": int(s["done_tasks"] or 0),
                    }
                    for s in sections
                ],
            }
        )
    return result


def summary(conn, course_ext_id: str | int) -> dict[str, int]:
    """统计一门课的节完成情况，用于 GUI 顶部的进度概览。

    Args:
        conn: 数据库连接。
        course_ext_id: 学习通 courseid。

    Returns:
        dict[str, int]: done / total 两个计数；课程不存在时均为 0。
    """
    tree = course_tree(conn, course_ext_id)
    return {
        "done": sum(1 for s in tree if s["status"] == STATUS_DONE),
        "total": len(tree),
    }
