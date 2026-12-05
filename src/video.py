"""视频任务自动化：真播放 + 平台完成校验。

这个模块替换掉原来的接口桩。玩法按调研报告 D4 落地，四条硬约束决定了实现形状：

1. **必须静音**：不静音浏览器会拦截自动播放，`play()` 直接 reject。
2. **倍速上限 2.0**：前端只认 0.75/1/1.25/1.5/2，填更高会被风控重置回 1x。
3. **完成线是「看过 90%」而不是 `ended`**：所以判定不能只等 `ended` 事件。
4. **暂停是常态**：心跳上报、切前台、缓冲都会让 `paused` 变 true（实测 3–70 秒），
   每轮巡检要唤回 `play()`，否则会被误判成卡死。

最后一条尤其重要：**本地看到 90% 只是「我播够了」，不等于平台认可**。因此
``play_task`` 在播完后一定回查 ``.ans-job-finished``，查不到就报 ``unverified``
让人来看，绝不自己写「完成」。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

import media
import scanner

# 巡检间隔：与播放器心跳（8 秒一次）错开，避免每次都在心跳窗口里读状态
POLL_SEC = 3.0
# 单节视频的等待上限。这里的上限只是防止时长读成天文数字时无限挂住，
# 绝不用它来推断「完成了」。
MAX_WAIT_SEC = 4 * 3600.0
# 连续多少次读不到播放器才判定「没有播放器」
MAX_MISSING = 5
# 播完后「先看一眼」平台标记的等待秒数。
#
# 以前是在这里连着复核 4 轮 × 8 秒（后来放宽到 6 × 10），把整轮卡在「等一个可能
# 几十秒后才出现的标记」。实测同一门课 3:45 那节 8 秒就有，8:05 那节等满 60 秒
# 也没有。现在只等这一次：没出现就挂起（``media.RESULT_DEFERRED``），继续跑下一节，
# 回头用章节树的完成图标复核并把进度补记上。
QUICK_CONFIRM_SEC = 8.0
# 等视频元数据（时长）的上限。弱网下能拖十几秒，但超过这个数就让 play() 自己触发
# 加载，不能为了读一个时长把整节卡在这里。
META_WAIT_MS = 8000
# 开播后的预热期：这段时间内不判「看够了」。
#
# 原因不是保守，是真机实测的必需品：播放器一进页面就在 ``currentTime`` 里显示**本地
# 上次位置**（实测 3:53/3:59，97%），而 ``play()`` 之后它会向服务端同步，把位置拉回
# 服务端记录的进度（实测回落到 1:59）。如果第一轮巡检就读到 97% 并判定完成，平台
# 那边其实只记着 50%，完成标记永远不出现——表现就是「刚播放就跳过去」。
#
# seek 到 0 也没用：播放器会把位置重新同步回服务端进度，实测设 0 后仍从 1:59 起播。
# 所以只能等它稳定，不猜它的位置。
WARMUP_SEC = 8.0
# 进度连续多少次巡检没有前进就判定卡住。实测暂停（心跳上报、缓冲）最长 70 秒，
# 取 40 轮 × 3 秒 = 120 秒，留出余量；再长就不是「等缓冲」而是真卡了。
STALL_POLLS = 40

# 内部状态：本地看够了 / 等到超时 / 进度不再前进
_WATCHED = "watched"
_TIMEOUT = "timeout"
_STALLED = "stalled"

# 开播前先把元数据加载出来：未播放时 ``duration`` 是 NaN，日志里的时长只能显示
# 「未知」，等待上限也会退化到 4 小时。只加载元数据、不播放，不产生观看上报。
_META_JS = """
async (timeoutMs) => {
  const v = document.querySelector('video');
  if (!v) return null;
  const from = v.currentTime || 0;
  if (isFinite(v.duration) && v.duration > 0) {
    return {cur: from, dur: v.duration, loaded: true};
  }
  try { v.preload = 'metadata'; v.load(); } catch (e) {}
  await new Promise((res) => {
    let done = false;
    const fin = () => { if (!done) { done = true; res(); } };
    v.addEventListener('loadedmetadata', fin, {once: true});
    v.addEventListener('error', fin, {once: true});
    setTimeout(fin, timeoutMs);
  });
  // load() 会把播放位置重置回 0，这里把位置还回去。位置本身不可信（见 WARMUP_SEC），
  // 这里只负责「别顺手改变它」。
  if (from > 0) { try { v.currentTime = from; } catch (e) {} }
  return {cur: from, dur: isFinite(v.duration) ? v.duration : 0,
          loaded: isFinite(v.duration) && v.duration > 0};
}
"""

_START_JS = """
(args) => {
  const v = document.querySelector('video');
  if (!v) return null;
  const [speed, mute] = args;
  if (mute) { v.muted = true; v.defaultMuted = true; v.volume = 0; }
  try { v.playbackRate = speed; } catch (e) {}
  const p = v.play();
  if (p && p.catch) p.catch(() => {});
  const big = document.querySelector('.vjs-big-play-button');
  if (big) big.click();
  return {cur: v.currentTime || 0, dur: v.duration || 0,
          paused: !!v.paused, ended: !!v.ended, rate: v.playbackRate};
}
"""

_STATE_JS = """
() => {
  const v = document.querySelector('video');
  if (!v) return null;
  return {cur: v.currentTime || 0, dur: v.duration || 0,
          paused: !!v.paused, ended: !!v.ended, rate: v.playbackRate};
}
"""

_RESUME_JS = """
(speed) => {
  const v = document.querySelector('video');
  if (!v) return false;
  v.muted = true;
  try { if (Math.abs(v.playbackRate - speed) > 0.01) v.playbackRate = speed; } catch (e) {}
  const p = v.play();
  if (p && p.catch) p.catch(() => {});
  return true;
}
"""

# 收尾：降回 1x、跳到末尾前一点点继续播，让播放器把最后一段进度上报出去。
# 不能用 2x 收尾——2x 下 8 秒心跳跨 16 秒内容，末段容易整段落在上报窗口之外。
_FINISH_JS = """
(args) => {
  const v = document.querySelector('video');
  if (!v) return null;
  const [tail] = args;
  try { v.playbackRate = 1.0; } catch (e) {}
  if (isFinite(v.duration) && v.duration > 0) {
    const target = Math.max(0, v.duration - tail);
    if (v.currentTime < target) { try { v.currentTime = target; } catch (e) {} }
  }
  const p = v.play();
  if (p && p.catch) p.catch(() => {});
  return {cur: v.currentTime || 0, dur: v.duration || 0,
          paused: !!v.paused, ended: !!v.ended, rate: v.playbackRate};
}
"""

# 视频内嵌弹窗题：不答会暂停播放；答错不影响视频进度，所以选第一个交上去即可
_QUIZ_JS = """
() => {
  const selectors = ['.ans-videoquiz', '#videoquiz', '.videoquiz'];
  for (const sel of selectors) {
    const box = document.querySelector(sel);
    if (!box) continue;
    const rect = box.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) continue;  // 隐藏的容器不算
    const opt = box.querySelector(
      'input[type=radio], input[type=checkbox], .ans-videoquiz-opt, li'
    );
    if (opt) opt.click();
    const btn = box.querySelector(
      '.ans-videoquiz-submit, .videoquiz-submit, button, input[type=submit]'
    );
    if (btn) btn.click();
    return true;
  }
  return false;
}
"""


def find_player(holder):
    """在页面所有 frame 里找一个含 ``<video>`` 的帧。

    不写死「iframe#iframe → ans-insertvideo-online → video/index.html」这条四层
    路径：不同课程版本、不同任务点（直播回放、外链视频）层数不一样，写死就只在
    测过的那门课上能用。按「谁有 video 算谁」找，代价是遍历 frame，但几十个
    frame 也就是毫秒级。

    Args:
        holder: 停在章节学习页的 Page。

    Returns:
        Frame | None: 含视频元素的帧；没找到返回 None。
    """
    try:
        frames = list(holder.frames)
    except Exception:  # noqa: BLE001
        return None
    for frame in frames:
        try:
            if frame.locator("video").count() > 0:
                return frame
        except Exception:  # noqa: BLE001
            # 跨域 / 正在导航的 frame 会瞬时报错，跳过继续找
            continue
    return None


def _read_state(frame) -> Optional[dict[str, Any]]:
    """读取播放器当前状态；读不到返回 None。"""
    try:
        state = frame.evaluate(_STATE_JS)
    except Exception:  # noqa: BLE001
        return None
    return state if isinstance(state, dict) else None


def _load_metadata(frame) -> Optional[dict[str, Any]]:
    """确保播放器已加载元数据（时长），返回含 ``cur`` / ``dur`` 的状态。

    真机上未播放时 ``duration`` 是 ``NaN``，于是日志里的时长只能显示「未知」、
    ``play_task`` 的等待上限会退化到 4 小时（实测「播放前 cur=233 dur=0」）。
    这里在 ``play()`` 之前先调一次 ``video.load()`` 只加载元数据：它不播放、不上报，
    代价是多等 1–3 秒；``load()`` 会重置 ``currentTime``，所以读完把位置还回去。

    返回的 ``cur`` 是**播放器的本地记忆位置**，不代表平台认可的进度——判断完成
    要看 ``WARMUP_SEC`` 之后的实际播放，不能用这个值。

    Args:
        frame: 含 ``<video>`` 的帧。

    Returns:
        dict | None: ``{cur, dur, loaded}``；读不到返回 None。
    """
    try:
        state = frame.evaluate(_META_JS, META_WAIT_MS)
    except Exception as exc:  # noqa: BLE001
        scanner.logger.warning("读取视频元数据失败：%s", exc)
        return None
    return state if isinstance(state, dict) else None


def _start(frame, speed: float, mute: bool) -> Optional[dict[str, Any]]:
    """设置静音与倍速并开始播放。"""
    try:
        state = frame.evaluate(_START_JS, [speed, mute])
    except Exception as exc:  # noqa: BLE001
        scanner.logger.warning("启动播放失败：%s", exc)
        return None
    return state if isinstance(state, dict) else None


def _resume(frame, speed: float) -> bool:
    """把被暂停的播放器唤回播放状态。"""
    try:
        return bool(frame.evaluate(_RESUME_JS, speed))
    except Exception:  # noqa: BLE001
        return False


def _answer_popup_quiz(frame) -> bool:
    """处理视频内嵌弹窗题（有则答，无则什么都不做）。"""
    try:
        return bool(frame.evaluate(_QUIZ_JS))
    except Exception:  # noqa: BLE001
        return False


def _finalize_playback(frame, duration: float, hold_sec: float = 5.0) -> None:
    """切节前补齐末尾：降回 1x、跳到末尾前 2 秒继续播几秒。

    真机上是这么翻车的：8:05 的视频按 2x 播到 90.3% 就切走，平台完成标记等到
    复核结束都没出现；同一门课 3:45 那节 90.7% 却过了。差别就是最后一小段有没有
    被上报——2x 下 8 秒心跳跨 16 秒内容，末段很容易整段落在上报窗口外。

    这里不做「猜服务端阈值」的事，只做一件确定有用的事：用 1x 把最后 2 秒真的播完，
    让心跳带着接近 100% 的位置多上报两次。失败就跳过，不影响后面的复核。

    Args:
        frame: 含 ``<video>`` 的 frame。
        duration: 视频总时长（秒）；非正数时直接跳过。
        hold_sec: 补齐后继续播放的秒数（1x 下即真实播放时长）。

    Returns:
        None
    """
    if duration <= 0:
        return
    try:
        state = frame.evaluate(_FINISH_JS, [2.0])
    except Exception as exc:  # noqa: BLE001
        scanner.logger.debug("补齐末尾失败（忽略）：%s", exc)
        return
    if not isinstance(state, dict):
        return
    scanner.logger.info(
        "补齐末尾：1x 播放 %s 秒（当前 %s / %s）",
        int(hold_sec),
        media.format_duration(state.get("cur")),
        media.format_duration(state.get("dur")),
    )
    try:
        frame.wait_for_timeout(int(hold_sec * 1000))
    except Exception:  # noqa: BLE001
        pass


def poll_until_watched(
    read_state: Callable[[], Optional[dict[str, Any]]],
    resume: Optional[Callable[[], Any]] = None,
    answer_quiz: Optional[Callable[[], Any]] = None,
    *,
    stop_event: Any = None,
    on_tick: Optional[Callable[[float, float], None]] = None,
    poll_sec: float = POLL_SEC,
    max_wait_sec: float = MAX_WAIT_SEC,
    done_ratio: float = media.DONE_RATIO,
    warmup_sec: float = 0.0,
    sleeper: Callable[[float], None] = time.sleep,
    max_missing: int = MAX_MISSING,
    max_stall_polls: int = STALL_POLLS,
) -> str:
    """轮询播放状态直到「看够」、被停止、卡住或超时。

    抽成只依赖注入动作的纯轮询函数，好处是这段最容易出错的逻辑可以在没有浏览器
    的情况下用假播放器测：暂停唤回、进度回调、停止响应、停顿兜底、超时兜底。

    **停顿检测是必需的**，不是保险丝：真机上见过 ``duration`` 为 0 的播放器（元
    数据没加载出来），此时 ``watch_enough`` 永远返回 False；不检测就会一直等到
    4 小时上限，用户看到的是「一直在播但没进度」。

    **预热期也是必需的**：开播瞬间读到的可能是播放器的本地记忆位置（见
    ``WARMUP_SEC``），此时判完成会让真正的播放从头再来一遍，且平台完成标记永不出现。

    Args:
        read_state: 返回 ``{cur, dur, paused, ended, rate}`` 的函数，读不到返回 None。
        resume: 唤回播放的函数。
        answer_quiz: 处理弹窗题的函数。
        stop_event: 停止信号，置位后立即返回。
        on_tick: 每次巡检回调 ``on_tick(cur, dur)``。
        poll_sec: 巡检间隔秒数。
        max_wait_sec: 总等待上限。
        done_ratio: 完成线比例。
        warmup_sec: 开播后多少秒内不判完成；0 表示不设预热（保持旧行为）。
        sleeper: 睡眠函数，测试可注入。
        max_missing: 连续读不到播放器的次数上限。
        max_stall_polls: 进度连续不前进的巡检次数上限。

    Returns:
        str: ``watched`` / ``stopped`` / ``no_player`` / ``stalled`` / ``timeout``。
    """
    waited = 0.0
    missing = 0
    stall = 0
    last_current = -1.0
    while waited < max_wait_sec:
        if stop_event is not None and stop_event.is_set():
            return media.RESULT_STOPPED

        state = read_state()
        if not state:
            missing += 1
            if missing >= max_missing:
                return media.RESULT_NO_PLAYER
        else:
            missing = 0
            if answer_quiz is not None:
                try:
                    answer_quiz()
                except Exception:  # noqa: BLE001
                    pass
            current = float(state.get("cur") or 0)
            duration = float(state.get("dur") or 0)
            if on_tick is not None:
                try:
                    on_tick(current, duration)
                except Exception:  # noqa: BLE001
                    pass
            warmed = waited >= warmup_sec
            if warmed and (
                state.get("ended") or media.watch_enough(current, duration, done_ratio)
            ):
                return _WATCHED

            # 位置有变化就清零停顿计数。**倒退也算变化**：播放器向服务端同步进度时
            # 位置会从本地记忆值掉回服务端值（实测 3:53 → 1:59），若把倒退当成
            # 「没前进」，这 120 秒里会一直累加，最后误报 stalled。
            if abs(current - last_current) > 0.05:
                last_current = current
                stall = 0
            else:
                stall += 1
                if stall >= max_stall_polls:
                    return _STALLED

            if state.get("paused") and resume is not None:
                try:
                    resume()
                except Exception:  # noqa: BLE001
                    pass

        sleeper(poll_sec)
        waited += poll_sec

    return _TIMEOUT


def play_task(
    holder,
    task: dict[str, Any],
    cfg: Any,
    *,
    stop_event: Any = None,
    on_progress: Optional[Callable[[str, str], None]] = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> str:
    """播放一个视频任务点，返回结果标记（取值见 ``media.RESULT_*``）。

    流程：切卡片 → 找播放器（找不到就点一下任务点再找）→ 静音按配置倍速开播 →
    轮询到看够 → 等心跳后回查平台完成标记。

    Args:
        holder: 停在章节学习页的 Page。
        task: ``scanner.scan_tasks`` 给出的任务点，需要 card / jobid / title。
        cfg: 运行配置，读取 ``task.video_speed`` 与 ``task.video_mute``。
        stop_event: 停止信号。
        on_progress: 进度回调 ``fn(label, detail)``，如 ``("视频", "01:23 / 12:30")``。
        sleeper: 睡眠函数，测试可注入。

    Returns:
        str: ``done`` / ``unverified`` / ``no_player`` / ``stopped``。
    """
    title = str(task.get("title") or "视频")
    jobid = str(task.get("jobid") or "")
    speed = media.pick_speed(getattr(cfg.task, "video_speed", 2.0))
    mute = bool(getattr(cfg.task, "video_mute", True))

    media.open_card(holder, int(task.get("card") or 0))
    frame = find_player(holder)
    if frame is None:
        scanner.logger.info("未找到播放器，尝试点击任务点后重试：%s", title)
        media.click_task(holder, jobid)
        for _ in range(20):
            holder.wait_for_timeout(500)
            frame = find_player(holder)
            if frame is not None:
                break
    if frame is None:
        scanner.logger.warning("任务点里没有视频元素：%s", title)
        return media.RESULT_NO_PLAYER

    # 先把元数据加载出来：未播放时 duration 是 NaN，日志只能显示「未知」，等待
    # 上限也会退化到 4 小时。注意这里读到的位置是播放器的**本地记忆值**，不能用来
    # 判断进度（见 WARMUP_SEC），只用于日志。
    initial = _load_metadata(frame) or _read_state(frame)
    if initial:
        scanner.logger.info(
            "播放器当前记录位置 %s / %s（本地记忆值，播放后会向服务端同步）：%s",
            media.format_duration(initial.get("cur")),
            media.format_duration(initial.get("dur")),
            title,
        )
    state = _start(frame, speed, mute)
    if state is None:
        scanner.logger.warning("播放器未能启动：%s", title)
        return media.RESULT_NO_PLAYER

    duration = float(state.get("dur") or 0)
    scanner.logger.info(
        "开始播放：%s（时长 %s，倍速 %sx，静音 %s）",
        title,
        media.format_duration(duration) if duration else "未知",
        speed,
        mute,
    )

    def tick(current: float, total: float) -> None:
        """把原始秒数转成界面友好的进度文本。"""
        if on_progress is None:
            return
        on_progress(
            "视频",
            f"{media.format_duration(current)} / {media.format_duration(total)}",
        )

    # 时长未知时不按「时长 × 系数」估上限，直接用保守上限
    limit = MAX_WAIT_SEC if duration <= 0 else min(MAX_WAIT_SEC, duration * 2 + 600)
    outcome = poll_until_watched(
        lambda: _read_state(frame),
        resume=lambda: _resume(frame, speed),
        answer_quiz=lambda: _answer_popup_quiz(frame),
        stop_event=stop_event,
        on_tick=tick,
        max_wait_sec=limit,
        warmup_sec=WARMUP_SEC,
        sleeper=sleeper,
    )

    if outcome == media.RESULT_STOPPED:
        scanner.logger.info("视频播放被用户停止：%s", title)
        return media.RESULT_STOPPED
    if outcome in (media.RESULT_NO_PLAYER, _TIMEOUT, _STALLED):
        reason = {
            media.RESULT_NO_PLAYER: "播放器丢失",
            _TIMEOUT: "等待超时",
            _STALLED: "进度长时间不前进（多为视频源无响应或时长读取失败）",
        }[outcome]
        scanner.logger.warning("视频未播放到完成线即中断：%s（%s）", title, reason)
        return media.RESULT_UNVERIFIED

    scanner.logger.info("已看过完成线，补齐末尾后先看一次平台标记：%s", title)
    _finalize_playback(frame, duration)
    if media.wait_finished(
        holder,
        jobid,
        rounds=1,
        interval_sec=QUICK_CONFIRM_SEC,
        stop_event=stop_event,
        log=lambda msg: scanner.logger.info("%s", msg),
    ):
        scanner.logger.info("视频任务已完成：%s", title)
        return media.RESULT_DONE

    # 标记没刷出来不代表没算，只是服务端还没落库。这里**不再干等**：把这一节交给
    # 上层挂起，继续跑下一节，回头用章节树图标复核（见 SectionRunner._resolve_pending）。
    scanner.logger.info(
        "平台标记暂未出现，先挂起待回查（继续下一节）：%s", title
    )
    return media.RESULT_DEFERRED
