"""用 OFL 参考字体生成学习通 font-cxsecret 对照表。

背景
----
学习通加密字体本质是「思源黑体 CN Normal v1.000」的字形，被重新挂到随机码位上。
对照表的 key 是字形轮廓路径的 MD5，因此**必须用与学习通同款字体的字形**才能命中。
思源黑体本身是 SIL OFL 授权，用它自行生成对照表可彻底解决 table.json 的许可问题。

用法
----
参数见 --help。TTC 会自动挑选 CN Normal 字重；也可用 --font-number 指定索引。

算法与 src/font_decrypt.py 保持一致：直接复用 FontDecryptor._glyph_path，
避免两处实现漂移。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from font_decrypt import CJK_END, CJK_START, FontDecryptor  # noqa: E402


def load_font(path: Path, font_number: int | None):
    """打开 TTF/OTF/TTC。TTC 未指定索引时自动挑选 CN Normal。"""
    from fontTools.ttLib import TTCollection, TTFont

    if path.suffix.lower() in (".ttc", ".otc"):
        collection = TTCollection(str(path), lazy=True)
        if font_number is not None:
            if not 0 <= font_number < len(collection.fonts):
                raise SystemExit(f"font-number 越界：{font_number}，共 {len(collection.fonts)} 个字体")
            font = collection.fonts[font_number]
            print(f"TTC 共 {len(collection.fonts)} 个字体，使用索引 {font_number}")
        else:
            font = None
            for idx, candidate in enumerate(collection.fonts):
                name4 = candidate["name"].getDebugName(4) or ""
                name6 = candidate["name"].getDebugName(6) or ""
                if "CN Normal" in name4 or "CN-Normal" in name6:
                    font = candidate
                    print(f"TTC 选中索引 {idx}：{name4} / {name6}")
                    break
            if font is None:
                raise SystemExit("TTC 中未找到 CN Normal，请用 --font-number 手动指定索引")
    else:
        font = TTFont(str(path), lazy=True)

    name4 = font["name"].getDebugName(4) or "?"
    name5 = font["name"].getDebugName(5) or "?"
    print(f"参考字体：{name4} | {name5}")
    return font


def build_table(font) -> tuple[dict[str, int], dict]:
    """构建 glyph 路径哈希 → Unicode 对照表。"""
    cmap = font.getBestCmap() or {}
    glyf = font["glyf"] if "glyf" in font else None
    if glyf is None:
        raise SystemExit("参考字体没有 glyf 表（CFF/OTF 轮廓暂不支持，请用 TTF 版本）")

    table: dict[str, int] = {}
    conflicts: dict[str, list[int]] = {}
    skipped_empty = 0
    total = 0

    for cp, gname in sorted(cmap.items()):
        if not (CJK_START <= cp < CJK_END):
            continue
        if gname not in glyf:
            continue
        glyph = glyf[gname]
        try:
            if glyph.numberOfContours == 0:
                skipped_empty += 1
                continue
            path = FontDecryptor._glyph_path(glyph, glyf)
        except Exception:
            continue
        if not path["cmds"]:
            skipped_empty += 1
            continue

        serialized = json.dumps(path, separators=(",", ":"), ensure_ascii=False)
        key = hashlib.md5(serialized.encode("utf-8")).hexdigest()[24:]
        total += 1
        if key in table and table[key] != cp:
            conflicts.setdefault(key, [table[key]]).append(cp)
            # 保留码位较小的（更可能是常用字）
            if cp < table[key]:
                table[key] = cp
        else:
            table[key] = cp

    stats = {
        "entries": len(table),
        "cjk_scanned": total,
        "skipped_empty": skipped_empty,
        "conflict_keys": len(conflicts),
        "conflict_detail": {k: v[:6] for k, v in list(conflicts.items())[:20]},
    }
    return table, stats


def verify(sample_path: Path, table: dict[str, int], compare_path: Path | None) -> None:
    """用真实加密字体样本验证命中率。"""
    from fontTools.ttLib import TTFont

    sample = TTFont(str(sample_path), lazy=True)
    cmap = sample.getBestCmap() or {}
    glyf = sample["glyf"]

    hit = 0
    miss = []
    decoded_chars = []
    for cp, gname in sorted(cmap.items()):
        if not (CJK_START <= cp < CJK_END) or gname not in glyf:
            continue
        glyph = glyf[gname]
        if glyph.numberOfContours == 0:
            continue
        path = FontDecryptor._glyph_path(glyph, glyf)
        if not path["cmds"]:
            continue
        serialized = json.dumps(path, separators=(",", ":"), ensure_ascii=False)
        key = hashlib.md5(serialized.encode("utf-8")).hexdigest()[24:]
        real = table.get(key)
        if isinstance(real, int):
            hit += 1
            decoded_chars.append(chr(real))
        else:
            miss.append(chr(cp))

    total = hit + len(miss)
    rate = (hit / total * 100) if total else 0.0
    print("\n=== 新表验证 ===")
    print(f"样本 {sample_path.name}：命中 {hit}/{total}（{rate:.1f}%）")
    print(f"解出文字：{''.join(decoded_chars)}")
    if miss:
        print(f"未命中字符（{len(miss)}）：{''.join(miss[:30])}")

    if compare_path and compare_path.exists():
        old = json.loads(compare_path.read_text(encoding="utf-8"))
        old_hit = 0
        for cp, gname in sorted(cmap.items()):
            if not (CJK_START <= cp < CJK_END) or gname not in glyf:
                continue
            glyph = glyf[gname]
            if glyph.numberOfContours == 0:
                continue
            path = FontDecryptor._glyph_path(glyph, glyf)
            if not path["cmds"]:
                continue
            serialized = json.dumps(path, separators=(",", ":"), ensure_ascii=False)
            key = hashlib.md5(serialized.encode("utf-8")).hexdigest()[24:]
            if isinstance(old.get(key), int):
                old_hit += 1
        print(f"对照旧表 {compare_path.name}：命中 {old_hit}/{total}")


def main() -> None:
    """命令行入口：读参考字体、生成对照表，可选验证命中率与对比旧表。

    Returns:
        None: 结果写入 --out 指定的 JSON 文件。

    Raises:
        SystemExit: 参考字体文件不存在时以非零码退出。
    """
    parser = argparse.ArgumentParser(description="用 OFL 参考字体生成 font-cxsecret 对照表")
    parser.add_argument("--font", required=True, help="参考字体路径（ttf/otf/ttc）")
    parser.add_argument("--font-number", type=int, default=None, help="TTC 内的字体索引")
    parser.add_argument("--out", required=True, help="输出 JSON 路径")
    parser.add_argument("--verify", default=None, help="用真实加密字体样本验证命中率")
    parser.add_argument("--compare", default=None, help="对比旧对照表命中率")
    args = parser.parse_args()

    font_path = Path(args.font)
    if not font_path.exists():
        raise SystemExit(f"参考字体不存在：{font_path}")

    font = load_font(font_path, args.font_number)
    table, stats = build_table(font)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(table, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    print("\n=== 生成结果 ===")
    print(f"输出：{out_path}")
    print(f"条目数：{stats['entries']}")
    print(f"CJK 扫描：{stats['cjk_scanned']}，空字形跳过：{stats['skipped_empty']}")
    print(f"哈希冲突：{stats['conflict_keys']} 个 key")
    if stats["conflict_detail"]:
        print(f"冲突样本：{stats['conflict_detail']}")

    if args.verify:
        verify(Path(args.verify), table, Path(args.compare) if args.compare else None)


if __name__ == "__main__":
    main()
