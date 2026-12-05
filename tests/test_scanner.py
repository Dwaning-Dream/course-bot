"""扫描器纯函数测试：任务类型识别。

只覆盖 ``detect_task_type`` 这类不碰浏览器的纯逻辑；扫描章节树 / 任务点需要
真实页面，放在实跑链路里验证。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import scanner  # noqa: E402
from models import TaskType  # noqa: E402


@pytest.mark.parametrize(
    "src,want",
    [
        ("/ananas/modules/video/index.html?v=1", TaskType.VIDEO),
        ("/ananas/modules/pdf/index.html", TaskType.DOCUMENT),
        ("/ananas/modules/document/index.html", TaskType.DOCUMENT),
        ("/ananas/modules/insertbook/index.html", TaskType.DOCUMENT),
        ("/ananas/modules/work/index.html?workid=1", TaskType.QUIZ),
        ("/ananas/modules/exam/index.html", TaskType.QUIZ),
        ("/ananas/modules/phoneexam/index.html", TaskType.QUIZ),
        # 讨论答疑：insertbbs 外壳里套 bbscircle 卡片，回帖才算完成
        (
            "/ananas/modules/insertbbs/index.html?v=2025-0109-1519&castscreen=0",
            TaskType.DISCUSS,
        ),
        ("/ananas/modules/unknown/index.html", None),
        ("", None),
    ],
)
def test_detect_task_type(src, want):
    """任务类型必须按 iframe 模块路径判定，讨论答疑不能被漏掉。"""
    assert scanner.detect_task_type(src) is want


def test_section_context_joins_chapter_and_section():
    """节标题要带上所属章，否则「任务七」看不出讲的是哪个组件。"""
    chapters = [
        {"chapter_id": 100, "title": "第7章 分布式采集", "level": 1, "parent_id": 0},
        {"chapter_id": 101, "title": "任务七 分布式采集", "level": 2, "parent_id": 100},
    ]
    assert scanner.section_context(chapters, 101) == "第7章 分布式采集 / 任务七 分布式采集"
    # 章节点自身被问到时只返回自己的标题
    assert scanner.section_context(chapters, 100) == "第7章 分布式采集"
    # 不存在的节返回空串，调用方据此降级为「只带课程名」
    assert scanner.section_context(chapters, 999) == ""


def test_section_context_falls_back_to_section_title():
    """父章缺失（或标题相同）时不应拼出重复的「A / A」。"""
    chapters = [
        {"chapter_id": 201, "title": "任务七", "level": 2, "parent_id": 200},
        {"chapter_id": 301, "title": "任务八", "level": 2, "parent_id": 0},
    ]
    assert scanner.section_context(chapters, 201) == "任务七"
    assert scanner.section_context(chapters, 301) == "任务八"


def test_section_context_drops_generic_section_title():
    """讨论答疑节标题只有「讨论答疑」，技术栈全在章标题里，不能拼进去凑字数。"""
    chapters = [
        {"chapter_id": 700, "title": "项目七 Azkaban任务调度实操", "level": 1, "parent_id": 0},
        {"chapter_id": 701, "title": "讨论答疑", "level": 2, "parent_id": 700},
    ]
    assert scanner.section_context(chapters, 701) == "项目七 Azkaban任务调度实操"


def test_section_context_strips_zero_width_chars():
    """章标题带零宽空格（项目一结尾就有），拼进提示词前必须清掉。"""
    chapters = [
        {
            "chapter_id": 100,
            "title": "项目一 数据采集预处理概述与Linux环境搭建准备\u200b",
            "level": 1,
            "parent_id": 0,
        },
        {"chapter_id": 101, "title": "任务一 环境搭建", "level": 2, "parent_id": 100},
    ]
    got = scanner.section_context(chapters, 101)
    assert "\u200b" not in got
    assert got == "项目一 数据采集预处理概述与Linux环境搭建准备 / 任务一 环境搭建"




# ---------- scan_tasks 的轻量模式（只读前 N 张卡片） ----------


class _FakeLocator:
    """只实现 scan_tasks 用到的 count / first / nth / click。"""

    def __init__(self, count: int = 1, on_click=None):
        self._count = count
        self._on_click = on_click or (lambda *a: None)

    def count(self) -> int:
        return self._count

    @property
    def first(self):
        return self

    def nth(self, index: int):
        return _FakeLocator(1, lambda: self._on_click(index))

    def click(self) -> None:
        self._on_click()


class _FakeHolder:
    """模拟停在章节学习页的 Page：记录切卡次数与当前卡片序号。"""

    def __init__(self, cards: int):
        self.cards = cards
        self.card_index = 0
        self.card_clicks: list[int] = []
        self.waits = 0

    def locator(self, selector: str):
        if selector == ".prev_list li":
            return _FakeLocator(self.cards, self._click_card)
        return _FakeLocator(1)

    def _click_card(self, index: int = 0) -> None:
        self.card_index = index
        self.card_clicks.append(index)

    def wait_for_timeout(self, ms: int) -> None:
        self.waits += 1


def _patch_scan_env(monkeypatch, holder):
    """把 scan_tasks 依赖的页面操作全部换成本地假实现。"""

    def fake_read(holder_):
        return [
            {
                "jobid": f"job-{holder_.card_index}",
                "src": "/ananas/modules/work/index.html?workid=1",
                "title": f"作业-{holder_.card_index}",
                "done": False,
                "order": 0,
                "data": {},
            }
        ]

    monkeypatch.setattr(scanner, "_page_with", lambda *a, **k: (holder, object()))
    monkeypatch.setattr(scanner, "_wait_content_match", lambda *a, **k: True)
    monkeypatch.setattr(scanner, "_read_task_blocks", fake_read)


def test_scan_tasks_reads_all_cards_by_default(monkeypatch):
    """默认要翻完所有卡片，作业常在第二张卡上。"""
    holder = _FakeHolder(cards=3)
    _patch_scan_env(monkeypatch, holder)

    tasks = scanner.scan_tasks(None, 123456)

    assert len(tasks) == 3
    assert {t["card"] for t in tasks} == {0, 1, 2}
    # 卡片多于一张时每张都要点一次（含第一张），否则读到的是上一张的内容
    assert holder.card_clicks == [0, 1, 2]


def test_scan_tasks_max_cards_one_skips_pagination(monkeypatch):
    """轻量模式只读首卡，不再点翻页。"""
    holder = _FakeHolder(cards=3)
    _patch_scan_env(monkeypatch, holder)

    tasks = scanner.scan_tasks(None, 123456, max_cards=1)

    assert len(tasks) == 1
    assert tasks[0]["card"] == 0
    assert holder.card_clicks == []


def test_scan_tasks_max_cards_larger_than_total_reads_all(monkeypatch):
    """上限大于实际卡片数时不该越界，仍读完现有卡片。"""
    holder = _FakeHolder(cards=2)
    _patch_scan_env(monkeypatch, holder)

    tasks = scanner.scan_tasks(None, 123456, max_cards=5)

    assert len(tasks) == 2
    assert holder.card_clicks == [0, 1]


# ---------- scan_tasks 的轻量模式（只读前 N 张卡片） ----------


class _FakeLocator:
    """只实现 scan_tasks 用到的 count / first / nth / click。"""

    def __init__(self, count: int = 1, on_click=None):
        self._count = count
        self._on_click = on_click or (lambda *a: None)

    def count(self) -> int:
        return self._count

    @property
    def first(self):
        return self

    def nth(self, index: int):
        return _FakeLocator(1, lambda: self._on_click(index))

    def click(self) -> None:
        self._on_click()


class _FakeHolder:
    """模拟停在章节学习页的 Page：记录切卡次数与当前卡片序号。"""

    def __init__(self, cards: int):
        self.cards = cards
        self.card_index = 0
        self.card_clicks: list[int] = []
        self.waits = 0

    def locator(self, selector: str):
        if selector == ".prev_list li":
            return _FakeLocator(self.cards, self._click_card)
        return _FakeLocator(1)

    def _click_card(self, index: int = 0) -> None:
        self.card_index = index
        self.card_clicks.append(index)

    def wait_for_timeout(self, ms: int) -> None:
        self.waits += 1






def test_scan_courses_dedupes_same_course_id(monkeypatch):
    """同一 courseid 被页面渲染多次时只保留一条，否则选课屏会出现重复行。"""
    raw = [
        {"course_id": 100000001, "clazz_id": 11, "name": "课程甲", "url": "u1"},
        {"course_id": 100000001, "clazz_id": 12, "name": "课程甲", "url": "u1"},
        {"course_id": 100000002, "clazz_id": 21, "name": "课程乙", "url": "u2"},
    ]

    class _Frame:
        def eval_on_selector_all(self, selector, script):
            return raw

    monkeypatch.setattr(scanner, "_frame_with", lambda *a, **k: _Frame())

    courses = scanner.scan_courses(object())

    assert [c["course_id"] for c in courses] == [100000001, 100000002]


def test_scan_courses_drops_entries_without_course_id(monkeypatch):
    """拿不到 courseid 的条目无法打开也无法登记，直接丢掉。"""
    raw = [
        {"course_id": 0, "name": "解析失败", "url": ""},
        {"course_id": 700001, "name": "正常课程", "url": "u"},
    ]

    class _Frame:
        def eval_on_selector_all(self, selector, script):
            return raw

    monkeypatch.setattr(scanner, "_frame_with", lambda *a, **k: _Frame())

    assert [c["course_id"] for c in scanner.scan_courses(object())] == [700001]




# ---------- 课程门户 → 章节页 ----------


def test_open_course_switches_portal_to_study_page():
    """落地在「课程门户」时要自动换成 studentcourse，否则一个章节入口都没有。

    真机日志：打开课程页后 4 秒就报 ``div.chapter_item[id] 未命中``。原因是新版
    主页 ``/mycourse/stu`` 默认渲染门户、目录在未加载的 iframe 里；同参数的
    studentcourse 直接带 68 个 chapter_item。
    """

    class _Page:
        def __init__(self):
            self.url = ""
            self.gotos: list[str] = []

        def goto(self, url, **kwargs):
            self.gotos.append(url)
            # stucoursemiddle 会 302 到课程门户，第二次 goto 才是直接落 url
            self.url = (
                "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/stu?courseid=1&enc=abc"
                if len(self.gotos) == 1
                else url
            )

        def wait_for_timeout(self, ms):
            pass

    page = _Page()
    landed = scanner.open_course(page, {"course_id": 1, "name": "x", "url": "https://middle"})

    assert len(page.gotos) == 2
    assert "/mycourse/studentcourse" in page.gotos[1]
    # enc 必须原样带过去：换页不重新签发，丢了就是校验失败
    assert "enc=abc" in page.gotos[1]
    assert landed == page.gotos[1]


def test_enter_study_page_clicks_chapter_tab_when_entry_missing(monkeypatch):
    """直接找不到 chapter_item 时，点顶部「章节」tab 兜底，不能立刻报错。"""

    class _Holder:
        def wait_for_timeout(self, ms):
            pass

    class _Locator:
        def __init__(self, text):
            self.text = text
            self.clicked = False

        def count(self):
            return 1

        @property
        def first(self):
            return self

        def click(self, timeout=0):
            self.clicked = True
            clicks.append(self.text)

    class _EntryFrame:
        def locator(self, selector):
            return _Locator("entry")

    class _Page:
        def get_by_text(self, text, exact=False):
            return _Locator(text)

    clicks: list[str] = []
    holder = _Holder()
    seen = {"frame_with": 0, "page_with": 0}

    def fake_frame_with(pg, selector, timeout_ms=0):
        seen["frame_with"] += 1
        # 第一次找入口落空；点完 tab 再找才命中
        return None if seen["frame_with"] == 1 else _EntryFrame()

    def fake_page_with(selector, pg, timeout_ms=0):
        seen["page_with"] += 1
        return (None, None) if seen["page_with"] == 1 else (holder, "frame")

    monkeypatch.setattr(scanner, "_frame_with", fake_frame_with)
    monkeypatch.setattr(scanner, "_page_with", fake_page_with)

    got_holder, got_frame = scanner.enter_study_page(_Page())

    assert got_holder is holder
    assert got_frame == "frame"
    # 第一次点击必须是「章节」tab；之后才是点目录里第一个章节进学习页
    assert clicks[0] == "章节"
