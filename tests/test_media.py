"""视频 / 文档任务自动化的测试。

这里只测不需要真实浏览器的部分：时长格式化、倍速夹取、完成线判定、播放轮询、
滚动节奏、以及媒体任务的分派与失败归因。

**最关键的断言不是「播完了」，而是「播完了但平台没确认时不能算完成」**——这正是
项目一直拒绝的「假刷课」，也是最容易在重构中被悄悄改坏的地方。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]

import document  # noqa: E402
import media  # noqa: E402
import run_quiz_once as rq  # noqa: E402
import video  # noqa: E402
from models import TaskType  # noqa: E402


# ---------- 纯函数 ----------


@pytest.mark.parametrize(
    "seconds, expected",
    [
        (0, "0:00"),
        (59, "0:59"),
        (60, "1:00"),
        (754, "12:34"),
        (3600, "1:00:00"),
        (3723, "1:02:03"),
        (None, "--:--"),
        ("abc", "--:--"),
        (-5, "--:--"),
        (float("nan"), "--:--"),
    ],
)
def test_format_duration(seconds, expected):
    """时长格式化覆盖正常值、跨小时与非法值。"""
    assert media.format_duration(seconds) == expected


@pytest.mark.parametrize(
    "configured, expected",
    [
        (1.0, 1.0),
        (1.5, 1.5),
        (2.0, 2.0),
        # 平台只认到 2x，写 3x 会被风控重置回 1x，反而更慢，必须夹住
        (3.0, 2.0),
        (99, 2.0),
        (0, 1.0),
        (-1, 1.0),
        ("bad", 1.0),
        (None, 1.0),
    ],
)
def test_pick_speed_clamps_to_platform_limit(configured, expected):
    """倍速必须夹到 2.0，非法值回退 1.0。"""
    assert media.pick_speed(configured) == expected


@pytest.mark.parametrize(
    "current, duration, expected",
    [
        (0, 600, False),
        (587, 600, False),  # 97.8%，差一点不算
        (588, 600, True),  # 正好 98%
        (600, 600, True),
        (100, 0, False),  # 时长未知时绝不算完成
        (0, 0, False),
        (None, 600, False),
    ],
)
def test_watch_enough(current, duration, expected):
    """完成线是 90%；时长未知时一律不算完成。"""
    assert media.watch_enough(current, duration) is expected


# ---------- 播放轮询 ----------


def _states(*items):
    """构造一个按顺序吐状态的读取器，用完后重复最后一个。"""
    queue = list(items)

    def read():
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return read


def test_poll_returns_watched_at_threshold():
    """看到 98%（588/600）就返回 watched，不再等 ended。"""
    read = _states({"cur": 595, "dur": 600, "paused": False, "ended": False})
    slept = []
    outcome = video.poll_until_watched(
        read, sleeper=slept.append, poll_sec=3, max_wait_sec=30
    )
    assert outcome == "watched"
    # 首轮就命中，不该有任何睡眠
    assert slept == []


def test_poll_waits_until_threshold():
    """进度不足时继续轮询，直到达标。"""
    read = _states(
        {"cur": 100, "dur": 600, "paused": False, "ended": False},
        {"cur": 300, "dur": 600, "paused": False, "ended": False},
        {"cur": 595, "dur": 600, "paused": False, "ended": False},
    )
    ticks = []
    slept = []
    outcome = video.poll_until_watched(
        read, on_tick=lambda c, d: ticks.append(c), sleeper=slept.append, poll_sec=3
    )
    assert outcome == "watched"
    assert ticks == [100, 300, 595]
    assert slept == [3, 3]


def test_poll_resumes_when_paused():
    """暂停是常态（心跳上报/缓冲），必须唤回播放而不是判卡死。"""
    resume_calls = []

    def resume():
        resume_calls.append(1)

    read = _states(
        {"cur": 100, "dur": 600, "paused": True, "ended": False},
        {"cur": 595, "dur": 600, "paused": False, "ended": False},
    )
    outcome = video.poll_until_watched(read, resume=resume, sleeper=lambda s: None)
    assert outcome == "watched"
    assert resume_calls == [1]


def test_poll_answers_popup_quiz():
    """内嵌弹窗题要被处理（不答会暂停播放）。"""
    answered = []
    read = _states(
        {"cur": 100, "dur": 600, "paused": False, "ended": False},
        {"cur": 595, "dur": 600, "paused": False, "ended": False},
    )
    video.poll_until_watched(
        read, answer_quiz=lambda: answered.append(1), sleeper=lambda s: None
    )
    assert len(answered) == 2


def test_poll_stops_immediately_on_stop_event():
    """用户点停止后一轮巡检内退出，不等视频播完。"""
    event = threading.Event()
    event.set()
    read = _states({"cur": 10, "dur": 600, "paused": False, "ended": False})
    assert video.poll_until_watched(read, stop_event=event) == media.RESULT_STOPPED


def test_poll_reports_no_player_after_consecutive_misses():
    """连续读不到播放器才判没播放器，偶发一次不算。"""
    read = _states(None, None, None, None)
    outcome = video.poll_until_watched(
        read, sleeper=lambda s: None, max_missing=5, max_wait_sec=60
    )
    assert outcome == media.RESULT_NO_PLAYER


def test_poll_survives_single_miss():
    """单次读取失败（导航瞬间）不应打断播放。"""
    read = _states(
        None,
        {"cur": 595, "dur": 600, "paused": False, "ended": False},
    )
    assert video.poll_until_watched(read, sleeper=lambda s: None) == "watched"


def test_poll_times_out_without_claiming_done():
    """超时返回 timeout，绝不返回完成态。"""
    read = _states({"cur": 10, "dur": 600, "paused": False, "ended": False})
    outcome = video.poll_until_watched(
        read, sleeper=lambda s: None, poll_sec=3, max_wait_sec=9
    )
    assert outcome == "timeout"


def test_poll_ended_counts_as_watched():
    """短于完成线的视频（如 3 秒）靠 ended 也算看完。"""
    read = _states({"cur": 3, "dur": 3, "paused": False, "ended": True})
    assert video.poll_until_watched(read, sleeper=lambda s: None) == "watched"


def test_poll_detects_stall_when_progress_never_advances():
    """进度一直不动就判卡住，不能空等到 4 小时上限。

    真机上见过 ``duration`` 为 0 的播放器（元数据没加载出来），此时完成线永远
    达不到；没有停顿检测的话，用户看到的就是「一直在播但没进度」。
    """
    read = _states({"cur": 12, "dur": 0, "paused": False, "ended": False})
    outcome = video.poll_until_watched(
        read, sleeper=lambda s: None, max_stall_polls=5, max_wait_sec=600
    )
    assert outcome == "stalled"


def test_poll_resets_stall_counter_when_progress_advances():
    """有进展就清空停顿计数，慢速视频不会被误判成卡住。"""
    counter = {"n": 0}

    def read():
        # 每个位置重复两次后前进：停顿计数最多到 1，永远达不到阈值 3
        current = 10 * (1 + counter["n"] // 2)
        counter["n"] += 1
        return {"cur": current, "dur": 0, "paused": False, "ended": False}

    outcome = video.poll_until_watched(
        read, sleeper=lambda s: None, max_stall_polls=3, poll_sec=3, max_wait_sec=12
    )
    assert outcome == "timeout"


def test_poll_does_not_stall_on_ended_video():
    """已结束的视频优先按 ended 判完成，不进入停顿分支。"""
    read = _states({"cur": 0, "dur": 0, "paused": False, "ended": True})
    assert video.poll_until_watched(read, sleeper=lambda s: None) == "watched"


# ---------- 滚动 ----------


class FakeFrame:
    """假的内容帧：记录滚动位置，可指定是否可滚动。"""

    def __init__(self, gap: float = 1000.0, fail: bool = False):
        self.gap = gap
        self.fail = fail
        self.positions: list[float] = []

    def evaluate(self, script, arg=None):
        if self.fail:
            raise RuntimeError("frame detached")
        if arg is None:
            return {"gap": self.gap, "top": 0.0}
        self.positions.append(float(arg))
        return None


def test_scroll_through_reaches_bottom_progressively():
    """渐进滚动：位置递增到末尾，进度回调走满。"""
    frame = FakeFrame(gap=1000)
    ratios: list[float] = []
    ok = document.scroll_through(
        frame, steps=4, seconds=4, on_progress=ratios.append, sleeper=lambda s: None
    )
    assert ok is True
    assert frame.positions == [250.0, 500.0, 750.0, 1000.0]
    assert ratios == [0.25, 0.5, 0.75, 1.0]


def test_scroll_through_falls_back_to_dwell_when_not_scrollable():
    """滚不动（原生 PDF 插件帧）时只停留，并如实返回 False。"""
    frame = FakeFrame(gap=0)
    ratios: list[float] = []
    ok = document.scroll_through(
        frame, steps=4, seconds=4, on_progress=ratios.append, sleeper=lambda s: None
    )
    assert ok is False
    assert frame.positions == []
    assert ratios == [0.25, 0.5, 0.75, 1.0]


def test_scroll_through_breaks_on_stop_event():
    """停止后不再继续滚。"""
    frame = FakeFrame(gap=1000)
    event = threading.Event()
    frame.evaluate = _stop_after_first(frame, event)
    ok = document.scroll_through(
        frame, steps=10, seconds=10, stop_event=event, sleeper=lambda s: None
    )
    assert ok is False


def _stop_after_first(frame, event):
    """包装 evaluate：第一次滚动后置位停止信号。"""
    original = frame.evaluate
    state = {"n": 0}

    def wrapped(script, arg=None):
        state["n"] += 1
        if state["n"] == 1:
            event.set()
        return original(script, arg)

    return wrapped


# ---------- 媒体任务分派 ----------


def _cfg(**overrides):
    """构造只含 task 分组的配置对象。"""
    base = {
        "video_speed": 2.0,
        "video_mute": True,
        "doc_max_stay_sec": 60,
        "auto_video": True,
        "auto_document": True,
    }
    base.update(overrides)
    return SimpleNamespace(task=SimpleNamespace(**base))


def _args(**overrides):
    """构造命令行的最小命名空间。"""
    base = {"skip_video": False, "skip_doc": False}
    base.update(overrides)
    return SimpleNamespace(**base)


def _task(kind: TaskType, title: str, done: bool = False, card: int = 0) -> dict:
    """构造一个任务点字典，字段与 scanner.scan_tasks 一致。"""
    return {
        "jobid": f"j-{title}",
        "type": kind,
        "title": title,
        "done": done,
        "card": card,
    }


@pytest.fixture(autouse=True)
def _silence(monkeypatch):
    """关掉节执行库的日志，避免测试输出被长流程日志刷屏。"""
    monkeypatch.setattr(rq, "log", lambda *a, **k: None)


def test_media_tasks_do_not_run_when_nothing_pending():
    """没有待办媒体任务时直接返回，不产生任何动作。"""
    tasks = [_task(TaskType.VIDEO, "已看完", done=True)]
    status, done = rq.run_media_tasks(None, tasks, _cfg(), _args())
    assert status is None
    assert done is False


def test_media_tasks_respect_config_switch(monkeypatch):
    """配置关掉视频后，视频任务不执行（文档仍按配置来）。"""
    called = []
    monkeypatch.setattr(video, "play_task", lambda *a, **k: called.append("video"))
    monkeypatch.setattr(document, "read_task", lambda *a, **k: called.append("doc"))

    tasks = [_task(TaskType.DOCUMENT, "讲义")]
    status, done = rq.run_media_tasks(
        None, tasks, _cfg(auto_document=False), _args()
    )
    assert called == []
    assert status is None


def test_media_tasks_run_documents_before_videos(monkeypatch):
    """文档在前、视频在后：先做完快的，被打断时不白费。"""
    order = []
    monkeypatch.setattr(
        document, "read_task", lambda *a, **k: (order.append("doc"), media.RESULT_DONE)[1]
    )
    monkeypatch.setattr(
        video, "play_task", lambda *a, **k: (order.append("video"), media.RESULT_DONE)[1]
    )

    tasks = [
        _task(TaskType.VIDEO, "第1集"),
        _task(TaskType.DOCUMENT, "讲义"),
    ]
    status, done = rq.run_media_tasks(None, tasks, _cfg(), _args())
    assert status is None
    assert done is True
    assert order == ["doc", "video"]


def test_media_tasks_report_failure_when_unverified(monkeypatch):
    """播完但平台没确认时，必须返回失败而不是完成。"""
    monkeypatch.setattr(video, "play_task", lambda *a, **k: media.RESULT_UNVERIFIED)
    tasks = [_task(TaskType.VIDEO, "第1集")]
    status, done = rq.run_media_tasks(None, tasks, _cfg(), _args())
    assert status == rq.RESULT_MEDIA_FAILED
    assert done is False


def test_media_tasks_report_failure_when_no_player(monkeypatch):
    """找不到播放器同样算失败，不能因为「页面没加载出来」就当看完。"""
    monkeypatch.setattr(video, "play_task", lambda *a, **k: media.RESULT_NO_PLAYER)
    status, _ = rq.run_media_tasks(
        None, [_task(TaskType.VIDEO, "第1集")], _cfg(), _args()
    )
    assert status == rq.RESULT_MEDIA_FAILED


def test_media_tasks_partial_failure_still_fails_section(monkeypatch):
    """两个任务一成一败时，整节算失败（不能只报成功的那个）。"""
    monkeypatch.setattr(document, "read_task", lambda *a, **k: media.RESULT_DONE)
    monkeypatch.setattr(video, "play_task", lambda *a, **k: media.RESULT_UNVERIFIED)
    tasks = [
        _task(TaskType.DOCUMENT, "讲义"),
        _task(TaskType.VIDEO, "第1集"),
    ]
    status, done = rq.run_media_tasks(None, tasks, _cfg(), _args())
    assert status == rq.RESULT_MEDIA_FAILED
    # 但「确实完成过一个」要如实返回，供日志与人工判断
    assert done is True


def test_media_tasks_stop_propagates(monkeypatch):
    """停止信号从任务里透传出来，本节不再继续跑后面的任务。"""
    calls = []
    monkeypatch.setattr(
        document,
        "read_task",
        lambda *a, **k: (calls.append("doc"), media.RESULT_STOPPED)[1],
    )
    monkeypatch.setattr(video, "play_task", lambda *a, **k: calls.append("video"))
    tasks = [
        _task(TaskType.DOCUMENT, "讲义"),
        _task(TaskType.VIDEO, "第1集"),
    ]
    status, _ = rq.run_media_tasks(None, tasks, _cfg(), _args())
    assert status == rq.RESULT_STOPPED
    assert calls == ["doc"]


def test_media_tasks_skip_flags_override_config(monkeypatch):
    """命令行 --skip-video / --skip-doc 能关掉配置里开着的项。"""
    called = []
    monkeypatch.setattr(video, "play_task", lambda *a, **k: called.append("video"))
    monkeypatch.setattr(document, "read_task", lambda *a, **k: called.append("doc"))
    tasks = [
        _task(TaskType.DOCUMENT, "讲义"),
        _task(TaskType.VIDEO, "第1集"),
    ]
    rq.run_media_tasks(
        None, tasks, _cfg(), _args(skip_video=True, skip_doc=True)
    )
    assert called == []


def test_media_enabled_reads_missing_attributes_safely():
    """精简命名空间（缺 skip_* 字段）不应让整节执行崩在参数解析上。"""
    video_on, doc_on = rq.media_enabled(_cfg(), SimpleNamespace())
    assert (video_on, doc_on) == (True, True)


# ---------- 开播预热：本地记忆位置不能当成「看完了」 ----------


def test_poll_does_not_finish_during_warmup():
    """开播头几秒读到的可能是播放器的本地记忆位置（真机 3:53/3:59）。

    若第一轮就判完成，平台那边其实只记着服务端进度，完成标记永远不出现——表现
    就是「刚播放就跳过去」。这里断言预热期内即使位置过线也要继续等。
    """
    calls = {"n": 0}

    def read():
        calls["n"] += 1
        # 前三次（0 / 3 / 6 秒）是本地记忆值，预热结束后才是真实播放位置
        return {"cur": 223 if calls["n"] <= 3 else 220, "dur": 224}

    seen: list[float] = []
    outcome = video.poll_until_watched(
        read,
        on_tick=lambda cur, dur: seen.append(cur),
        poll_sec=3.0,
        warmup_sec=8.0,
        sleeper=lambda s: None,
    )

    assert outcome == "watched"
    # 前三次都在预热期内，必须被忽略；第四次（9 秒）才允许判定
    assert seen == [223, 223, 223, 220]


def test_poll_without_warmup_judges_on_first_tick():
    """warmup 为 0 时保持旧行为：第一轮达标即返回（命令行之外的调用不受影响）。"""
    seen: list[float] = []

    outcome = video.poll_until_watched(
        lambda: {"cur": 232, "dur": 236},
        on_tick=lambda cur, dur: seen.append(cur),
        sleeper=lambda s: None,
    )

    assert outcome == "watched"
    assert seen == [232]


def test_play_task_passes_warmup_to_poll(monkeypatch):
    """play_task 必须真的把预热期传下去，否则上面的保护等于没接线。"""
    got: dict = {}
    monkeypatch.setattr(media, "open_card", lambda *a, **k: None)
    monkeypatch.setattr(video, "find_player", lambda holder: object())
    monkeypatch.setattr(video, "_load_metadata", lambda frame: {"cur": 0.0, "dur": 100.0})
    monkeypatch.setattr(
        video, "_start", lambda frame, speed, mute: {"cur": 0.0, "dur": 100.0}
    )

    def fake_poll(*args, **kwargs):
        got["warmup"] = kwargs.get("warmup_sec")
        return "watched"

    monkeypatch.setattr(video, "poll_until_watched", fake_poll)
    monkeypatch.setattr(media, "wait_finished", lambda *a, **k: True)

    cfg = SimpleNamespace(task=SimpleNamespace(video_speed=2.0, video_mute=True))
    video.play_task(object(), {"jobid": "1", "card": 0, "title": "视频"}, cfg)

    assert got["warmup"] == video.WARMUP_SEC


def test_play_task_defers_when_platform_mark_lags(monkeypatch):
    """标记没刷出来时返回 deferred，而不是 unverified。

    平台完成标记有几十秒延迟，这一节先挂起、接着跑下一节，回头用章节树图标
    复核；如果这里直接判 unverified，上层只能当失败处理。
    """
    monkeypatch.setattr(media, "open_card", lambda *a, **k: None)
    monkeypatch.setattr(video, "find_player", lambda holder: object())
    monkeypatch.setattr(video, "_load_metadata", lambda frame: {"cur": 0.0, "dur": 100.0})
    monkeypatch.setattr(
        video, "_start", lambda frame, speed, mute: {"cur": 0.0, "dur": 100.0}
    )
    monkeypatch.setattr(video, "poll_until_watched", lambda *a, **k: "watched")
    monkeypatch.setattr(video, "_finalize_playback", lambda *a, **k: None)
    monkeypatch.setattr(media, "wait_finished", lambda *a, **k: False)

    cfg = SimpleNamespace(task=SimpleNamespace(video_speed=2.0, video_mute=True))
    got = video.play_task(object(), {"jobid": "1", "card": 0, "title": "视频"}, cfg)

    assert got == media.RESULT_DEFERRED


def test_run_media_tasks_returns_deferred_and_calls_back(monkeypatch):
    """deferred 不能算失败：本节不记进度，但要把任务交给上层挂起。"""
    monkeypatch.setattr(video, "play_task", lambda *a, **k: media.RESULT_DEFERRED)
    seen: list[dict] = []
    task = _task(TaskType.VIDEO, "第1集")

    status, done = rq.run_media_tasks(
        None, [task], _cfg(), _args(), on_deferred=seen.append
    )

    assert status == rq.RESULT_MEDIA_DEFERRED
    assert done is False
    assert seen and seen[0]["title"] == "第1集"


# ---------- 文档滚动：快节奏到底 + 提前退出 ----------


def test_scroll_through_uses_fast_fixed_pace():
    """默认 12 步、每步 0.4 秒：滚到底约 5 秒，而不是把 60 秒摊在滚动上。

    真机上原来 20 步摊满 60 秒，每 3 秒才挪 5% 高度，用户看到的是「一点一点
    往下爬」，一节 5 页的文档白耗 69 秒。
    """
    frame = FakeFrame(gap=1200)
    sleeps: list[float] = []
    ratios: list[float] = []

    ok = document.scroll_through(
        frame, on_progress=ratios.append, sleeper=sleeps.append
    )

    assert ok is True
    assert len(frame.positions) == document.SCROLL_STEPS == 12
    assert frame.positions[-1] == 1200.0
    assert sleeps == [document.SCROLL_STEP_SEC] * 12
    assert sum(sleeps) < 6.0        # 不是 60 秒
    assert ratios[-1] == 1.0


def _read_task_cfg(stay: int = 60) -> SimpleNamespace:
    """构造 read_task 需要的配置替身。"""
    return SimpleNamespace(task=SimpleNamespace(doc_max_stay_sec=stay))


class _Holder:
    """章节学习页替身：只提供 read_task 会碰到的两个属性。"""

    def __init__(self) -> None:
        self.context = SimpleNamespace(pages=[])
        self.waits: list[int] = []

    def wait_for_timeout(self, ms: int) -> None:
        self.waits.append(ms)


def _patch_read_task(monkeypatch, frame, *, finished, wait_ok, sleeps):
    """把 read_task 的外部依赖全部换掉，只保留被测逻辑。"""
    monkeypatch.setattr(media, "open_card", lambda *a, **k: None)
    monkeypatch.setattr(media, "click_task", lambda *a, **k: None)
    monkeypatch.setattr(document, "find_doc_frame", lambda target: frame)
    monkeypatch.setattr(media, "task_finished", lambda holder, jobid: finished[0])
    monkeypatch.setattr(media, "wait_finished", lambda *a, **k: wait_ok)
    # dwell 内部是真实 sleep，测试里换成记账，否则每条白等 3 秒
    tail: list[float] = []

    def fake_dwell(seconds, **kwargs):
        tail.append(seconds)
        return True

    monkeypatch.setattr(media, "dwell", fake_dwell)
    return tail


def test_read_task_exits_early_once_marked(monkeypatch):
    """滚到底后一旦看到完成标记就收工，不再空等满 ``doc_max_stay_sec``。"""
    frame = FakeFrame(gap=1200)
    sleeps: list[float] = []
    tail = _patch_read_task(monkeypatch, frame, finished=[True], wait_ok=False, sleeps=sleeps)

    got = document.read_task(
        _Holder(),
        {"title": "演示文稿", "jobid": "9", "card": 0},
        _read_task_cfg(60),
        sleeper=sleeps.append,
    )

    assert got == media.RESULT_DONE
    spent = sum(sleeps)
    assert spent < 15            # 滚动 4.8s + 一次 3s 复核，远小于 60 秒
    assert tail == []            # 提前退出，连 TAIL 都不必等
    assert frame.positions[-1] == 1200.0


def test_read_task_dwells_full_stay_when_mark_lags(monkeypatch):
    """标记没出现时必须把停留时长走满再判定，不能因为滚动变快就少停留。"""
    frame = FakeFrame(gap=1200)
    sleeps: list[float] = []
    _patch_read_task(monkeypatch, frame, finished=[False], wait_ok=False, sleeps=sleeps)

    got = document.read_task(
        _Holder(),
        {"title": "演示文稿", "jobid": "9", "card": 0},
        _read_task_cfg(60),
        sleeper=sleeps.append,
    )

    assert got == media.RESULT_UNVERIFIED
    # 滚动 4.8s + 停留 55.2s == 60s，一秒都不能少
    assert sum(sleeps) >= 60.0
