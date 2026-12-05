"""免费额度模型池：按顺序切换模型，全部耗尽时中断并留下可恢复的状态。

阿里云百炼给新账号每个模型 100 万 token 的免费额度（90 天有效），额度是**按模型
独立**的——A 模型用完不影响 B 模型。因此最省钱的做法不是死守一个模型，而是备一
条模型链：前一个返回「额度耗尽」就永久标记它、换下一个，直到全链耗尽才停。

三条判定比「见 4xx 就换」更细，否则会把参数错误当成额度问题白白跳过模型：

* ``quota``：额度/欠费类错误 → 标记该模型耗尽，切下一个；
* ``auth``：Key 无效或未授权 → 换模型也没用，直接中断；
* ``other``：参数、超时、5xx、内容为空 → 不标记，交给调用方决定是否跳过。

状态落在 ``data/model_quota.json``，进程重启后仍然生效，避免每次运行都拿同一个
已耗尽的模型去撞墙。用户换模型或充值后可用 ``reset()`` 清空。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from logger import get

logger = get(__name__)

# 默认模型链：通用多模态能稳定输出正文，其次旧版 OCR，最后才是专用文档 OCR。
# 顺序不是按价格排的——``qwen-vl-ocr`` 默认走文本检测模式，对 PPT 页面图会返回
# ``896,66,31,151,90`` 这类版面坐标而非正文（第 51 节实测 13 页全中），只能兜底。
DEFAULT_MODELS: tuple[str, ...] = (
    "qwen3.8-omni-flash",
    "qwen3.5-ocr",
    "qwen-vl-ocr",
)

# 运行时可用 configure() 覆盖（由配置文件的 ocr_models 注入）
_active_models: list[str] = list(DEFAULT_MODELS)

# 额度耗尽的关键字与错误码。刻意不收单独的 "quota"——限流错误里也常出现
# quota 字样，误判会把还能用的模型直接拉黑。
_QUOTA_CODES = (
    "allocationquota",
    "freetieronly",
    "quotaexhausted",
    "quota_exceeded",
    "insufficientbalance",
    "arrearage",
)
_QUOTA_HINTS = (
    "free tier",
    "free-tier",
    "free allocated quota",
    "exceeded your free",
    "quota exhausted",
    "quota exceeded",
    "insufficient balance",
    "arrearage",
    "免费额度",
    "额度已用完",
    "额度耗尽",
    "额度不足",
    "余额不足",
    "欠费",
)
_AUTH_CODES = (
    "invalidapikey",
    "invalid_api_key",
    "unauthorized",
    "authentication",
    "accessdenied",
)
_AUTH_HINTS = (
    "invalid api key",
    "incorrect api key",
    "api key not valid",
    "无效的api",
    "未授权",
)

STATE_ENV = "MODEL_QUOTA_STATE"


def configure(models: Optional[Iterable[str]] = None) -> None:
    """设置本次运行的模型链，供配置驱动覆盖默认值。

    Args:
        models: 模型名序列；为空或全空串时退回 :data:`DEFAULT_MODELS`。

    Returns:
        None
    """
    global _active_models
    cleaned = [str(m).strip() for m in (models or []) if str(m or "").strip()]
    _active_models = cleaned or list(DEFAULT_MODELS)


def default_models() -> list[str]:
    """返回当前生效的模型链副本。

    Returns:
        list[str]: 模型名列表，按使用优先级排列。
    """
    return list(_active_models)


def state_path() -> Path:
    """返回额度状态文件路径。

    优先读环境变量 ``MODEL_QUOTA_STATE``（测试用它隔离），否则固定落在项目根的
    ``data/model_quota.json``。

    Returns:
        Path: 状态文件绝对路径。
    """
    override = os.environ.get(STATE_ENV, "")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "data" / "model_quota.json"


def classify_error(status_code: int, body: str) -> str:
    """把一次失败响应分类，决定是换模型、中断还是跳过。

    额度类必须排在鉴权类之前：阿里云额度耗尽返回的是 403，和 Key 无权限同码，
    只能靠响应体里的错误码/文案区分。

    Args:
        status_code: HTTP 状态码；0 表示请求未拿到响应（超时等）。
        body: 响应体文本，可为空。

    Returns:
        str: ``"quota"`` / ``"auth"`` / ``"other"`` 之一。
    """
    text = (str(body or "")).lower()
    code = _extract_code(body)
    if _match_any(code, _QUOTA_CODES) or _match_any(text, _QUOTA_HINTS):
        return "quota"
    if status_code in (401, 403) or _match_any(code, _AUTH_CODES) or _match_any(
        text, _AUTH_HINTS
    ):
        return "auth"
    return "other"


def _match_any(text: str, needles: Iterable[str]) -> bool:
    """判断文本是否包含任一关键字（已统一小写）。

    Args:
        text: 待检索文本。
        needles: 关键字序列。

    Returns:
        bool: 命中任一即 True。
    """
    low = (text or "").lower()
    return any(n in low for n in needles)


def _extract_code(body: str) -> str:
    """从错误响应里取出错误码。

    阿里云的两种形态都要兼容：``{"code": "..."}` 与
    ``{"error": {"code": "..."}}``。解析失败一律返回空串，交给关键字判定。

    Args:
        body: 响应体文本。

    Returns:
        str: 小写错误码；取不到时为空串。
    """
    try:
        obj = json.loads(body or "")
    except (ValueError, TypeError):
        return ""
    if not isinstance(obj, dict):
        return ""
    err = obj.get("error")
    if isinstance(err, dict):
        return str(err.get("code") or err.get("type") or "").lower()
    return str(obj.get("code") or "").lower()


@dataclass
class QuotaState:
    """已耗尽模型的记录。

    Attributes:
        exhausted: 模型名 -> ``{"at": 时间, "reason": 摘要, "hits": 命中次数}``。
    """

    exhausted: dict[str, dict] = field(default_factory=dict)

    def available(self, chain: Iterable[str]) -> list[str]:
        """过滤出尚未耗尽的模型，保持原顺序。

        Args:
            chain: 候选模型链。

        Returns:
            list[str]: 可用模型名列表。
        """
        return [m for m in chain if str(m or "").strip() and m not in self.exhausted]

    def all_exhausted(self, chain: Iterable[str]) -> bool:
        """判断整条链是否已全部耗尽。

        Args:
            chain: 候选模型链。

        Returns:
            bool: 链非空且每个模型都在耗尽表里时为 True。
        """
        names = [m for m in chain if str(m or "").strip()]
        return bool(names) and not self.available(names)

    def mark(self, model: str, reason: str = "") -> None:
        """把模型记为额度耗尽。

        Args:
            model: 模型名。
            reason: 触发原因摘要，用于事后排查。

        Returns:
            None
        """
        name = str(model or "").strip()
        if not name:
            return
        prev = self.exhausted.get(name) or {}
        self.exhausted[name] = {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "reason": str(reason or "")[:200],
            "hits": int(prev.get("hits") or 0) + 1,
        }

    def reset(self, model: str = "") -> None:
        """清除耗尽标记。

        Args:
            model: 指定模型名；为空时清空全部（用户换 Key / 充值后用）。

        Returns:
            None
        """
        if model:
            self.exhausted.pop(str(model).strip(), None)
        else:
            self.exhausted.clear()

    def summary(self) -> str:
        """生成「哪些模型已耗尽」的一行摘要，供日志与提示使用。

        Returns:
            str: 形如 ``qwen-vl-ocr(02:10)、qwen3.5-ocr(02:12)``；无记录时为空串。
        """
        if not self.exhausted:
            return ""
        parts = []
        for name, info in self.exhausted.items():
            stamp = str((info or {}).get("at") or "")
            parts.append(f"{name}({stamp[-8:-3] or stamp})" if stamp else name)
        return "、".join(parts)


def load_state(path: Optional[Path] = None) -> QuotaState:
    """读取额度状态；文件缺失或损坏时返回空状态。

    解析失败不能抛错：这是辅助数据，坏掉了顶多重新挨一次 4xx，不该让采集起不来。

    Args:
        path: 状态文件路径；为 None 时用 :func:`state_path`。

    Returns:
        QuotaState: 已耗尽模型记录。
    """
    target = Path(path) if path else state_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return QuotaState()
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        logger.warning("额度状态文件损坏，按空状态处理：%s", target)
        return QuotaState()
    exhausted = data.get("exhausted") if isinstance(data, dict) else None
    if not isinstance(exhausted, dict):
        return QuotaState()
    return QuotaState(exhausted={str(k): v for k, v in exhausted.items() if isinstance(v, dict)})


def save_state(state: QuotaState, path: Optional[Path] = None) -> bool:
    """把额度状态写回磁盘（先写临时文件再替换，避免中断留下半个 JSON）。

    Args:
        state: 待保存状态。
        path: 状态文件路径；为 None 时用 :func:`state_path`。

    Returns:
        bool: 写入成功为 True。
    """
    target = Path(path) if path else state_path()
    payload = {
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "exhausted": state.exhausted,
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, target)
        return True
    except OSError as exc:
        logger.warning("额度状态写入失败：%s", exc)
        return False


def mark_exhausted(model: str, reason: str = "", path: Optional[Path] = None) -> QuotaState:
    """把模型标记为额度耗尽并立即落盘。

    Args:
        model: 模型名。
        reason: 触发原因摘要。
        path: 状态文件路径；为 None 时用 :func:`state_path`。

    Returns:
        QuotaState: 更新后的状态。
    """
    state = load_state(path)
    state.mark(model, reason)
    save_state(state, path)
    logger.warning("模型 %s 免费额度已耗尽，后续不再使用（%s）", model, reason[:120])
    return state


def reset(path: Optional[Path] = None, model: str = "") -> QuotaState:
    """清空耗尽标记，让模型重新进入候选链。

    Args:
        path: 状态文件路径。
        model: 只重置指定模型；为空时全部重置。

    Returns:
        QuotaState: 清空后的状态。
    """
    state = load_state(path)
    state.reset(model)
    save_state(state, path)
    logger.info("已重置额度标记：%s", model or "全部模型")
    return state


def pick_models(
    preferred: Optional[Iterable[str]] = None,
    state: Optional[QuotaState] = None,
    chain: Optional[Iterable[str]] = None,
) -> list[str]:
    """生成本次调用的模型尝试顺序：调用方指定优先，其后是配置链，已耗尽的剔除。

    Args:
        preferred: 调用方显式指定的模型（去重后排最前）。
        state: 额度状态；为 None 时现读。
        chain: 基础模型链；为 None 时用当前生效链。

    Returns:
        list[str]: 可尝试的模型名列表，可能为空（表示全链耗尽）。
    """
    st = state if state is not None else load_state()
    order: list[str] = []
    for name in list(preferred or []) + list(chain or default_models()):
        model = str(name or "").strip()
        if model and model not in order and model not in st.exhausted:
            order.append(model)
    return order
