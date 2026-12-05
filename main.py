"""course bot 程序入口。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

import config as config_module  # noqa: E402
import db  # noqa: E402
import logger as app_logger  # noqa: E402
import progress  # noqa: E402
import run_quiz_once as cli  # noqa: E402
from scheduler import Scheduler  # noqa: E402
from section_runner import build_section_handler  # noqa: E402
from ui.main_window import MainWindow  # noqa: E402
from verifier import Verifier  # noqa: E402


def main() -> int:
    """启动 GUI 应用并进入事件循环。

    启动顺序有依赖：先校验环境变量（缺 Key 时直接弹框退出，避免进了界面才在
    答题阶段失败），再建目录与日志，最后才连数据库——日志没就绪时写库出错将
    无法留下排查线索。

    Returns:
        int: 进程退出码，0 正常退出，1 启动阶段失败。
    """
    app = QApplication(sys.argv)

    try:
        config_module.require_env()
    except RuntimeError as exc:
        QMessageBox.critical(None, "启动失败", str(exc))
        return 1

    cfg = config_module.load(str(ROOT / "config" / "config.yaml"))
    for relative in (cfg.paths.database, cfg.paths.report_file):
        path = Path(relative)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
    Path(ROOT / "logs").mkdir(parents=True, exist_ok=True)

    app_logger.setup(str(ROOT / "logs"))
    log = app_logger.get(__name__)

    conn = db.connect(str(ROOT / cfg.paths.database))
    db.init_schema(conn)

    synonyms = config_module.load_synonyms(str(ROOT / cfg.answer.synonyms_file))
    verifier = Verifier(synonyms, cfg.answer)

    # 窗口要在工厂里被引用（日志回调），但窗口构造又需要工厂——用一元列表打破这个环
    window_ref: list[MainWindow] = []

    def scheduler_factory(course_ext_id: int) -> Scheduler:
        """按课程新建调度器，并注入真实的节级执行器。

        每次「开始」都新建一个实例：stop_event 一旦置位无法复位，复用会让第二次
        点击开始立刻退出。

        Args:
            course_ext_id: 用户选中的学习通课程 id。

        Returns:
            Scheduler: 装配好配置、数据库、判定器与节执行器的调度器。
        """

        def sink(level: str, text: str) -> None:
            """把节执行器的日志转进界面日志区。

            Args:
                level: 日志级别名。
                text: 日志正文。

            Returns:
                None
            """
            if window_ref:
                window_ref[0].on_log(level, text)

        handler = build_section_handler(course_ext_id, cfg, log_sink=sink)
        return Scheduler(cfg, conn, verifier, section_handler=handler)

    window = MainWindow(cfg, conn, scheduler_factory)
    window_ref.append(window)

    # 进度库里已有课程/章节就先把树画出来，用户不必等一次扫描
    try:
        window.load_chapters(progress.all_courses(conn))
    except Exception as exc:  # noqa: BLE001
        log.warning("加载课程树失败：%s", exc)

    window.show()

    # 登录态只看 storage_state 里的实际 Cookie，不看任何内存标记
    try:
        state = cli.inspect_state()
    except Exception as exc:  # noqa: BLE001
        log.warning("登录态自检失败：%s", exc)
        state = {"hit": [], "exists": False, "age_sec": -1}
    # hit 非空不等于登录可用：只剩一个 Cookie 时它也为真，还要看 missing 是否为空
    logged_in = bool(state.get("hit")) and not state.get("missing")
    window.on_login_state(logged_in)
    if logged_in:
        log.info("检测到登录态（%s，%ss 前）", ",".join(state["hit"]), state.get("age_sec"))
    else:
        log.info("未登录：请点左上角「扫码登录」，登录后才能选择课程")

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
