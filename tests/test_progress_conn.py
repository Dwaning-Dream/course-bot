"""进度库连接必须按线程隔离。

真机错误：点「开始」后界面出现
``按页面状态分拣失败，按原列表执行：SQLite objects created in a thread can only
be used in that same thread``。原因是 ``progress_conn()`` 原来是进程级单例，
GUI 主线程建好后被 SectionWorker 线程拿去查章节树。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]

import run_quiz_once as cli  # noqa: E402


def test_progress_conn_is_per_thread(tmp_path, monkeypatch):
    """子线程必须拿到自己的连接，且能正常查询；同线程重复取仍复用同一条。"""
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "PROGRESS_PATH", tmp_path / "data" / "progress.json")
    monkeypatch.setattr(cli, "log", lambda *args, **kwargs: None)

    main_conn = cli.progress_conn()
    box: dict = {}

    def worker() -> None:
        try:
            conn = cli.progress_conn()
            box["conn"] = conn
            box["count"] = conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0]
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()

    assert "error" not in box, f"子线程取连接失败：{box.get('error')}"
    assert box["conn"] is not main_conn
    assert isinstance(box["count"], int)
    # 同线程内仍然复用，不要每次调用都新建（GUI 里调用很频繁）
    assert cli.progress_conn() is main_conn
