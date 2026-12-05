"""数据模型：枚举与 dataclass 定义。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class TaskType(str, Enum):
    VIDEO = "video"
    DOCUMENT = "document"
    QUIZ = "quiz"
    SIGN = "sign"
    DISCUSS = "discuss"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    SKIPPED = "skipped"


class ChapterStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"


class PendingReason(str, Enum):
    CONFLICT = "conflict"
    SINGLE_FAILED = "single_failed"
    BOTH_FAILED = "both_failed"


class ErrorType(str, Enum):
    LOGIN_EXPIRED = "login_expired"
    CAPTCHA = "captcha"
    NETWORK_TIMEOUT = "network_timeout"
    API_ERROR = "api_error"
    PAGE_CHANGED = "page_changed"
    # 免费额度用尽：不是故障，而是需要人工换模型，调度器不应重试。
    QUOTA_EXHAUSTED = "quota_exhausted"
    UNKNOWN = "unknown"


@dataclass
class QueryResult:
    question: str
    search_answer: Optional[str] = None
    llm_answer: Optional[str] = None
    # 第二次独立作答：同一模型换提示词与温度再答一遍，用于交叉校验。
    # 与 llm_answer 由不同请求产生，因此两者一致才有可信度。
    llm_check_answer: Optional[str] = None
    search_elapsed: float = 0.0
    llm_elapsed: float = 0.0
    llm_check_elapsed: float = 0.0
    llm_model_used: str = ""
    llm_check_model_used: str = ""
    llm_fallback_count: int = 0
    llm_check_fallback_count: int = 0
    llm_error: Optional[str] = None
    llm_check_error: Optional[str] = None
    search_error: Optional[str] = None

    @property
    def both_ok(self) -> bool:
        """判断搜题与首次 LLM 是否都拿到了答案。

        Returns:
            bool: 搜题与 LLM 答案均非空时为 True。
        """
        return bool(self.search_answer) and bool(self.llm_answer)

    @property
    def available_answers(self) -> dict[str, str]:
        """收集所有非空的原始答案，键为来源标识。

        供上层做多路投票：只有真正拿到内容的来源才参与表决，空值在这里就被
        过滤掉，避免调用方到处写 ``if answer``。

        Returns:
            dict[str, str]: 形如 ``{"search": "...", "llm": "...", "llm_check": "..."}``
            的字典，可能为空。
        """
        pairs = (
            ("search", self.search_answer),
            ("llm", self.llm_answer),
            ("llm_check", self.llm_check_answer),
        )
        return {name: str(ans).strip() for name, ans in pairs if ans and str(ans).strip()}

    @property
    def either_ok(self) -> bool:
        """判断是否至少有一路拿到答案。

        Returns:
            bool: 任一答案非空即 True；两路都空说明题目彻底没查到。
        """
        return bool(self.search_answer) or bool(self.llm_answer)


@dataclass
class VerifyResult:
    matched: bool
    normalized_a: str = ""
    normalized_b: str = ""
    chosen_answer: Optional[str] = None
    reason: Optional[PendingReason] = None


@dataclass
class Task:
    id: int
    chapter_id: int
    type: TaskType
    title: str
    status: TaskStatus
    order_index: int = 0


@dataclass
class Chapter:
    id: int
    course_id: int
    title: str
    total_tasks: int = 0
    done_tasks: int = 0
    status: ChapterStatus = ChapterStatus.PENDING


@dataclass
class Course:
    id: int
    name: str
    url: str = ""
    updated_at: str = ""
    chapters: list = field(default_factory=list)
