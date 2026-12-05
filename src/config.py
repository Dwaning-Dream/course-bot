"""配置加载、校验与保存。"""
from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

VALID_MATCH_MODES = {"strict", "medium", "loose"}
VALID_BACKOFF_MODES = {"fixed", "exponential"}


@dataclass
class BrowserConfig:
    headless: bool = False
    slow_mo: int = 100
    user_data_dir: str = "data/browser"


@dataclass
class TaskConfig:
    video_speed: float = 2.0
    video_mute: bool = True
    task_interval_sec: int = 3
    quiz_interval_sec: int = 5
    doc_max_stay_sec: int = 60
    # 媒体任务开关。视频是实时耗时的绝对大头（一节 20 分钟的视频按 2x 也要 10
    # 分钟），把它做成开关而不是每次问用户，是因为选课屏点「开始」之后没人盯着。
    # 关掉只影响「做不做」，不影响判定口径：开着时仍只认平台完成标记。
    auto_video: bool = True
    auto_document: bool = True


@dataclass
class AnswerConfig:
    llm_model: str = "qwen4-max"
    llm_fallback_model: str = "kimi-k3.1-pro"
    llm_fallback_retries: int = 3
    llm_fallback_backoff_sec: int = 2
    llm_max_tokens: int = 800
    # 二次独立作答开关：开启后每道题让 LLM 换一种问法再答一遍，
    # 只有两次（或与搜题结果）一致时才作答，用于压制单次调用偶发答错。
    llm_check_enabled: bool = True
    llm_check_temperature: float = 0.8
    # 课程上下文：部分题干脱离课程就无法判断（如「Agent 本质是一个 JVM 进程」
    # 在 Flume 课里是对的，裸题却被模型判错）。查询前把课程名拼进题干，实测
    # 能把这类题的准确率从 4/6 提到 4/4 且不再抖动。
    course_context: str = ""
    # 课程操作手册注入：把课程特有的操作约定按题干命中后拼进 LLM 题干，补上
    # 通用模型与搜题接口都拿不到的「本次安装版本」类事实。搜题接口仍用裸题干，
    # 不受注入影响；top_k 控制单次最多注入几条，避免长 prompt 稀释题干重点。
    course_notes_file: str = "config/course_notes.yaml"
    course_notes_enabled: bool = True
    course_notes_top_k: int = 3
    # 自动知识库：把课程里的 PDF/文档讲义 OCR 后抽成知识条目，按课程
    # course_<id>.yaml 存放，答题时与手工库合并注入（手工库在前、同分优先）。
    course_docs_dir: str = "data/knowledge"
    course_docs_enabled: bool = True
    # 采集机制化：默认在答题前自动采集本节讲义，不再逐次向用户确认。成本用预算
    # 闸门控制——单节预估超过 course_docs_budget_cny 才跳过并告警。
    course_docs_auto_collect: bool = True
    course_docs_budget_cny: float = 5.0
    # 免费额度模型池：按顺序尝试，某模型返回「额度耗尽」就永久标记并换下一个，
    # 全链耗尽时中断采集并写断点，由用户决定换模型还是等额度恢复。
    # 顺序有讲究：qwen-vl-ocr 默认走文本检测模式，对 PPT 页面图会返回版面坐标
    # 而不是正文（第 51 节实测 13 页全是坐标），必须排末位。
    ocr_models: list[str] = field(
        default_factory=lambda: ["qwen3.8-omni-flash", "qwen3.5-ocr", "qwen-vl-ocr"]
    )
    # 搜题命中阈值：接口对未收录题会返回最相似的一道无关题及答案，必须用题干
    # 实词在返回题目里的覆盖率判断真伪。实测精确命中=1.00、相似但不同=0.50、
    # 完全无关=0.25，故默认 0.7。
    search_match_threshold: float = 0.7
    # 冲突仲裁：三路投票没有任何两路一致时，换备用模型（与主模型不同，错误
    # 不相关）再答一次作为第四票。仲裁票只需与原有任一路一致即可形成多数。
    # 注意：若题干缺上下文导致所有模型都理解错，仲裁会稳定给出同一个错误答案，
    # 这种情况应先配好 course_context，而不是依赖仲裁。
    llm_arbiter_enabled: bool = True
    llm_arbiter_temperature: float = 0.2
    # 跨模型第三票：主模型与复核是同一个模型（qwen4-max），两票一致只证明
    # 「同模型自洽」，不证明答案正确——实测第 12 题两票一起答错。开启后，当
    # 两票同源一致时再让备用模型（kimi-k3.1-pro，不同厂商、错误不相关）独立
    # 投一票：三票一致则提升置信度，第三票异议时交给讲义弱证据与讲义复查裁决。
    # 代价是每题多一次备用模型调用；搜题接口能命中时它本来就是第三路，无需再补。
    llm_cross_vote_enabled: bool = True
    # 作答并发路数：同时查询多少道题。1 = 完全串行（改造前行为）。
    # 单题内部还有搜题 + 两票共 3 路并发，故峰值请求数 ≈ 本值 × 3。
    # 单题耗时主要由「两票 2 秒 + 跨模型第三票 3 秒」构成且互不依赖，
    # 并发后总耗时从「题数 × 5 秒」降到「批次 × 5 秒」。
    answer_concurrency: int = 6
    query_timeout_sec: int = 30
    parallel_query: bool = True
    synonyms_file: str = "config/synonyms.yaml"
    match_mode: str = "medium"


@dataclass
class RetryConfig:
    max_attempts: int = 3
    backoff_sec: int = 10
    backoff_mode: str = "fixed"


@dataclass
class GuiConfig:
    theme: str = "light"
    log_lines: int = 200


@dataclass
class PathConfig:
    session_file: str = "data/session.json"
    database: str = "data/progress.db"
    report_file: str = "data/pending_report.md"
    selectors_file: str = "config/selectors.json"


@dataclass
class Config:
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    task: TaskConfig = field(default_factory=TaskConfig)
    answer: AnswerConfig = field(default_factory=AnswerConfig)
    retry: RetryConfig = field(default_factory=RetryConfig)
    gui: GuiConfig = field(default_factory=GuiConfig)
    paths: PathConfig = field(default_factory=PathConfig)

    def to_dict(self) -> dict[str, Any]:
        """把配置对象转成可直接 YAML 序列化的嵌套字典。

        用 ``vars()`` 而不是逐字段罗列，新增配置项时无需同步改这里，避免出现
        「加了字段但保存时丢失」的隐蔽问题。

        Returns:
            dict[str, Any]: 六个分组的字典，键名与 YAML 顶层结构一致。
        """
        return {
            "browser": vars(self.browser),
            "task": vars(self.task),
            "answer": vars(self.answer),
            "retry": vars(self.retry),
            "gui": vars(self.gui),
            "paths": vars(self.paths),
        }


def _fill(target: Any, data: dict[str, Any]) -> None:
    """把 YAML 中的一段配置覆盖到对应的 dataclass 实例上。

    ``hasattr`` 过滤未知键而不报错：用户手改 YAML 时多写的键不应导致程序起不来；
    反之缺键保留 dataclass 默认值，配置文件可以只写想改的项。

    Args:
        target: 目标 dataclass 实例（如 cfg.answer）。
        data: YAML 中对应分组的字典，可为空或 None。

    Returns:
        None: 结果原地写入 target。
    """
    for key, value in (data or {}).items():
        if hasattr(target, key):
            setattr(target, key, value)


def _validate(cfg: Config) -> None:
    """就地修正越界或非法的配置值，并记录告警。

    采取「回退默认值 + 告警」而非抛异常：配置错误多半是手误，直接拒绝启动会让
    用户在 GUI 里看不到任何提示；回退后仍能跑，日志里也有痕迹可查。视频倍速上限
    锁 3.0 是因为超过后学习通前端会判定异常并停止计进度。

    Args:
        cfg: 待校验的配置对象，违规字段会被直接改写。

    Returns:
        None
    """
    a = cfg.answer
    if not 1.0 <= cfg.task.video_speed <= 3.0:
        logger.warning("video_speed 非法，回退 2.0")
        cfg.task.video_speed = 2.0
    if not 0 <= a.llm_fallback_retries <= 10:
        logger.warning("llm_fallback_retries 非法，回退 3")
        a.llm_fallback_retries = 3
    if a.llm_max_tokens < 100:
        logger.warning("llm_max_tokens 过小，回退 200")
        a.llm_max_tokens = 200
    if a.query_timeout_sec < 5:
        logger.warning("query_timeout_sec 过小，回退 30")
        a.query_timeout_sec = 30
    if a.match_mode not in VALID_MATCH_MODES:
        logger.warning("match_mode 非法，回退 medium")
        a.match_mode = "medium"
    # 温度越界会让部分模型直接返回 400，回退到默认值而不是照原样发出去
    if not 0.0 <= a.llm_check_temperature <= 2.0:
        logger.warning("llm_check_temperature 非法，回退 0.8")
        a.llm_check_temperature = 0.8
    if not 0.0 <= a.llm_arbiter_temperature <= 2.0:
        logger.warning("llm_arbiter_temperature 非法，回退 0.2")
        a.llm_arbiter_temperature = 0.2
    if not 0.0 <= a.search_match_threshold <= 1.0:
        logger.warning("search_match_threshold 非法，回退 0.7")
        a.search_match_threshold = 0.7
    if a.course_notes_top_k < 0 or a.course_notes_top_k > 10:
        logger.warning("course_notes_top_k 非法，回退 3")
        a.course_notes_top_k = 3
    if cfg.retry.backoff_mode not in VALID_BACKOFF_MODES:
        logger.warning("backoff_mode 非法，回退 fixed")
        cfg.retry.backoff_mode = "fixed"


def load(path: str = "config/config.yaml") -> Config:
    """从 YAML 加载配置，缺失或损坏时退回全默认值。

    配置文件不存在属正常首次运行，只告警不抛错；解析失败同理，因为此时用户更
    需要程序能启动进 GUI 去改配置。

    Args:
        path: 配置文件路径，默认 config/config.yaml。

    Returns:
        Config: 已填值并通过 ``_validate`` 修正的配置对象。
    """
    cfg = Config()
    p = Path(path)
    if not p.exists():
        logger.warning("配置文件不存在：%s，使用默认值", path)
        return cfg
    try:
        with p.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("配置文件读取失败（%s），使用默认值", exc)
        return cfg
    _fill(cfg.browser, data.get("browser", {}))
    _fill(cfg.task, data.get("task", {}))
    _fill(cfg.answer, data.get("answer", {}))
    _fill(cfg.retry, data.get("retry", {}))
    _fill(cfg.gui, data.get("gui", {}))
    _fill(cfg.paths, data.get("paths", {}))
    _validate(cfg)
    return cfg


def save(cfg: Config, path: str = "config/config.yaml") -> None:
    """把配置原子性地写回 YAML 文件。

    先写同目录临时文件再 ``os.replace`` 覆盖：os.replace 在同一分区上是原子操作，
    即使写入中途断电也不会留下半截 YAML 把下次启动搞挂。

    Args:
        cfg: 待保存的配置对象。
        path: 目标配置文件路径。

    Returns:
        None

    Raises:
        Exception: 写入或替换失败时原样抛出，并清理临时文件。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg.to_dict(), f, allow_unicode=True, sort_keys=False)
        os.replace(tmp, p)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def load_selectors(path: str = "config/selectors.json") -> dict[str, Any]:
    """加载页面选择器表，读不到时返回空字典。

    返回空字典而非抛错，是为了让上层统一按「选择器缺失」处理（跳过该任务），
    也便于尚未调研完的模块用空表跑通流程。

    Args:
        path: 选择器 JSON 路径，默认 config/selectors.json。

    Returns:
        dict[str, Any]: 选择器配置；文件不存在或格式错误时为空字典。
    """
    import json

    p = Path(path)
    if not p.exists():
        logger.warning("选择器文件不存在：%s", path)
        return {}
    try:
        with p.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("选择器读取失败：%s", exc)
        return {}


def load_synonyms(path: str = "config/synonyms.yaml") -> dict[str, Any]:
    """加载同义词映射表，读不到时返回空字典。

    空表意味着归一化退化为「只去标点」，不会崩，只是判定更容易出现假冲突，
    因此仅在告警级别提示。

    Args:
        path: 同义词 YAML 路径，默认 config/synonyms.yaml。

    Returns:
        dict[str, Any]: 含 judgement/option/punctuation/synonyms 等分组的字典。
    """
    p = Path(path)
    if not p.exists():
        logger.warning("同义词表不存在：%s", path)
        return {}
    try:
        with p.open("r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("同义词表读取失败：%s", exc)
        return {}


def require_env() -> str:
    """读取并校验必需的 LLM API Key 环境变量。

    Key 走环境变量而不是写进 config.yaml，是为了避免误提交到 git。

    Returns:
        str: 去除首尾空白的 ALIYUN_API_KEY。

    Raises:
        RuntimeError: 环境变量未设置或为空白时抛出，由启动流程提示用户配置。
    """
    key = os.environ.get("ALIYUN_API_KEY", "").strip()
    if not key:
        raise RuntimeError("环境变量 ALIYUN_API_KEY 未设置，程序无法启动")
    return key
