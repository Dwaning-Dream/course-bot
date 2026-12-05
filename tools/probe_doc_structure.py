"""只读探测：看文档任务点与思维导图节的实际页面结构。

对指定节打印任务点 iframe、打开后的预览帧、帧内的图片/文档直链，用于确认
「讲义原文能不能程序化取到」。思维导图节额外 dump 内容帧里的 iframe 与关键
HTML 片段——它不以 ``div.ans-attach-ct`` 任务点形式出现，需要单独判断承载方式。

用法：
    .venv/Scripts/python.exe tools/probe_doc_structure.py --course <课程id> --chapter <节id>
    .venv/Scripts/python.exe tools/probe_doc_structure.py --course <课程id> --title 思维导图
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import logger as app_logger  # noqa: E402
import scanner  # noqa: E402

STATE = ROOT / "data" / "browser" / "state.json"
LOG = ROOT / "logs" / "probe_doc_structure.log"
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")


def log(msg: str, *args) -> None:
    """同时打印并追加到日志文件，支持 % 格式化。

    Args:
        msg: 一行文本，可含 %s 占位符。
        *args: 格式化参数。

    Returns:
        None
    """
    text = msg % args if args else msg
    line = f"[{time.strftime('%H:%M:%S')}] {text}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def click_chapter(holder, chapter_id: int) -> None:
    """点开章节树里的某一节并等内容帧切换完成。

    Args:
        holder: 停在章节学习页的 Page。
        chapter_id: 节 id。

    Returns:
        None
    """
    for selector in (f"#cur{chapter_id}", f'[id="{chapter_id}"]'):
        locator = holder.locator(selector)
        if locator.count() > 0:
            locator.first.click()
            break
    holder.wait_for_timeout(5000)


def dump_doc_task(holder, jobid: str) -> None:
    """点开一个文档任务点，打印预览帧结构与可取的资源链接。

    预览帧 ``ananas/modules/pdf/index.html`` 本身不含讲义内容：objectid 与页数
    由父页面 postMessage 传入，页面图再异步加载。因此除了看帧 HTML，还要监听
    网络请求，才能拿到真正的图片/文档直链。

    Args:
        holder: 停在章节学习页的 Page。
        jobid: 文档任务点的 jobid。

    Returns:
        None
    """
    captured: list[tuple[int, str]] = []

    def _on_response(resp) -> None:
        """记录可能承载讲义内容的请求。

        Args:
            resp: Playwright Response。

        Returns:
            None
        """
        url = resp.url or ""
        if any(k in url for k in ("mtiView", "screen/file", "objectid", "thumb", ".png", "/file")):
            captured.append((resp.status, url))

    holder.context.on("response", _on_response)

    frame = scanner._frame_with(holder, "div.ans-attach-ct", timeout_ms=8000)
    if frame is None:
        log("  任务点帧未就绪")
        holder.context.remove_listener("response", _on_response)
        return
    box = frame.locator(f'div.ans-attach-ct:has(iframe[jobid="{jobid}"])').first
    if box.count() == 0:
        log("  找不到 jobid=%s 的任务点", jobid)
        holder.context.remove_listener("response", _on_response)
        return
    box.scroll_into_view_if_needed(timeout=3000)
    try:
        log("  任务点 HTML：%s", re.sub(r"\s+", " ", box.evaluate("el => el.outerHTML"))[:700])
    except Exception as exc:  # noqa: BLE001
        log("  读任务点 HTML 失败：%s", exc)
    box.click(timeout=8000)
    holder.wait_for_timeout(8000)

    log("  文档相关请求 %d 条：", len(captured))
    seen: set[str] = set()
    for status, url in captured:
        if url in seen:
            continue
        seen.add(url)
        log("    %s %s", status, url[:220])

    for pg in holder.context.pages:
        for fr in pg.frames:
            url = fr.url or ""
            if any(k in url for k in ("ananas/modules/pdf", "screen/file", "modules/document", "mindmap", "map/")):
                log("  预览帧 URL=%s", url[:220])
                try:
                    html = fr.content()
                except Exception as exc:  # noqa: BLE001
                    log("  取帧 HTML 失败：%s", exc)
                    continue
                log("  帧 HTML 长度=%d", len(html))
                imgs = sorted(set(re.findall(r'https?://[^\s"\'<>]+?\.(?:png|jpg|jpeg)', html)))
                log("  图片链接 %d 个：", len(imgs))
                for u in imgs[:15]:
                    log("    %s", u[:200])
                for kw in ("thumb", "pageCount", "page_count", "totalPage", "pdfUrl", "fileUrl", "objectid"):
                    hits = re.findall(r".{0,60}" + kw + r".{0,120}", html, re.I)[:2]
                    for h in hits:
                        log("    关键词 %s: %s", kw, re.sub(r"\s+", " ", h)[:200])
                try:
                    text = fr.locator("body").inner_text(timeout=3000)
                    log("  帧可见文本(%d 字)：%s", len(text), " ".join(text.split())[:200])
                except Exception:  # noqa: BLE001
                    pass
    holder.context.remove_listener("response", _on_response)


def dump_mindmap_section(holder) -> None:
    """打印当前节内容区里所有 iframe 与思维导图相关的 HTML 片段。

    Args:
        holder: 停在章节学习页的 Page。

    Returns:
        None
    """
    frames = list(holder.frames)
    log("  页面共有 %d 个 frame：", len(frames))
    for fr in frames:
        if fr.url and "about:blank" not in fr.url:
            log("    frame: %s", fr.url[:180])

    content = ""
    try:
        content = holder.content()
    except Exception as exc:  # noqa: BLE001
        log("  取顶层 HTML 失败：%s", exc)
    for kw in ("思维导图", "mindmap", "mind", "xmind", "map"):
        hits = re.findall(r".{0,80}" + kw + r".{0,160}", content, re.I)[:3]
        for h in hits:
            log("  顶层关键词 %s：%s", kw, re.sub(r"\s+", " ", h)[:240])

    for fr in frames:
        url = fr.url or ""
        if not url or "about:blank" in url:
            continue
        try:
            html = fr.content()
        except Exception:  # noqa: BLE001
            continue
        if any(k in html.lower() for k in ("mindmap", "思维导图", "kityminder", "jsmind")):
            log("  命中导图的帧：%s（HTML %d 字节）", url[:180], len(html))
            imgs = sorted(set(URL_RE.findall(html)))
            for u in imgs[:12]:
                log("    资源：%s", u[:180])


def main() -> int:
    """执行探测。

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
    parser.add_argument("--chapter", type=int, default=0, help="节 id")
    parser.add_argument("--title", default="", help="按标题关键字找节，如 思维导图")
    parser.add_argument("--jobid", default="", help="文档任务点 jobid；留空则取该节第一个文档任务点")
    args = parser.parse_args()

    # scanner 的 WARNING 要落盘，否则探测失败时只剩一份没有原因的 JSON。
    app_logger.setup(str(ROOT / "logs"))

    from playwright.sync_api import sync_playwright

    LOG.write_text("", encoding="utf-8")
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=False, slow_mo=20)
        context = browser.new_context(
            storage_state=str(STATE), viewport={"width": 1440, "height": 900}
        )
        page = context.new_page()
        page.goto("https://i.chaoxing.com", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        courses = scanner.scan_courses(page)
        course = next(c for c in courses if c["course_id"] == args.course)
        scanner.open_course(page, course)
        holder, _ = scanner.enter_study_page(page)

        chapter_id = args.chapter
        if not chapter_id and args.title:
            sections = [c for c in scanner.scan_chapters(holder) if c["level"] == 2]
            for section in sections:
                if args.title in (section.get("title") or ""):
                    chapter_id = section["chapter_id"]
                    log("按标题命中：%s id=%s", section.get("title"), chapter_id)
                    break
        if not chapter_id:
            log("未指定或未找到目标节")
            context.close()
            browser.close()
            return 1

        click_chapter(holder, chapter_id)
        tasks = scanner.scan_tasks(holder, chapter_id)
        log("节 %s 任务点：%s", chapter_id, [(t["type"].value, t["jobid"], t["title"]) for t in tasks])

        doc_tasks = [t for t in tasks if "modules/pdf" in (t.get("src") or "") or "modules/document" in (t.get("src") or "")]
        if doc_tasks:
            target = args.jobid or doc_tasks[0]["jobid"]
            log("探测文档任务点 %s", target)
            dump_doc_task(holder, target)
        else:
            log("该节没有文档任务点，按思维导图/内嵌内容探测")
            dump_mindmap_section(holder)

        context.close()
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
