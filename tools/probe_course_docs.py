"""只读探测：列出某门课所有节的文档类任务点，供设计课程资料采集用。

遍历章节树的每个二级节，调用 ``scanner.scan_tasks`` 拿任务点，把类型、
jobid、iframe 模块路径、标题与完成状态落盘为 JSON。同时打印每节耗时，
用于评估全量采集的时间成本。

用法：
    .venv/Scripts/python.exe tools/probe_course_docs.py --course <课程id>
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import logger as app_logger  # noqa: E402
import scanner  # noqa: E402

STATE = ROOT / "data" / "browser" / "state.json"
OUT = ROOT / "data" / "course_tasks_probe.json"
LOG = ROOT / "logs" / "probe_course_docs.log"


def log(msg: str) -> None:
    """同时打印并追加到日志文件，避免后台运行时输出丢失。

    Args:
        msg: 一行文本。

    Returns:
        None
    """
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def main() -> int:
    """执行探测并把结果写成 JSON。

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
    args = parser.parse_args()

    # scanner 的 WARNING（找不到任务点、iframe 竞态等）只在控制台出现的话事后
    # 无从查起，探测类脚本同样要落盘。
    app_logger.setup(str(ROOT / "logs"))

    from playwright.sync_api import sync_playwright

    rows: list[dict] = []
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
        log(f"课程《{course['name']}》")
        scanner.open_course(page, course)
        holder, _ = scanner.enter_study_page(page)

        sections = [c for c in scanner.scan_chapters(holder) if c["level"] == 2]
        log(f"共 {len(sections)} 节")
        for i, section in enumerate(sections, 1):
            t0 = time.time()
            try:
                tasks = scanner.scan_tasks(holder, section["chapter_id"])
            except Exception as exc:  # noqa: BLE001
                log(f"ERR {i} id={section['chapter_id']} {exc}")
                continue
            for task in tasks:
                rows.append(
                    {
                        "seq": i,
                        "chapter_id": section["chapter_id"],
                        "chapter": section.get("title", ""),
                        "type": task["type"].value,
                        "jobid": task["jobid"],
                        "title": task.get("title", ""),
                        "src": task.get("src", ""),
                        "done": task["done"],
                        "card": task.get("card", 0),
                    }
                )
            mods = sorted(
                {
                    (t.get("src") or "").split("modules/")[-1].split("/")[0]
                    for t in tasks
                    if "modules/" in (t.get("src") or "")
                }
            )
            log(
                f"{i}/{len(sections)} id={section['chapter_id']} "
                f"{(section.get('title') or '')[:26]} 任务点={len(tasks)} 模块={mods} "
                f"{time.time() - t0:.1f}s"
            )
        OUT.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"TOTAL_TASKS={len(rows)} 已保存 {OUT}")
        context.close()
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
