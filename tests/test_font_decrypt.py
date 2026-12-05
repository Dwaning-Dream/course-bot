"""font-cxsecret 字体解密测试。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from font_decrypt import UNKNOWN_CHAR, DecodeResult, FontDecryptor, FontInfo  # noqa: E402

TABLE = ROOT / "data" / "cxsecret" / "table.json"
FIXTURE = ROOT / "data" / "cxsecret" / "cxsecret-ceramic.ttf"


@pytest.fixture
def decryptor() -> FontDecryptor:
    return FontDecryptor(str(TABLE))


@pytest.fixture
def font_info(decryptor) -> FontInfo:
    info = decryptor.analyze(FIXTURE.read_bytes())
    assert info is not None
    return info


def test_table_and_fixture_exist():
    assert TABLE.exists(), "glyph 对照表缺失"
    assert FIXTURE.exists(), "字体样本缺失"


def test_analyze_maps_all_31_chars(decryptor, font_info):
    assert font_info.mapped_count == 31
    assert font_info.unknown_count == 0
    assert len(font_info.encoded) == 31


def test_analyze_is_cached(decryptor):
    data = FIXTURE.read_bytes()
    a = decryptor.analyze(data)
    b = decryptor.analyze(data)
    assert a is b


def test_decode_fake_chars(decryptor, font_info):
    # 样本假字：吖=北 吢=为 吤=于 吥=的 吪=会 吰=国 吲=是
    result = decryptor.decode("吖吢吤", font_info)
    assert result.text == "北为于"
    assert result.status == "decoded"
    assert result.mapped_count == 3
    assert result.encoded_count == 3


def test_decode_preserves_plain_text(decryptor, font_info):
    result = decryptor.decode("普通文字abc，。123", font_info)
    assert result.text == "普通文字abc，。123"
    assert result.status == "plain"
    assert result.mapped_count == 0


def test_decode_mixed_text(decryptor, font_info):
    result = decryptor.decode("吥吢（abc）吤", font_info)
    assert result.text == "的为（abc）于"
    assert result.status == "decoded"
    assert result.encoded_count == 3


def test_decode_without_font_info(decryptor):
    result = decryptor.decode("吥吢吤", None)
    assert result.text == "吥吢吤"
    assert result.status == "plain"


def test_decode_empty_text(decryptor, font_info):
    assert decryptor.decode("", font_info).status == "plain"
    assert decryptor.decode(None, font_info).text == ""


def test_decode_reports_unknown(decryptor):
    # 构造一个映射表：只声明编码一个假字，但不给真字映射
    fake = FontInfo(
        sha256="fake", byte_length=0,
        encoded=frozenset({ord("吖")}), mapping={}, unknown=(ord("吖"),),
    )
    result = decryptor.decode("吖正常字", fake)
    assert result.status == "partial"
    assert result.text == UNKNOWN_CHAR + "正常字"
    assert result.unknown == ["吖"]


def test_extract_base64_from_css():
    css = '@font-face{font-family:"font-cxsecret";src:url("data:application/font-ttf;charset=utf-8;base64,AAEAAAAMAIAAAwBAQkFTRR==") format("truetype");}'
    assert FontDecryptor.extract_base64(css) == "AAEAAAAMAIAAAwBAQkFTRR=="


def test_font_from_base64_roundtrip():
    raw = FIXTURE.read_bytes()
    import base64
    b64 = base64.b64encode(raw).decode()
    assert FontDecryptor.font_from_base64(b64) == raw


def test_count_encoded(decryptor, font_info):
    assert FontDecryptor.count_encoded("吖吢普通", font_info) == 2
    assert FontDecryptor.count_encoded("普通", font_info) == 0
