"""免费额度模型池测试：错误分类、耗尽标记、自动切换与断点续采。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import course_docs as cd  # noqa: E402
import model_pool as mp  # noqa: E402
import ocr  # noqa: E402
from exceptions import HttpStatusError, QuotaExhaustedError  # noqa: E402


class FakeResp:
    """模拟 requests 响应，只实现 OCR 链路用到的字段。"""

    def __init__(self, status_code: int, payload: dict) -> None:
        """保存状态码与响应体。

        Args:
            status_code: HTTP 状态码。
            payload: 响应 JSON。

        Returns:
            None
        """
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self) -> dict:
        """返回响应体。

        Returns:
            dict: 构造时传入的 payload。
        """
        return self._payload


@pytest.fixture()
def state_file(tmp_path, monkeypatch):
    """把额度状态文件隔离到临时目录，避免污染真实 data/。"""
    path = tmp_path / "quota.json"
    monkeypatch.setenv(mp.STATE_ENV, str(path))
    return path


@pytest.fixture()
def checkpoint_file(tmp_path, monkeypatch):
    """把采集断点隔离到临时目录。"""
    path = tmp_path / "checkpoint.json"
    monkeypatch.setenv("COLLECT_CHECKPOINT", str(path))
    return path


@pytest.mark.parametrize(
    "status,body,want",
    [
        (403, '{"code":"AllocationQuota.FreeTierOnly","message":"free tier exhausted"}', "quota"),
        (403, '{"error":{"code":"Arrearage","message":"account in arrears"}}', "quota"),
        (400, '{"code":"QuotaExhausted","message":"no quota left"}', "quota"),
        (429, '{"code":"Throttling","message":"rate limit exceeded"}', "other"),
        (401, '{"code":"InvalidApiKey","message":"Invalid API-key provided."}', "auth"),
        (403, '{"code":"AccessDenied","message":"no permission"}', "auth"),
        (400, '{"code":"InvalidParameter","message":"bad image"}', "other"),
        (500, "internal server error", "other"),
    ],
)
def test_classify_error(status, body, want):
    """额度 / 鉴权 / 普通失败要能区分，限流不能被误判成额度耗尽。"""
    assert mp.classify_error(status, body) == want


def test_mark_exhausted_persists_across_load(state_file):
    """标记后必须落盘，进程重启才知道这个模型不能再用。"""
    mp.mark_exhausted("qwen-vl-ocr", "free tier exhausted")
    state = mp.load_state()
    assert "qwen-vl-ocr" in state.exhausted
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert "qwen-vl-ocr" in saved["exhausted"]


def test_mark_counts_repeated_hits(state_file):
    """同一模型反复命中要累计次数，便于判断是不是被限流误伤。"""
    mp.mark_exhausted("m1", "quota")
    mp.mark_exhausted("m1", "quota")
    assert mp.load_state().exhausted["m1"]["hits"] == 2


def test_pick_models_skips_exhausted_and_dedupes():
    """已耗尽模型剔除，显式指定的模型排最前且不重复。"""
    state = mp.QuotaState()
    state.mark("qwen-vl-ocr")
    got = mp.pick_models(
        ["qwen3.5-ocr", ""],
        state=state,
        chain=["qwen-vl-ocr", "qwen3.5-ocr", "qwen3.8-omni-flash"],
    )
    assert got == ["qwen3.5-ocr", "qwen3.8-omni-flash"]


def test_all_exhausted_requires_non_empty_chain():
    """空链不算「全部耗尽」，否则会凭空抛中断异常。"""
    state = mp.QuotaState({"a": {}, "b": {}})
    assert state.all_exhausted(["a", "b"])
    assert not state.all_exhausted(["a", "c"])
    assert not state.all_exhausted([])


def test_load_state_tolerates_broken_file(state_file):
    """状态文件损坏时按空状态处理，不能拦住采集启动。"""
    state_file.write_text("{not json", encoding="utf-8")
    assert mp.load_state().exhausted == {}


def test_reset_clears_single_model(state_file):
    """--reset-quota 只清指定模型或全部，不能顺带抹掉别的记录。"""
    mp.mark_exhausted("a", "x")
    mp.mark_exhausted("b", "y")
    mp.reset(model="a")
    assert set(mp.load_state().exhausted) == {"b"}
    mp.reset()
    assert mp.load_state().exhausted == {}


def test_ocr_switches_model_on_quota(state_file, monkeypatch):
    """第一个模型额度耗尽时自动切下一个，并把它永久标记。"""
    calls: list[str] = []

    def fake_post(url, json=None, headers=None, timeout=0):
        name = (json or {}).get("model", "")
        calls.append(name)
        if len(calls) == 1:
            return FakeResp(
                403,
                {"code": "AllocationQuota.FreeTierOnly", "message": "free tier exhausted"},
            )
        return FakeResp(200, {"choices": [{"message": {"content": "讲义正文"}}]})

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    text = ocr.ocr_image(b"img", api_key="k")

    assert text == "讲义正文"
    assert len(calls) == 2, calls
    assert calls[0] in mp.load_state().exhausted


@pytest.mark.parametrize(
    "text,want",
    [
        ("896,66,31,151,90\n498,412,47,191,90\n498,514,95,307,90", True),
        ("<|ref|>text<|/ref|><|det|>[[100,200,300,400]]<|/det|>", True),
        ('{"bbox": [1, 2, 3, 4], "text": "x"}', True),
        ("100,200,300,400", True),  # 纯坐标单行也判为版面输出，宁可丢一页也不写垃圾
        ("a1.channels.c1.capacity = 1000", False),  # 含数字的配置行不能误杀
        ("Sqoop 的全称是 SQL-to-Hadoop", False),
        ("a1.sources.r1.type = spooldir\na1.sources.r1.spoolDir = /tmp/flume", False),
        ("", False),
    ],
)
def test_looks_like_layout(text, want):
    """坐标输出要能识别，正常命令行/配置文本不能被误判。"""
    assert ocr.looks_like_layout(text) is want


def test_ocr_rejects_layout_output_and_falls_back(state_file, monkeypatch):
    """某模型返回版面坐标时必须当失败换下一个，不能把它当正文写进知识库。"""
    calls: list[str] = []

    def fake_post(url, json=None, headers=None, timeout=0):
        name = (json or {}).get("model", "")
        calls.append(name)
        if len(calls) == 1:
            return FakeResp(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": "896,66,31,151,90\n498,412,47,191,90\n498,514,95,307,90"
                            }
                        }
                    ]
                },
            )
        return FakeResp(200, {"choices": [{"message": {"content": "Sqoop 是数据迁移工具"}}]})

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    text = ocr.ocr_image(b"img", api_key="k")

    assert text == "Sqoop 是数据迁移工具"
    assert len(calls) == 2, calls
    # 版面输出属普通失败，不能拉黑模型——它下一张图可能表现正常
    assert mp.load_state().exhausted == {}


def test_ocr_all_layout_output_returns_empty(state_file, monkeypatch):
    """整条链都只返回坐标时，结果是空串（让该页跳过），而不是坐标正文。"""

    def fake_post(url, json=None, headers=None, timeout=0):
        return FakeResp(
            200,
            {"choices": [{"message": {"content": "100,200,300,400,90\n500,600,700,800,90"}}]},
        )

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    assert ocr.ocr_image(b"img", api_key="k") == ""
    assert mp.load_state().exhausted == {}


def test_ocr_url_retries_download(state_file, monkeypatch):
    """CDN 偶发 SSL EOF 时要退避重试，不能一次失败就丢页。"""
    import requests as real_requests

    attempts: list[int] = []

    class BadResp:
        """模拟下载成功的最小响应。"""

        status_code = 200
        content = b"img-bytes"
        headers = {"Content-Type": "image/png"}

    def fake_get(url, timeout=0):
        attempts.append(1)
        if len(attempts) < 3:
            raise real_requests.RequestException("SSL: UNEXPECTED_EOF_WHILE_READING")
        return BadResp()

    monkeypatch.setattr(ocr.requests, "get", fake_get)
    monkeypatch.setattr(ocr.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        ocr,
        "ocr_image",
        lambda data, **kwargs: f"识别成功{len(data)}",
    )

    assert ocr.ocr_url("http://cdn/1.png") == "识别成功9"
    assert len(attempts) == 3


def test_ocr_url_gives_up_after_retries(monkeypatch):
    """重试耗尽后返回空串，并保证只尝试约定的次数。"""
    import requests as real_requests

    attempts: list[int] = []

    def fake_get(url, timeout=0):
        attempts.append(1)
        raise real_requests.RequestException("boom")

    monkeypatch.setattr(ocr.requests, "get", fake_get)
    monkeypatch.setattr(ocr.time, "sleep", lambda s: None)

    assert ocr.ocr_url("http://cdn/1.png") == ""
    assert len(attempts) == ocr.DOWNLOAD_ATTEMPTS


def test_ocr_raises_when_all_models_exhausted(state_file, monkeypatch):
    """整条链都额度耗尽时必须抛中断异常，而不是静默返回空串。"""

    def fake_post(url, json=None, headers=None, timeout=0):
        return FakeResp(403, {"code": "Arrearage", "message": "account in arrears"})

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    with pytest.raises(QuotaExhaustedError) as exc:
        ocr.ocr_image(b"img", api_key="k")
    assert exc.value.models


def test_ocr_normal_failure_does_not_blacklist(state_file, monkeypatch):
    """参数错误属普通失败：不能标记耗尽，否则会白白跳过还能用的模型。"""

    def fake_post(url, json=None, headers=None, timeout=0):
        return FakeResp(400, {"code": "InvalidParameter", "message": "bad image"})

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    assert ocr.ocr_image(b"img", api_key="k") == ""
    assert mp.load_state().exhausted == {}


def test_ocr_auth_error_raises_http_error(state_file, monkeypatch):
    """Key 无效时换模型没用，应直接抛出便于上层停止。"""

    def fake_post(url, json=None, headers=None, timeout=0):
        return FakeResp(401, {"code": "InvalidApiKey", "message": "invalid key"})

    monkeypatch.setattr(ocr.requests, "post", fake_post)
    with pytest.raises(HttpStatusError):
        ocr.ocr_image(b"img", api_key="k")


def _task(objectid: str = "oid1", pages: int = 3) -> dict:
    """构造一个最小可用的文档任务点。

    Args:
        objectid: 文档对象 id。
        pages: 声明页数。

    Returns:
        dict: 含 data JSON 的任务点字典。
    """
    return {
        "title": "讲义A",
        "data": {"objectid": objectid, "pagenum": pages, "name": "讲义A"},
    }


def test_read_document_writes_checkpoint_on_quota(checkpoint_file, monkeypatch):
    """第 2 页额度耗尽时，断点要记下已识别的第 1 页与下一页页码。"""
    monkeypatch.setattr(
        cd, "fetch_page_urls", lambda page, oid, timeout_ms=60000: ["u1", "u2", "u3"]
    )

    def fake_ocr(url, model="", **kwargs):
        if url == "u2":
            raise QuotaExhaustedError("额度耗尽", models=["qwen-vl-ocr"])
        return "第" + url[-1] + "页"

    monkeypatch.setattr(cd.ocr, "ocr_url", fake_ocr)
    with pytest.raises(QuotaExhaustedError):
        cd.read_document(None, _task(), chapter_id=11, course_id=22)

    cp = cd.load_checkpoint()
    assert cp["objectid"] == "oid1"
    assert cp["next_page"] == 2
    assert cp["chunks"] == ["第1页"]
    assert cp["course_id"] == 22
    assert cp["chapter_id"] == 11


def test_read_document_resumes_from_checkpoint(checkpoint_file, monkeypatch):
    """重跑时跳过已识别页，只 OCR 剩下的，且拼出来的正文仍完整。"""
    cd.save_checkpoint(
        {"objectid": "oid1", "next_page": 2, "chunks": ["第1页"], "page_total": 3}
    )
    monkeypatch.setattr(
        cd, "fetch_page_urls", lambda page, oid, timeout_ms=60000: ["u1", "u2", "u3"]
    )
    seen: list[str] = []

    def fake_ocr(url, model="", **kwargs):
        seen.append(url)
        return "第" + url[-1] + "页"

    monkeypatch.setattr(cd.ocr, "ocr_url", fake_ocr)
    doc = cd.read_document(None, _task())

    assert seen == ["u2", "u3"]
    assert doc is not None
    assert doc.text == "第1页\n\n第2页\n\n第3页"


def test_checkpoint_only_resumes_matching_document(checkpoint_file, monkeypatch):
    """断点属于别的文档时不得套用，否则会把两份讲义的文本拼在一起。"""
    cd.save_checkpoint({"objectid": "other", "next_page": 3, "chunks": ["别人的"]})
    monkeypatch.setattr(
        cd, "fetch_page_urls", lambda page, oid, timeout_ms=60000: ["u1"]
    )
    monkeypatch.setattr(cd.ocr, "ocr_url", lambda url, model="", **k: "本页内容")

    doc = cd.read_document(None, _task())

    assert doc is not None
    assert "别人的" not in doc.text


def test_clear_checkpoint_respects_objectid(checkpoint_file):
    """只清属于该文档的断点，避免误删另一份文档的进度。"""
    cd.save_checkpoint({"objectid": "oid1", "next_page": 2, "chunks": []})
    cd.clear_checkpoint("other")
    assert cd.load_checkpoint().get("objectid") == "oid1"
    cd.clear_checkpoint("oid1")
    assert cd.load_checkpoint() == {}
