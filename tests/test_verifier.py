"""四层归一化与一致性判定测试。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from config import AnswerConfig, load_synonyms  # noqa: E402
from models import PendingReason  # noqa: E402
from verifier import Verifier  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def verifier() -> Verifier:
    synonyms = load_synonyms(str(ROOT / "config" / "synonyms.yaml"))
    return Verifier(synonyms, AnswerConfig())


def test_judgement_synonyms(verifier):
    assert verifier.compare("对", "正确").matched
    assert verifier.compare("答案为错", "错误").matched


def test_option_set_order_irrelevant(verifier):
    assert verifier.compare("A#B", "B、A").matched


def test_punctuation_and_leading_hash(verifier):
    assert verifier.compare("#具有记忆能力 #能自动运行", "具有记忆能力、能够自动运行").matched


def test_conflict(verifier):
    result = verifier.compare("传输层", "网络层")
    assert not result.matched
    assert result.reason == PendingReason.CONFLICT


def test_single_failed(verifier):
    result = verifier.compare("传输层", None)
    assert result.reason == PendingReason.SINGLE_FAILED


def test_strict_mode():
    cfg = AnswerConfig(match_mode="strict")
    synonyms = load_synonyms(str(ROOT / "config" / "synonyms.yaml"))
    v = Verifier(synonyms, cfg)
    assert not v.compare("对", "正确").matched
