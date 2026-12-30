"""SQLite-backed job persistence (stdlib only, no extra service).

Why SQLite and not Redis: this service runs as one process with in-process
workers. SQLite keeps job status across *process* restarts with zero extra
infrastructure, as long as DATA_DIR is on a disk that survives them.

On hosts with ephemeral storage (Render Free has no persistent disk) the
database lives in the container filesystem and is erased on every redeploy,
restart or spin-down: job ids and download links from before the restart then
return 404. Jobs never survive a restart as *running* either way: on start-up
they are marked failed (``worker_restarted``). If you scale to several
machines, move to Redis + a queue library (ARCHITECTURE.md, "Scaling path").
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT,
    progress REAL,
    bytes_done INTEGER,
    bytes_total INTEGER,
    client TEXT,
    params TEXT NOT NULL DEFAULT '{}',
    outputs TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}',
    error_code TEXT,
    error_message TEXT,
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    heartbeat_at REAL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_expires ON jobs(expires_at);
CREATE INDEX IF NOT EXISTS idx_jobs_client ON jobs(client, status);
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
"""

ACTIVE = ("queued", "running")
TERMINAL = ("succeeded", "failed", "cancelled", "expired")

# Fine-grained lifecycle phase reported next to ``status`` (which keeps its 2.x values for API compatibility):
# queued -> analyzing -> downloading -> processing -> completed | failed | cancelled | expired
PHASES = ("queued", "analyzing", "downloading", "processing", "cancelling", "completed", "failed", "cancelled", "expired")
_ANALYZING_STAGES = ("starting", "fetching media information", "analyzing")
_DOWNLOADING_STAGES = ("downloading", "finalizing")


def phase_of(status: str, stage: Optional[str]) -> str:
    if status == "succeeded":
        return "completed"
    if status in ("failed", "cancelled", "expired", "queued"):
        return status
    st = (stage or "").lower()
    if st == "cancelling":
        return "cancelling"
    if st in _ANALYZING_STAGES:
        return "analyzing"
    if st.startswith(_DOWNLOADING_STAGES):
        return "downloading"
    return "processing"


@dataclass
class Job:
    id: str
    kind: str
    status: str
    created_at: float
    expires_at: float
    stage: Optional[str] = None
    progress: Optional[float] = None
    bytes_done: Optional[int] = None
    bytes_total: Optional[int] = None
    client: Optional[str] = None
    params: dict = field(default_factory=dict)
    outputs: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    heartbeat_at: Optional[float] = None


class JobStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            row = self._conn.execute("SELECT version FROM schema_version").fetchone()
            if row is None:
                self._conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
            # future migrations: if row["version"] < 2: ALTER TABLE ...; UPDATE schema_version ...

    def _row(self, r: sqlite3.Row | None) -> Optional[Job]:
        if r is None:
            return None
        d = dict(r)
        d["params"] = json.loads(d["params"] or "{}")
        d["outputs"] = json.loads(d["outputs"] or "[]")
        d["meta"] = json.loads(d["meta"] or "{}")
        return Job(**d)

    def create(self, job: Job) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO jobs(id,kind,status,stage,progress,client,params,outputs,meta,created_at,expires_at,heartbeat_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (job.id, job.kind, job.status, job.stage, job.progress, job.client, json.dumps(job.params),
                 json.dumps(job.outputs), json.dumps(job.meta), job.created_at, job.expires_at, job.created_at),
            )

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._row(self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    _COLUMNS = {"kind", "status", "stage", "progress", "bytes_done", "bytes_total", "client", "params", "outputs", "meta",
                "error_code", "error_message", "started_at", "finished_at", "heartbeat_at", "expires_at"}

    def update(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        unknown = set(fields) - self._COLUMNS
        if unknown:
            raise ValueError(f"unknown job columns: {unknown}")
        for k in ("params", "outputs", "meta"):
            if k in fields:
                fields[k] = json.dumps(fields[k])
        cols = ", ".join(f"{k}=?" for k in fields)
        with self._lock:
            self._conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))  # nosec B608 - column names allowlisted

    def count_active(self, client: Optional[str] = None) -> int:
        q = "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')"
        args: tuple = ()
        if client is not None:
            q += " AND client=?"
            args = (client,)
        with self._lock:
            return int(self._conn.execute(q, args).fetchone()[0])

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {r[0]: r[1] for r in self._conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status")}

    def active_ids(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._conn.execute("SELECT id FROM jobs WHERE status IN ('queued','running')")]

    def overdue(self, started_before: float) -> list[str]:
        with self._lock:
            return [r[0] for r in self._conn.execute(
                "SELECT id FROM jobs WHERE status='running' AND started_at IS NOT NULL AND started_at < ?", (started_before,))]

    def running_newest_first(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._conn.execute(
                "SELECT id FROM jobs WHERE status='running' ORDER BY started_at DESC")]

    def stalled(self, older_than: float) -> list[str]:
        with self._lock:
            return [r[0] for r in self._conn.execute(
                "SELECT id FROM jobs WHERE status='running' AND heartbeat_at < ?", (older_than,))]

    def expired(self, now: float) -> list[str]:
        with self._lock:
            return [r[0] for r in self._conn.execute(
                "SELECT id FROM jobs WHERE expires_at < ? AND status IN ('succeeded','failed','cancelled')", (now,))]

    def purge_old(self, older_than: float) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM jobs WHERE status='expired' AND expires_at < ?", (older_than,))
            return cur.rowcount

    def ping(self) -> bool:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def now() -> float:
    return time.time()
