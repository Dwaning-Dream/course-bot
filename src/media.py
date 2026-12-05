"""视频 / 文档任务点的公共页面操作。

学习通的一节内容按「卡片」分页，视频与文档都可能落在不同卡片上。两类任务在页面上
共用同一套动作链：**切到目标卡片 → 点任务点（触发加载）→ 在子 frame 里操作 →
回查 ``.ans-job-finished``**，差异只在具体玩法（播放 vs 滚动阅读）。

把公共部分集中在这里，而不是让 video / document 各写一遍，是为了避免两份实现
在「怎么判定完成」这种要命的地方慢慢漂移：一旦判定口径不一致，就会出现「视频算
完成、文档不算」的诡异结果，而排查起来要翻两个文件。

判定原则（与项目一贯的「宁停不错」一致）：只认平台给的 ``.ans-job-finished``。
自己数着播放秒数、自己滚动到底，都只是「我做了动作」，不等于「平台认可了」。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

import scanner

# 任务结果标记：平台已确认完成
RESULT_DONE = "done"
# 动作做完了，但平台完成标记没出现（延迟、风控、或根本没被认可）
RESULT_UNVERIFIED = "unverified"
# 播够了、只是平台标记还没刷出来：先不阻塞，挂起等后续回查。
#
# 真机实测这个延迟很常见：同一门课 3:45 那节播完 8 秒就标完成，8:05 那节等满
# 60 秒还没动静。继续干等只是把整轮拖慢，不如先去做下一节，回头再用章节树的
# 完成图标复核——图标是服务端渲染的，不受当前停在哪个节影响。
RESULT_DEFERRED = "deferred"
# 页面结构对不上，连播放器 / 阅读器都没找到
RESULT_NO_PLAYER = "no_player"
# 用户主动停止
RESULT_STOPPED = "stopped"

# 平台允许的倍速档位。实测 video.js 菜单只有这几个，填 3x / 4x 会被前端风控
# 重置回 1x——比老实开 2x 还慢，所以必须夹取而不是原样下传。
ALLOWED_SPEEDS = (0.75, 1.0, 1.25, 1.5, 2.0)
MAX_SPEED = 2.0

# 观看完成线：看过总时长的 98% 才算达标。
#
# 一直是 90%，真机上吃了亏：8:05 的视频在 2x 下播到 90.3% 就切节，平台
# ``.ans-job-finished`` 到最后都没出现（同一门课 3:45 那节 90.7% 却过了）。
# 服务端记的是播放器上报的位置，末段越接近 100% 越稳；多播几秒远比「判失败、
# 整节重来」便宜，所以把线提到 98%。真的播不动时 ``ended`` 会兜底，不会卡死。
DONE_RATIO = 0.98


def format_duration(seconds: Any) -> str:
    """把秒数格式化成 ``分:秒``（超过一小时用 ``时:分:秒``）。

    用于日志与 GUI 进度显示。非法值（None、负数、NaN 字符串）统一返回 ``--:--``，
    因为视频元数据在加载完成前就是 ``NaN``，此时显示「0:00」会让人误以为视频是空的。

    Args:
        seconds: 秒数，可为 float / int / 字符串。

    Returns:
        str: 形如 ``12:30``、``1:02:03`` 或 ``--:--``。
    """
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "--:--"
    if total < 0:
        return "--:--"
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def pick_speed(configured: Any) -> float:
    """把配置倍速压到平台允许的最高档位。

    配置允许写到 3.0（``config._validate`` 的上限），但前端只认到 2.0，写更高会被
    重置回 1x。这里夹到 2.0 的意义不是「保守」，而是**避免实际更慢**。

    Args:
        configured: 配置里的倍速。

    Returns:
        float: 不超过 2.0 的可用倍速；非法值回退 1.0。
    """
    try:
        speed = float(configured)
    except (TypeError, ValueError):
        return 1.0
    if speed <= 0:
        return 1.0
    return min(speed, MAX_SPEED)


def watch_enough(current: Any, duration: Any, ratio: float = DONE_RATIO) -> bool:
    """判断已看时长是否达到完成线。

    时长未知（``NaN`` / 0）时一律返回 False：宁可按未完成继续等，也不要因为元数据
    没加载出来就把「刚开始播」当成「看完了」。

    Args:
        current: 当前播放位置（秒）。
        duration: 视频总时长（秒）。
        ratio: 完成线比例，默认 0.9。

    Returns:
        bool: 达到完成线返回 True。
    """
    try:
        cur = float(current)
        dur = float(duration)
    except (TypeError, ValueError):
        return False
    if dur <= 0 or cur <= 0:
        return False
    return cur >= dur * ratio


# ---------- 页面动作 ----------


def task_frame(holder, timeout_ms: int = 3000):
    """取任务点容器所在的 frame。

    任务列表在四层 iframe 里，不同账号 / 课程可能落在不同层，因此按「谁命中算谁」
    查找，不写死 frame 序号（与 ``scanner.scan_tasks`` 的做法保持一致）。

    Args:
        holder: 停在章节学习页的 Page。
        timeout_ms: 最长等待毫秒数。

    Returns:
        Frame | None: 命中的 frame；超时返回 None。
    """
    return scanner._frame_with(holder, scanner.TASK_ITEM, timeout_ms=timeout_ms)


def _locate_box(frame, jobid: str = ""):
    """在任务帧里定位任务点容器。

    优先按 ``iframe[jobid=...]`` 精确匹配；jobid 有时只写在 iframe 的 data 属性
    JSON 里，此时退化为第一个任务点——单卡片节通常只有一个，够用。

    Args:
        frame: 任务点所在 frame。
        jobid: 任务点 id，可为空。

    Returns:
        Locator | None: 命中且数量大于 0 的 locator；找不到返回 None。
    """
    if frame is None:
        return None
    if jobid:
        try:
            box = frame.locator(f'div.ans-attach-ct:has(iframe[jobid="{jobid}"])').first
            if box.count() > 0:
                return box
        except Exception:  # noqa: BLE001
            pass
    try:
        box = frame.locator(scanner.TASK_ITEM).first
        return box if box.count() > 0 else None
    except Exception:  # noqa: BLE001
        return None


def open_card(holder, card: int) -> None:
    """切到任务点所在的内容卡片。

    一节的视频、文档、作业常常分散在多张卡片上，不先切卡片就找不到目标 iframe。
    只有一张卡片时直接返回，省掉一次无谓的点击与等待。

    Args:
        holder: 停在章节学习页的 Page。
        card: 卡片序号（0 基），来自 ``scanner.scan_tasks``。

    Returns:
        None
    """
    try:
        total = holder.locator(".prev_list li").count()
    except Exception:  # noqa: BLE001
        return
    if total <= 1 or not (0 <= card < total):
        return
    try:
        holder.locator(".prev_list li").nth(card).click()
        holder.wait_for_timeout(3000)
    except Exception as exc:  # noqa: BLE001
        scanner.logger.warning("切换章节内卡片 %d 失败：%s", card, exc)


def click_task(holder, jobid: str = "") -> bool:
    """点击任务点，触发播放器 / 阅读器加载。

    部分课程的媒体任务点是「点开才加载」的：不点，iframe 里就是一张封面图，
    永远等不到 ``<video>``。点击失败不抛错——调用方会走「找不到播放器」的分支，
    那里有更完整的诊断信息。

    Args:
        holder: 停在章节学习页的 Page。
        jobid: 任务点 id，可为空。

    Returns:
        bool: 点击动作是否成功发出。
    """
    box = _locate_box(task_frame(holder), jobid)
    if box is None:
        return False
    try:
        box.scroll_into_view_if_needed(timeout=3000)
    except Exception:  # noqa: BLE001
        pass
    try:
        box.click(timeout=8000)
        return True
    except Exception as exc:  # noqa: BLE001
        scanner.logger.warning("点击任务点 %s 失败：%s", jobid or "?", exc)
        return False


def task_finished(holder, jobid: str = "") -> bool:
    """回查任务点容器上是否已有 ``.ans-job-finished``。

    这是唯一的「平台认可」判据：本地播放到 90%、本地滚动到底，都只是动作完成。

    Args:
        holder: 停在章节学习页的 Page。
        jobid: 任务点 id，可为空。

    Returns:
        bool: 平台已标完成返回 True。
    """
    box = _locate_box(task_frame(holder), jobid)
    if box is None:
        return False
    try:
        return "ans-job-finished" in (box.get_attribute("class") or "")
    except Exception:  # noqa: BLE001
        return False


def wait_finished(
    holder,
    jobid: str = "",
    *,
    rounds: int = 4,
    interval_sec: float = 8.0,
    stop_event: Any = None,
    log: Optional[Callable[[str], None]] = None,
) -> bool:
    """等心跳回传后轮询完成标记。

    播放结束不代表平台立刻记完成：播放器每 8 秒向服务端上报一次进度，最后一段要等
    心跳落库，``.ans-job-finished`` 才会出现。实测常常晚几秒到半分钟，因此这里最多
    重试 4 轮、每轮 8 秒，而不是播完立刻判定失败。

    Args:
        holder: 停在章节学习页的 Page。
        jobid: 任务点 id。
        rounds: 最多重试轮数。
        interval_sec: 每轮等待秒数。
        stop_event: 停止信号，置位后立即返回。
        log: 日志回调，为空则用模块 logger。

    Returns:
        bool: 平台已标完成返回 True。
    """
    emit = log or (lambda msg: scanner.logger.info("%s", msg))
    for index in range(rounds):
        if stop_event is not None and stop_event.is_set():
            return False
        holder.wait_for_timeout(int(interval_sec * 1000))
        if task_finished(holder, jobid):
            return True
        emit(f"完成标记未出现，第 {index + 1}/{rounds} 轮复核")
    return False


# ---------- 滚动阅读（文档任务用） ----------


_SCROLL_METRICS_JS = """
() => {
  // 取「可滚动高度最大」的容器，而不是第一个够大的就返回。
  // 实测 modules/pdf 的外层文档只有 34px 溢出，真正的阅读容器在里面一个 div 上，
  // 早退会让人以为这个 PDF 根本不能滚。
  let best = null;
  let bestGap = 0;
  const consider = (el) => {
    if (!el) return;
    const gap = el.scrollHeight - el.clientHeight;
    if (gap > bestGap) { bestGap = gap; best = el; }
  };
  consider(document.scrollingElement);
  consider(document.body);
  consider(document.documentElement);
  for (const el of document.querySelectorAll('div')) consider(el);
  if (!best || bestGap <= 8) return {gap: bestGap, top: 0};
  window.__cbScrollTarget = best;
  return {gap: bestGap, top: best.scrollTop};
}
"""


def scroll_metrics(frame) -> dict[str, float]:
    """读取当前 frame 内可滚动区域的高度与位置。

    找不到可滚动容器时返回 ``gap=0``：调用方据此改为「只停留不滚动」，而不是
    假装自己滚动过了。原生 PDF 插件帧（``application/pdf``）就是这种情况——里面
    没有 DOM，无法滚动，只能靠停留时长赌平台自己的计时。

    Args:
        frame: 文档内容所在 frame。

    Returns:
        dict[str, float]: 含 ``gap``（可滚动高度）与 ``top``（当前位置）。
    """
    try:
        data = frame.evaluate(_SCROLL_METRICS_JS)
    except Exception:  # noqa: BLE001
        return {"gap": 0.0, "top": 0.0}
    if not isinstance(data, dict):
        return {"gap": 0.0, "top": 0.0}
    return {
        "gap": float(data.get("gap") or 0),
        "top": float(data.get("top") or 0),
    }


def scroll_to(frame, position: float) -> None:
    """把内容滚到指定位置。

    Args:
        frame: 文档内容所在 frame。
        position: 目标 scrollTop。

    Returns:
        None
    """
    try:
        frame.evaluate(
            """(y) => {
                const el = window.__cbScrollTarget;
                if (el) { el.scrollTop = y; }
                const doc = document.scrollingElement || document.body;
                if (doc) { doc.scrollTop = y; }
            }""",
            position,
        )
    except Exception:  # noqa: BLE001
        pass


def dwell(seconds: float, *, stop_event: Any = None, step_sec: float = 1.0) -> bool:
    """按秒分段睡眠，支持中途停止。

    不用 ``wait_for_timeout`` 是因为它不可中断：用户关窗或点停止后还要干等几十秒，
    在 GUI 里表现为「已经点了停止但还卡着」。

    Args:
        seconds: 总停留秒数。
        stop_event: 停止信号，置位后立即返回。
        step_sec: 分片粒度。

    Returns:
        bool: 完整等待返回 True，被中断返回 False。
    """
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        if stop_event is not None and stop_event.is_set():
            return False
        time.sleep(min(step_sec, remaining))
        remaining -= step_sec
    return True
