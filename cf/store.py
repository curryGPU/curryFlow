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


TERMINAL_STATUSES = {
    "passed",
    "code_failed",
    "infra_failed",
    "cancelled",
    "stopped",
    "unverified",
    "agent_exhausted",
}


class Store:
    """SQLite control plane for CurryFlow runs, rounds, and durable commands."""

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
            if "config_json" not in cols:
                self.conn.execute("ALTER TABLE runs ADD COLUMN config_json TEXT NOT NULL DEFAULT '{}'")
            if "summary_json" not in cols:
                self.conn.execute("ALTER TABLE runs ADD COLUMN summary_json TEXT NOT NULL DEFAULT '{}'")

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def _init_schema(self) -> None:
        with self._lock, self.conn:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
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
                    config_json TEXT NOT NULL DEFAULT '{}',
                    summary_json TEXT NOT NULL DEFAULT '{}',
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
                CREATE TABLE IF NOT EXISTS rounds (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    round_no INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    status TEXT NOT NULL,
                    verdict TEXT,
                    commit_sha TEXT,
                    archive_branch TEXT,
                    summary TEXT,
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    feedback TEXT,
                    timed_out INTEGER NOT NULL DEFAULT 0,
                    artifacts_json TEXT NOT NULL DEFAULT '{}',
                    started_at REAL,
                    ended_at REAL,
                    UNIQUE(run_id, round_no)
                );
                CREATE TABLE IF NOT EXISTS research_trials (
                    id INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    round_no INTEGER NOT NULL,
                    split TEXT NOT NULL,
                    name TEXT NOT NULL,
                    hypothesis TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    metrics_json TEXT NOT NULL,
                    artifacts_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(run_id, round_no, split, name)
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
                CREATE INDEX IF NOT EXISTS rounds_run_idx ON rounds(run_id, round_no);
                CREATE INDEX IF NOT EXISTS commands_status_idx ON commands(status, created_at);
                """
            )

    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        for key in (
            "resolved_json",
            "command_json",
            "budget_json",
            "config_json",
            "summary_json",
            "requested_json",
            "actual_json",
            "argv_json",
            "detail_json",
            "metrics_json",
            "artifacts_json",
            "payload_json",
            "result_json",
            "data_json",
            "value_json",
        ):
            if key in result:
                result[key[:-5]] = json_value(result.pop(key), {})
        if "timed_out" in result:
            result["timed_out"] = bool(result["timed_out"])
        return result

    def get_meta(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self.conn.execute("SELECT value_json FROM meta WHERE key=?", (key,)).fetchone()
            if row is None:
                return default
            return json_value(row["value_json"], default)

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO meta(key,value_json,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (key, json_text(value), now()),
            )

    def reset_history(self, *, reconcile_since: float | None = None) -> dict[str, Any]:
        ts = now() if reconcile_since is None else float(reconcile_since)
        with self._lock, self.conn:
            for table in ("rounds", "steps", "attempts", "commands", "events", "runs", "revision_sets"):
                self.conn.execute(f"DELETE FROM {table}")
            self.conn.execute(
                "INSERT INTO meta(key,value_json,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                ("reconcile_since", json_text(ts), now()),
            )
        self.add_audit("system", "reset_history", None, {"reconcile_since": ts})
        return {"reconcile_since": ts}

    def append_event(
        self,
        event_type: str,
        *,
        run_id: str | None = None,
        attempt_id: str | None = None,
        step_id: str | None = None,
        data: Any = None,
    ) -> int:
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

    def create_run(
        self,
        *,
        kind: str,
        flow: str | None,
        task: str | None,
        source_ref: str,
        revision_set_id: str | None,
        cwd: str,
        command: list[str],
        budget: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        summary: dict[str, Any] | None = None,
        parent_run_id: str | None = None,
        status: str = "queued",
        executor: str = "local",
        project: str | None = None,
        run_id: str | None = None,
    ) -> str:
        prefix = {"rlcr": "RLCR", "relay": "RELAY", "research": "RES", "flow-job": "JOB"}.get(kind, "RUN")
        rid = run_id or (prefix + "-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(3))
        ts = now()
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO runs(id,parent_run_id,revision_set_id,kind,flow,task,executor,project,source_ref,cwd,"
                "command_json,budget_json,config_json,summary_json,status,version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid,
                    parent_run_id,
                    revision_set_id,
                    kind,
                    flow,
                    task,
                    executor,
                    project,
                    source_ref,
                    cwd,
                    json_text(command),
                    json_text(budget or {}),
                    json_text(config or {}),
                    json_text(summary or {}),
                    status,
                    0,
                    ts,
                    ts,
                ),
            )
        self.append_event("run_created", run_id=rid, data={"status": status, "source_ref": source_ref, "kind": kind, "flow": flow})
        return rid

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone())

    def list_runs(self, limit: int = 100, status: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if status:
                clauses.append("status=?")
                params.append(status)
            if kind:
                clauses.append("kind=?")
                params.append(kind)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            params.append(limit)
            rows = self.conn.execute(f"SELECT * FROM runs {where} ORDER BY updated_at DESC LIMIT ?", params).fetchall()
            return [self._row(row) for row in rows if row]

    def run_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self.conn.execute("SELECT status, COUNT(*) AS count FROM runs GROUP BY status").fetchall()
            return {str(row["status"]): int(row["count"]) for row in rows}

    def set_run_times(
        self,
        run_id: str,
        *,
        created_at: float | None = None,
        updated_at: float | None = None,
        ended_at: float | None = None,
    ) -> None:
        fields = []
        values: list[Any] = []
        if created_at is not None:
            fields.append("created_at=?")
            values.append(created_at)
        if updated_at is not None:
            fields.append("updated_at=?")
            values.append(updated_at)
        if ended_at is not None:
            fields.append("ended_at=?")
            values.append(ended_at)
        if not fields:
            return
        values.append(run_id)
        with self._lock, self.conn:
            self.conn.execute(f"UPDATE runs SET {','.join(fields)} WHERE id=?", values)

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        error: str | None = None,
        clear_error: bool = False,
        config: dict[str, Any] | None = None,
        summary: dict[str, Any] | None = None,
        merge_summary: dict[str, Any] | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        with self._lock, self.conn:
            row = self.conn.execute("SELECT version,status,error,config_json,summary_json FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(run_id)
            if expected_version is not None and int(row["version"]) != expected_version:
                raise ValueError(f"version conflict for {run_id}: expected {expected_version}, got {row['version']}")
            ts = now()
            new_status = status or row["status"]
            ended = ts if status in TERMINAL_STATUSES else None
            new_error = None if clear_error else (error if error is not None else row["error"])
            new_config = json_value(row["config_json"], {}) if config is None else config
            cur_summary = json_value(row["summary_json"], {})
            if summary is not None:
                new_summary = summary
            elif merge_summary is not None:
                new_summary = {**cur_summary, **merge_summary}
            else:
                new_summary = cur_summary
            self.conn.execute(
                "UPDATE runs SET status=?,error=?,config_json=?,summary_json=?,version=version+1,updated_at=?,"
                "ended_at=CASE WHEN ? IS NOT NULL THEN ? ELSE ended_at END WHERE id=?",
                (new_status, new_error, json_text(new_config), json_text(new_summary), ts, ended, ended, run_id),
            )
        self.append_event("run_status", run_id=run_id, data={"status": new_status, "error": new_error, "summary": new_summary})
        return self.get_run(run_id) or {}

    def create_attempt(
        self,
        run_id: str,
        *,
        requested: dict[str, Any] | None = None,
        machine: str | None = None,
        slot: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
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
            values.append(json_text(value) if key == "actual_json" else value)
        if not updates:
            return self.get_attempt(attempt_id) or {}
        values.append(attempt_id)
        with self._lock, self.conn:
            self.conn.execute(f"UPDATE attempts SET {','.join(updates)} WHERE id=?", values)
        attempt = self.get_attempt(attempt_id) or {}
        self.append_event("attempt_updated", run_id=attempt.get("run_id"), attempt_id=attempt_id, data=attempt)
        return attempt

    def create_step(
        self,
        run_id: str,
        *,
        attempt_id: str | None,
        name: str,
        step_type: str,
        argv: list[str],
        display_cmd: str,
        parent_step_id: str | None = None,
        detail: dict[str, Any] | None = None,
        status: str = "queued",
    ) -> str:
        sid = "STEP-" + secrets.token_hex(5)
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO steps(id,run_id,attempt_id,parent_step_id,name,step_type,status,argv_json,display_cmd,detail_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (sid, run_id, attempt_id, parent_step_id, name, step_type, status, json_text(argv), display_cmd, json_text(detail or {})),
            )
        self.append_event("step_created", run_id=run_id, attempt_id=attempt_id, step_id=sid, data={"name": name, "status": status, "argv": argv})
        return sid

    def update_step(self, step_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {"status", "detail_json", "started_at", "ended_at", "exit_code", "display_cmd"}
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

    def upsert_round(
        self,
        run_id: str,
        round_no: int,
        *,
        role: str,
        agent: str,
        status: str,
        verdict: str | None = None,
        commit_sha: str | None = None,
        archive_branch: str | None = None,
        summary: str | None = None,
        metrics: dict[str, Any] | None = None,
        feedback: str | None = None,
        timed_out: bool = False,
        artifacts: dict[str, Any] | None = None,
        started_at: float | None = None,
        ended_at: float | None = None,
    ) -> dict[str, Any]:
        with self._lock, self.conn:
            existing = self.conn.execute("SELECT * FROM rounds WHERE run_id=? AND round_no=?", (run_id, round_no)).fetchone()
            if existing is None:
                rid = "RND-" + secrets.token_hex(5)
                self.conn.execute(
                    "INSERT INTO rounds(id,run_id,round_no,role,agent,status,verdict,commit_sha,archive_branch,"
                    "summary,metrics_json,feedback,timed_out,artifacts_json,started_at,ended_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rid,
                        run_id,
                        round_no,
                        role,
                        agent,
                        status,
                        verdict,
                        commit_sha,
                        archive_branch,
                        summary,
                        json_text(metrics or {}),
                        feedback,
                        1 if timed_out else 0,
                        json_text(artifacts or {}),
                        started_at or now(),
                        ended_at,
                    ),
                )
            else:
                old = self._row(existing) or {}
                merged_metrics = {**(old.get("metrics") or {}), **(metrics or {})}
                merged_artifacts = {**(old.get("artifacts") or {}), **(artifacts or {})}
                self.conn.execute(
                    "UPDATE rounds SET role=?,agent=?,status=?,verdict=COALESCE(?,verdict),"
                    "commit_sha=COALESCE(?,commit_sha),archive_branch=COALESCE(?,archive_branch),"
                    "summary=COALESCE(?,summary),metrics_json=?,feedback=COALESCE(?,feedback),"
                    "timed_out=?,artifacts_json=?,started_at=COALESCE(?,started_at),ended_at=COALESCE(?,ended_at) "
                    "WHERE run_id=? AND round_no=?",
                    (
                        role or old.get("role"),
                        agent or old.get("agent"),
                        status,
                        verdict,
                        commit_sha,
                        archive_branch,
                        summary,
                        json_text(merged_metrics),
                        feedback,
                        1 if (timed_out or old.get("timed_out")) else 0,
                        json_text(merged_artifacts),
                        started_at,
                        ended_at,
                        run_id,
                        round_no,
                    ),
                )
        row_out = self.get_round(run_id, round_no) or {}
        self.append_event("round_updated", run_id=run_id, data={"round_no": round_no, "status": status, "verdict": row_out.get("verdict")})
        return row_out

    def get_round(self, run_id: str, round_no: int) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self.conn.execute("SELECT * FROM rounds WHERE run_id=? AND round_no=?", (run_id, round_no)).fetchone())

    def list_rounds(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM rounds WHERE run_id=? ORDER BY round_no ASC", (run_id,)).fetchall()
            return [self._row(row) for row in rows if row]

    def save_trial(self, run_id: str, round_no: int, split: str, *, name: str, hypothesis: str,
                   verdict: str, reason: str, metrics: dict[str, Any], artifacts: dict[str, Any]) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO research_trials(run_id,round_no,split,name,hypothesis,verdict,reason,"
                "metrics_json,artifacts_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (run_id, round_no, split, name, hypothesis, verdict, reason, json_text(metrics),
                 json_text(artifacts), now()),
            )
        self.append_event("research_trial", run_id=run_id,
                          data={"round_no": round_no, "split": split, "name": name, "verdict": verdict})

    def list_trials(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM research_trials WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
            return [self._row(row) for row in rows if row]

    def submit_command(
        self,
        action: str,
        *,
        run_id: str | None,
        payload: dict[str, Any] | None,
        idempotency_key: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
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
