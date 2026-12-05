"""答案归一化与一致性判定（中等宽松度）。

负责把搜题接口和 LLM 两路返回的原始答案文本，按「判断题标准值 → 选项标记 →
标点分隔 → 同义实词」四层依次归一化，再比较两路是否一致。归一化的目的不是
追求文本相同，而是消除表述差异对判定的干扰，因此每一层都只做「不影响语义」
的替换。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from config import AnswerConfig
from logger import get
from models import PendingReason, VerifyResult

logger = get(__name__)


def _build_reverse_map(groups: dict[str, Iterable[str]]) -> dict[str, str]:
    """把「标准值 → 同义词列表」的配置展开成「小写变体 → 标准值」反查表。

    配置方向是便于人工维护的（一个标准值挂若干变体），但归一化时需要按任意
    变体查回标准值，故在建对象时一次性反转，避免每次比较都遍历嵌套列表。

    Args:
        groups: 形如 ``{"正确": ["对", "true"], ...}`` 的映射，值可为空。

    Returns:
        dict[str, str]: 键统一转小写、值保留原始标准写法的反查表。
    """
    mapping: dict[str, str] = {}
    for canonical, variants in (groups or {}).items():
        mapping[str(canonical).strip().lower()] = str(canonical).strip()
        for v in variants or []:
            key = str(v).strip()
            if key:
                mapping[key.lower()] = str(canonical).strip()
    return mapping


class Verifier:
    """封装四层归一化与两路答案一致性判定。

    实例化一次即可复用；所有映射表在 ``__init__`` 中预构建，``normalize`` 与
    ``compare`` 为纯计算，不做 IO，可安全地在多题之间重复调用。
    """

    def __init__(self, synonyms: dict[str, Any], cfg: AnswerConfig):
        """解析同义词配置并预置归一化所需的全部映射与排序结果。

        Args:
            synonyms: ``config/synonyms.yaml`` 解析后的字典，含 judgement、
                option、punctuation、synonyms、prefixes_to_remove 五段。
            cfg: 判定配置，其中 ``match_mode`` 决定 strict/medium/loose。

        Raises:
            AttributeError: 传入的 cfg 缺少 match_mode 时，在首次 compare 才会暴露。
        """
        self.cfg = cfg
        self.judgement = _build_reverse_map(synonyms.get("judgement", {}))
        self.options = _build_reverse_map(synonyms.get("option", {}))
        punctuation = synonyms.get("punctuation", {}) or {}
        self.separators = [str(s) for s in punctuation.get("separators", [])]
        self.strip_chars = str("".join(punctuation.get("strip_chars", [])))
        self.synonyms = _build_reverse_map(synonyms.get("synonyms", {}))
        # 前缀按长度降序排列，保证「答案为」先于「答案」匹配，否则会被短前缀
        # 截断后留下一个「为」字污染答案
        self.prefixes = sorted(
            (str(p) for p in synonyms.get("prefixes_to_remove", [])),
            key=len,
            reverse=True,
        )

    @staticmethod
    def _is_option_set(text: str) -> bool:
        """判断文本是否为 ``A|B|C`` 这类纯选项字母集合。

        用于区分「选项答案」与「填空/简答题的普通文本」，只有全部片段都是单个
        大写字母时才认定是选项集合。

        Args:
            text: 已按 ``|`` 拆分前的原始文本。

        Returns:
            bool: 非空且每个片段均为单个大写字母时返回 True。
        """
        parts = [p.strip() for p in text.split("|") if p.strip()]
        return bool(parts) and all(re.fullmatch(r"[A-Z]", p) for p in parts)

    def _strip_prefixes(self, text: str) -> str:
        """剥离答案前缀（如「答案是」「正确答案：」）。

        前缀表已在 ``__init__`` 中按长度降序排好，逐轮剥离可覆盖「答案」与
        「答案为」叠加出现的情况。

        Args:
            text: 待处理的答案文本。

        Returns:
            str: 去掉前缀并去除首尾空白后的文本。
        """
        for prefix in self.prefixes:
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
        return text

    def _judgement_layer(self, text: str) -> str:
        """把判断题的各种说法映射为标准值（对/错/正确/错误）。

        只对 ``|`` 分隔后的片段逐个查表，不改动片段内部文字。

        Args:
            text: 已切分过的答案文本。

        Returns:
            str: 片段逐一标准化后用 ``|`` 重新拼接的文本。
        """
        parts = [p.strip() for p in text.split("|") if p.strip()]
        return "|".join(self.judgement.get(p.lower(), p) for p in parts)

    def _option_layer(self, text: str) -> str:
        """把选项的各种写法（小写、带括号、文字描述）映射为选项字母。

        仅当全部片段都落在 A-Z 范围内时才排序去重，因为多选题的顺序无意义；
        若混有非字母片段（如填空题文本），则保持原顺序，避免误伤语义顺序。

        Args:
            text: 已切分过的答案文本。

        Returns:
            str: 选项字母按集合形式排序去重、或原顺序拼接后的文本。
        """
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if not parts:
            return text
        mapped: list[str] = []
        changed = False
        for part in parts:
            canonical = self.options.get(part.lower())
            if canonical and re.fullmatch(r"[A-Z]", canonical):
                changed = True
                mapped.append(canonical)
            else:
                mapped.append(part)
        if changed and all(re.fullmatch(r"[A-Z]", p) for p in mapped):
            return "|".join(sorted(set(mapped)))
        return "|".join(mapped)

    def _punctuation_layer(self, text: str) -> str:
        """统一分隔符并清理标点，把答案切成 ``|`` 连接的片段。

        ``#`` 是搜题接口多选题的原生分隔符，先转成 ``|`` 再统一处理其余分隔符，
        避免在后续层里出现两套分隔逻辑。

        Args:
            text: 任意写法的答案文本。

        Returns:
            str: 以 ``|`` 连接、已去标点且丢弃空片段的文本。
        """
        text = text.replace("#", "|")
        for sep in self.separators:
            text = text.replace(sep, "|")
        parts = [p.strip().strip(self.strip_chars).strip() for p in text.split("|")]
        return "|".join(p for p in parts if p)

    def _synonym_layer(self, text: str) -> str:
        """按同义实词表做词级替换，统一近义表述。

        长词优先替换，防止「不正确」被「正确」先命中而语义反转。

        Args:
            text: 已切分的答案文本。

        Returns:
            str: 同义词替换后用 ``|`` 拼接的文本。
        """
        pairs = sorted(self.synonyms.items(), key=lambda kv: len(kv[0]), reverse=True)
        parts = [p.strip() for p in text.split("|") if p.strip()]
        result: list[str] = []
        for part in parts:
            for source, target in pairs:
                part = part.replace(source, target)
            result.append(part)
        return "|".join(result)

    def normalize(self, answer: str | None) -> str:
        """按四层顺序把原始答案归一化为可比较的规范文本。

        顺序不可调换：前缀必须在标点清理前剥离（否则「答案为：」的冒号会被
        先切掉导致前缀失配），选项层在判断题层之后（判断题标准值可能被选项
        表再加工），同义词层放最后以免替换结果被前面几层误判。

        Args:
            answer: 单路查询返回的原始答案，可为 None。

        Returns:
            str: 归一化结果；输入为空或全空白时返回空串，调用方据此判定单路失败。
        """
        if not answer or not str(answer).strip():
            return ""
        text = str(answer).strip()
        text = self._strip_prefixes(text)
        text = self._punctuation_layer(text)
        text = self._judgement_layer(text)
        text = self._option_layer(text)
        text = self._synonym_layer(text)
        return text.strip("|")

    def compare(self, a: str | None, b: str | None) -> VerifyResult:
        """比较两路答案并给出判定结果与待定原因。

        strict 模式跳过归一化，仅去空格后全等；medium 模式归一化后全等；
        loose 模式在 medium 基础上允许 Jaccard 相似度不低于 0.6。任一单路
        为空都直接判为 SINGLE_FAILED，而不是 CONFLICT——前者是这次查询没拿到
        答案，后者是两路都拿到了但说法不一致，后续报告要区分这两类。

        Args:
            a: 搜题接口答案。
            b: LLM 答案。

        Returns:
            VerifyResult: 含是否一致、两侧归一化答案、采用答案与待定原因。
        """
        raw_a = "" if a is None else str(a).strip()
        raw_b = "" if b is None else str(b).strip()

        # strict 模式不做任何归一化，仅去空格后完全相等（SPEC 6.x）
        if self.cfg.match_mode == "strict":
            if not raw_a or not raw_b:
                return VerifyResult(False, raw_a, raw_b, None, PendingReason.SINGLE_FAILED)
            na, nb = raw_a, raw_b
            matched = na.replace(" ", "") == nb.replace(" ", "")
        else:
            na, nb = self.normalize(a), self.normalize(b)
            if not na or not nb:
                return VerifyResult(False, na, nb, None, PendingReason.SINGLE_FAILED)
            if self.cfg.match_mode == "loose":
                matched = na == nb or self._similarity(na, nb) >= 0.6
            else:
                matched = na == nb

        if matched:
            return VerifyResult(True, na, nb, raw_a)
        return VerifyResult(False, na, nb, None, PendingReason.CONFLICT)

    @staticmethod
    def _similarity(a: str, b: str) -> float:
        """用 Jaccard 系数衡量两段文本的字符集合重合度。

        只在 loose 模式使用。以字符集合而非编辑距离计算，是为了让语序差异
        不参与打分（中文短答案里语序常被接口改动）。

        Args:
            a: 归一化后的答案 A。
            b: 归一化后的答案 B。

        Returns:
            float: 交集除以并集，取值 0.0-1.0；任一为空返回 0.0。
        """
        sa, sb = set(a.replace("|", "")), set(b.replace("|", ""))
        if not sa or not sb:
            return 0.0
        return len(sa & sb) / len(sa | sb)
