"""待确认报告生成：Markdown 与 CSV 导出。

报告是「跳过题目」策略的兜底出口：两路答案冲突或单路失败时程序不猜答案，而是
把题目位置、两路原始答案、失败原因全部记下来，等用户人工复核。Markdown 适合
直接阅读，CSV 适合导进表格批量处理，两份内容等价。
"""
from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
from typing import Any

REASON_LABELS = {
    "conflict": "冲突",
    "single_failed": "单路失败",
    "both_failed": "双路均失败",
}

CSV_HEADER = [
    "序号", "课程", "章节", "题目", "搜题接口答案", "LLM答案",
    "使用模型", "降级次数", "跳过原因", "生成时间",
]


def _reason_label(value: Any) -> str:
    """把 PendingReason 枚举或其字符串值翻成中文说明。

    报告面向用户而非开发者，直接印 ``single_failed`` 不友好；同时兼容传入枚举
    对象和裸字符串两种情况，因为 pending 表读出来的是字符串，内存里传的是枚举。

    Args:
        value: PendingReason 枚举、字符串或空值。

    Returns:
        str: 中文原因标签；未收录的值原样返回，避免丢信息。
    """
    key = getattr(value, "value", str(value))
    return REASON_LABELS.get(str(key), str(key))


def _resolve(row: dict[str, Any], *names: str) -> str:
    """按候选键名依次取值，取不到时返回占位文本。

    同一个字段在不同来源里的键名不一致（如 chapter_title 与 chapter），这里用
    候选列表兼容，免得每个调用点都写一遍 ``row.get(a) or row.get(b)``。

    Args:
        row: 数据行字典。
        *names: 候选键名，按优先级从高到低排列。

    Returns:
        str: 第一个非空值转成的字符串；全部为空时返回 ``（无）``。
    """
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return str(value)
    return "（无）"


def generate(rows: list[dict[str, Any]], path: str = "data/pending_report.md") -> str:
    """生成 Markdown 格式的待确认题目报告。

    头部取第一行的课程名与章节名做概览：一次运行只处理一个章节，故首行即全章。

    Args:
        rows: 待确认题目列表，通常来自 ``db.get_pending_all``。
        path: 输出文件路径，父目录不存在会自动创建。

    Returns:
        str: 实际写入的文件路径。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    chapter = _resolve(rows[0], "chapter_title", "chapter") if rows else "（无）"
    course = _resolve(rows[0], "course_name", "course") if rows else "（无）"

    lines = [
        "# 待确认题目报告",
        f"生成时间：{timestamp}",
        f"章节：{course} / {chapter}",
        f"共 {len(rows)} 题需人工确认",
        "",
    ]
    for index, row in enumerate(rows, 1):
        lines.extend(
            [
                f"## {index}. {_resolve(row, 'question')}",
                f"- 搜题接口答案：{_resolve(row, 'search_answer')}",
                f"- LLM 答案：{_resolve(row, 'llm_answer')}",
                f"- 使用模型：{_resolve(row, 'llm_model_used')}（降级 "
                f"{row.get('llm_fallback_count', 0)} 次）",
                f"- 跳过原因：{_reason_label(row.get('reason', ''))}",
                "",
            ]
        )
    lines.append("> 以上题目已自动跳过，未提交答案。请人工核对后在学习通页面手动作答。")
    p.write_text("\n".join(lines), encoding="utf-8")
    return str(p)


def export_csv(rows: list[dict[str, Any]], path: str = "data/pending_report.csv") -> str:
    """导出 CSV 版报告，便于导入 Excel 批量核对。

    编码用 ``utf-8-sig``，否则 Excel 打开中文会乱码；``newline=""`` 是 csv 模块
    在 Windows 上避免多出空行的必要写法。

    Args:
        rows: 待确认题目列表。
        path: 输出 CSV 路径，父目录不存在会自动创建。

    Returns:
        str: 实际写入的文件路径。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with p.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADER)
        for index, row in enumerate(rows, 1):
            writer.writerow(
                [
                    index,
                    _resolve(row, "course_name", "course"),
                    _resolve(row, "chapter_title", "chapter"),
                    _resolve(row, "question"),
                    _resolve(row, "search_answer"),
                    _resolve(row, "llm_answer"),
                    _resolve(row, "llm_model_used"),
                    row.get("llm_fallback_count", 0),
                    _reason_label(row.get("reason", "")),
                    timestamp,
                ]
            )
    return str(p)
