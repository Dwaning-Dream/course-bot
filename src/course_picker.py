"""选课屏的纯逻辑：把页面扫到的课程与进度库里的记录合并成表格行。

单独成模块是为了能在不启动浏览器、不构造 Qt 控件的前提下测试——课程名缺失、
库里没记录、节数与完成数怎么拼，这些都只该在字符串层面被决定，和界面无关。
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

# 与 progress.STATUS_DONE 取值一致；这里写字面量是为了让本模块零依赖，
# 免得纯函数因为 import 链把 sqlite 也拖进来
DONE_STATUS = "done"

# 库里还没有章节记录时的占位文案。不用「0/0 节」，那会被误读成「这门课没有节」
NO_OUTLINE_TEXT = "未同步"


def merge_courses(
    courses: Iterable[dict[str, Any]],
    lib_courses: Iterable[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """把扫描结果与进度库里的课程合并成一行一课的表格数据。

    扫描结果决定「有哪些课」（页面上真实存在的），进度库只补「已经记了多少节、
    完成了几节」。反过来做会漏掉页面上新开的课——库里没有就永远不显示。

    Args:
        courses: ``scanner.scan_courses`` 的返回值，每项含 course_id/name/url。
        lib_courses: ``progress.all_courses`` 的返回值，每项含 ext_id/chapters。

    Returns:
        list[dict[str, Any]]: 每项含 course_id / name / url / total / done。
        课程名为空时用 ``课程 <id>`` 占位，不整行丢弃——丢一行等于让用户没法选它。
    """
    lib: dict[str, dict[str, Any]] = {}
    for item in lib_courses:
        ext = str(item.get("ext_id") or "").strip()
        if ext:
            lib[ext] = item

    rows: list[dict[str, Any]] = []
    for course in courses:
        ext = str(course.get("course_id") or "").strip()
        chapters = lib.get(ext, {}).get("chapters") or []
        name = str(course.get("name") or "").strip()
        rows.append(
            {
                "course_id": course.get("course_id"),
                "name": name or f"课程 {ext or '?'}",
                "url": str(course.get("url") or ""),
                "total": len(chapters),
                "done": sum(1 for s in chapters if s.get("status") == DONE_STATUS),
            }
        )
    return rows


def filter_rows(rows: Iterable[dict[str, Any]], keyword: str = "") -> list[dict[str, Any]]:
    """按关键词过滤课程行；空关键词返回全部。

    除课程名外还接受课程 id 精确匹配：用户从别处看到一串 id 想直接定位时，按名字
    搜是搜不到的。

    Args:
        rows: ``merge_courses`` 的输出。
        keyword: 搜索词，忽略大小写与首尾空白。

    Returns:
        list[dict[str, Any]]: 命中的行，保持原有顺序。
    """
    items = list(rows)
    kw = (keyword or "").strip().lower()
    if not kw:
        return items
    return [
        r
        for r in items
        if kw in str(r.get("name") or "").lower() or kw == str(r.get("course_id") or "")
    ]


def progress_text(row: dict[str, Any]) -> str:
    """把一行的节数/完成数拼成表格里显示的文案。

    Args:
        row: ``merge_courses`` 输出的一行。

    Returns:
        str: 有记录时为 ``已完成/总数 节``，没有章节记录时为「未同步」。
    """
    total = int(row.get("total") or 0)
    if total <= 0:
        return NO_OUTLINE_TEXT
    return f"{int(row.get('done') or 0)}/{total} 节"


def find_row(rows: Iterable[dict[str, Any]], course_id: Any) -> Optional[dict[str, Any]]:
    """按课程 id 找行，供界面恢复上次选中的课程。

    Args:
        rows: 课程行列表。
        course_id: 学习通课程 id，允许是字符串或整数。

    Returns:
        Optional[dict[str, Any]]: 命中的行；找不到时返回 None。
    """
    key = str(course_id or "").strip()
    if not key:
        return None
    for row in rows:
        if str(row.get("course_id") or "") == key:
            return row
    return None
