"""任务表 + 执行器接口。

契约原则 2：解析是秒到分钟级，接口只返回 task_id，进度靠轮询。
MVP 用 SQLite 任务表 + 进程内线程池跑通异步语义；W2 起可把执行器换成
DBOS / Redis Stream + 独立 Worker（见 docs/decisions/ADR-001），接口形态不变。
"""

from __future__ import annotations

import concurrent.futures
import datetime
import json
import logging
import sqlite3
import threading
import uuid
from contextlib import closing
from typing import Any, Callable, Protocol

log = logging.getLogger("brandvault_api.tasks")

STAGE_TO_STATUS = {
    "probe": "probing",
    "chunk": "chunking",
    "transcribe": "transcribing",
    "tag": "tagging",
    "embed": "embedding",
    "compliance": "compliance",
    "index": "indexing",
}
TERMINAL = {"done", "failed"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id          TEXT PRIMARY KEY,
    asset_uid        TEXT NOT NULL,
    brand_id         TEXT NOT NULL,
    pipeline_version TEXT NOT NULL,
    status           TEXT NOT NULL,
    stages           TEXT NOT NULL,
    request          TEXT NOT NULL,
    error_code       TEXT,
    error_message    TEXT,
    retryable        INTEGER,
    attempts         INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (asset_uid, pipeline_version)
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
"""


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str) -> None:
    with closing(connect(db_path)) as c:
        c.execute("PRAGMA journal_mode=WAL")  # 读写并发：HTTP 线程读、执行器线程写
        c.executescript(_SCHEMA)
        c.commit()


class TaskStore:
    """任务表读写。每次调用独立连接，线程安全。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    def _row(self, r: sqlite3.Row | None) -> dict[str, Any] | None:
        if r is None:
            return None
        d = dict(r)
        d["stages"] = json.loads(d["stages"])
        d["request"] = json.loads(d["request"])
        d["retryable"] = None if d["retryable"] is None else bool(d["retryable"])
        return d

    def create(
        self, asset_uid: str, brand_id: str, pipeline_version: str, stage_names: list[str], request: dict
    ) -> dict[str, Any]:
        """新建任务；同 (asset_uid, pipeline_version) 已存在时抛 sqlite3.IntegrityError。"""
        task_id = "tsk_" + uuid.uuid4().hex
        ts = now_iso()
        stages = [{"name": n, "status": "pending", "started_at": None, "finished_at": None} for n in stage_names]
        with closing(connect(self.db_path)) as c:
            c.execute(
                "INSERT INTO tasks(task_id,asset_uid,brand_id,pipeline_version,status,stages,request,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (task_id, asset_uid, brand_id, pipeline_version, "queued", json.dumps(stages),
                 json.dumps(request, ensure_ascii=False), ts, ts),
            )
            c.commit()
        return self.get(task_id)  # type: ignore[return-value]

    def get(self, task_id: str) -> dict[str, Any] | None:
        with closing(connect(self.db_path)) as c:
            return self._row(c.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())

    def find(self, asset_uid: str, pipeline_version: str) -> dict[str, Any] | None:
        with closing(connect(self.db_path)) as c:
            return self._row(
                c.execute(
                    "SELECT * FROM tasks WHERE asset_uid=? AND pipeline_version=?",
                    (asset_uid, pipeline_version),
                ).fetchone()
            )

    def unfinished(self) -> list[str]:
        with closing(connect(self.db_path)) as c:
            rows = c.execute(
                "SELECT task_id FROM tasks WHERE status NOT IN ('done','failed') ORDER BY created_at"
            ).fetchall()
        return [r["task_id"] for r in rows]

    def update(self, task_id: str, **fields: Any) -> None:
        if "stages" in fields:
            fields["stages"] = json.dumps(fields["stages"])
        if "retryable" in fields and fields["retryable"] is not None:
            fields["retryable"] = int(bool(fields["retryable"]))
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in fields)
        with closing(connect(self.db_path)) as c:
            c.execute(f"UPDATE tasks SET {cols} WHERE task_id=?", (*fields.values(), task_id))
            c.commit()

    def requeue(self, task_id: str) -> None:
        t = self.get(task_id)
        if t is None:
            return
        stages = [{**s, "status": "pending", "started_at": None, "finished_at": None} for s in t["stages"]]
        self.update(task_id, status="queued", stages=stages, error_code=None, error_message=None, retryable=None)


# ---------------------------------------------------------------- 执行器
class Executor(Protocol):
    def submit(self, task_id: str) -> None: ...
    def shutdown(self, wait: bool = True) -> None: ...


class InlineExecutor:
    """同步执行（测试 / 单步排查用）。生产不要用：会阻塞请求线程。"""

    def __init__(self, runner: Callable[[str], None]) -> None:
        self.runner = runner

    def submit(self, task_id: str) -> None:
        self.runner(task_id)

    def shutdown(self, wait: bool = True) -> None:
        return None


class ThreadPoolTaskExecutor:
    """进程内线程池。同一 task_id 正在跑时不重复提交。"""

    def __init__(self, runner: Callable[[str], None], max_workers: int = 2) -> None:
        self.runner = runner
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="bv-ingest")
        self._inflight: set[str] = set()
        self._lock = threading.Lock()

    def submit(self, task_id: str) -> None:
        with self._lock:
            if task_id in self._inflight:
                return
            self._inflight.add(task_id)
        self._pool.submit(self._run, task_id)

    def _run(self, task_id: str) -> None:
        try:
            self.runner(task_id)
        except Exception:  # noqa: BLE001 - runner 自己负责落失败状态，这里只兜底记录
            log.exception("task %s crashed outside runner", task_id)
        finally:
            with self._lock:
                self._inflight.discard(task_id)

    def shutdown(self, wait: bool = True) -> None:
        self._pool.shutdown(wait=wait)
