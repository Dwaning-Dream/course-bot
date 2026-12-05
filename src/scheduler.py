"""章节任务调度：主循环、异常重试、断点续跑。"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from config import Config
from db import get_pending_tasks, insert_answer, insert_pending, update_task_status
from exceptions import (
    AppError,
    LoginExpiredError,
    PageChangedError,
    QuotaExhaustedError,
    SelectorNotReadyError,
)
from logger import get
from models import ErrorType, PendingReason, QueryResult, Task, TaskStatus, TaskType, VerifyResult
from answer_query import query as query_answers
from verifier import Verifier

logger = get(__name__)

RETRYABLE = {
    ErrorType.NETWORK_TIMEOUT,
    ErrorType.API_ERROR,
}
MAX_PAGE_RETRIES = 1

# 节级执行器的契约：给定学习通节 id 与标题，跑完整节，返回结果标记字符串。
# 结果取值沿用调用方的 RESULT_* 常量（submitted / discuss / no_task / ...），
# 调度层不解释含义，只做透传，避免 scheduler 反向依赖页面层。
SectionHandler = Callable[[str, str], str]


class Scheduler:
    def __init__(
        self,
        cfg: Config,
        conn,
        verifier: Verifier,
        signals: Optional[object] = None,
        stop_event: Optional[threading.Event] = None,
        handlers: Optional[dict] = None,
        section_handler: Optional[SectionHandler] = None,
    ):
        """组装调度器所需的全部依赖，构造阶段不做任何 IO。

        处理器通过字典注入而非在类内直接 import，是为了让 scheduler 不依赖页面
        层：video/document/scanner 尚未实现时，单元测试可以塞入假处理器验证调度
        逻辑本身。

        ``section_handler`` 是「节级执行器」，与 ``handlers`` 的「任务级处理器」并存：
        学习通页面上一节是一个整体（一页多题的作业、多个话题的讨论），拆成一行一个
        任务反而会把流程切断；而 tasks 表目前也没有真实入口写入。因此 GUI 主流程走
        节级，任务级保留给将来能独立执行的任务点。

        Args:
            cfg: 运行配置，读取任务间隔与重试策略。
            conn: SQLite 连接，用于读写任务状态与答案记录。
            verifier: 答案一致性判定器。
            signals: 具备 task_started/progress_changed 等信号的 Qt 对象，可为空。
            stop_event: 停止信号；为空时自建，保证 stop() 始终有对象可置位。
            handlers: 任务类型 → 处理函数的映射，quiz 走内置流程不在此表中。
            section_handler: 节级执行器，签名 ``(节id, 标题) -> 结果标记``。

        Returns:
            None: 构造函数无返回值。
        """
        self.cfg = cfg
        self.conn = conn
        self.verifier = verifier
        self.signals = signals
        self.stop_event = stop_event or threading.Event()
        self.handlers = handlers or {}
        self.section_handler = section_handler

    def _emit(self, name: str, *args) -> None:
        """按名字向 GUI 发信号，信号不存在时静默跳过。

        用 getattr 动态取信号而不是写死引用，使同一份调度代码可在无 GUI 的测试
        环境下运行（signals 为 None）。

        Args:
            name: 信号名，如 ``progress_changed``。
            *args: 该信号的参数，原样透传。

        Returns:
            None
        """
        signal = getattr(self.signals, name, None) if self.signals else None
        if signal is not None:
            signal.emit(*args)

    def stop(self) -> None:
        """请求停止调度。

        仅置位事件，由主循环在每个任务边界检查，因此不会中断正在执行的任务，
        避免页面操作做到一半被打断。

        Returns:
            None
        """
        self.stop_event.set()

    def run_section(self, section_ext_id: str, title: str = "") -> str:
        """执行一节（节级入口，GUI 与 GUI 化连跑走这里）。

        与 ``run_chapter`` 的区别是执行单元：这里把整节交给 ``section_handler``，
        由它内部走「采讲义 → 答题 / 回帖 → 提交 → 记进度」。不按 task 行拆分，因为
        学习通的一节在页面上就是一个整体，拆开会把「一页多题」的作业切断。

        **不做自动重试**：节级重试意味着整节重跑，而作业可能已经提交成功只是进度没
        写下来，重跑会有重复提交风险。出错一律原样返回，由上层（连跑循环）按
        「宁停不错」决定是否继续。

        Args:
            section_ext_id: 学习通节 id。
            title: 节标题，仅用于日志与界面提示。

        Returns:
            str: 结果标记；正常时是节执行器返回的标记（如 submitted / discuss），
            异常时为 ``error`` / ``quota`` / ``stopped``。

        Raises:
            RuntimeError: 未注入 section_handler 时抛出，属于装配错误，应尽早暴露。
        """
        if self.section_handler is None:
            raise RuntimeError(
                "Scheduler 未注入 section_handler，无法按节执行；"
                "请在装配处传 section_handler（见 main.py）"
            )
        if self.stop_event.is_set():
            logger.info("启动前已收到停止信号，跳过本节")
            return "stopped"

        self._emit("task_started", title or f"节 {section_ext_id}")
        logger.info("开始执行节 %s：%s", section_ext_id, title or "（无标题）")
        try:
            result = self.section_handler(section_ext_id, title)
        except QuotaExhaustedError as exc:
            # 额度耗尽不是故障，重试只会拿到同样的 4xx，必须停下来让人换模型
            self._emit("error_raised", exc.error_type.value, exc.message)
            logger.error("额度耗尽，本节中断：%s", exc.message)
            return "quota"
        except AppError as exc:
            self._emit("error_raised", exc.error_type.value, exc.message)
            logger.error("节 %s 执行失败：%s", section_ext_id, exc.message)
            return "error"
        except Exception as exc:  # noqa: BLE001
            self._emit("error_raised", ErrorType.UNKNOWN.value, str(exc))
            logger.exception("节 %s 执行未预期错误", section_ext_id)
            return "error"

        logger.info("节 %s 执行结束，结果 %s", section_ext_id, result)
        return result

    def run_chapter(self, chapter_id: int) -> None:
        """按顺序执行一个章节内所有待处理任务。

        LoginExpired / SelectorNotReady 属于「再试也没用」的错误，直接终止本章；
        其余错误交给 ``_handle_error`` 决定重试或终止。每完成一个任务都会推送
        进度信号，供进度条与日志面板刷新。

        Args:
            chapter_id: 数据库中的章节主键。

        Returns:
            None: 结束时统一发出 ``chapter_finished`` 信号。

        Raises:
            None: 任务级异常在内部消化，未预期异常记录后终止本章。
        """
        tasks = get_pending_tasks(self.conn, chapter_id)
        total = len(tasks)
        logger.info("章节 %s 开始，待处理任务 %d 个", chapter_id, total)
        self._emit("progress_changed", 0, total)

        for index, task in enumerate(tasks, 1):
            if self.stop_event.is_set():
                logger.info("收到停止信号，安全退出")
                break
            self._emit("task_started", task.title)
            try:
                self._process_task(task)
            except AppError as exc:
                if not self._handle_error(exc, task):
                    break
            except Exception as exc:
                logger.exception("任务处理未预期错误：%s", exc)
                self._emit("error_raised", ErrorType.UNKNOWN.value, str(exc))
                break
            self._emit("progress_changed", index, total)
            time.sleep(max(0, self.cfg.task.task_interval_sec))

        self._emit("chapter_finished", chapter_id)
        logger.info("章节 %s 执行结束", chapter_id)

    def _process_task(self, task: Task) -> None:
        """按任务类型分派处理：测验走双路答题，其余交给注入的处理器。

        测验不放进 handlers，是因为它需要 verifier 与数据库写入配合，属于核心
        逻辑而非页面操作，放在这里可保证所有入口的行为一致。

        Args:
            task: 待处理任务。

        Returns:
            None: 结果直接写回数据库任务状态。

        Raises:
            AppError: 由具体处理器抛出，交由 ``_handle_error`` 分类处理。
        """
        if task.type == TaskType.QUIZ:
            # 页面级处理器：真实测验是一页多题，抽题/查询/回填/提交要整体处理，
            # 不能按「一个任务=一道题」来做。未注入时退回单题模式，便于无浏览器
            # 环境下跑调度逻辑的单元测试。
            page_handler = self.handlers.get(TaskType.QUIZ)
            if callable(page_handler):
                ok = page_handler(task, self)
                update_task_status(self.conn, task.id, TaskStatus.DONE if ok else TaskStatus.SKIPPED)
                return
            self._process_quiz(task)
            return
        handler = self.handlers.get(task.type)
        if handler is None:
            logger.warning("任务类型 %s 暂无处理器，标记为跳过", task.type.value)
            update_task_status(self.conn, task.id, TaskStatus.SKIPPED)
            return
        ok = handler(task)
        update_task_status(self.conn, task.id, TaskStatus.DONE if ok else TaskStatus.SKIPPED)

    def _process_quiz(self, task: Task) -> None:
        """双路查询一道题，一致则作答，不一致则记入待定报告并跳过。

        不一致时**不猜测、不仲裁**：为避免答错影响成绩，宁可留空并记录位置，
        等章节跑完由用户决定。这也是两路都拿到答案但互不相同时唯一安全的处理。

        Args:
            task: 测验任务；若未注入 ``extract_question`` 处理器，则退化为用
                task.title 当题干。

        Returns:
            None: 结果写入 answers 或 pending 表，并更新任务状态。
        """
        question = self.handlers.get("extract_question")
        question_text = question(task) if callable(question) else task.title

        result: QueryResult = query_answers(question_text, self.cfg.answer)
        verify: VerifyResult = self.verifier.compare(result.search_answer, result.llm_answer)

        base = {
            "task_id": task.id,
            "question": question_text,
            "search_answer": result.search_answer,
            "llm_answer": result.llm_answer,
            "llm_model_used": result.llm_model_used,
        }
        if verify.matched:
            insert_answer(
                self.conn,
                {
                    **base,
                    "normalized_match": True,
                    "chosen_answer": verify.chosen_answer,
                    "submitted": False,
                },
            )
            submit = self.handlers.get("submit_answer")
            if callable(submit):
                submit(question_text, verify.chosen_answer or "")
            update_task_status(self.conn, task.id, TaskStatus.DONE)
            logger.info("题目已作答：%s", question_text[:40])
        else:
            insert_pending(
                self.conn,
                {
                    **base,
                    "reason": (verify.reason or PendingReason.SINGLE_FAILED).value,
                },
            )
            update_task_status(self.conn, task.id, TaskStatus.SKIPPED)
            logger.warning(
                "题目跳过：%s（原因：%s）",
                question_text[:40],
                (verify.reason or PendingReason.SINGLE_FAILED).value,
            )

    def record_quiz_outcomes(self, task: Task, outcomes) -> int:
        """把一个作业页里每道题的结论写入答案表或待定表。

        用鸭子类型接收 ``quiz.QuestionOutcome`` 而不直接 import quiz 模块：调度层
        不应依赖页面层，否则单独测调度时会被 playwright 拖进来。

        Args:
            task: 该作业对应的任务记录，用作外键。
            outcomes: 逐题结论列表，需具备 question/values/reason 等属性。

        Returns:
            int: 成功作答的题数。

        Raises:
            sqlite3.Error: 写库失败时向上抛出，由调度主循环兜底。
        """
        answered = 0
        for out in outcomes:
            question = out.question
            base = {
                "task_id": task.id,
                "question": question.plain_title,
                "search_answer": out.search_answer,
                "llm_answer": out.llm_answer,
                "llm_model_used": out.llm_model_used,
            }
            if out.values:
                insert_answer(
                    self.conn,
                    {
                        **base,
                        "normalized_match": out.matched,
                        "chosen_answer": "".join(out.values),
                        "submitted": True,
                    },
                )
                answered += 1
            elif out.reason and out.reason != "unsupported":
                insert_pending(self.conn, {**base, "reason": out.reason})
        logger.info("作业记录写入完成：作答 %d 题 / 共 %d 题", answered, len(outcomes))
        return answered

    def _handle_error(self, exc: AppError, task: Task) -> bool:
        """按错误类型决定重试还是中止本章。

        可重试错误（网络超时、接口报错）按配置重试；页面结构变化这类错误重试
        一次仍失败就中止——反复重试只会刷屏且无法自愈。登录过期与选择器未就绪
        必须立即停，因为后续每个任务都会以同样方式失败。

        Args:
            exc: 任务处理中抛出的应用异常。
            task: 出错的任务，重试时原样再次处理。

        Returns:
            bool: True 表示已处理完（重试成功），False 表示应终止本章。
        """
        if isinstance(exc, (LoginExpiredError, SelectorNotReadyError)):
            self._emit("error_raised", exc.error_type.value, exc.message)
            logger.error("暂停：%s", exc.message)
            return False

        retry_cfg = self.cfg.retry
        if exc.error_type not in RETRYABLE:
            max_attempts = MAX_PAGE_RETRIES
        else:
            max_attempts = retry_cfg.max_attempts

        for attempt in range(1, max_attempts + 1):
            if self.stop_event.is_set():
                return False
            wait = retry_cfg.backoff_sec
            if retry_cfg.backoff_mode == "exponential":
                wait = min(60, wait * (2 ** (attempt - 1)))
            logger.warning("异常重试 %d/%d，%d 秒后继续：%s", attempt, max_attempts, wait, exc.message)
            time.sleep(wait)
            try:
                self._process_task(task)
                return True
            except AppError as retry_exc:
                exc = retry_exc
            except Exception as retry_exc:
                logger.exception("重试中未预期错误", retry_exc)

        self._emit("error_raised", exc.error_type.value, exc.message)
        logger.error("重试超限，暂停：%s", exc.message)
        return False
