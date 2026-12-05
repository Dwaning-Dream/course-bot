"""扫码登录线程测试（不启动真实浏览器）。

登录是「未登录 → 不能选课」这条硬约束的唯一出口。它错一次的表现是「点了没反应」
或「扫完还是不能选课」，都很难从界面看出原因，所以把成功、超时、中断、落盘失败
以及登录态注入这五条路径全部钉住。
"""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import worker  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


class _FakePage:
    """只记录调用，不做任何网络动作。"""

    def __init__(self) -> None:
        self.url = ""
        self.waited = 0

    def goto(self, url, **_kwargs) -> None:
        self.url = url

    def wait_for_timeout(self, ms) -> None:
        self.waited = ms


class _FakeContext:
    def __init__(self, cookies: list | None = None) -> None:
        self.page = _FakePage()
        self.closed = False
        self.storage = "unset"
        self._cookies = cookies or []

    def new_page(self):
        return self.page

    def cookies(self):
        return list(self._cookies)

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[_FakeContext] = []
        self.closed = False
        # 下一次 new_context 返回什么 Cookie：用来模拟「扫完是另一个账号」
        self.next_cookies: list = []

    def new_context(self, **kwargs):
        ctx = _FakeContext(self.next_cookies)
        ctx.storage = kwargs.get("storage_state")
        self.contexts.append(ctx)
        return ctx

    def close(self) -> None:
        self.closed = True


class _FakeChromium:
    def __init__(self) -> None:
        self.browser = _FakeBrowser()

    def launch(self, **_kwargs):
        return self.browser


class _FakePlaywright:
    def __init__(self) -> None:
        self.chromium = _FakeChromium()
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


def _install_fake_playwright(monkeypatch) -> _FakePlaywright:
    """把 ``from playwright.sync_api import sync_playwright`` 换成假的。

    ``run`` 里是局部导入，因此改 ``sys.modules`` 就能拦住，不必改生产代码。
    """
    fake = _FakePlaywright()
    module = types.ModuleType("playwright.sync_api")
    module.sync_playwright = lambda: types.SimpleNamespace(start=lambda: fake)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    return fake


def _patch_cli(
    monkeypatch,
    *,
    wait_login,
    save_result: bool = True,
    state: dict | None = None,
) -> dict:
    """替掉登录线程依赖的四个外部动作，返回可断言的观测点。"""
    import run_quiz_once as cli

    seen: dict = {}
    monkeypatch.setattr(
        cli,
        "inspect_state",
        lambda: state or {"exists": False, "hit": [], "missing": ["_uid"]},
    )

    def fake_wait(page, timeout, stop_event=None, **kwargs):
        seen["timeout"] = timeout
        seen["stop_event"] = stop_event
        seen["grace_sec"] = kwargs.get("grace_sec", "unset")
        return wait_login(page, stop_event)

    def fake_save(context):
        seen["saved"] = context
        return save_result

    monkeypatch.setattr(cli, "wait_login", fake_wait)
    monkeypatch.setattr(cli, "save_state", fake_save)
    # 不把日志接到测试进程的全局 sink 上，避免污染其他用例
    monkeypatch.setattr(cli, "set_log_sink", lambda _sink: None)
    return seen


def _run(worker_obj):
    """直接调用 ``run`` 而不是 ``start``：信号同步发出，断言不需要等线程。"""
    got = {"ok": [], "err": [], "cancel": [], "switched": []}
    worker_obj.login_succeeded.connect(lambda name: got["ok"].append(name))
    worker_obj.error_raised.connect(lambda kind, text: got["err"].append((kind, text)))
    worker_obj.cancelled.connect(lambda: got["cancel"].append(1))
    worker_obj.account_switched.connect(
        lambda old, new: got["switched"].append((old, new))
    )
    worker_obj.run()
    return got


def test_login_success_saves_state_and_closes_browser(qapp, monkeypatch):
    """扫码成功要落盘并立刻关浏览器，否则会留一个空窗口让人以为还要操作。"""
    fake = _install_fake_playwright(monkeypatch)
    seen = _patch_cli(monkeypatch, wait_login=lambda page, stop: True)

    got = _run(worker.LoginWorker(login_timeout=120))

    assert got["ok"] == [""]
    assert got["err"] == []
    assert seen["saved"] is fake.chromium.browser.contexts[0]
    assert fake.chromium.browser.contexts[0].closed is True
    assert fake.chromium.browser.closed is True
    assert fake.stopped is True
    assert seen["timeout"] == 120


def test_login_timeout_reports_expired(qapp, monkeypatch):
    """停在登录页超时，要明确告诉用户「超时」而不是笼统失败。"""
    _install_fake_playwright(monkeypatch)
    _patch_cli(monkeypatch, wait_login=lambda page, stop: False)

    got = _run(worker.LoginWorker())

    assert got["ok"] == []
    assert got["cancel"] == []
    assert got["err"][0][0] == "login_expired"
    assert "超时" in got["err"][0][1]


def test_login_stop_reports_cancelled_not_error(qapp, monkeypatch):
    """用户点停止/关窗时是「取消」，不该报红字，也不该提示超时。"""
    _install_fake_playwright(monkeypatch)

    def stop_then_fail(page, stop):
        # 模拟用户在等待期间点了停止：wait_login 会在轮询边界看到事件并返回 False
        w = _CURRENT["worker"]
        w.stop()
        return False

    _CURRENT: dict = {}

    class _Tracking(worker.LoginWorker):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            _CURRENT["worker"] = self

    _patch_cli(monkeypatch, wait_login=stop_then_fail)
    got = _run(_Tracking())

    assert got["cancel"] == [1]
    assert got["err"] == []


def test_save_failure_is_reported_separately(qapp, monkeypatch):
    """扫成功了但没落盘，不能当成登录成功——下次启动还要再扫一次。"""
    _install_fake_playwright(monkeypatch)
    _patch_cli(monkeypatch, wait_login=lambda page, stop: True, save_result=False)

    got = _run(worker.LoginWorker())

    assert got["ok"] == []
    assert got["err"][0][0] == "state_save_failed"


def test_existing_state_is_not_injected_on_relogin(qapp, monkeypatch):
    """点「扫码登录」= 换账号，绝不能把旧 Cookie 带进去。

    带上旧 state 的后果是一开浏览器就是上一个账号的已登录首页，``wait_login``
    3 秒内判成功、浏览器随即关闭——用户既看不到二维码，也没能换掉账号，界面却
    显示「登录成功」。所以这里断言 storage_state 必须是 None。
    """
    _install_fake_playwright(monkeypatch)
    seen = _patch_cli(
        monkeypatch,
        wait_login=lambda page, stop: True,
        state={"exists": True, "hit": ["_uid", "JSESSIONID"], "missing": []},
    )

    fake = sys.modules["playwright.sync_api"].sync_playwright().start()
    _run(worker.LoginWorker())

    assert fake.chromium.browser.contexts[0].storage is None
    # 必然要扫码，不该再空等 20 秒观察期
    assert seen["grace_sec"] == 0


def test_incomplete_state_is_not_injected(qapp, monkeypatch):
    """只剩半个 Cookie 时宁可不注入：残缺状态会停在半登录页，比重新扫码更难查。"""
    _install_fake_playwright(monkeypatch)
    _patch_cli(
        monkeypatch,
        wait_login=lambda page, stop: True,
        state={"exists": True, "hit": ["_uid"], "missing": ["JSESSIONID"]},
    )

    fake = sys.modules["playwright.sync_api"].sync_playwright().start()
    _run(worker.LoginWorker())

    assert fake.chromium.browser.contexts[0].storage is None


def test_switching_account_logs_out_the_old_one(qapp, monkeypatch):
    """换了账号就必须注销旧会话：旧账号退出，新账号接管本地登录态。"""
    fake = _install_fake_playwright(monkeypatch)
    _patch_cli(monkeypatch, wait_login=lambda page, stop: True)
    fake.chromium.browser.next_cookies = [{"name": "_uid", "value": "222"}]

    logged_out: list = []
    monkeypatch.setattr(
        worker, "_cookies_from_state", lambda _p: [{"name": "_uid", "value": "111"}]
    )
    monkeypatch.setattr(
        worker,
        "_logout_old_account",
        lambda _pw, cookies: logged_out.append(cookies) or True,
    )

    got = _run(worker.LoginWorker(switch=True))

    assert got["switched"] == [("111", "222")]
    assert logged_out == [[{"name": "_uid", "value": "111"}]]
    assert got["ok"] == [""]


def test_same_account_does_not_log_out(qapp, monkeypatch):
    """同一个账号重新扫码不该顺手把人踢下线。"""
    fake = _install_fake_playwright(monkeypatch)
    _patch_cli(monkeypatch, wait_login=lambda page, stop: True)
    fake.chromium.browser.next_cookies = [{"name": "_uid", "value": "111"}]

    called = []
    monkeypatch.setattr(
        worker, "_cookies_from_state", lambda _p: [{"name": "_uid", "value": "111"}]
    )
    monkeypatch.setattr(
        worker, "_logout_old_account", lambda _pw, cookies: called.append(1) or True
    )

    got = _run(worker.LoginWorker())

    assert got["switched"] == []
    assert called == []


def test_save_failure_never_logs_out_old_account(qapp, monkeypatch):
    """落盘失败时不能注销旧账号：新账号没存下、旧账号又退了，等于两头掉线。"""
    fake = _install_fake_playwright(monkeypatch)
    _patch_cli(monkeypatch, wait_login=lambda page, stop: True, save_result=False)
    fake.chromium.browser.next_cookies = [{"name": "_uid", "value": "222"}]

    called = []
    monkeypatch.setattr(
        worker, "_cookies_from_state", lambda _p: [{"name": "_uid", "value": "111"}]
    )
    monkeypatch.setattr(
        worker, "_logout_old_account", lambda _pw, cookies: called.append(1) or True
    )

    got = _run(worker.LoginWorker(switch=True))

    assert got["err"][0][0] == "state_save_failed"
    assert called == []
