"""执行器启动失败时的资源回收。

真机事故：点「开始」后日志只有一行
``Playwright Sync API inside the asyncio loop``，真正的错误是「课程不在当前账号
列表里」。原因是 ``start()`` 已经起了 Playwright，进入课程失败后没关，同一线程
第二次启动就被这个 loop 判定拦下，把真因盖掉了。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]

import playwright.sync_api as pw_api  # noqa: E402
import section_runner  # noqa: E402


def _instance() -> section_runner.SectionRunner:
    """绕过 __init__ 造一个只够 start() 用的实例（不读配置、不连库）。"""
    inst = section_runner.SectionRunner.__new__(section_runner.SectionRunner)
    inst.course_ext_id = 100000001
    inst.headless = True
    inst._log_sink = None
    inst.stop_event = None
    inst._pw = None
    inst.browser = None
    inst.context = None
    inst.page = None
    inst.course = {}
    inst.holder = None
    return inst


class _FakePage:
    def goto(self, *args, **kwargs):
        pass

    def wait_for_timeout(self, ms):
        pass


class _FakeContext:
    def new_page(self):
        return _FakePage()

    def close(self):
        pass


class _FakeBrowser:
    def new_context(self, **kwargs):
        return _FakeContext()

    def close(self):
        pass


class _FakePW:
    def __init__(self, closed: dict):
        self._closed = closed
        self.chromium = self

    def launch(self, **kwargs):
        return _FakeBrowser()

    def start(self):
        """``sync_playwright()` 返回的是上下文管理器，``start()`` 才给出本体。"""
        return self

    def stop(self):
        self._closed["pw"] += 1


def test_start_releases_playwright_when_course_missing(monkeypatch):
    """进入课程失败时，已经启动的 Playwright 必须被关掉。"""
    closed = {"pw": 0}
    monkeypatch.setattr(pw_api, "sync_playwright", lambda: _FakePW(closed))
    monkeypatch.setattr(section_runner.cli, "inspect_state", lambda: {"exists": True, "hit": ["_uid"], "age_sec": 0})
    monkeypatch.setattr(section_runner.cli, "log", lambda *a, **k: None)
    monkeypatch.setattr(section_runner.cli, "wait_login", lambda page, stop_event=None: True)
    monkeypatch.setattr(section_runner.cli, "save_state", lambda ctx: True)

    def boom(page, course_id):
        raise RuntimeError("课程列表里找不到该课程")

    monkeypatch.setattr(section_runner.cli, "open_target_course", boom)

    inst = _instance()
    with pytest.raises(RuntimeError, match="找不到该课程"):
        inst.start()

    assert closed["pw"] == 1
    assert inst._pw is None
    assert inst.browser is None
    assert inst.context is None
