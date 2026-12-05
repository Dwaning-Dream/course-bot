"""课程讲义采集测试：任务点解析、页面图提取、条目抽取与知识库落盘。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import course_docs as cd  # noqa: E402
from course_notes import CourseNote, CourseNotes  # noqa: E402
from exceptions import AppError  # noqa: E402


class FakeTab:
    """模拟预览页标签页，只回放固定 HTML。"""

    def __init__(self, html: str) -> None:
        """保存要回放的 HTML。

        Args:
            html: ``content()`` 返回的内容。

        Returns:
            None
        """
        self._html = html
        self.closed = False

    def goto(self, url: str, wait_until: str = "", timeout: int = 0) -> None:
        """空实现，测试不关心导航参数。

        Args:
            url: 目标地址。
            wait_until: 等待条件。
            timeout: 超时毫秒数。

        Returns:
            None
        """

    def wait_for_timeout(self, ms: int) -> None:
        """空实现，测试不需要真等待。

        Args:
            ms: 毫秒数。

        Returns:
            None
        """

    def content(self) -> str:
        """返回预置 HTML。

        Returns:
            str: 预置的页面内容。
        """
        return self._html

    def close(self) -> None:
        """标记为已关闭。

        Returns:
            None
        """
        self.closed = True


class FakePage:
    """模拟章节页，只提供开新标签的能力。"""

    def __init__(self, html: str) -> None:
        """绑定一个只回放固定 HTML 的上下文。

        Args:
            html: 预览页 HTML。

        Returns:
            None
        """
        self._tab = FakeTab(html)
        self.context = self

    def new_page(self) -> FakeTab:
        """返回新的模拟标签页。

        Returns:
            FakeTab: 模拟标签页。
        """
        return self._tab


def make_task(**data) -> dict:
    """构造一个最小任务点字典。

    Args:
        **data: 写进 iframe data 属性的字段。

    Returns:
        dict: 任务点字典。
    """
    return {
        "jobid": "1",
        "type": None,
        "title": "",
        "src": "/ananas/modules/pdf/index.html?v=1",
        "done": True,
        "order": 0,
        "card": 0,
        "data": data,
    }


def test_is_doc_task_by_module():
    """按 iframe 模块路径识别文档任务点。"""
    assert cd.is_doc_task(make_task(objectid="x"))
    assert not cd.is_doc_task({"src": "/ananas/modules/video/index.html", "data": {}})


def test_is_doc_task_by_suffix():
    """模块路径认不出时，退回按文件后缀判断。"""
    task = {"src": "/ananas/other/index.html", "data": {"type": ".pdf"}}
    assert cd.is_doc_task(task)


def test_doc_meta_parses_fields():
    """objectid、标题与页数都从 data JSON 里取。"""
    meta = cd.doc_meta(make_task(objectid="abc", name="讲义.doc", type=".doc", pagenum="9"))
    assert meta["objectid"] == "abc"
    assert meta["title"] == "讲义.doc"
    assert meta["suffix"] == ".doc"
    assert meta["pagenum"] == 9


def test_doc_meta_tolerates_bad_pagenum():
    """页数非法时归零而不是抛错。"""
    assert cd.doc_meta(make_task(objectid="abc", pagenum="x"))["pagenum"] == 0


def test_fetch_page_urls_sorted_by_page_number():
    """页面图按页码数字排序，而不是按字典序（10 应排在 2 之后）。"""
    html = """
    <img src="https://s3.cldisk.com/sv-w9/doc/a/b/c/oid/thumb/10.png">
    <img src="https://s3.cldisk.com/sv-w9/doc/a/b/c/oid/thumb/2.png">
    <img src="https://s3.cldisk.com/sv-w9/doc/a/b/c/oid/thumb/1.png">
    """
    urls = cd.fetch_page_urls(FakePage(html), "oid")
    assert [u.rsplit("/", 1)[-1] for u in urls] == ["1.png", "2.png", "10.png"]


def test_fetch_page_urls_dedup_same_page():
    """同一页出现多次时只保留一条。"""
    one = '<img src="https://s3.cldisk.com/sv-w9/doc/a/oid/thumb/1.png">'
    urls = cd.fetch_page_urls(FakePage(one * 3), "oid")
    assert len(urls) == 1


def test_fetch_page_urls_empty_when_no_image():
    """预览页没有页面图时返回空列表，由调用方跳过。"""
    assert cd.fetch_page_urls(FakePage("<html><body>空</body></html>"), "oid") == []


def test_parse_notes_json_plain():
    """标准 JSON 数组直接解析。"""
    raw = '[{"topic": "版本", "keywords": ["1.11.0"], "content": "安装 1.11.0"}]'
    items = cd._parse_notes_json(raw)
    assert items and items[0]["topic"] == "版本"


def test_parse_notes_json_with_code_fence():
    """模型把 JSON 包在代码块里时也能取出来。"""
    raw = '好的：\n```json\n[{"topic":"A","content":"B"}]\n```\n以上。'
    assert cd._parse_notes_json(raw)[0]["topic"] == "A"


def test_parse_notes_json_garbage_returns_empty():
    """不是 JSON 时返回空列表，交给规则切分兜底。"""
    assert cd._parse_notes_json("我觉得这个讲义讲得很好") == []


def test_parse_notes_json_salvages_truncated():
    """整体被截断时，仍能救回前面完整的对象。"""
    raw = (
        '[{"topic":"A","content":"甲"},'
        '{"topic":"B","content":"乙"},'
        '{"topic":"C","content":"被截断的内'
    )
    items = cd._parse_notes_json(raw)
    assert [i["topic"] for i in items] == ["A", "B"]


def test_parse_notes_json_skips_broken_item():
    """中间某条混进非法字符时，只丢那一条，其它照常救回。"""
    raw = (
        '[{"topic":"A","content":"甲"},'
        '{"topic":"B","content":"乙"内容坏了},'
        '{"topic":"C","content":"丙"}]'
    )
    items = cd._parse_notes_json(raw)
    assert [i["topic"] for i in items] == ["A", "C"]


def test_split_by_rule_keeps_config_tokens():
    """规则兜底把配置项名与数值抽成关键词，便于检索命中。"""
    text = "\n".join(
        [
            "a1.channels.c1.capacity = 1000",
            "a1.channels.c1.transactionCapacity = 100",
            "启动命令为 bin/flume-ng agent -n a1 -c conf -f conf/agent.conf",
        ]
    )
    notes = cd._split_by_rule("讲义", text)
    assert notes
    joined = " ".join(k for n in notes for k in n.keywords)
    assert "capacity" in joined


def test_split_by_rule_skips_short_block():
    """过短的片段不成条目。"""
    assert cd._split_by_rule("讲义", "标题") == []


def test_build_notes_rejects_layout_text(monkeypatch):
    """OCR 文本是版面坐标时直接返回空，不能把坐标抽成知识条目。"""
    called: list[int] = []

    def fake_post(url, payload, headers=None, timeout=0):
        """若被调用说明守卫失效，记录下来。

        Args:
            url: 请求地址。
            payload: 请求体。
            headers: 请求头。
            timeout: 超时秒数。

        Returns:
            dict: 模拟的接口响应。
        """
        called.append(1)
        return {"choices": [{"message": {"content": "[]"}}]}

    monkeypatch.setattr(cd.http_client, "post_json", fake_post)
    garbage = "\n".join(f"{100 + i},66,31,151,90" for i in range(20))
    doc = cd.DocText(
        chapter_id=1,
        chapter="任务一",
        objectid="oid",
        title="Sqoop核心原理与应用场景.pptx",
        page_count=13,
        text=garbage,
    )

    assert cd.build_notes(doc, None, api_key="k") == []
    assert called == []


def test_build_notes_uses_model_result(monkeypatch):
    """模型返回合法 JSON 时按模型结果建条目。"""

    def fake_post(url, payload, headers=None, timeout=0):
        """返回一条知识条目。

        Args:
            url: 请求地址。
            payload: 请求体。
            headers: 请求头。
            timeout: 超时秒数。

        Returns:
            dict: 模拟的接口响应。
        """
        return {
            "choices": [
                {
                    "message": {
                        "content": '[{"topic":"Channel 容量","keywords":["capacity"],'
                        '"content":"capacity 设为 1000"}]'
                    }
                }
            ]
        }

    monkeypatch.setattr(cd.http_client, "post_json", fake_post)
    doc = cd.DocText(
        chapter_id=1, chapter="任务四", objectid="oid", title="任务四讲义", page_count=1,
        text="a1.channels.c1.capacity = 1000。" * 5,
    )
    notes = cd.build_notes(doc, None, api_key="k")
    assert len(notes) == 1
    assert notes[0].topic == "Channel 容量"
    assert "1000" in notes[0].content


def test_build_notes_falls_back_on_failure(monkeypatch):
    """模型调用失败时退回规则切分，不返回空。"""

    def boom(*args, **kwargs):
        """模拟请求失败（与真实 http_client 一致抛 AppError）。

        Args:
            *args: 位置参数。
            **kwargs: 关键字参数。

        Raises:
            AppError: 总是抛出。
        """
        raise AppError("网络断了")

    monkeypatch.setattr(cd.http_client, "post_json", boom)
    doc = cd.DocText(
        chapter_id=1, chapter="", objectid="oid", title="讲义", page_count=1,
        text="capacity = 1000\n" * 20,
    )
    assert cd.build_notes(doc, None, api_key="k")


def test_merge_doc_dedup_by_objectid(tmp_path):
    """同一份讲义重复采集时不重复追加条目。"""
    store = cd.KnowledgeStore(course="c", course_id=1)
    doc = cd.DocText(
        chapter_id=1, chapter="", objectid="oid", title="讲义", page_count=1, text="正文"
    )
    note = CourseNote(topic="t", keywords=("k",), content="正文")
    assert cd.merge_doc(store, doc, [note]) == 1
    assert cd.merge_doc(store, doc, [note]) == 0
    assert len(store.notes) == 1 and len(store.docs) == 1


def test_save_and_load_store_roundtrip(tmp_path):
    """落盘后能原样读回，包含讲义原文与条目。"""
    target = tmp_path / "course_1.yaml"
    store = cd.KnowledgeStore(course="示例课程", course_id=1)
    store.docs.append(
        cd.DocText(
            chapter_id=11, chapter="任务四", objectid="oid", title="讲义", page_count=3,
            text="capacity = 1000",
        )
    )
    store.notes.append(CourseNote(topic="容量", keywords=("capacity",), content="capacity 为 1000"))
    cd.save_store(target, store)

    loaded = cd.load_store(target)
    assert loaded.course == "示例课程"
    assert loaded.course_id == 1
    assert loaded.docs[0].objectid == "oid"
    assert loaded.notes[0].content == "capacity 为 1000"


def test_load_store_missing_returns_empty(tmp_path):
    """文件不存在时返回空库而不是抛错。"""
    store = cd.load_store(tmp_path / "none.yaml")
    assert store.notes == [] and store.docs == []


def test_match_options_prefers_unique_lecture_evidence():
    """讲义里只出现 B 的文本时，直判 B，覆盖模型的 A。"""
    notes = CourseNotes(
        course="Flume",
        notes=(
            CourseNote(
                topic="单节点配置",
                keywords=("最大 Event 数量", "capacity"),
                content="a1.channels.c1.capacity = 1000（默认 100，此处调整为 1000）",
            ),
        ),
    )
    hit = notes.match_options(
        "本次配置文件中 Channel 的最大 Event 数量是",
        [("A", "100"), ("B", "1000"), ("C", "10000")],
    )
    assert hit is not None and hit[0] == "B"


def test_match_options_rejects_substring_hit():
    """选项 1000 只是 10000 的一部分时不算命中。"""
    notes = CourseNotes(
        course="Flume",
        notes=(
            CourseNote(
                topic="容量",
                keywords=("capacity",),
                content="capacity 最大值 10000",
            ),
        ),
    )
    assert notes.match_options("capacity 多少", [("A", "1000"), ("B", "2000")]) is None


def test_match_options_returns_none_when_multiple_hits():
    """两个选项都出现在讲义里时不直判，交回投票。"""
    notes = CourseNotes(
        course="Flume",
        notes=(
            CourseNote(
                topic="选型",
                keywords=("Channel",),
                content="Memory Channel 与 File Channel 的区别",
            ),
        ),
    )
    assert notes.match_options(
        "Channel 选型", [("A", "Memory Channel"), ("B", "File Channel")]
    ) is None


def test_match_options_ignores_short_option():
    """单字符选项没有区分度，不参与匹配。"""
    notes = CourseNotes(
        course="", notes=(CourseNote(topic="t", keywords=("题",), content="答案为 A"),)
    )
    assert notes.match_options("题", [("A", "A")]) is None
