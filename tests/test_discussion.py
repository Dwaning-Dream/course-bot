"""讨论答疑链路测试：任务识别、话题地址定位、无待做话题时不做任何操作。

真实的回帖动作需要登录态与浏览器，放在实跑链路里验证，这里只覆盖纯逻辑。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import discussion as dc  # noqa: E402
from models import TaskType  # noqa: E402


class FakeLocator:
    """模拟 Playwright 的 Locator，只实现 count/attribute。"""

    def __init__(self, count: int = 1, data: str = "") -> None:
        """保存命中数与 data 属性值。

        Args:
            count: ``count()`` 的返回值。
            data: ``get_attribute`` 的返回值。

        Returns:
            None
        """
        self._count = count
        self._data = data

    def count(self) -> int:
        """返回命中元素数。

        Returns:
            int: 命中数。
        """
        return self._count

    def get_attribute(self, selector: str, name: str = "") -> str:
        """返回构造时给的 data 属性。

        Args:
            selector: CSS 选择器，本桩忽略。
            name: 属性名；只关心 data。

        Returns:
            str: 属性值。
        """
        return self._data if name == "data" else ""


class FakeFrame:
    """模拟 frame：带 url 与固定返回的定位器。"""

    def __init__(self, url: str, count: int = 1, data: str = "") -> None:
        """保存帧地址与卡片状态。

        Args:
            url: 帧地址。
            count: ``#topicMainDiv`` 命中数。
            data: 卡片上的话题地址。

        Returns:
            None
        """
        self.url = url
        self._locator = FakeLocator(count, data)

    def locator(self, selector: str) -> FakeLocator:
        """按选择器返回桩定位器。

        Args:
            selector: CSS 选择器。

        Returns:
            FakeLocator: 固定结果的定位器。
        """
        return self._locator

    def get_attribute(self, selector: str, name: str = "") -> str:
        """转交给桩定位器取属性，签名与 Playwright 的 frame 一致。

        Args:
            selector: CSS 选择器。
            name: 属性名。

        Returns:
            str: 属性值。
        """
        return self._locator.get_attribute(selector, name)


class FakeHolder:
    """模拟章节学习页，只暴露 frames。"""

    def __init__(self, frames: list) -> None:
        """保存帧列表。

        Args:
            frames: FakeFrame 列表。

        Returns:
            None
        """
        self.frames = frames


def test_is_discussion_task_accepts_enum_and_string():
    """枚举与字符串两种形态都要认，否则透传后会漏判。"""
    assert dc.is_discussion_task({"type": TaskType.DISCUSS})
    assert dc.is_discussion_task({"type": "discuss"})
    assert not dc.is_discussion_task({"type": TaskType.QUIZ})
    assert not dc.is_discussion_task({})
    assert not dc.is_discussion_task(None)


def test_find_topic_url_matches_jobid():
    """同一节有两个话题时必须按 jobid 精确命中，不能串页。"""
    holder = FakeHolder(
        [
            FakeFrame("https://x/bbscircle/chapter?mtopicid=1&jobid=999&isPortal=false", data="u-999"),
            FakeFrame("https://x/bbscircle/chapter?mtopicid=2&jobid=123&isPortal=false", data="u-123"),
        ]
    )
    assert dc.find_topic_url(holder, "123") == "u-123"


def test_find_topic_url_skips_frame_without_card():
    """卡片还没渲染出来时（count=0）不能返回空 data 当成功。"""
    holder = FakeHolder(
        [FakeFrame("https://x/bbscircle/chapter?jobid=7&isPortal=false", count=0, data="")]
    )
    assert dc.find_topic_url(holder, "7") == ""


def test_find_topic_url_ignores_other_modules():
    """非 bbscircle 帧（如作业、视频）不能被误认成讨论卡。"""
    holder = FakeHolder([FakeFrame("https://x/ananas/modules/work/index.html", data="u")])
    assert dc.find_topic_url(holder, "1") == ""


def test_looks_like_meta_rejects_followup_and_short():
    """追问/拒答与过短内容都不能发出去——这是实跑踩过的坑。"""
    assert dc.looks_like_meta("讨论题的正文没有贴出来，把题目内容发我，我再写。")
    assert dc.looks_like_meta("无法确定")
    assert dc.looks_like_meta("Memory 快，File 稳。")
    good = (
        "Memory Channel 吞吐量高、延迟低，配置只需 a1.channels.c1.type = memory，"
        "适合可以容忍丢数据的场景。File Channel 把 Event 落到磁盘，宕机不丢数据，"
        "代价是磁盘 IO 成为瓶颈，生产环境默认选它。" * 2
    )
    assert not dc.looks_like_meta(good)


def test_answer_tasks_skips_when_question_unreadable(monkeypatch):
    """标题读不到时应放弃该话题，而不是拿占位标题去生成内容。"""

    def fake_open(context, holder, jobid, **kwargs):
        """模拟 open_topic 因题干过短而拒绝。

        Args:
            context: 忽略。
            holder: 忽略。
            jobid: 任务点 id。
            **kwargs: 忽略。

        Returns:
            None
        """
        raise dc.DiscussionError("话题标题读取失败（''）")

    monkeypatch.setattr(dc, "find_topic_url", lambda *a, **k: "https://x/topic")
    monkeypatch.setattr(dc, "open_topic", fake_open)
    tasks = [{"type": TaskType.DISCUSS, "jobid": "1", "title": "题", "done": False}]
    logs: list[str] = []
    assert dc.answer_tasks(None, None, tasks, cfg=None, on_log=logs.append) == (0, 1)
    assert any("话题标题读取失败" in line for line in logs)


def test_answer_tasks_skips_meta_answer(monkeypatch):
    """模型输出追问式内容时不得发帖。"""

    class FakePage:
        """只实现 close，供 finally 调用。"""

        def close(self) -> None:
            """关闭页面桩。

            Returns:
                None
            """

    monkeypatch.setattr(dc, "find_topic_url", lambda *a, **k: "https://x/topic")
    monkeypatch.setattr(
        dc, "open_topic", lambda *a, **k: (FakePage(), "Flume 的 Channel 怎么选？")
    )
    monkeypatch.setattr(
        dc, "post_reply", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应发帖"))
    )
    import answer_query

    monkeypatch.setattr(
        answer_query, "compose_discussion_answer", lambda *a, **k: "把题目内容发我"
    )
    tasks = [{"type": TaskType.DISCUSS, "jobid": "1", "title": "题", "done": False}]
    logs: list[str] = []
    assert dc.answer_tasks(None, None, tasks, cfg=None, on_log=logs.append) == (0, 1)
    assert any("放弃发帖" in line for line in logs)


def test_answer_tasks_noop_without_pending(monkeypatch):
    """没有未完成的讨论任务时，不应启动浏览器或调用模型。"""

    def boom(*args, **kwargs):
        """一旦被调用就说明守卫失效。

        Args:
            *args: 忽略。
            **kwargs: 忽略。

        Returns:
            None
        """
        raise AssertionError("不应调用")

    monkeypatch.setattr(dc, "open_topic", boom)
    tasks = [{"type": TaskType.DISCUSS, "jobid": "1", "title": "已完成的题", "done": True}]
    assert dc.answer_tasks(None, None, tasks, cfg=None) == (0, 0)


def test_answer_tasks_passes_section_title(monkeypatch):
    """章节标题要一路透传到生成函数，否则模型仍拿不到技术栈约束。"""
    captured = {}

    class FakePage:
        """只实现 close，供 finally 调用。"""

        def close(self) -> None:
            """关闭页面桩。

            Returns:
                None
            """

    def fake_compose(question, cfg, api_key=None, **kwargs):
        """记录生成参数并返回一段合格正文。

        Args:
            question: 题干。
            cfg: 配置桩。
            api_key: 忽略。
            **kwargs: 需要检查的关键字参数（section_title）。

        Returns:
            str: 一段长度足够、不含元话语的正文。
        """
        captured["section_title"] = kwargs.get("section_title")
        return "Zookeeper 在 Flume 里只负责配置同步，不承担数据搬运，" * 4

    monkeypatch.setattr(dc, "find_topic_url", lambda *a, **k: "https://x/topic")
    monkeypatch.setattr(dc, "open_topic", lambda *a, **k: (FakePage(), "Flume 的 Agent 怎么配？"))
    monkeypatch.setattr(dc, "post_reply", lambda *a, **k: True)
    import answer_query

    monkeypatch.setattr(answer_query, "compose_discussion_answer", fake_compose)
    tasks = [{"type": TaskType.DISCUSS, "jobid": "1", "title": "题", "done": False}]
    ok, total = dc.answer_tasks(
        None, None, tasks, cfg=None, section_title="第7章 分布式采集 / 任务七 分布式采集"
    )

    assert (ok, total) == (1, 1)
    assert captured["section_title"] == "第7章 分布式采集 / 任务七 分布式采集"


