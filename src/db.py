"""SQLite 数据访问封装。

所有表结构集中在 SCHEMA 常量里，用 ``CREATE TABLE IF NOT EXISTS`` 保证重复初始化
幂等。上层只通过本模块的函数读写数据库，不直接拼 SQL，便于后续换存储时集中改动。

幂等设计是断点续跑的基础：课程/章节/任务都按业务键去重（同名视为同一条），
所以重复扫描同一门课不会产生重复任务，已完成的记录也不会被重置。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from models import ChapterStatus, Task, TaskStatus, TaskType

SCHEMA = """
CREATE TABLE IF NOT EXISTS courses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    url TEXT,
    ext_id TEXT,
    last_seen_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chapters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    ext_id TEXT,
    total_tasks INTEGER DEFAULT 0,
    done_tasks INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending',
    finished_at TEXT,
    FOREIGN KEY (course_id) REFERENCES courses(id)
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chapter_id INTEGER NOT NULL,
    type TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    order_index INTEGER DEFAULT 0,
    FOREIGN KEY (chapter_id) REFERENCES chapters(id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_chapter_status ON tasks(chapter_id, status);
CREATE TABLE IF NOT EXISTS answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    question TEXT NOT NULL,
    search_answer TEXT,
    llm_answer TEXT,
    llm_model_used TEXT,
    normalized_match INTEGER,
    chosen_answer TEXT,
    submitted INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);
CREATE TABLE IF NOT EXISTS pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    question TEXT NOT NULL,
    search_answer TEXT,
    llm_answer TEXT,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);
"""

# 老库是按「课程名 / 章节名」建立的，没有学习通的 ext_id 列。SQLite 的
# ALTER TABLE 不支持 ADD COLUMN IF NOT EXISTS，因此新增列靠 PRAGMA 探测后补，
# 索引必须在补列之后才能建（否则老库会因列不存在而报错）。
MIGRATIONS: list[tuple[str, str, str]] = [
    ("courses", "ext_id", "TEXT"),
    ("courses", "last_seen_at", "TEXT"),
    ("chapters", "ext_id", "TEXT"),
    ("chapters", "finished_at", "TEXT"),
]

INDEXES = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_courses_ext ON courses(ext_id) WHERE ext_id IS NOT NULL AND ext_id != '';
CREATE UNIQUE INDEX IF NOT EXISTS idx_chapters_course_ext
    ON chapters(course_id, ext_id) WHERE ext_id IS NOT NULL AND ext_id != '';
"""


def now() -> str:
    """返回当前本地时间，格式化为数据库统一的文本形式。

    统一用 ``YYYY-MM-DD HH:MM:SS`` 而不是时间戳，是为了让用户直接打开 db 文件
    也能读懂报告里的时间。

    Returns:
        str: 形如 ``2026-12-02 01:50:00`` 的时间字符串。
    """
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def connect(path: str = "data/progress.db") -> sqlite3.Connection:
    """打开（必要时创建）数据库连接，并统一连接行为。

    自动创建父目录，避免首次运行因 data/ 不存在而失败；打开外键约束，让删除
    课程时能级联暴露孤儿记录；行工厂设为 Row，使查询结果可按列名取值。

    Args:
        path: 数据库文件路径，默认项目内 data/progress.db。

    Returns:
        sqlite3.Connection: 已配置好的连接，调用方负责关闭。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """读取一张表已有的列名，用于判断是否需要补列。

    Args:
        conn: 数据库连接。
        table: 表名（内部常量，不接受外部输入）。

    Returns:
        set[str]: 已存在的列名集合；表不存在时为空集合。
    """
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r["name"]) for r in rows}


def init_schema(conn: sqlite3.Connection) -> None:
    """建表建索引，并把老库缺的列补齐。

    两步都要做且顺序不能反：``CREATE TABLE IF NOT EXISTS`` 对已存在的表是空操作，
    所以老库不会自动获得新列；而唯一索引依赖 ext_id 列，必须等补列完成后才能建。
    整个过程幂等，可以每次启动都跑。

    Args:
        conn: 数据库连接。

    Returns:
        None
    """
    conn.executescript(SCHEMA)
    for table, column, decl in MIGRATIONS:
        if column not in _table_columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            # 老库升级：课程没有「最近一次扫描见过」的时间，用 updated_at 兜底。
            # 只在新补这一列时跑一次——每次启动都跑的话，被扫描判定为已退课的
            # 课程（last_seen_at 被置 NULL）会在重启后被 updated_at 复活。
            if (table, column) == ("courses", "last_seen_at"):
                conn.execute("UPDATE courses SET last_seen_at = updated_at")
    conn.executescript(INDEXES)
    conn.commit()


def upsert_course(
    conn: sqlite3.Connection,
    name: str,
    url: str = "",
    ext_id: str | int | None = None,
    *,
    seen_at: str | None = None,
    commit: bool = True,
) -> int:
    """按学习通课程 id 写入或更新课程，返回课程主键 id。

    优先用 ext_id 作为业务键：学习通课程 URL 带动态参数、课程名也可能被老师改动，
    只有 courseid 稳定。按名称兜底时**只认还没有 ext_id 的老记录**——否则「两门
    同名但 courseid 不同」的课（不同学期 / 不同班级）会被合并成一条，全量登记时
    表现为「扫到 44 门、库里只有 43 门」。

    ``last_seen_at`` 记录「最近一次在课程列表里见到它」的时间：选课屏每次全量扫描
    会用一个批次时间统一写入，没出现在本次列表里的课程则由
    ``mark_courses_seen`` 置空，主界面据此不再展示已退课的课程。

    Args:
        conn: 数据库连接。
        name: 课程名称；已存在时会被新名字覆盖，保持与页面一致。
        url: 课程链接，更新时会覆盖旧值。
        ext_id: 学习通 courseid；为空表示不参与身份判定。
        seen_at: 本次「见到」的时间；为空时更新不改写原值，新建则取当前时间。
        commit: 是否立即提交。批量登记时传 False，由调用方统一提交/回滚。

    Returns:
        int: 已存在课程的 id 或新插入记录的 id。
    """
    key = "" if ext_id is None else str(ext_id).strip()
    row = None
    if key:
        row = conn.execute("SELECT id FROM courses WHERE ext_id = ?", (key,)).fetchone()
    if row is None:
        # 只认「还没有 ext_id」的同名记录：那是上个版本按名字建的行，需要认领并补
        # 上 ext_id。已有 ext_id 的同名记录属于另一门课，不能合并。
        row = conn.execute(
            "SELECT id FROM courses WHERE name = ? AND (ext_id IS NULL OR ext_id = '')",
            (name,),
        ).fetchone()
    if row:
        conn.execute(
            "UPDATE courses SET name = COALESCE(NULLIF(?, ''), name), url = ?,"
            " ext_id = COALESCE(NULLIF(?, ''), ext_id),"
            " last_seen_at = COALESCE(?, last_seen_at), updated_at = ? WHERE id = ?",
            (name, url, key, seen_at, now(), row["id"]),
        )
        if commit:
            conn.commit()
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO courses (name, url, ext_id, last_seen_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (name, url, key or None, seen_at or now(), now()),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid)


def mark_courses_seen(
    conn: sqlite3.Connection, courses: list[dict[str, object]]
) -> int:
    """用一次扫描结果整体刷新课程清单：扫到的登记，没扫到的置为「已退课」。

    做法是先把所有课程的 ``last_seen_at`` 清空，再逐条写回本批次时间。相比逐个
    「按 id 删除」，这样不会误删还有章节记录的课程——章节与已完成进度都保留着，
    用户重新选上这门课时历史进度仍然在。

    整个刷新在一个事务里完成：中途任何一条写失败就整体回滚。否则「已清空、只写
    了一半」会让主界面的课程树凭空少掉几门，而这种状态没有任何提示。

    **空列表直接返回、不做清空**：扫到 0 门课几乎必然是页面没加载出来或登录态
    失效，而不是用户真把课退光了。把「扫描异常」当成「全部退课」，代价是整个课程
    树变空，比保留几门旧课严重得多。

    Args:
        conn: 数据库连接。
        courses: ``scanner.scan_courses`` 的返回值，每项需含 course_id 与 name。

    Returns:
        int: 实际登记（新建或刷新）的课程数；列表为空时返回 0 且不改动任何记录。
    """
    if not courses:
        return 0
    stamp = now()
    written = 0
    try:
        conn.execute("UPDATE courses SET last_seen_at = NULL")
        for course in courses:
            ext = str(course.get("course_id") or "").strip()
            if not ext:
                continue
            upsert_course(
                conn,
                str(course.get("name") or ""),
                url=str(course.get("url") or ""),
                ext_id=ext,
                seen_at=stamp,
                commit=False,
            )
            written += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return written


def upsert_chapter(
    conn: sqlite3.Connection,
    course_id: int,
    title: str,
    ext_id: str | int | None = None,
    total_tasks: int = 0,
) -> int:
    """按「课程 + 学习通节 id」写入或复用章节，返回章节主键 id。

    用 ext_id 而不是标题作业务键，是因为同一门课里存在多个同名节（实测多个
    「讨论答疑」节的标题完全相同），按标题去重会把它们错误合并成一条，导致进度
    统计少算。没有 ext_id 时才退回按标题匹配。

    Args:
        conn: 数据库连接。
        course_id: 所属课程 id。
        title: 章节标题；已存在时更新为新标题。
        ext_id: 学习通节 id；为空则按标题匹配。
        total_tasks: 本节任务点总数，仅在新建时写入。

    Returns:
        int: 已存在章节的 id 或新插入记录的 id。
    """
    key = "" if ext_id is None else str(ext_id).strip()
    row = None
    if key:
        row = conn.execute(
            "SELECT id FROM chapters WHERE course_id = ? AND ext_id = ?", (course_id, key)
        ).fetchone()
        if row is None:
            # 只认领「还没有 ext_id」的同名行（老库留下的），绝不按标题去抢一条已经
            # 有 ext_id 的记录——同一门课存在多个同名节（如多个「讨论答疑」），
            # 按标题抢会把两个节合并成一条，导致总节数少算。
            row = conn.execute(
                "SELECT id FROM chapters WHERE course_id = ? AND title = ?"
                " AND (ext_id IS NULL OR ext_id = '')",
                (course_id, title),
            ).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM chapters WHERE course_id = ? AND title = ?", (course_id, title)
        ).fetchone()
    if row:
        conn.execute(
            "UPDATE chapters SET title = COALESCE(NULLIF(?, ''), title),"
            " ext_id = COALESCE(NULLIF(?, ''), ext_id) WHERE id = ?",
            (title, key, row["id"]),
        )
        conn.commit()
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO chapters (course_id, title, ext_id, total_tasks) VALUES (?, ?, ?, ?)",
        (course_id, title, key or None, total_tasks),
    )
    conn.commit()
    return int(cur.lastrowid)


def upsert_task(
    conn: sqlite3.Connection,
    chapter_id: int,
    type_: TaskType,
    title: str,
    order_index: int = 0,
) -> int:
    """按「章节 + 任务标题」写入或复用任务，返回任务主键 id。

    复用已有记录而非覆盖，是为了保住原任务的状态：重新扫描章节时，已完成的任务
    不能被重置成 pending，否则会重复刷课。

    Args:
        conn: 数据库连接。
        chapter_id: 所属章节 id。
        type_: 任务类型（视频/文档/测验等）。
        title: 任务标题，同时作为章节内的业务键。
        order_index: 章节内的顺序号，用于按页面顺序执行。

    Returns:
        int: 已存在任务的 id 或新插入记录的 id。
    """
    row = conn.execute(
        "SELECT id FROM tasks WHERE chapter_id = ? AND title = ?", (chapter_id, title)
    ).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO tasks (chapter_id, type, title, status, order_index) VALUES (?, ?, ?, ?, ?)",
        (chapter_id, type_.value, title, TaskStatus.PENDING.value, order_index),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_pending_tasks(conn: sqlite3.Connection, chapter_id: int) -> list[Task]:
    """取出指定章节中所有待处理任务，按页面顺序排列。

    只取 pending 状态，因此「断点续跑」等价于「重新调用一次本函数」——已完成的
    任务自然不在结果里。

    Args:
        conn: 数据库连接。
        chapter_id: 章节 id。

    Returns:
        list[Task]: 按 order_index 升序的任务对象列表，可能为空。
    """
    rows = conn.execute(
        "SELECT * FROM tasks WHERE chapter_id = ? AND status = ? ORDER BY order_index",
        (chapter_id, TaskStatus.PENDING.value),
    ).fetchall()
    return [
        Task(
            id=int(r["id"]),
            chapter_id=int(r["chapter_id"]),
            type=TaskType(r["type"]),
            title=r["title"],
            status=TaskStatus(r["status"]),
            order_index=int(r["order_index"]),
        )
        for r in rows
    ]


def update_task_status(conn: sqlite3.Connection, task_id: int, status: TaskStatus) -> None:
    """更新任务状态，并同步累加所属章节的已完成计数。

    只在终态（DONE/SKIPPED）累加，避免任务被反复置为 RUNNING 时把进度条刷爆。

    Args:
        conn: 数据库连接。
        task_id: 任务 id。
        status: 目标状态。

    Returns:
        None
    """
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status.value, task_id))
    row = conn.execute("SELECT chapter_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row and status in (TaskStatus.DONE, TaskStatus.SKIPPED):
        conn.execute(
            "UPDATE chapters SET done_tasks = done_tasks + 1 WHERE id = ?", (row["chapter_id"],)
        )
    conn.commit()


def finish_chapter(
    conn: sqlite3.Connection,
    chapter_id: int,
    *,
    total_tasks: int | None = None,
    done_tasks: int | None = None,
) -> None:
    """把一节标记为已完成，并记录完成时间。

    「已完成」在业务上指这一节的作业整份提交成功，与任务点是否逐个做完无关（视频
    可能被跳过、文档可能只翻了一页）。因此 done_tasks 不在此时强行等于 total_tasks，
    否则进度条会显示「全部任务点已做」这种与事实不符的状态。

    Args:
        conn: 数据库连接。
        chapter_id: 章节主键。
        total_tasks: 任务点总数；为 None 时不改动原值。
        done_tasks: 已完成任务点数；为 None 时不改动原值。

    Returns:
        None
    """
    conn.execute(
        "UPDATE chapters SET status = ?, finished_at = ?,"
        " total_tasks = COALESCE(?, total_tasks),"
        " done_tasks = COALESCE(?, done_tasks) WHERE id = ?",
        (ChapterStatus.DONE.value, now(), total_tasks, done_tasks, chapter_id),
    )
    conn.commit()


def insert_answer(conn: sqlite3.Connection, record: dict[str, Any]) -> int:
    """写入一条作答记录（含两路答案与最终选择）。

    布尔值转成 0/1 存整型：SQLite 没有原生布尔类型，统一转换可避免驱动版本差异
    导致的取值类型不一致。

    Args:
        conn: 数据库连接。
        record: 至少含 task_id、question；可选 search_answer、llm_answer、
            llm_model_used、normalized_match、chosen_answer、submitted。

    Returns:
        int: 新记录的自增 id。
    """
    cur = conn.execute(
        """INSERT INTO answers
           (task_id, question, search_answer, llm_answer, llm_model_used,
            normalized_match, chosen_answer, submitted, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            record["task_id"],
            record["question"],
            record.get("search_answer"),
            record.get("llm_answer"),
            record.get("llm_model_used", ""),
            int(bool(record.get("normalized_match"))),
            record.get("chosen_answer"),
            int(bool(record.get("submitted", False))),
            now(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def insert_pending(conn: sqlite3.Connection, record: dict[str, Any]) -> int:
    """写入一条待定题目记录，供章节结束后统一报告。

    与 answers 分表存放，是为了让「需要人工回看」的题目可以直接整表导出，不必
    在已作答题里按原因过滤。

    Args:
        conn: 数据库连接。
        record: 含 task_id、question、reason；可选 search_answer、llm_answer。

    Returns:
        int: 新记录的自增 id。
    """
    cur = conn.execute(
        """INSERT INTO pending
           (task_id, question, search_answer, llm_answer, reason, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            record["task_id"],
            record["question"],
            record.get("search_answer"),
            record.get("llm_answer"),
            str(record["reason"]),
            now(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_pending_all(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """取出全部待定题目，并连带课程名与章节名，用于生成报告。

    报告需要「哪门课、哪一章、第几题」这三层定位信息，若由上层逐条查库会产生
    N+1 查询，故在此一次性 LEFT JOIN 出来。

    Args:
        conn: 数据库连接。

    Returns:
        list[dict[str, Any]]: 每项含 pending 全字段及 chapter_title、course_name；
        join 不到时对应字段为 None。
    """
    rows = conn.execute(
        """SELECT p.*, c.title AS chapter_title, co.name AS course_name
           FROM pending p
           LEFT JOIN tasks t ON t.id = p.task_id
           LEFT JOIN chapters c ON c.id = t.chapter_id
           LEFT JOIN courses co ON co.id = c.course_id
           ORDER BY p.id"""
    ).fetchall()
    return [dict(r) for r in rows]


def clear_pending(conn: sqlite3.Connection) -> None:
    """清空待定题目表。

    报告导出后由用户手动触发，避免上次运行的遗留题目混进本次报告。

    Args:
        conn: 数据库连接。

    Returns:
        None
    """
    conn.execute("DELETE FROM pending")
    conn.commit()
