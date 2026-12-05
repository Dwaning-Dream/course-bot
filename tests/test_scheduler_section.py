"""节级调度与装配测试。

`scheduler.run_section` 是 GUI 主流程的唯一执行入口，它必须做到三件事：
把节交给注入的处理器、把异常翻译成稳定的结果标记、在未装配时立刻报错。
这里用假处理器覆盖这些分支，不碰浏览器。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from exceptions import LoginExpiredError, QuotaExhaustedError  # noqa: E402
from scheduler import Scheduler  # noqa: E402


class FakeSignals:
    """记录调度器发出的信号，替代 Qt 对象。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, tuple]] = []

    def _record(self, name: str):
        def emit(*args) -> None:
            self.events.append((name, args))

        return emit

    def __getattr__(self, name: str):
        # 只对信号名返回可 emit 的对象；其他属性访问照常失败
        if name in {"task_started", "progress_changed", "error_raised", "chapter_finished"}:
            return type("Sig", (), {"emit": staticmethod(self._record(name))})()
        raise AttributeError(name)


def make_scheduler(handler) -> tuple[Scheduler, FakeSignals]:
    """构造一个只用于测分派的调度器。

    Args:
        handler: 节级处理函数，或 None 表示不注入。

    Returns:
        tuple[Scheduler, FakeSignals]: 调度器与信号收集器。
    """
    signals = FakeSignals()
    sched = Scheduler(
        cfg=object(), conn=None, verifier=None, signals=signals, section_handler=handler
    )
    return sched, signals


def test_run_section_passes_result_through():
    calls: list[tuple[str, str]] = []

    def handler(ext_id: str, title: str) -> str:
        calls.append((ext_id, title))
        return "submitted"

    sched, signals = make_scheduler(handler)
    result = sched.run_section("900101", "第 1 节")

    assert result == "submitted"
    assert calls == [("900101", "第 1 节")]
    assert ("task_started", ("第 1 节",)) in signals.events


def test_run_section_emits_title_fallback():
    """没有标题时用节 id 兜底，界面不该出现空白提示。"""
    sched, signals = make_scheduler(lambda e, t: "no_task")
    sched.run_section("900101", "")

    assert ("task_started", ("节 900101",)) in signals.events


def test_missing_handler_raises():
    sched, _ = make_scheduler(None)

    with pytest.raises(RuntimeError, match="section_handler"):
        sched.run_section("900101", "第 1 节")


def test_quota_error_maps_to_quota():
    def handler(ext_id: str, title: str) -> str:
        raise QuotaExhaustedError("全部模型耗尽", models=["m1"])

    sched, signals = make_scheduler(handler)
    result = sched.run_section("900101", "第 1 节")

    assert result == "quota"
    assert any(name == "error_raised" for name, _ in signals.events)


def test_app_error_maps_to_error():
    def handler(ext_id: str, title: str) -> str:
        raise LoginExpiredError("登录已失效")

    sched, signals = make_scheduler(handler)
    result = sched.run_section("900101", "第 1 节")

    assert result == "error"
    level_and_msg = [args for name, args in signals.events if name == "error_raised"]
    assert level_and_msg[0][0] == "login_expired"


def test_unexpected_error_maps_to_error():
    def handler(ext_id: str, title: str) -> str:
        raise ValueError("页面结构变了")

    sched, signals = make_scheduler(handler)
    assert sched.run_section("900101", "") == "error"
    assert [a for n, a in signals.events if n == "error_raised"][0][0] == "unknown"


def test_stopped_before_call():
    """停止信号已置位时不该再进页面，直接返回 stopped。"""
    called: list[str] = []

    def handler(ext_id: str, title: str) -> str:
        called.append(ext_id)
        return "submitted"

    sched, _ = make_scheduler(handler)
    sched.stop_event.set()

    assert sched.run_section("900101", "") == "stopped"
    assert called == []


def test_stop_results_set():
    """额度耗尽 / 出错 / 已提交过都必须中断连跑，不能继续下一节。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from worker import STOP_RESULTS

    assert {"quota", "error", "already", "stopped"} <= STOP_RESULTS
    assert "submitted" not in STOP_RESULTS
    assert "discuss" not in STOP_RESULTS


def test_build_options_covers_required_fields():
    """节执行器读取的字段必须都在最小选项集合里，否则运行时才 KeyError。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    from section_runner import build_options

    opts = build_options(900001, dry_run=True)

    for name in (
        "course",
        "no_collect",
        "collect_docs",
        "max_pages",
        "dry_run",
        "status",
        "trace_submit",
    ):
        assert hasattr(opts, name), name
    assert opts.course == 900001
    assert opts.dry_run is True
    assert opts.no_collect is False
