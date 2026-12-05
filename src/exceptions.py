"""异常层次：所有业务异常继承 AppError。"""
from __future__ import annotations

from typing import Optional

from models import ErrorType


class AppError(Exception):
    """应用异常基类。"""

    error_type: ErrorType = ErrorType.UNKNOWN

    def __init__(self, message: str = "", error_type: Optional[ErrorType] = None):
        """构造业务异常，可覆盖子类预设的错误类型。

        error_type 默认由子类以类属性声明，仅在需要动态指定时才传参。调度器据此
        判断是否可重试，因此该字段比 message 更重要。

        Args:
            message: 面向用户/日志的错误描述。
            error_type: 覆盖类级别的错误类型；为 None 时沿用类属性。

        Returns:
            None
        """
        super().__init__(message)
        self.message = message
        if error_type is not None:
            self.error_type = error_type


class NetworkTimeoutError(AppError):
    error_type = ErrorType.NETWORK_TIMEOUT


class HttpStatusError(AppError):
    error_type = ErrorType.API_ERROR

    def __init__(self, status_code: int, message: str = ""):
        """记录 HTTP 状态码，便于把 401/403 与 5xx 区分开来排查。

        Args:
            status_code: 响应状态码。
            message: 自定义描述；为空时自动生成 ``HTTP <code>``。

        Returns:
            None
        """
        super().__init__(message or f"HTTP {status_code}")
        self.status_code = status_code


class ResponseParseError(AppError):
    error_type = ErrorType.UNKNOWN


class ContentEmptyError(AppError):
    """LLM 返回 content 为空。降级触发条件之一，不直接通知界面。"""
    error_type = ErrorType.API_ERROR


class LoginExpiredError(AppError):
    error_type = ErrorType.LOGIN_EXPIRED


class CaptchaError(AppError):
    error_type = ErrorType.CAPTCHA


class PageChangedError(AppError):
    error_type = ErrorType.PAGE_CHANGED


class SelectorNotReadyError(AppError):
    """页面选择器尚未调研，接口桩调用时抛出。"""
    error_type = ErrorType.PAGE_CHANGED


class QuotaExhaustedError(AppError):
    """免费额度全部耗尽。

    这不是故障，重试没有意义：继续调用只会反复拿到同样的 4xx。采集流程必须就
    地中断、把已完成的进度写成断点，由用户决定是换模型还是等额度恢复。

    Attributes:
        models: 本次耗尽（或全部不可用）的模型名列表，用于提示用户。
    """

    error_type = ErrorType.QUOTA_EXHAUSTED

    def __init__(self, message: str = "", models: Optional[list[str]] = None):
        """构造额度耗尽异常。

        Args:
            message: 面向用户的说明，通常包含「已中断在第几页」。
            models: 涉及的模型名列表。

        Returns:
            None
        """
        super().__init__(message)
        self.models = list(models or [])
