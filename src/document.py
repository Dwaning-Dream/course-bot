"""文档任务自动化：分步滚动阅读 + 平台完成校验。

文档任务点有三种形态，处理难度依次上升：

| 形态 | iframe 模块 | 能否滚动 |
|---|---|---|
| 在线文档（文字/图片） | ``modules/document`` | 能，DOM 可读写 |
| PDF / PPT | ``modules/pdf`` | 多数能（学习通自己的阅读器），少数是原生 PDF 插件帧，里面没有 DOM |
| 插入教材 | ``modules/insertbook`` | 能，同上 |

统一策略：**尽量滚，滚不动就只停留**，最后一律以 ``.ans-job-finished`` 为准。
滚不动的情况（原生 PDF 插件）不会假报成功——报 ``unverified`` 交给人看，比
「看起来跑完了但平台没记住」要诚实得多。

滚动的节奏是「分步」而不是「一次跳到底」：一次性跳到底对平台来说是可疑行为，
而且多数阅读器的进度记录绑定在滚动事件上。分 12 步、每步 0.4 秒，既有足够多的
滚动事件，又能几秒内真的到底——不必把整段停留时间都花在往下爬。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

import media
import scanner

# 滚动分片数：整份内容分这么多步滚到底
SCROLL_STEPS = 12
# 每步之间的间隔。滚动节奏与停留时长是分开的：真机上原来把 60 秒均分成 20 步、
# 每 3 秒才挪 5% 高度，用户看到的是「一点一点往下爬」，一节 5 页的文档白耗 69 秒。
# 平台要的只有「滚到底 + 累计停留」，所以先花 ~5 秒滚完，再靠停留攒时长。
SCROLL_STEP_SEC = 0.4
# 滚到底后每隔这么久查一次完成标记：出现了就立刻收工，不必耗满停留时长
LINGER_CHECK_SEC = 3.0
# 滚完后额外停留一小段，让平台的进度上报落库
TAIL_SEC = 3.0
# 完成标记复核轮数 / 间隔
FINISH_ROUNDS = 3
FINISH_INTERVAL_SEC = 6.0

# 文档阅读器帧的 URL 特征，用于优先定位
DOC_FRAME_HINTS = ("modules/document", "modules/pdf", "modules/insertbook")


def _descendants(frame, depth: int = 3) -> list[Any]:
    """递归取子帧（含自身），最多下探 ``depth`` 层。

    阅读器常常是「模块帧里再套一层真正的渲染帧」，只查顶层会把滚动目标搞错。
    限制深度是为了避免某些页面的帧树异常深导致遍历失控。

    Args:
        frame: 起始帧。
        depth: 最大下探层数。

    Returns:
        list[Any]: 自身与所有后代帧。
    """
    result = [frame]
    if depth <= 0:
        return result
    try:
        children = list(frame.child_frames)
    except Exception:  # noqa: BLE001
        return result
    for child in children:
        result.extend(_descendants(child, depth - 1))
    return result


def find_doc_frame(holder, prefer: Optional[list[Any]] = None):
    """定位文档内容所在的帧。

    先按 URL 特征圈定候选（``modules/pdf`` 等），再在候选及其**子帧**里挑可滚动
    高度最大的那个。实测 ``modules/pdf`` 外层帧只有几十像素溢出，真正能滚的容器
    在它内部；只认顶层会把「滚不动」误判成「这个文档本来就不用滚」。

    Args:
        holder: 当前 Page（可能是新开的标签页）。
        prefer: 优先尝试的页列表（如新标签）；为空则只用 holder。

    Returns:
        Frame | None: 文档内容帧；找不到返回 None。
    """
    pages = list(prefer or [])
    if holder not in pages:
        pages.insert(0, holder)

    hinted: list[Any] = []
    for page in pages:
        try:
            frames = list(page.frames)
        except Exception:  # noqa: BLE001
            continue
        for frame in frames:
            url = (frame.url or "").lower()
            if any(hint in url for hint in DOC_FRAME_HINTS):
                hinted.append(frame)

    if not hinted:
        return None

    # 在「候选帧 + 其后代」里挑可滚动高度最大的
    candidates: list[Any] = []
    for frame in hinted:
        candidates.extend(_descendants(frame))

    best = None
    best_gap = 0.0
    for frame in candidates:
        gap = media.scroll_metrics(frame)["gap"]
        if gap > best_gap:
            best, best_gap = frame, gap
    # 全都不够高（例如原生 PDF 插件帧里没有 DOM）：返回外层候选，由调用方
    # 走「只停留不滚动」的分支
    return best if best is not None else hinted[0]


def scroll_through(
    frame,
    *,
    steps: int = SCROLL_STEPS,
    seconds: float = 60.0,
    step_sec: Optional[float] = None,
    stop_event: Any = None,
    on_progress: Optional[Callable[[float], None]] = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> bool:
    """分步滚到内容末尾。

    滚动分支按 ``step_sec`` 走固定节奏（默认 0.4 秒／步，12 步约 5 秒到底），
    与 ``seconds``（总停留时长）解耦：停留的剩余时间由调用方在滚完之后用
    「边等边查完成标记」的方式消耗，不必把时间摊在滚动上。

    可滚动高度为 0 时退化为纯停留，并把总停留 ``seconds`` 均分成 ``steps`` 份；
    返回值体现「没滚动」，调用方据此在日志里说明「这可能是原生 PDF，只能靠停留计时」。

    Args:
        frame: 文档内容帧。
        steps: 分片数。
        seconds: 纯停留分支的总停留时长（滚不动时用）。
        step_sec: 滚动分支每步间隔；为空则取 ``SCROLL_STEP_SEC``。
        stop_event: 停止信号。
        on_progress: 进度回调，参数为完成比例 0–1。
        sleeper: 睡眠函数，测试可注入。

    Returns:
        bool: 是否真的发生了滚动（True 表示滚到底了）。
    """
    metrics = media.scroll_metrics(frame)
    gap = float(metrics.get("gap") or 0)
    # 滚不动时只能靠停留计时，这时才把停留时长均分；能滚时用固定快节奏
    dwell_step = max(0.05, float(seconds) / max(1, steps))
    pace = SCROLL_STEP_SEC if step_sec is None else max(0.0, float(step_sec))

    if gap <= 0:
        # 滚不动：只停留。返回 False 让上层在日志里说明原因
        for index in range(steps):
            if stop_event is not None and stop_event.is_set():
                return False
            sleeper(dwell_step)
            if on_progress is not None:
                on_progress((index + 1) / steps)
        return False

    for index in range(1, steps + 1):
        if stop_event is not None and stop_event.is_set():
            return False
        media.scroll_to(frame, gap * index / steps)
        sleeper(pace)
        if on_progress is not None:
            on_progress(index / steps)
    return True


def _linger_for_finish(
    holder,
    jobid: str,
    seconds: float,
    *,
    stop_event: Any = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> tuple[bool, bool]:
    """滚到底后的停留期：每隔 ``LINGER_CHECK_SEC`` 查一次平台完成标记。

    标记一出现就返回，不必把整段停留时长耗完——那段时间本来只是为了等平台把
    进度落库，已经落库就没必要继续等。

    Args:
        holder: 停在章节学习页的 Page。
        jobid: 任务点 id。
        seconds: 剩余停留时长。
        stop_event: 停止信号。
        sleeper: 睡眠函数，测试可注入。

    Returns:
        tuple[bool, bool]: ``(是否已确认完成, 是否被中断)``。
    """
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        chunk = min(LINGER_CHECK_SEC, remaining)
        waited = 0.0
        # 按 1 秒切片睡：停止信号要能在这个粒度内响应，不能一觉睡 3 秒
        while waited < chunk:
            if stop_event is not None and stop_event.is_set():
                return False, True
            piece = min(1.0, chunk - waited)
            sleeper(piece)
            waited += piece
        remaining -= chunk
        if media.task_finished(holder, jobid):
            return True, False
    return False, False


def read_task(
    holder,
    task: dict[str, Any],
    cfg: Any,
    *,
    stop_event: Any = None,
    on_progress: Optional[Callable[[str, str], None]] = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> str:
    """阅读一个文档任务点，返回结果标记（取值见 ``media.RESULT_*``）。

    流程：切卡片 → 点任务点（可能原地展开，也可能开新标签）→ 找内容帧 →
    渐进滚到底并把停留时长走完 → 回查平台完成标记 → 关掉临时标签。

    Args:
        holder: 停在章节学习页的 Page。
        task: ``scanner.scan_tasks`` 给出的任务点，需要 card / jobid / title。
        cfg: 运行配置，读取 ``task.doc_max_stay_sec``。
        stop_event: 停止信号。
        on_progress: 进度回调 ``fn(label, detail)``。
        sleeper: 睡眠函数，测试可注入。

    Returns:
        str: ``done`` / ``unverified`` / ``no_player`` / ``stopped``。
    """
    title = str(task.get("title") or "文档")
    jobid = str(task.get("jobid") or "")
    stay = float(getattr(cfg.task, "doc_max_stay_sec", 60) or 60)

    media.open_card(holder, int(task.get("card") or 0))

    before: list[Any] = []
    try:
        before = list(holder.context.pages)
    except Exception:  # noqa: BLE001
        before = []

    media.click_task(holder, jobid)
    holder.wait_for_timeout(2000)

    # 阅读器可能开在新标签（学习通的 PDF 预览常这样）
    extra: list[Any] = []
    try:
        extra = [
            p for p in holder.context.pages if p not in before and not p.is_closed()
        ]
    except Exception:  # noqa: BLE001
        extra = []
    target = extra[0] if extra else holder

    try:
        frame = find_doc_frame(target)
        if frame is None:
            scanner.logger.warning("文档任务点里找不到内容帧：%s", title)
            return media.RESULT_NO_PLAYER

        def tick(ratio: float) -> None:
            """把滚动比例转成界面文本。"""
            if on_progress is None:
                return
            on_progress("文档", f"{int(ratio * 100)}%")

        scanner.logger.info(
            "开始阅读文档：%s（停留 %ss，%s）",
            title,
            int(stay),
            "新标签" if extra else "当前页",
        )
        scrolled = scroll_through(
            frame,
            seconds=stay,
            stop_event=stop_event,
            on_progress=tick,
            sleeper=sleeper,
        )
        if stop_event is not None and stop_event.is_set():
            scanner.logger.info("文档阅读被用户停止：%s", title)
            return media.RESULT_STOPPED
        if not scrolled:
            # 不是错误：原生 PDF 插件帧里没有 DOM，只能靠停留时长
            scanner.logger.info(
                "内容帧不可滚动，已按停留时长等待：%s（多为原生 PDF 预览）", title
            )
            linger_left = 0.0
        else:
            # 滚动只花几秒，剩下的停留时间用来等平台落库；期间一旦出现完成标记
            # 就直接收工，不再空等满 ``doc_max_stay_sec``
            linger_left = max(0.0, stay - SCROLL_STEPS * SCROLL_STEP_SEC)

        if linger_left > 0:
            finished, interrupted = _linger_for_finish(
                holder,
                jobid,
                linger_left,
                stop_event=stop_event,
                sleeper=sleeper,
            )
            if interrupted:
                scanner.logger.info("文档阅读被用户停止：%s", title)
                return media.RESULT_STOPPED
            if finished:
                scanner.logger.info("已滚到底且平台已标完成，提前结束停留：%s", title)
                return media.RESULT_DONE

        # 滚到底后再停一下，等平台进度上报落库
        if not media.dwell(
            min(TAIL_SEC, stay), stop_event=stop_event, step_sec=1.0
        ):
            return media.RESULT_STOPPED

        if media.wait_finished(
            holder,
            jobid,
            rounds=FINISH_ROUNDS,
            interval_sec=FINISH_INTERVAL_SEC,
            stop_event=stop_event,
            log=lambda msg: scanner.logger.info("%s", msg),
        ):
            scanner.logger.info("文档任务已完成：%s", title)
            return media.RESULT_DONE

        scanner.logger.warning(
            "文档已读完但平台完成标记未出现：%s（可能要求更长时间，也可能已读未记）",
            title,
        )
        return media.RESULT_UNVERIFIED
    finally:
        # 临时标签必须关掉：多开标签会占用同账号会话，视频那侧的风控红线里
        # 「同账号两个 study 标签」会被判多终端登录
        for page in extra:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
