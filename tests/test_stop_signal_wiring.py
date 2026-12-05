"""停止信号必须一路传到「等登录」那一步。

``SectionRunner.start`` 里默认会等 300 秒扫码。GUI 的「停止」与关窗都只置一个
Event，如果这个 Event 没被传进 ``wait_login``，用户点完停止只能干等 5 分钟——
表现为「按钮点了没反应」，最后往往直接强关窗口，又撞上 QThread 未退出的问题。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]

import run_quiz_once as cli  # noqa: E402
import scanner  # noqa: E402
import section_runner  # noqa: E402
from exceptions import LoginExpiredError  # noqa: E402


class _Page:
    """最小页面替身：只提供 start() 会碰的两个方法。"""

    url = "https://mooc1-1.chaoxing.com/"

    def goto(self, url, **kwargs):
        pass

    def wait_for_timeout(self, ms):
        pass


class _Playwright:
    """最小 Playwright 替身：``chromium.launch`` 一路返回到 new_page。"""

    def __init__(self):
        self.chromium = SimpleNamespace(launch=self._launch)

    def _launch(self, **kwargs):
        return SimpleNamespace(
            new_context=lambda **k: SimpleNamespace(new_page=_Page)
        )


def _bare_runner(stop_event):
    """绕开 ``__init__`` 的真实依赖（Verifier / 同义词表），只保留 start 用到的字段。"""
    runner = object.__new__(section_runner.SectionRunner)
    runner.course_ext_id = 900001
    runner.headless = False
    runner.cfg = SimpleNamespace()
    runner._log_sink = None
    runner.stop_event = stop_event
    runner._pw = None
    runner.browser = None
    runner.context = None
    runner.page = None
    runner.holder = None
    runner.course = {}
    return runner


@pytest.fixture
def start_env(monkeypatch):
    """把 start() 的外部动作全部替换成假对象，只保留信号传递这条真实逻辑。"""
    seen: dict = {"login_ok": True}

    def fake_wait_login(page, timeout_sec=300, stop_event=None):
        seen["stop_event"] = stop_event
        return seen["login_ok"]

    monkeypatch.setattr(
        cli, "inspect_state", lambda: {"exists": False, "hit": [], "age_sec": -1}
    )
    monkeypatch.setattr(cli, "log", lambda *a, **k: None)
    monkeypatch.setattr(cli, "wait_login", fake_wait_login)
    monkeypatch.setattr(cli, "save_state", lambda ctx: None)
    monkeypatch.setattr(
        cli, "open_target_course", lambda page, cid: {"name": "课", "course_id": cid}
    )
    monkeypatch.setattr(cli, "remember_course", lambda course: None)
    monkeypatch.setattr(scanner, "open_course", lambda page, course: None)
    monkeypatch.setattr(scanner, "enter_study_page", lambda page: (object(), None))

    import playwright.sync_api as pw_api

    monkeypatch.setattr(
        pw_api, "sync_playwright", lambda: SimpleNamespace(start=lambda: _Playwright())
    )
    return seen


def test_start_passes_stop_event_into_login_wait(start_env):
    """执行链路必须把自己持有的那个 Event 传给 wait_login（同一个对象）。"""
    event = threading.Event()

    _bare_runner(event).start()

    assert start_env["stop_event"] is event


def test_start_without_stop_event_still_works(start_env):
    """命令行直接调用时没有停止信号，不能因此报错。"""
    _bare_runner(None).start()

    assert start_env["stop_event"] is None


def test_aborted_login_raises_login_expired(start_env):
    """被中断时要抛出可识别的错误，而不是继续去打开课程。"""
    start_env["login_ok"] = False

    with pytest.raises(LoginExpiredError):
        _bare_runner(threading.Event()).start()


def test_wait_login_returns_false_when_already_stopped():
    """语义兜底：stop_event 已置位时立即返回 False，不进入等待。"""
    event = threading.Event()
    event.set()

    class _PassportPage:
        url = "https://passport2.chaoxing.com/login"

        def wait_for_timeout(self, ms):
            pass

    assert cli.wait_login(_PassportPage(), stop_event=event) is False


class _CountingPage:
    """停在登录页、只统计轮询次数的假 Page。"""

    url = "https://passport2.chaoxing.com/login"

    def __init__(self) -> None:
        self.waits = 0

    def wait_for_timeout(self, ms) -> None:
        self.waits += 1


def test_wait_login_announces_immediately_when_grace_is_zero():
    """grace_sec=0：确定要扫码时不该再空等 20 秒「可能还在跳转」观察期。"""
    page = _CountingPage()

    assert cli.wait_login(page, timeout_sec=2, grace_sec=0) is False
    # 只有 while 里那一轮，没有任何静默观察
    assert page.waits == 1


def test_wait_login_keeps_grace_window_by_default():
    """默认观察期保留：带登录态进页面时先等它跳完，避免误报一次扫码。"""
    page = _CountingPage()

    assert cli.wait_login(page, timeout_sec=2) is False
    assert page.waits >= 10


def test_outline_worker_injects_its_stop_event(monkeypatch):
    """选课后的章节同步也要可停止：Event 必须在 start() 之前注入 runner。"""
    import worker

    captured: dict = {}

    class _FakeRunner:
        def __init__(self, *args, **kwargs):
            self.stop_event = None
            captured["runner"] = self

        def start(self):
            # 记录 start 那一刻看到的值：构造后再注入就来不及了
            captured["at_start"] = self.stop_event

        def sync_outline(self):
            return []

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr(section_runner, "SectionRunner", _FakeRunner)

    outline = worker.OutlineWorker("900001", SimpleNamespace())
    outline.stop()
    outline.run()

    assert captured["at_start"] is outline.stop_event
    assert captured["at_start"].is_set() is True
    assert captured["closed"] is True


def test_plan_failure_is_written_to_log(monkeypatch):
    """分拣失败必须落日志：否则日志里只剩后面那句误导性的 asyncio 报错。

    真机那次点「开始」，界面只看到 ``Playwright Sync API inside the asyncio loop``，
    真正原因（课程不在当前账号下）被这句吞掉了。
    """
    import worker

    class _Handler:
        def plan_sections(self, start):
            raise RuntimeError("课程列表里找不到该课程")

    class _Sched:
        section_handler = _Handler()

        def __init__(self):
            self.stop_event = threading.Event()

    lines: list[str] = []
    monkeypatch.setattr(
        worker.logger,
        "warning",
        lambda template, *args: lines.append(template % args if args else template),
    )

    job = worker.SectionWorker(_Sched(), [("100000001", "示例章节")])
    to_run, skipped = job._plan()

    # 失败不阻断执行：退回原列表
    assert to_run == [("100000001", "示例章节")]
    assert skipped == []
    assert lines and "课程列表里找不到该课程" in lines[0]
