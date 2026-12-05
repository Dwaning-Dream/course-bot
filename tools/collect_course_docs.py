"""课程讲义采集：把课程里的 PDF/文档任务点 OCR 成知识库。

答题链路已默认按节自动采集（见 ``run_quiz_once.py``），本命令用于**离开答题流程
批量补采**——比如一次把整门课采完，或针对某一节单独重采。

模型走免费额度池：``config.yaml`` 的 ``ocr_models`` 决定顺序，某个模型额度耗尽
自动切下一个；全链耗尽则中断并把进度写进断点，换模型后重跑可续采。

用法：
    # 列出账号下的课程，拿到 --course 要用的 id（不进入课程、不调模型）
    .venv/Scripts/python.exe tools/run_quiz_once.py --list-courses

    # 只列文档清单与预估费用，不调用任何计费模型
    .venv/Scripts/python.exe tools/collect_course_docs.py --course <课程id> --list-docs

    # 采集指定节
    .venv/Scripts/python.exe tools/collect_course_docs.py --course <课程id> --chapter <节id> --yes

    # 采集整门课（慢：需要逐节扫描，107 节约 18 分钟）
    .venv/Scripts/python.exe tools/collect_course_docs.py --course <课程id> --all --yes

    # 换了模型或充值后清掉「额度耗尽」标记
    .venv/Scripts/python.exe tools/collect_course_docs.py --course <课程id> --reset-quota

结果写入 ``data/knowledge/course_<课程id>.yaml``，该目录已在 .gitignore 中排除
（讲义含课程版权与真实姓名，绝不进版本库）。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import config as config_module  # noqa: E402
import course_docs  # noqa: E402
import logger as app_logger  # noqa: E402
import model_pool  # noqa: E402
import scanner  # noqa: E402
from exceptions import QuotaExhaustedError  # noqa: E402

STATE = ROOT / "data" / "browser" / "state.json"
# 单页成本估算常量集中在 course_docs 里，避免两个脚本各写一份口径不同的数
COST_PER_PAGE = course_docs.COST_PER_PAGE


def log(msg: str, *args: Any) -> None:
    """打印带时间戳的进度信息。

    Args:
        msg: 格式化字符串。
        *args: 格式化参数。

    Returns:
        None
    """
    print(f"[{time.strftime('%H:%M:%S')}] " + (msg % args if args else msg), flush=True)


def store_path(course_id: int, cfg) -> Path:
    """按课程 id 拼出自动知识库文件路径。

    Args:
        course_id: 课程 id。
        cfg: 运行配置，提供 ``answer.course_docs_dir``。

    Returns:
        Path: 知识库 YAML 路径。
    """
    docs_dir = str(getattr(cfg.answer, "course_docs_dir", "") or "data/knowledge")
    base = Path(docs_dir)
    if not base.is_absolute():
        base = ROOT / base
    return base / f"course_{course_id}.yaml"


def scan_doc_tasks(holder, chapter_ids: list[int] | None) -> list[dict[str, Any]]:
    """扫出待采集的文档任务点，附带所在节信息。

    全课程扫描会逐节点开每一节（107 节约 18 分钟），因此 ``--list-docs`` 也走同一
    条路径：先把清单摆出来，用户才知道这笔钱花在哪些文档上。

    Args:
        holder: 停在章节学习页的 Page。
        chapter_ids: 只扫这些节；None 表示全课程所有二级节。

    Returns:
        list[dict[str, Any]]: 每项含 chapter_id/chapter/task/pages。
    """
    if chapter_ids is None:
        sections = [c for c in scanner.scan_chapters(holder) if c["level"] == 2]
        chapter_ids = [s["chapter_id"] for s in sections]
        titles = {s["chapter_id"]: s.get("title", "") for s in sections}
    else:
        titles = {cid: "" for cid in chapter_ids}

    found: list[dict[str, Any]] = []
    for index, chapter_id in enumerate(chapter_ids, 1):
        try:
            tasks = scanner.scan_tasks(holder, chapter_id)
        except Exception as exc:  # noqa: BLE001
            log("扫描节 %s 失败：%s", chapter_id, exc)
            continue
        docs = [t for t in tasks if course_docs.is_doc_task(t)]
        for task in docs:
            meta = course_docs.doc_meta(task)
            found.append(
                {
                    "chapter_id": chapter_id,
                    "chapter": titles.get(chapter_id, ""),
                    "task": task,
                    "objectid": meta["objectid"],
                    "title": meta["title"],
                    "pages": meta["pagenum"],
                }
            )
        if docs:
            log(
                "%d/%d 节 %s：文档 %d 份（%s）",
                index,
                len(chapter_ids),
                chapter_id,
                len(docs),
                "、".join(d["title"][:24] for d in found if d["chapter_id"] == chapter_id),
            )
    return found


def print_plan(plans: list[dict[str, Any]], max_pages: int) -> int:
    """打印采集计划与预估费用，返回实际要识别的总页数。

    Args:
        plans: ``scan_doc_tasks`` 的结果。
        max_pages: 每份文档的页数上限；0 表示不限。

    Returns:
        int: 预计识别的总页数。
    """
    log("=" * 74)
    log("%-4s %-24s %-8s %s", "序号", "文档", "页数", "所在节")
    total = 0
    for index, item in enumerate(plans, 1):
        pages = item["pages"] or 0
        take = min(pages, max_pages) if max_pages > 0 and pages else pages
        total += take
        log(
            "%-4d %-24s %-8s %s",
            index,
            (item["title"] or item["objectid"])[:24],
            f"{take or '?'}/{pages or '?'}",
            item["chapter_id"],
        )
    log("=" * 74)
    log(
        "共 %d 份文档、约 %d 页；按每页约 %.3f 元估算，本批约 %.1f 元",
        len(plans),
        total,
        COST_PER_PAGE,
        total * COST_PER_PAGE,
    )
    return total


def confirm(prompt: str, assume_yes: bool) -> bool:
    """向用户确认是否执行计费操作。

    非交互环境（无 stdin）下 input 会抛 EOFError，此时按「不确认」处理，
    宁可让用户显式加 --yes，也不要在后台静默花钱。

    Args:
        prompt: 提示语。
        assume_yes: 为 True 时跳过询问。

    Returns:
        bool: 用户确认时返回 True。
    """
    if assume_yes:
        return True
    try:
        answer = input(f"{prompt} [y/N] ").strip().lower()
    except EOFError:
        log("当前环境无法交互确认，请追加 --yes 明确授权")
        return False
    return answer in ("y", "yes")


def rebuild_notes(target: Path, store: course_docs.KnowledgeStore, cfg, assume_yes: bool) -> int:
    """只重建知识条目，复用已 OCR 的讲义原文。

    OCR 是按页计费里最贵的一环，改进抽取提示词或解析容错后没必要重新识别图片；
    这里直接拿已存的 text 重新抽取，只花抽取那一次调用的钱。

    Args:
        target: 知识库路径。
        store: 已加载的知识库。
        cfg: 运行配置。
        assume_yes: 为 True 时跳过确认。

    Returns:
        int: 重建后的条目数；无文档或用户取消时返回 -1。
    """
    if not store.docs:
        log("知识库里没有已 OCR 的文档，无法重建")
        return -1
    log(
        "将用 %s 重新抽取 %d 份文档的条目（不再 OCR，仍会调用一次抽取模型）",
        str(getattr(cfg.answer, "llm_model", "")),
        len(store.docs),
    )
    if not confirm("确认重建知识条目？", assume_yes):
        log("已取消")
        return -1

    notes = []
    for doc in store.docs:
        log("重新抽取《%s》（%d 字）", doc.title, len(doc.text))
        notes.extend(course_docs.build_notes(doc, cfg.answer))
    store.notes = notes
    course_docs.save_store(target, store)
    log("重建完成：%d 条知识", len(notes))
    return len(notes)


def main() -> int:
    """执行讲义采集。

    Returns:
        int: 进程退出码。
    """
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--course",
        type=int,
        required=True,
        help="课程 id（必填，源码不设默认值；可用 run_quiz_once.py --list-courses 查）",
    )
    parser.add_argument("--chapter", default="", help="节 id，逗号分隔；不给则全课程")
    parser.add_argument("--all", action="store_true", help="扫描整门课的所有节")
    parser.add_argument("--list-docs", action="store_true", help="只列清单与费用，不识别")
    parser.add_argument("--rebuild-notes", action="store_true", help="只重建知识条目，复用已 OCR 文本")
    parser.add_argument("--max-pages", type=int, default=0, help="每份文档最多识别几页，0 不限")
    parser.add_argument("--yes", action="store_true", help="跳过确认，直接开始计费调用")
    parser.add_argument("--ocr-model", default="", help="覆盖 OCR 模型链（单个模型名）")
    parser.add_argument(
        "--reset-quota", action="store_true", help="清空额度耗尽标记（换模型或充值后）"
    )
    args = parser.parse_args()

    # 采集是长时间无人值守任务，日志必须落盘：OCR 的丢页、版面坐标、下载重试
    # 都是 WARNING，只在控制台出现的话，事后排障无从查起（控制台一滚就没了）。
    app_logger.setup(str(ROOT / "logs"))

    cfg = config_module.load(str(ROOT / "config" / "config.yaml"))
    model_pool.configure(getattr(cfg.answer, "ocr_models", None))
    if args.reset_quota:
        model_pool.reset()
    quota_state = model_pool.load_state()
    log(
        "OCR 模型池：%s；已耗尽：%s",
        " -> ".join(model_pool.default_models()),
        quota_state.summary() or "无",
    )
    # 这里直接读环境变量是否设置，避免跑到一半才发现没有 Key
    import os

    if not os.environ.get("ALIYUN_API_KEY"):
        log("未设置 ALIYUN_API_KEY，无法调用模型")
        return 1

    target = store_path(args.course, cfg)
    if args.rebuild_notes:
        store = course_docs.load_store(target)
        return 0 if rebuild_notes(target, store, cfg, args.yes) >= 0 else 1

    chapter_ids = [int(x) for x in str(args.chapter).split(",") if x.strip()] if args.chapter else None
    if chapter_ids is None and not args.all:
        log("请指定 --chapter <节id> 或 --all；用 --list-docs 可先看清单")
        return 2

    from playwright.sync_api import sync_playwright

    store = course_docs.load_store(target)
    done_ids = {d.objectid for d in store.docs}
    log("已有自动知识库：%s（%d 条知识，%d 份文档）", target.name, len(store.notes), len(store.docs))

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=False, slow_mo=20)
        context = browser.new_context(
            storage_state=str(STATE), viewport={"width": 1440, "height": 900}
        )
        page = context.new_page()
        page.goto("https://i.chaoxing.com", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        courses = scanner.scan_courses(page)
        course = next((c for c in courses if c["course_id"] == args.course), None)
        if course is None:
            log("课程列表里没有 id=%s", args.course)
            context.close()
            browser.close()
            return 1
        scanner.open_course(page, course)
        holder, _ = scanner.enter_study_page(page)
        if holder is None:
            log("未能进入章节学习页")
            context.close()
            browser.close()
            return 1

        store.course = store.course or str(course.get("name") or "")
        store.course_id = args.course

        plans = scan_doc_tasks(holder, chapter_ids)
        pending = [d for d in plans if d["objectid"] and d["objectid"] not in done_ids]
        if len(pending) != len(plans):
            log("其中 %d 份已采集过，跳过", len(plans) - len(pending))
        if not pending:
            log("没有待采集的文档")
            context.close()
            browser.close()
            return 0

        total_pages = print_plan(pending, args.max_pages)
        if args.list_docs:
            log("仅列清单模式，未调用任何计费模型")
            context.close()
            browser.close()
            return 0

        if not confirm(
            f"将用模型链 {' -> '.join(model_pool.default_models())} 识别约 {total_pages} 页，确认开始？",
            args.yes,
        ):
            log("已取消")
            context.close()
            browser.close()
            return 0

        for index, item in enumerate(pending, 1):
            log("[%d/%d] 采集《%s》", index, len(pending), item["title"] or item["objectid"])
            try:
                doc = course_docs.read_document(
                    page,
                    item["task"],
                    chapter_id=item["chapter_id"],
                    chapter=item["chapter"],
                    max_pages=args.max_pages,
                    ocr_model=args.ocr_model,
                    course_id=args.course,
                )
                if doc is None:
                    log("  采集失败，跳过")
                    continue
                notes = course_docs.build_notes(doc, cfg.answer)
            except QuotaExhaustedError as exc:
                # 额度耗尽不是故障：把断点与已完成部分报清楚，让用户换模型后接着跑
                cp = course_docs.load_checkpoint()
                remain = model_pool.pick_models(None, state=model_pool.load_state())
                log("=" * 60)
                log("免费额度已全部耗尽，采集中断：%s", exc.message)
                log(
                    "断点：《%s》第 %s/%s 页（已识别 %d 页文本已保存）",
                    cp.get("title") or item["title"],
                    cp.get("next_page") or "?",
                    cp.get("page_total") or "?",
                    len(cp.get("chunks") or []),
                )
                log("剩余模型：%s", "、".join(remain) or "无")
                log("换模型后重跑同一命令即可续采；充值后可用 --reset-quota 清标记")
                log("=" * 60)
                context.close()
                browser.close()
                return 2
            added = course_docs.merge_doc(store, doc, notes)
            # 每份立刻落盘：整门课要跑很久，中途中断不能把已花的钱白扔
            course_docs.save_store(target, store)
            course_docs.clear_checkpoint(doc.objectid)
            log("  新增 %d 条知识（累计 %d 条）", added, len(store.notes))

        log("完成：知识库 %s，共 %d 条知识、%d 份文档", target, len(store.notes), len(store.docs))
        context.close()
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
