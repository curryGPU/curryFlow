from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any


def now() -> float:
    return time.time()


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts or now()))


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def json_value(value: str | None, default: Any = None) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


class Store:
    """SQLite control plane for CurryFlow runs and durable commands."""

    def __init__(self, path: str | os.PathLike[str] | None = None):
        root = Path(os.environ.get("CF_HOME", Path.home() / ".local/state/curryflow"))
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.path = Path(path) if path else root / "control.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self._init_schema()
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        with self._lock, self.conn:
            cols = {row[1] for row in self.conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "executor" not in cols:
                self.conn.execute("ALTER TABLE runs ADD COLUMN executor TEXT NOT NULL DEFAULT 'local'")
            if "project" not in cols:
                self.conn.execute("ALTER TABLE runs ADD COLUMN project TEXT")

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def _init_schema(self) -> None:
        with self._lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS revision_sets (
                    id TEXT PRIMARY KEY,
                    source_ref TEXT NOT NULL,
                    resolved_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    parent_run_id TEXT REFERENCES runs(id),
                    revision_set_id TEXT REFERENCES revision_sets(id),
                    kind TEXT NOT NULL,
                    flow TEXT,
                    task TEXT,
                    executor TEXT NOT NULL DEFAULT 'local',
                    project TEXT,
                    source_ref TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    command_json TEXT NOT NULL,
                    budget_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    ended_at REAL
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    attempt_no INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    machine TEXT,
                    slot TEXT,
                    lease_id TEXT,
                    requested_json TEXT NOT NULL,
                    actual_json TEXT NOT NULL,
                    reason TEXT,
                    started_at REAL,
                    ended_at REAL,
                    UNIQUE(run_id, attempt_no)
                );
                CREATE TABLE IF NOT EXISTS steps (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    attempt_id TEXT REFERENCES attempts(id),
                    parent_step_id TEXT REFERENCES steps(id),
                    name TEXT NOT NULL,
                    step_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    argv_json TEXT NOT NULL,
                    display_cmd TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    started_at REAL,
                    ended_at REAL,
                    exit_code INTEGER
                );
                CREATE TABLE IF NOT EXISTS commands (
                    id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    run_id TEXT REFERENCES runs(id),
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    expected_version INTEGER,
                    status TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    started_at REAL,
                    ended_at REAL
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    run_id TEXT,
                    attempt_id TEXT,
                    step_id TEXT,
                    data_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id TEXT PRIMARY KEY,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    target TEXT,
                    data_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_run_idx ON events(run_id, seq);
                CREATE INDEX IF NOT EXISTS events_created_idx ON events(created_at);
                CREATE INDEX IF NOT EXISTS runs_updated_idx ON runs(updated_at DESC);
                CREATE INDEX IF NOT EXISTS commands_status_idx ON commands(status, created_at);
                """
            )

    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        for key in ("resolved_json", "command_json", "budget_json", "requested_json", "actual_json", "argv_json", "detail_json", "payload_json", "result_json", "data_json"):
            if key in result:
                result[key.removesuffix("_json")] = json_value(result.pop(key), {})
        return result

    def append_event(self, event_type: str, *, run_id: str | None = None, attempt_id: str | None = None,
                     step_id: str | None = None, data: Any = None) -> int:
        with self._lock, self.conn:
            cur = self.conn.execute(
                "INSERT INTO events(event_type,run_id,attempt_id,step_id,data_json,created_at) VALUES(?,?,?,?,?,?)",
                (event_type, run_id, attempt_id, step_id, json_text(data or {}), now()),
            )
            return int(cur.lastrowid)

    def add_audit(self, actor: str, action: str, target: str | None, data: Any = None) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO audit(id,actor,action,target,data_json,created_at) VALUES(?,?,?,?,?,?)",
                (str(uuid.uuid4()), actor, action, target, json_text(data or {}), now()),
            )

    def create_revision_set(self, source_ref: str, resolved: dict[str, Any]) -> str:
        rid = "rev-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3)
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO revision_sets(id,source_ref,resolved_json,created_at) VALUES(?,?,?,?)",
                (rid, source_ref, json_text(resolved), now()),
            )
        return rid

    def get_revision_set(self, revision_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.conn.execute("SELECT * FROM revision_sets WHERE id=?", (revision_id,)).fetchone())

    def create_run(self, *, kind: str, flow: str | None, task: str | None, source_ref: str,
                   revision_set_id: str | None, cwd: str, command: list[str], budget: dict[str, Any] | None = None,
                   parent_run_id: str | None = None, status: str = "queued", executor: str = "local",
                   project: str | None = None, run_id: str | None = None) -> str:
        rid = run_id or ("RUN-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3))
        ts = now()
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO runs(id,parent_run_id,revision_set_id,kind,flow,task,executor,project,source_ref,cwd,command_json,budget_json,status,version,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, parent_run_id, revision_set_id, kind, flow, task, executor, project, source_ref, cwd, json_text(command), json_text(budget or {}), status, 0, ts, ts),
            )
        self.append_event("run_created", run_id=rid, data={"status": status, "source_ref": source_ref, "kind": kind})
        return rid

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())

    def list_runs(self, limit: int = 100, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self.conn.execute("SELECT * FROM runs WHERE status=? ORDER BY updated_at DESC LIMIT ?", (status, limit)).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM runs ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            return [self._row(row) for row in rows if row]

    def run_counts(self) -> dict[str, int]:
        """Return counts for every run status without the list endpoint's display limit."""
        with self._lock:
            rows = self.conn.execute("SELECT status, COUNT(*) AS count FROM runs GROUP BY status").fetchall()
            return {str(row["status"]): int(row["count"]) for row in rows}

    def set_run_times(self, run_id: str, *, created_at: float | None = None, updated_at: float | None = None,
                      ended_at: float | None = None) -> None:
        fields = []
        values: list[Any] = []
        if created_at is not None:
            fields.append("created_at=?"); values.append(created_at)
        if updated_at is not None:
            fields.append("updated_at=?"); values.append(updated_at)
        if ended_at is not None:
            fields.append("ended_at=?"); values.append(ended_at)
        if not fields:
            return
        values.append(run_id)
        with self._lock, self.conn:
            self.conn.execute(f"UPDATE runs SET {','.join(fields)} WHERE id=?", values)

    def update_run(self, run_id: str, *, status: str | None = None, error: str | None = None,
                   expected_version: int | None = None) -> dict[str, Any]:
        with self._lock, self.conn:
            row = self.conn.execute("SELECT version,status FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if expected_version is not None and int(row["version"]) != expected_version:
                raise ValueError(f"version conflict for {run_id}: expected {expected_version}, got {row['version']}")
            ts = now()
            ended = ts if status in {"passed", "code_failed", "infra_failed", "cancelled", "stopped", "unverified"} else None
            new_status = status or row["status"]
            self.conn.execute(
                "UPDATE runs SET status=?,error=COALESCE(?,error),version=version+1,updated_at=?,ended_at=COALESCE(?,ended_at) WHERE id=?",
                (new_status, error, ts, ended, run_id),
            )
        self.append_event("run_status", run_id=run_id, data={"status": new_status, "error": error})
        return self.get_run(run_id) or {}

    def create_attempt(self, run_id: str, *, requested: dict[str, Any] | None = None, machine: str | None = None,
                       slot: str | None = None, reason: str | None = None) -> dict[str, Any]:
        with self._lock, self.conn:
            n = int(self.conn.execute("SELECT COALESCE(MAX(attempt_no),0)+1 FROM attempts WHERE run_id=?", (run_id,)).fetchone()[0])
            aid = "ATT-" + secrets.token_hex(5)
            self.conn.execute(
                "INSERT INTO attempts(id,run_id,attempt_no,status,machine,slot,requested_json,actual_json,reason) VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, run_id, n, "created", machine, slot, json_text(requested or {}), json_text({}), reason),
            )
        self.append_event("attempt_created", run_id=run_id, attempt_id=aid, data={"attempt_no": n, "machine": machine, "slot": slot})
        return self.get_attempt(aid) or {}

    def get_attempt(self, attempt_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.conn.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone())

    def update_attempt(self, attempt_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {"status", "machine", "slot", "lease_id", "actual_json", "reason", "started_at", "ended_at"}
        updates = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            updates.append(f"{key}=?")
            values.append(json_text(value) if key in {"actual_json"} else value)
        if not updates:
            return self.get_attempt(attempt_id) or {}
        values.append(attempt_id)
        with self._lock, self.conn:
            self.conn.execute(f"UPDATE attempts SET {','.join(updates)} WHERE id=?", values)
        attempt = self.get_attempt(attempt_id) or {}
        self.append_event("attempt_updated", run_id=attempt.get("run_id"), attempt_id=attempt_id, data=attempt)
        return attempt

    def create_step(self, run_id: str, *, attempt_id: str | None, name: str, step_type: str,
                    argv: list[str], display_cmd: str, parent_step_id: str | None = None,
                    detail: dict[str, Any] | None = None, status: str = "queued") -> str:
        sid = "STEP-" + secrets.token_hex(5)
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO steps(id,run_id,attempt_id,parent_step_id,name,step_type,status,argv_json,display_cmd,detail_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (sid, run_id, attempt_id, parent_step_id, name, step_type, status, json_text(argv), display_cmd, json_text(detail or {})),
            )
        self.append_event("step_created", run_id=run_id, attempt_id=attempt_id, step_id=sid, data={"name": name, "status": status, "argv": argv})
        return sid

    def update_step(self, step_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {"status", "detail_json", "started_at", "ended_at", "exit_code"}
        updates, values = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            updates.append(f"{key}=?")
            values.append(json_text(value) if key == "detail_json" else value)
        if not updates:
            return self.get_step(step_id) or {}
        values.append(step_id)
        with self._lock, self.conn:
            self.conn.execute(f"UPDATE steps SET {','.join(updates)} WHERE id=?", values)
        step = self.get_step(step_id) or {}
        self.append_event("step_updated", run_id=step.get("run_id"), attempt_id=step.get("attempt_id"), step_id=step_id, data=step)
        return step

    def get_step(self, step_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.conn.execute("SELECT * FROM steps WHERE id=?", (step_id,)).fetchone())

    def list_steps(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM steps WHERE run_id=? ORDER BY COALESCE(started_at,9999999999),id", (run_id,)).fetchall()
            return [self._row(row) for row in rows if row]

    def list_attempts(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM attempts WHERE run_id=? ORDER BY attempt_no", (run_id,)).fetchall()
            return [self._row(row) for row in rows if row]

    def submit_command(self, action: str, *, run_id: str | None, payload: dict[str, Any] | None,
                       idempotency_key: str, expected_version: int | None = None) -> dict[str, Any]:
        with self._lock, self.conn:
            existing = self.conn.execute("SELECT * FROM commands WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if existing:
                return self._row(existing) or {}
            cid = "CMD-" + secrets.token_hex(5)
            self.conn.execute(
                "INSERT INTO commands(id,idempotency_key,run_id,action,payload_json,expected_version,status,result_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (cid, idempotency_key, run_id, action, json_text(payload or {}), expected_version, "pending", json_text({}), now()),
            )
        self.append_event("command_submitted", run_id=run_id, data={"command_id": cid, "action": action})
        return self.get_command(cid) or {}

    def get_command(self, command_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.conn.execute("SELECT * FROM commands WHERE id=?", (command_id,)).fetchone())

    def claim_command(self) -> dict[str, Any] | None:
        with self._lock, self.conn:
            row = self.conn.execute("SELECT * FROM commands WHERE status='pending' ORDER BY created_at LIMIT 1").fetchone()
            if row is None:
                return None
            updated = self.conn.execute("UPDATE commands SET status='running',started_at=? WHERE id=? AND status='pending'", (now(), row["id"]))
            if updated.rowcount != 1:
                return None
            return self.get_command(row["id"])

    def finish_command(self, command_id: str, *, status: str, result: Any = None) -> dict[str, Any]:
        with self._lock, self.conn:
            self.conn.execute("UPDATE commands SET status=?,result_json=?,ended_at=? WHERE id=?", (status, json_text(result or {}), now(), command_id))
        command = self.get_command(command_id) or {}
        self.append_event("command_finished", run_id=command.get("run_id"), data={"command_id": command_id, "status": status, "result": result or {}})
        return command


    def list_audit(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM audit ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [self._row(row) for row in rows if row]

    def events_after(self, seq: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?", (seq, limit)).fetchall()
            return [self._row(row) for row in rows if row]

    def latest_event_seq(self) -> int:
        with self._lock:
            return int(self.conn.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0])
