"""账号实测：采集学习通真实页面的 HTML / 网络请求 / 字体 CSS / 截图。

用途
----
用你的账号扫码登录，手动点开一门有测验的课程章节，脚本保存当前页所有 iframe 的
HTML、网络请求记录、字体样式、截图到 data/collect/，供离线复核选择器与字体解密。

运行（在项目根目录）
--------------------
    .venv/Scripts/python.exe tools/collect_real_page.py

为什么采所有标签页
------------------
课程卡片与测验任务都是 ``target="_blank"`` 打开的新标签页。只抓初始 page 会得到一份
和「个人空间」一模一样的空洞报告（实测踩过这个坑），因此每次采集都遍历
``context.pages``，按标签序号分别落盘为 ``<tag>_p<N>_frame<M>.html``。

为什么要手动点
--------------
学习通的章节 URL 带动态 enc token，手工拼接会报 enc 校验失败；且同账号只能开
一个 studentstudy 标签。所以脚本只负责打开浏览器与采集，导航全由你手动完成。

隐私提醒
--------
采集到的数据含你的账号 Cookie 与课程信息，仅保存在本地 data/collect/，不要外传。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "collect"
OUT.mkdir(parents=True, exist_ok=True)

STATE_PATH = OUT / "storage_state.json"
LOGIN_URL = (
    "https://passport2.chaoxing.com/login?fid=&newversion=true&refer=http://i.chaoxing.com"
)

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("缺少 playwright，请先运行：")
    print("  .venv/Scripts/python.exe -m pip install -i https://mirrors.aliyun.com/pypi/simple/ playwright")
    sys.exit(1)

# 反风控启动参数（调研报告 D4 风控红线）
LAUNCH_ARGS = [
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 优先复用系统浏览器，避开 Playwright 自带 Chromium（国内 CDN 经常卡死）
BROWSER_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
]

# 判定「已登录」的 cookie：_uid 是学习通的用户 id，未登录时不存在
LOGIN_COOKIES = ("_uid", "uf", "_d")


def save_json(name: str, obj) -> Path:
    """把采集结果序列化为 JSON 写入输出目录。

    ``ensure_ascii=False`` 保留中文原文，方便直接阅读采集到的题干与章节名。

    Args:
        name: 输出文件名，相对 OUT 目录。
        obj: 可 JSON 序列化的对象。

    Returns:
        Path: 实际写入的文件路径。
    """
    path = OUT / name
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def dump_frames(page, tag: str) -> dict:
    """递归遍历单个标签页的所有 frame，保存 HTML 与关键 DOM 片段。

    Args:
        page: Playwright 的 Page 对象。
        tag: 输出文件名前缀，通常形如 ``01_courses_p0``。

    Returns:
        dict: 该标签页的采集报告，含 url/title/frames 等字段。
    """
    report = {"tag": tag, "url": page.url, "title": page.title(), "frames": []}
    for idx, frame in enumerate(page.frames):
        info = {"index": idx, "name": frame.name, "url": frame.url}
        try:
            html = frame.content()
            html_path = OUT / f"{tag}_frame{idx}.html"
            html_path.write_text(html, encoding="utf-8")
            info["html_file"] = html_path.name
            info["html_len"] = len(html)
        except Exception as exc:
            info["html_error"] = repr(exc)

        # 关键选择器命中情况（调研报告 D1/D3）
        selectors = [
            "ul#courseList > li.course", "ul.course-list > li.course",
            "li[courseid]", ".ulDiv > ul > li", "[name=courseId]", "[name=classId]",
            "#cells", ".ans-attach-ct", ".ans-job-finished",
            "iframe#iframe", ".TiMu", ".questionLi", ".Zy_TItle",
            ".newZy_TItle", ".Zy_ulTop", "li[qid]", ".num_option",
            "input[name^=answer]", "input[name^=answertype]",
            ".font-cxsecret", "style#cxSecretStyle", "video",
            ".vjs-big-play-button", ".ans-videoquiz", ".posCatalog_level",
            "#mainid", ".chapter_item",
        ]
        hits = {}
        for sel in selectors:
            try:
                hits[sel] = frame.locator(sel).count()
            except Exception:
                hits[sel] = -1
        info["selector_hits"] = {k: v for k, v in hits.items() if v}

        # 字体样式全文（含 base64 TTF），单独存文件
        try:
            styles = frame.locator("style").all_text_contents()
            cx = [s for s in styles if "cxsecret" in s.lower() or "font-face" in s.lower()]
            if cx:
                css_path = OUT / f"{tag}_frame{idx}_font.css"
                css_path.write_text("\n\n".join(cx), encoding="utf-8")
                info["font_css_file"] = css_path.name
                info["font_css_count"] = len(cx)
        except Exception as exc:
            info["font_error"] = repr(exc)

        # 题目文本样本（前 5 题，含乱码原文）——字体解密的输入
        try:
            titles = frame.locator(".TiMu .Zy_TItle, div.TiMu").all_text_contents()
            if titles:
                info["sample_questions"] = [t.strip()[:200] for t in titles[:5]]
        except Exception:
            pass

        report["frames"].append(info)
    return report


def attach_network(page, log: list) -> None:
    """给一个标签页挂上请求监听，把请求元信息累积到共享日志。

    Args:
        page: 需要监听的 Playwright Page。
        log: 跨标签页共享的请求日志列表。

    Returns:
        None
    """
    def on_request(req):
        """把一次网络请求的关键字段追加到日志列表。

        只保留方法与 URL 等元信息，POST body 截断到 500 字符：采集日志会存到本地
        目录，完整 body 里可能带账号信息。

        Args:
            req: Playwright 的 Request 对象。

        Returns:
            None
        """
        item = {
            "method": req.method,
            "url": req.url,
            "resource_type": req.resource_type,
            "page_url": page.url,
            "post_data": (req.post_data or "")[:500] if req.method == "POST" else None,
        }
        log.append(item)

    page.on("request", on_request)


def dump_all_pages(context, tag: str) -> list:
    """把浏览器上下文里每个标签页各采一份，避免漏掉 target=_blank 打开的新页。

    Args:
        context: Playwright BrowserContext。
        tag: 文件名前缀，如 ``02_quiz``。

    Returns:
        list[dict]: 每个标签页一份报告，附加 ``page_index`` 字段。
    """
    reports = []
    pages = [p for p in context.pages if not p.is_closed()]
    for i, p in enumerate(pages):
        prefix = f"{tag}_p{i}"
        try:
            report = dump_frames(p, prefix)
        except Exception as exc:
            report = {"tag": prefix, "error": repr(exc), "frames": []}
        report["page_index"] = i
        reports.append(report)
        hit_total = sum(
            sum(f.get("selector_hits", {}).values()) for f in report["frames"]
        )
        print(f"  [{i}] {report.get('title', '?')} | 选择器命中合计 {hit_total}")
    print(f"{tag}：共 {len(pages)} 个标签页")
    return reports


def is_logged_in(context) -> bool:
    """用 cookie 判断当前上下文是否已登录，避免每次重跑都要扫码。

    Args:
        context: Playwright BrowserContext。

    Returns:
        bool: 存在学习通用户 cookie 即视为已登录。
    """
    names = {c.get("name") for c in context.cookies()}
    return any(n in names for n in LOGIN_COOKIES)


def wait_for_user(prompt: str) -> None:
    """在终端打印提示并阻塞等待回车。

    登录、翻页等动作必须由真人完成，脚本只能停在这里等；刻意不用 ``time.sleep``
    定时等待，因为扫码耗时不可预测。

    Args:
        prompt: 展示给用户的操作说明。

    Returns:
        None
    """
    print("\n" + "=" * 60)
    input(prompt)
    print("-" * 60)


def main() -> None:
    """跑完整条采集流程：登录 → 课程 → 章节 → 测验页 → 字体与选择器样本。

    有 storage_state.json 时直接复用登录态并跳过扫码；采集对象是整个上下文的
    所有标签页，因为课程与测验都在新标签里打开。

    Returns:
        None: 结果全部写入 data/collect/ 目录。
    """
    print("学习通账号实测采集脚本")
    print(f"输出目录：{OUT}")
    print("提示：全程在浏览器窗口中操作，采集时回到终端按回车。\n")

    reports: list = []
    network_log: list = []

    with sync_playwright() as p:
        executable = next((str(x) for x in BROWSER_CANDIDATES if x.exists()), None)
        if executable:
            print(f"使用系统浏览器：{executable}")
            browser = p.chromium.launch(
                headless=False, executable_path=executable, args=LAUNCH_ARGS
            )
        else:
            print("未找到 Edge/Chrome，使用 Playwright 自带 Chromium")
            browser = p.chromium.launch(headless=False, args=LAUNCH_ARGS)

        reuse_state = STATE_PATH.exists()
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=USER_AGENT,
            storage_state=str(STATE_PATH) if reuse_state else None,
        )
        if reuse_state:
            print(f"复用已有登录态：{STATE_PATH.name}")

        # 新标签页也要挂监听，否则测验页的请求一条都抓不到
        context.on("page", lambda new_page: attach_network(new_page, network_log))

        page = context.new_page()
        attach_network(page, network_log)
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2000)

        # cookie 存在不等于会话有效：旧 cookie 可能已过期，跳转后仍会落回登录页
        still_logged_in = False
        if is_logged_in(context):
            page.goto("https://i.chaoxing.com/base?ws=1", wait_until="domcontentloaded")
            page.wait_for_timeout(4000)
            still_logged_in = "passport" not in page.url and "login" not in page.url
            print(f"登录态校验：{'有效' if still_logged_in else '已失效'}（{page.url[:80]}）")

        if not still_logged_in:
            wait_for_user(
                "① 浏览器已打开学习通登录页。请用手机学习通扫码登录；"
                "登录成功、看到个人主页后，回到这里按回车继续..."
            )

        # 保存登录态（cookies）
        context.storage_state(path=str(STATE_PATH))
        print(f"登录态已保存：{STATE_PATH.name}")

        # 采集课程列表（所有标签页）
        print("\n采集课程页：")
        reports.extend(dump_all_pages(context, "01_courses"))

        wait_for_user(
            "② 请在浏览器里点开一门【有章节测验】的课程（会在新标签打开）→ "
            "进入章节学习页 → 点开一个测验任务，让题目显示出来。"
            "完成后回到这里按回车采集..."
        )
        print("\n采集测验页：")
        reports.extend(dump_all_pages(context, "02_quiz"))

        # 截图：逐页各存一张，便于对照是哪一层 iframe 出的问题
        for i, p in enumerate([x for x in context.pages if not x.is_closed()]):
            try:
                p.screenshot(path=str(OUT / f"page{i}_screenshot.png"), full_page=True)
            except Exception as exc:
                print(f"标签 {i} 截图失败：{exc}")

        save_json("reports.json", reports)
        save_json("network.json", network_log)
        print(f"\n采集完成，共记录 {len(network_log)} 条网络请求。文件在 {OUT}")

        input("\n按回车关闭浏览器...")
        browser.close()


if __name__ == "__main__":
    main()
