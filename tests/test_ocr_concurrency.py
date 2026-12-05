"""讲义逐页 OCR 并发的调度测试。

页与页之间没有依赖，串行识别是准备阶段的主要耗时（14 页约 50 秒）。并发后
必须保住三件事：**页序不乱**、**断点只推进到连续前缀**（否则会跳过中间失败
的页）、**额度耗尽能熔断**。

全部用例都用替身 OCR，不联网、不调用任何模型。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import course_docs as cd  # noqa: E402
from exceptions import QuotaExhaustedError  # noqa: E402


@pytest.fixture
def checkpoint_file(tmp_path, monkeypatch):
    """把采集断点隔离到临时目录。

    Args:
        tmp_path: pytest 临时目录。
        monkeypatch: pytest 补丁器。

    Returns:
        Path: 断点文件路径。
    """
    path = tmp_path / "checkpoint.json"
    monkeypatch.setenv("COLLECT_CHECKPOINT", str(path))
    return path


def _task(pages: int = 3) -> dict:
    """构造一个文档任务点。

    Args:
        pages: 声明页数。

    Returns:
        dict: 含 data JSON 的任务点字典。
    """
    return {
        "title": "讲义A",
        "data": {"objectid": "oid1", "pagenum": pages, "name": "讲义A"},
    }


def _urls(count: int) -> list[str]:
    """生成页面图直链列表。

    Args:
        count: 页数。

    Returns:
        list[str]: 形如 ``u1``、``u2`` 的地址。
    """
    return [f"u{i}" for i in range(1, count + 1)]


def test_pages_keep_order_when_finishing_out_of_order(
    checkpoint_file, monkeypatch
):
    """第 1 页最慢时，拼出的正文仍按页码顺序。"""
    monkeypatch.setattr(
        cd, "fetch_page_urls", lambda page, oid, timeout_ms=60000: _urls(4)
    )

    def slow_ocr(url, model="", **kwargs):
        """让第 1 页最后返回，其余按页号递增延迟。

        Args:
            url: 页面图直链。
            model: 模型名（未使用）。
            **kwargs: 其它参数（未使用）。

        Returns:
            str: 形如「第1页」的文本。
        """
        page = int(url[1:])
        time.sleep(0.02 * (5 - page))
        return f"第{page}页"

    monkeypatch.setattr(cd.ocr, "ocr_url", slow_ocr)
    doc = cd.read_document(None, _task(4))

    assert doc is not None
    assert doc.text == "第1页\n\n第2页\n\n第3页\n\n第4页"


def test_failed_page_still_advances_checkpoint(checkpoint_file, monkeypatch):
    """识别失败的页也要推进断点，否则续跑会卡在同一页无限重试。

    这是原串行实现的既定语义（「宁可留个缺页」），并发改造必须保持一致。
    """
    monkeypatch.setattr(
        cd, "fetch_page_urls", lambda page, oid, timeout_ms=60000: _urls(4)
    )

    def flaky_ocr(url, model="", **kwargs):
        """第 2 页返回空串（识别失败），其余正常。

        Args:
            url: 页面图直链。
            model: 模型名（未使用）。
            **kwargs: 其它参数（未使用）。

        Returns:
            str: 第 2 页为空串，其余为「第N页」。
        """
        if url == "u2":
            return ""
        return f"第{url[1:]}页"

    monkeypatch.setattr(cd.ocr, "ocr_url", flaky_ocr)
    doc = cd.read_document(None, _task(4))

    assert doc is not None
    assert doc.text == "第1页\n\n第3页\n\n第4页"
    checkpoint = cd.load_checkpoint()
    assert checkpoint["next_page"] == 5


def test_pages_never_started_do_not_advance_checkpoint(checkpoint_file, monkeypatch):
    """额度熔断后没开跑的页不能记成已完成，否则续跑会漏页。"""
    monkeypatch.setattr(
        cd, "fetch_page_urls", lambda page, oid, timeout_ms=60000: _urls(8)
    )

    def quota_on_second(url, model="", **kwargs):
        """第 2 页抛额度耗尽，其余页正常或被熔断跳过。

        Args:
            url: 页面图直链。
            model: 模型名（未使用）。
            **kwargs: 其它参数（未使用）。

        Returns:
            str: 「第N页」。

        Raises:
            QuotaExhaustedError: 命中第 2 页时抛出。
        """
        if url == "u2":
            raise QuotaExhaustedError("额度耗尽", models=["qwen-vl-ocr"])
        return f"第{url[1:]}页"

    monkeypatch.setattr(cd.ocr, "ocr_url", quota_on_second)
    with pytest.raises(QuotaExhaustedError):
        cd.read_document(None, _task(8))

    checkpoint = cd.load_checkpoint()
    # 第 1 页完成、第 2 页是缺口，因此续跑必须从第 2 页开始
    assert checkpoint["next_page"] == 2
    assert checkpoint["chunks"] == ["第1页"]


def test_quota_exhausted_sets_checkpoint_and_raises(checkpoint_file, monkeypatch):
    """某页额度耗尽时抛异常，断点记为连续前缀，后续页不再产生新文本。"""
    monkeypatch.setattr(
        cd, "fetch_page_urls", lambda page, oid, timeout_ms=60000: _urls(3)
    )

    def quota_ocr(url, model="", **kwargs):
        """第 3 页抛额度耗尽，其余正常。

        Args:
            url: 页面图直链。
            model: 模型名（未使用）。
            **kwargs: 其它参数（未使用）。

        Returns:
            str: 「第N页」。

        Raises:
            QuotaExhaustedError: 命中第 3 页时抛出。
        """
        if url == "u3":
            raise QuotaExhaustedError("额度耗尽", models=["qwen-vl-ocr"])
        return f"第{url[1:]}页"

    monkeypatch.setattr(cd.ocr, "ocr_url", quota_ocr)
    with pytest.raises(QuotaExhaustedError):
        cd.read_document(None, _task(3), chapter_id=7, course_id=8)

    checkpoint = cd.load_checkpoint()
    assert checkpoint["next_page"] == 3
    assert checkpoint["chunks"] == ["第1页", "第2页"]
    assert checkpoint["reason"] == "quota_exhausted"


def test_concurrent_is_faster_than_serial(checkpoint_file, monkeypatch):
    """同样的页数，4 路并发的总耗时应明显低于串行。"""
    monkeypatch.setattr(
        cd, "fetch_page_urls", lambda page, oid, timeout_ms=60000: _urls(8)
    )

    def sleepy_ocr(url, model="", **kwargs):
        """每页固定睡 0.1 秒，模拟一次视觉模型往返。

        Args:
            url: 页面图直链。
            model: 模型名（未使用）。
            **kwargs: 其它参数（未使用）。

        Returns:
            str: 「第N页」。
        """
        time.sleep(0.1)
        return f"第{url[1:]}页"

    monkeypatch.setattr(cd.ocr, "ocr_url", sleepy_ocr)

    monkeypatch.setattr(cd, "OCR_CONCURRENCY", 1)
    start = time.perf_counter()
    cd.read_document(None, _task(8))
    serial = time.perf_counter() - start

    cd.clear_checkpoint("oid1")
    monkeypatch.setattr(cd, "OCR_CONCURRENCY", 4)
    start = time.perf_counter()
    cd.read_document(None, _task(8))
    concurrent = time.perf_counter() - start

    assert concurrent < serial * 0.6, f"串行 {serial:.2f}s，并发 {concurrent:.2f}s"
