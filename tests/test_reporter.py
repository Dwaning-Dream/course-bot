"""待确认报告生成测试。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import reporter  # noqa: E402

ROWS = [
    {
        "course_name": "计算机网络",
        "chapter_title": "第 3 章",
        "question": "端到端可靠传输是哪一层？",
        "search_answer": "传输层",
        "llm_answer": "网络层",
        "llm_model_used": "qwen4-max",
        "llm_fallback_count": 0,
        "reason": "conflict",
    },
    {
        "course_name": "计算机网络",
        "chapter_title": "第 3 章",
        "question": "CSMA/CD 原理",
        "search_answer": None,
        "llm_answer": "先听后发",
        "llm_model_used": "kimi-k3.1-pro",
        "llm_fallback_count": 3,
        "reason": "single_failed",
    },
]


def test_generate_markdown(tmp_path):
    path = reporter.generate(ROWS, str(tmp_path / "report.md"))
    text = Path(path).read_text(encoding="utf-8")
    assert "共 2 题需人工确认" in text
    assert "端到端可靠传输是哪一层？" in text
    assert "跳过原因：冲突" in text
    assert "跳过原因：单路失败" in text
    assert "降级 3 次" in text


def test_export_csv(tmp_path):
    path = reporter.export_csv(ROWS, str(tmp_path / "report.csv"))
    raw = Path(path).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    assert "序号,课程,章节,题目" in text
    assert "单路失败" in text
