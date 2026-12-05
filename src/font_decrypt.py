"""学习通 font-cxsecret 字体解密。

部分课程把题干/选项的汉字替换为「假字符」，再用页面内嵌字体渲染回真字。
DOM 的 textContent 是乱码，必须先解密才能送搜题接口与 LLM 双路查询。

算法（与 dsh-xuexi/decode.mjs 对齐，已在 cxsecret-ceramic.ttf 样本上 31/31 验证）：
1. 解析 TTF 的 cmap/glyf，找出字体实际编码的字符（假字符）
2. 对假字符取 Typr.U.glyphToPath 等价的 {cmds, crds} 路径
3. JSON.stringify 后 MD5，取第 25-32 位（hex[24:]）作为 key
4. 查 glyph→Unicode 对照表得到真字
5. 只替换字体声明编码的字符，其余原样保留

许可提示：对照表 table.json 的原始出处与再分发许可未最终确认，
仅用于本地个人工具；商用前需替换为 OFL 参考字体自行生成的表。
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from logger import get

logger = get(__name__)

# CJK 基本区，与参考实现一致（19968=0x4E00, 40870=0x9FA6）
CJK_START = 19968
CJK_END = 40870

# 默认对照表位置（相对项目根）
DEFAULT_TABLE_PATH = "data/cxsecret/table.json"

# 占位符：字体声明编码但对照表缺失的字符
UNKNOWN_CHAR = "\ufffd"


@dataclass(frozen=True)
class FontInfo:
    """单个加密字体的分析结果。"""

    sha256: str
    byte_length: int
    encoded: frozenset[int] = field(repr=False)
    mapping: dict[int, int] = field(repr=False)
    unknown: tuple[int, ...] = field(repr=False)

    @property
    def mapped_count(self) -> int:
        """返回该字体中已成功对上真字的字符数量。

        Returns:
            int: 明文映射的字符个数，用于日志与命中率统计。
        """
        return len(self.mapping)

    @property
    def unknown_count(self) -> int:
        """返回字体声明编码但对照表里查不到真字的字符数量。

        Returns:
            int: 未知字符个数，大于 0 说明对照表覆盖不全。
        """
        return len(self.unknown)


@dataclass
class DecodeResult:
    """decode 的输出，带状态与未知字符清单。"""

    text: str
    status: str  # plain / decoded / partial / failed
    unknown: list[str] = field(default_factory=list)
    mapped_count: int = 0
    encoded_count: int = 0


class FontDecryptor:
    """字体解密器。按字体 sha256 缓存分析结果，避免同字体重复解析。"""

    def __init__(self, table_path: str = DEFAULT_TABLE_PATH):
        """加载 glyph 对照表并初始化分析缓存。

        对照表缺失或损坏时不让构造失败，而是把 table 置空并告警：加密字体并非
        每门课都有，缺表时整条解密链路应退化为「原样返回文本」，不应阻断刷课。

        Args:
            table_path: 对照表 JSON 路径，默认为项目内的 data/cxsecret/table.json。

        Returns:
            None: 构造函数无返回值。

        Raises:
            OSError: 仅在打开文件时抛出非受控异常（已捕获常见 IO 错误）。
        """
        p = Path(table_path)
        if not p.is_absolute():
            # 相对路径一律按项目根解析：脚本可能从任意工作目录启动，用裸相对
            # 路径会在别的目录下静默变成「对照表不存在」，导致所有题干以乱码
            # 送搜题——解密失效却不报错，最难排查。
            p = Path(__file__).resolve().parents[1] / p
        if not p.exists():
            logger.warning("glyph 对照表不存在：%s，解密功能不可用", p)
            self.table: dict[str, int] = {}
        else:
            try:
                with p.open("r", encoding="utf-8") as f:
                    self.table = json.load(f)
                logger.info("glyph 对照表加载完成：%d 条", len(self.table))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("glyph 对照表读取失败（%s），解密功能不可用", exc)
                self.table = {}
        self._cache: dict[str, FontInfo | None] = {}

    # ---------- 字体提取 ----------

    @staticmethod
    def extract_base64(css: str) -> str | None:
        """从 style#cxSecretStyle 的 CSS 文本里提取 base64 字体数据。

        兼容 data:font/ttf;base64,xxx / data:application/font-ttf;base64,xxx
        以及裸 base64（CSS 里直接写 url("...")）。
        """
        if not css:
            return None
        m = re.search(r"data:(?:application/)?font[^,]*?;base64,([A-Za-z0-9+/=\s]+)", css, re.I)
        if m:
            return re.sub(r"\s+", "", m.group(1))
        m = re.search(r"url\(\s*['\"]?([A-Za-z0-9+/=]{100,})['\"]?\s*\)", css)
        return m.group(1) if m else None

    @staticmethod
    def font_from_base64(b64: str) -> bytes | None:
        """把 base64 字体文本解码为字节串。

        Args:
            b64: 已从 CSS 中提取出的 base64 片段，可含换行与空格。

        Returns:
            bytes | None: 解码成功返回字体字节；输入为空或解码异常返回 None。

        Raises:
            None: 内部已捕获所有解码异常并记录告警。
        """
        if not b64:
            return None
        try:
            return base64.b64decode(re.sub(r"\s+", "", b64), validate=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("base64 字体解码失败：%s", exc)
            return None

    # ---------- 字体分析 ----------

    def analyze(self, font_bytes: bytes | bytearray | None) -> FontInfo | None:
        """解析加密字体，建立 假字符→真字 映射。无字体或解析失败返回 None。"""
        if not font_bytes:
            return None
        buf = bytes(font_bytes)
        sha = hashlib.sha256(buf).hexdigest()
        if sha in self._cache:
            return self._cache[sha]

        info = self._analyze_uncached(buf, sha)
        self._cache[sha] = info
        return info

    def _analyze_uncached(self, buf: bytes, sha: str) -> FontInfo | None:
        """真正执行字体解析的路径（不含缓存查询）。

        只处理 CJK 基本区内、且字形非空的编码点：字体里大量字符是空轮廓占位，
        它们不参与 Typr 路径哈希（参考实现 codeToGlyph 同样返回 0），纳入只会
        制造无意义的 unknown 噪声。

        Args:
            buf: 字体文件字节。
            sha: 该字节串的 sha256，写入 FontInfo 供上层按字体去重。

        Returns:
            FontInfo | None: 解析成功返回分析结果；无对照表、fonttools 缺失、
            或字体为 CFF 轮廓（无 glyf 表，与哈希算法不兼容）时返回 None。
        """
        if not self.table:
            logger.warning("对照表为空，跳过字体解析")
            return None
        try:
            from fontTools.ttLib import TTFont
        except ImportError:
            logger.error("fonttools 未安装，无法解析加密字体：pip install fonttools")
            return None

        try:
            font = TTFont(__import__("io").BytesIO(buf), fontNumber=0, lazy=True)
            cmap = font.getBestCmap() or {}
            glyf = font["glyf"] if "glyf" in font else None
            has_cff = "CFF " in font
        except Exception as exc:  # noqa: BLE001
            logger.warning("字体解析失败（%s），按未加密处理", exc)
            return None

        if glyf is None:
            if has_cff:
                logger.warning("CFF 字体暂不支持字体解密，按未加密处理")
            return None

        encoded: set[int] = set()
        mapping: dict[int, int] = {}
        unknown: list[int] = []

        # 只对 CJK 区里的、字体确实声明编码的字符建映射
        for cp, gname in cmap.items():
            if not (CJK_START <= cp < CJK_END):
                continue
            if gname not in glyf:
                continue
            glyph = glyf[gname]
            if glyph.numberOfContours == 0:
                continue  # 空字形，Typr 的 codeToGlyph 也返回 0

            path = self._glyph_path(glyph, glyf)
            if not path["cmds"]:
                continue
            encoded.add(cp)

            # JSON.stringify 等价：无空格、键序 cmds 后 crds
            serialized = json.dumps(path, separators=(",", ":"), ensure_ascii=False)
            key = hashlib.md5(serialized.encode("utf-8")).hexdigest()[24:]
            real = self.table.get(key)
            if isinstance(real, int):
                mapping[cp] = real
            else:
                unknown.append(cp)

        info = FontInfo(
            sha256=sha,
            byte_length=len(buf),
            encoded=frozenset(encoded),
            mapping=mapping,
            unknown=tuple(unknown),
        )
        logger.info(
            "字体分析完成：sha256=%s 字节=%d 编码字符=%d 已映射=%d 未知=%d",
            sha[:12], len(buf), len(encoded), len(mapping), len(unknown),
        )
        return info

    # ---------- Typr 路径复现 ----------

    @classmethod
    def _glyph_path(cls, glyph: Any, glyf: Any) -> dict[str, list[Any]]:
        """复现 Typr.U.glyphToPath 的 {cmds, crds} 输出。

        fontTools 的 SimpleGlyph.coordinates/flags/endPtsOfContours 与 Typr
        的 xs/ys/flags/endPts 一一对应；复合字形递归后按变换矩阵展开。
        """
        cmds: list[str] = []
        crds: list[int | float] = []
        cls._draw_glyph(glyph, glyf, cmds, crds, set())
        return {"cmds": cmds, "crds": crds}

    @classmethod
    def _draw_glyph(
        cls, glyph: Any, glyf: Any,
        cmds: list[str], crds: list[int | float], visiting: set[str],
    ) -> None:
        """递归把一个字形（含复合字形的所有分量）的轮廓写入 cmds/crds。

        复合字形需要按分量的变换矩阵展开坐标后再平铺进同一组 cmds，因为 Typr
        的 glyphToPath 输出的是「一个字形一条平铺路径」，不做嵌套表示。

        Args:
            glyph: fontTools 的字形对象，简单字形或复合字形。
            glyf: 字体的 glyf 表，用于按名字取子字形。
            cmds: 累计的绘图指令列表（M/L/Q/Z），原地追加。
            crds: 累计的坐标列表，与 cmds 一一对应，原地追加。
            visiting: 当前递归路径上已访问的字形名，用于阻断循环引用的复合字形。

        Returns:
            None: 结果通过 cmds 与 crds 原地返回。
        """
        name = glyph.get("name") if hasattr(glyph, "get") else None
        if name and name in visiting:
            return  # 防止复合字形循环引用
        if name:
            visiting = visiting | {name}

        if getattr(glyph, "numberOfContours", 0) > 0:
            cls._simple_glyph(glyph, cmds, crds)
        elif getattr(glyph, "isComposite", lambda: False)():
            for component in glyph.components:
                child_name = component.glyphName
                if child_name not in glyf:
                    continue
                child_cmds: list[str] = []
                child_crds: list[int | float] = []
                cls._draw_glyph(glyf[child_name], glyf, child_cmds, child_crds, visiting)
                # fontTools transform: (xx, xy, yx, yy, dx, dy)
                a, b, c, d, tx, ty = component.getComponentInfo()[1][:6]
                for i in range(0, len(child_crds), 2):
                    x, y = child_crds[i], child_crds[i + 1]
                    crds.append(x * a + y * b + tx)
                    crds.append(x * c + y * d + ty)
                cmds.extend(child_cmds)

    @staticmethod
    def _simple_glyph(glyph: Any, cmds: list[str], crds: list[int | float]) -> None:
        """把简单字形（TrueType 二次贝塞尔）逐点翻译成 M/L/Q/Z 指令。

        逐行对照 Typr.U.glyphToPath 的原始实现：起点用控制点中点、非 on-curve
        点用 1/4 中点插值，坐标一律取整（``// 2``），因为只有与 JS 端完全一致的
        整数坐标才能算出相同的 MD5。

        Args:
            glyph: 简单字形，需带 coordinates/flags/endPtsOfContours。
            cmds: 绘图指令列表，原地追加。
            crds: 坐标列表，原地追加。

        Returns:
            None: 结果通过 cmds 与 crds 原地返回。
        """
        coords = glyph.coordinates
        flags = glyph.flags
        ends = glyph.endPtsOfContours
        xs = [coords[i][0] for i in range(len(coords))]
        ys = [coords[i][1] for i in range(len(coords))]

        for c in range(len(ends)):
            i0 = 0 if c == 0 else ends[c - 1] + 1
            il = ends[c]
            for i in range(i0, il + 1):
                pr = il if i == i0 else i - 1
                nx = i0 if i == il else i + 1
                on = bool(flags[i] & 1)
                pr_on = bool(flags[pr] & 1)
                nx_on = bool(flags[nx] & 1)
                x, y = xs[i], ys[i]

                if i == i0:
                    if on:
                        if pr_on:
                            cmds.append("M"); crds.extend([xs[pr], ys[pr]])
                        else:
                            cmds.append("M"); crds.extend([x, y])
                            continue  # 参考实现在此 continue，末尾统一 CurveTo
                    else:
                        if pr_on:
                            cmds.append("M"); crds.extend([xs[pr], ys[pr]])
                        else:
                            cmds.append("M")
                            crds.extend([(xs[pr] + x) // 2, (ys[pr] + y) // 2])

                if on:
                    if pr_on:
                        cmds.append("L"); crds.extend([x, y])
                else:
                    if nx_on:
                        cmds.append("Q"); crds.extend([x, y, xs[nx], ys[nx]])
                    else:
                        cmds.append("Q")
                        crds.extend([x, y, (x + xs[nx]) // 2, (y + ys[nx]) // 2])
            cmds.append("Z")

    # ---------- 文本替换 ----------

    def decode(self, text: str | None, info: FontInfo | None) -> DecodeResult:
        """只替换字体声明编码的字符；标点、英文、普通汉字原样保留。"""
        if text is None:
            return DecodeResult("", "plain")
        if not text:
            return DecodeResult(text, "plain")
        if not info:
            return DecodeResult(text, "plain")

        out: list[str] = []
        unknown: list[str] = []
        mapped = 0
        encoded = 0
        for ch in text:
            cp = ord(ch)
            if cp in info.mapping:
                out.append(chr(info.mapping[cp]))
                mapped += 1
                encoded += 1
            elif cp in info.encoded:
                out.append(UNKNOWN_CHAR)
                unknown.append(ch)
                encoded += 1
            else:
                out.append(ch)

        result_text = "".join(out)
        if unknown:
            status = "partial"
            logger.warning("字体解密存在未知字符：%d 个 -> %s", len(unknown), "".join(unknown[:20]))
        elif encoded:
            status = "decoded"
        else:
            status = "plain"
        return DecodeResult(
            text=result_text,
            status=status,
            unknown=unknown,
            mapped_count=mapped,
            encoded_count=encoded,
        )

    def decode_with_font(self, text: str | None, font_bytes: bytes | None) -> DecodeResult:
        """便捷方法：给一段文本和字体字节，直接返回解密结果。"""
        return self.decode(text, self.analyze(font_bytes))

    @staticmethod
    def count_encoded(text: str | None, info: FontInfo | None) -> int:
        """统计文本中有多少字符属于该字体的编码范围。

        用于判断一段文本是否值得走解密：命中数为 0 说明不是加密文本，可跳过
        解析开销。

        Args:
            text: 待统计的文本。
            info: 字体分析结果，为 None 时直接返回 0。

        Returns:
            int: 落在 ``info.encoded`` 内的字符个数。
        """
        if not text or not info:
            return 0
        return sum(1 for ch in text if ord(ch) in info.encoded)
