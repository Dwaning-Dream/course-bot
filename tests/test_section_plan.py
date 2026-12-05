"""按页面实时状态分拣待跑节的测试。

这里防的是「GUI 与命令行行为不一致」：命令行早就用 ``section_scan_mode`` 跳过
页面上已完成的节，GUI 却只信进度库，于是 95 个 pending 节里有大半被重复扫描
（实测约 14 分钟）。分拣只影响本次执行列表，绝不写库。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]

import progress  # noqa: E402
import section_runner  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtCore import QCoreApplication

    app = QCoreApplication.instance() or QCoreApplication([])
    yield app


def _chapter(cid: str, title: str, done: bool) -> dict:
    """构造一节章节树节点，字段与 scanner.scan_chapters 一致。"""
    return {
        "chapter_id": cid,
        "title": title,
        "level": 2,
        "parent_id": "1",
        "done": done,
    }


def _seed(tmp_path: Path, chapters: list[dict], done_ids: tuple[str, ...] = ()) -> None:
    """把节登记进临时库，可选标成已完成。"""
    conn = progress.connect(tmp_path)
    progress.sync_sections(conn, "900001", chapters)
    for cid in done_ids:
        progress.record_section_done(conn, "900001", cid)
    conn.commit()
    conn.close()


@pytest.fixture
def runner(tmp_path, monkeypatch):
    """构造只用于分拣的 SectionRunner，绕开配置与浏览器依赖。"""
    monkeypatch.setattr(section_runner, "ROOT", tmp_path)
    monkeypatch.setattr(section_runner.cli, "log", lambda *a, **k: None)
    inst = section_runner.SectionRunner.__new__(section_runner.SectionRunner)
    inst.course_ext_id = 900001
    inst.holder = object()
    return inst


# ---------- 分拣规则 ----------


def test_icon_done_non_discuss_is_skipped(runner, tmp_path, monkeypatch):
    chapters = [
        _chapter("s1", "第1节", True),
        _chapter("s2", "第2节", False),
        _chapter("s3", "第3节", True),
    ]
    _seed(tmp_path, chapters)
    monkeypatch.setattr(section_runner.scanner, "scan_chapters", lambda page: chapters)

    to_run, skipped = runner.plan_sections()

    assert [x[0] for x in to_run] == ["s2"]
    assert [(x[0], x[2]) for x in skipped] == [("s1", "skip_icon"), ("s3", "skip_icon")]


def test_icon_done_discuss_is_kept(runner, tmp_path, monkeypatch):
    chapters = [_chapter("d1", "讨论答疑", True)]
    _seed(tmp_path, chapters)
    monkeypatch.setattr(section_runner.scanner, "scan_chapters", lambda page: chapters)

    to_run, skipped = runner.plan_sections()

    # 讨论节图标不可信，必须保留交给轻量判定
    assert [x[0] for x in to_run] == ["d1"]
    assert skipped == []


def test_library_done_wins_over_icon(runner, tmp_path, monkeypatch):
    chapters = [_chapter("s1", "第1节", False)]
    _seed(tmp_path, chapters, done_ids=("s1",))
    monkeypatch.setattr(section_runner.scanner, "scan_chapters", lambda page: chapters)

    to_run, skipped = runner.plan_sections()

    assert to_run == []
    assert [(x[0], x[2]) for x in skipped] == [("s1", "skip_done")]


def test_section_missing_from_tree_is_kept(runner, tmp_path, monkeypatch):
    chapters = [_chapter("s1", "第1节", True), _chapter("s2", "第2节", True)]
    _seed(tmp_path, chapters)
    # 页面只渲染出第 1 节：第 2 节不能因为「没看到」而被当成完成
    monkeypatch.setattr(
        section_runner.scanner, "scan_chapters", lambda page: [chapters[0]]
    )

    to_run, skipped = runner.plan_sections()

    assert [x[0] for x in to_run] == ["s2"]
    assert [x[0] for x in skipped] == ["s1"]


def test_scan_failure_falls_back_to_library_order(runner, tmp_path, monkeypatch):
    chapters = [_chapter("s1", "第1节", True), _chapter("s2", "第2节", True)]
    _seed(tmp_path, chapters)

    def boom(page):
        raise RuntimeError("页面不可用")

    monkeypatch.setattr(section_runner.scanner, "scan_chapters", boom)

    to_run, skipped = runner.plan_sections()

    # 拿不到实时状态就宁可多扫，不能凭猜测跳过
    assert [x[0] for x in to_run] == ["s1", "s2"]
    assert skipped == []


def test_start_section_filters_earlier_ones(runner, tmp_path, monkeypatch):
    chapters = [
        _chapter("s1", "第1节", False),
        _chapter("s2", "第2节", False),
        _chapter("s3", "第3节", False),
    ]
    _seed(tmp_path, chapters)
    monkeypatch.setattr(section_runner.scanner, "scan_chapters", lambda page: chapters)

    to_run, _ = runner.plan_sections("s2")

    assert [x[0] for x in to_run] == ["s2", "s3"]


# ---------- worker 接线 ----------


def _scheduler(handler, results: dict | None = None):
    """构造只满足 worker 需要的最小调度器替身，并记录实际执行的节。"""
    calls: list[tuple[str, str]] = []

    def run_section(sid: str, title: str) -> str:
        calls.append((sid, title))
        return (results or {}).get(sid, "submitted")

    return SimpleNamespace(
        section_handler=handler, run_section=run_section, calls=calls
    )


def test_worker_applies_planner_and_reports_plan(qapp):
    from worker import SectionWorker

    handler = SimpleNamespace(
        plan_sections=lambda start: ([("s2", "B")], [("s1", "A", "skip_icon")]),
        close=lambda: None,
    )
    sched = _scheduler(handler)
    worker = SectionWorker(sched, [("s1", "A"), ("s2", "B")])

    got: dict = {}
    worker.sections_planned.connect(lambda run, skipped: got.update(run=run, skipped=skipped))
    worker.run()

    assert sched.calls == [("s2", "B")]
    assert got["run"] == [("s2", "B")]
    assert got["skipped"] == [("s1", "A", "skip_icon")]


def test_worker_without_planner_keeps_list(qapp):
    from worker import SectionWorker

    handler = SimpleNamespace(close=lambda: None)
    sched = _scheduler(handler)
    worker = SectionWorker(sched, [("s1", "A")])
    worker.run()

    assert sched.calls == [("s1", "A")]


def test_worker_planner_error_falls_back(qapp):
    from worker import SectionWorker

    def boom(start):
        raise RuntimeError("扫树炸了")

    handler = SimpleNamespace(plan_sections=boom, close=lambda: None)
    sched = _scheduler(handler)
    worker = SectionWorker(sched, [("s1", "A")])

    errors: list[tuple[str, str]] = []
    worker.error_raised.connect(lambda kind, msg: errors.append((kind, msg)))
    worker.run()

    assert sched.calls == [("s1", "A")]
    assert errors and "分拣失败" in errors[0][1]


def test_worker_infers_start_from_first_section(qapp):
    from worker import SectionWorker

    captured: dict = {}

    def planner(start):
        captured["start"] = start
        return [], []

    handler = SimpleNamespace(plan_sections=planner, close=lambda: None)
    sched = _scheduler(handler)
    worker = SectionWorker(sched, [("s3", "C"), ("s4", "D")])
    worker.run()

    # 不显式传起点时以列表首项为准，否则全课分拣会把起点之前的节放回来
    assert captured["start"] == "s3"
    assert sched.calls == []


def test_worker_stops_on_quota(qapp):
    from worker import SectionWorker

    handler = SimpleNamespace(close=lambda: None)
    sched = _scheduler(handler, {"s1": "quota"})
    worker = SectionWorker(sched, [("s1", "A"), ("s2", "B")])
    worker.run()

    assert [c[0] for c in sched.calls] == ["s1"]


def test_worker_continues_after_media_failed(qapp):
    """媒体任务没被平台确认时**继续跑下一节**。

    平台的完成标记本来就有几十秒延迟，一遇「播完不算」就整轮停下，等于把延迟
    当成失败。本节照样不记进度（宁停不错），但流程要往下走；挂起的节由
    ``SectionRunner._resolve_pending`` 回头用章节树图标复核并补记。
    """
    from worker import SectionWorker

    handler = SimpleNamespace(close=lambda: None)
    sched = _scheduler(handler, {"s1": "media_failed"})
    worker = SectionWorker(sched, [("s1", "A"), ("s2", "B")])
    worker.run()

    assert [c[0] for c in sched.calls] == ["s1", "s2"]


def test_worker_binds_progress_callback(qapp):
    """进度回调必须接到执行器上，否则界面看不到视频播放到哪了。"""
    from worker import SectionWorker

    captured: dict = {}

    def set_progress(cb):
        captured["cb"] = cb

    handler = SimpleNamespace(close=lambda: None, set_progress=set_progress)
    sched = _scheduler(handler)
    worker = SectionWorker(sched, [("s1", "A")])

    got: list[tuple[str, str]] = []
    worker.task_progress.connect(lambda label, detail: got.append((label, detail)))
    worker.run()

    assert "cb" in captured
    # 模拟执行器上报一次进度，确认能透出成信号
    captured["cb"]("视频", "01:23 / 12:30")
    assert got == [("视频", "01:23 / 12:30")]


def test_worker_binds_stop_event(qapp):
    """停止信号必须接到执行器上，否则点停止要等整集视频播完。"""
    from worker import SectionWorker

    captured: dict = {}

    def set_stop_event(event):
        captured["event"] = event

    handler = SimpleNamespace(close=lambda: None, set_stop_event=set_stop_event)
    sched = _scheduler(handler)
    worker = SectionWorker(sched, [("s1", "A")])
    worker.run()

    # set_stop_event 收到的是调度器自己的 stop_event
    assert captured["event"] is sched.stop_event


def test_worker_tolerates_handler_without_media_hooks(qapp):
    """假执行器没有 set_progress / set_stop_event 时不能报错（旧测试用的都是它）。"""
    from worker import SectionWorker

    handler = SimpleNamespace(close=lambda: None)
    sched = _scheduler(handler)
    worker = SectionWorker(sched, [("s1", "A")])

    errors: list[tuple[str, str]] = []
    worker.error_raised.connect(lambda kind, msg: errors.append((kind, msg)))
    worker.run()

    assert sched.calls == [("s1", "A")]
    assert errors == []


# ---------- 延迟确认：播够了但平台标记没刷新 ----------


def test_resolve_pending_records_done_and_keeps_rest(runner, tmp_path, monkeypatch):
    """挂起的节只要章节树图标变绿就补记进度，没变绿的继续留着。"""
    chapters = [_chapter("s1", "第1节", True), _chapter("s2", "第2节", False)]
    _seed(tmp_path, chapters)
    monkeypatch.setattr(
        section_runner.scanner, "scan_chapters", lambda page, force=False: chapters
    )
    monkeypatch.setattr(
        section_runner.cli, "progress_conn", lambda: progress.connect(tmp_path)
    )

    runner.pending_media = [
        {"section_id": "s1", "title": "第1节", "jobid": "j1"},
        {"section_id": "s2", "title": "第2节", "jobid": "j2"},
    ]
    runner._resolve_pending()

    assert [p["section_id"] for p in runner.pending_media] == ["s2"]
    conn = progress.connect(tmp_path)
    try:
        assert progress.load_done_sections(conn, 900001) >= {"s1"}
    finally:
        conn.close()


def test_resolve_pending_keeps_everything_when_tree_unavailable(runner, monkeypatch):
    """章节树读不到时不能把待确认清单清空，否则这几节的进度永远补不上。"""
    monkeypatch.setattr(
        section_runner.scanner,
        "scan_chapters",
        lambda page, force=False: (_ for _ in ()).throw(RuntimeError("页面没就绪")),
    )
    runner.pending_media = [{"section_id": "s1", "title": "第1节", "jobid": "j1"}]

    runner._resolve_pending()

    assert [p["section_id"] for p in runner.pending_media] == ["s1"]


# ---------- 延迟确认：播够了但平台标记没刷新 ----------



