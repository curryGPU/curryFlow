from __future__ import annotations

import http.server
import json
import os
import secrets
import threading
import urllib.parse
from pathlib import Path
from typing import Any

from .agents import AgentFlowRunner, discover_harnesses, templates_payload
from .flows import FlowRegistry
from .machines import MachineInventory, is_local_host
from .reconcile import FlowReconciler
from .runtime import LocalRunner, RevisionResolver
from .store import Store


class ControlPlane:
    def __init__(self, store: Store | None = None, *, start_reconciler: bool = True):
        self.store = store or Store()
        self.resolver = RevisionResolver(self.store)
        self.runner = LocalRunner(self.store)
        self.agents = AgentFlowRunner(self.store)
        self.machines = MachineInventory()
        self.flows = FlowRegistry()
        self.reconciler = FlowReconciler(self.store)
        if start_reconciler:
            self.reconciler.start()
        key_file = self.store.root / "web.key"
        configured = os.environ.get("CF_WEB_KEY")
        if configured:
            self.key = configured
        elif key_file.is_file():
            self.key = key_file.read_text().strip()
        else:
            self.key = secrets.token_urlsafe(24)
            key_file.write_text(self.key)
            try:
                key_file.chmod(0o600)
            except OSError:
                pass
        self.csrf = secrets.token_urlsafe(18)
        self._stop = threading.Event()
        self._command_thread = threading.Thread(target=self._command_loop, daemon=True)
        self._command_thread.start()

    def _command_loop(self) -> None:
        while not self._stop.wait(0.2):
            command = self.store.claim_command()
            if not command:
                continue
            try:
                action = command["action"]
                run_id = command.get("run_id")
                payload = command.get("payload") or {}
                expected = command.get("expected_version")
                run = self.store.get_run(run_id) if run_id else None
                if expected is not None and run_id:
                    if not run or run["version"] != expected:
                        raise ValueError(f"version conflict for {run_id}")
                is_agent = bool(run and run.get("kind") in {"rlcr", "relay", "research"})
                if action == "stop" and run_id:
                    result = self.agents.stop(run_id) if is_agent else self.runner.stop(run_id)
                elif action == "pause" and run_id and is_agent:
                    result = self.agents.pause(run_id)
                elif action in {"retry", "resume"} and run_id:
                    result = self.agents.resume(run_id) if is_agent else self.runner.retry(run_id)
                elif action == "start" and run_id:
                    result = self.agents.start(run_id) if is_agent else self.runner.start(run_id)
                elif action == "steer" and run_id and is_agent:
                    msg = str(payload.get("message") or "").strip()
                    if not msg:
                        raise ValueError("steer message is required")
                    result = self.agents.steer(run_id, msg, actor="web", auto_resume=bool(payload.get("auto_resume", False)))
                elif action == "update_spec" and run_id and is_agent:
                    content = str(payload.get("content") or "")
                    result = self.agents.update_spec(run_id, content, actor="web")
                else:
                    raise ValueError(f"unsupported command {action}")
                self.store.add_audit("web", action, run_id, {"command_id": command["id"]})
                self.store.finish_command(command["id"], status="done", result=result)
            except Exception as exc:
                self.store.finish_command(command["id"], status="failed", result={"error": str(exc)})

    def create_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("kind") or payload.get("flow") or "manual").strip().lower()
        if kind in {"rlcr", "relay", "research"}:
            run = self.agents.create_agent_run(payload)
            return self.detail(run, include_files=True)

        source_host = str(payload.get("source_host") or payload.get("host") or "").strip()
        remote_src = bool(source_host and not is_local_host(source_host))
        raw_cwd = str(payload.get("cwd") or ("." if not remote_src else "")).strip()
        cwd = raw_cwd if remote_src else str(Path(raw_cwd or os.getcwd()).expanduser().resolve())
        source_ref = str(payload.get("source_ref") or "here")
        revision_id, resolved = self.resolver.resolve(source_ref, cwd, source_host=source_host or None)
        command = payload.get("command")
        if isinstance(command, str):
            command = command.strip()
            if not command:
                raise ValueError("command must be non-empty")
            if payload.get("executor") == "flow":
                import shlex
                command = shlex.split(command)
            else:
                command = ["/bin/sh", "-lc", command]
        if not isinstance(command, list) or not command:
            raise ValueError("command must be a non-empty list or string")
        cfg = {
            "source_host": source_host,
            "machine": payload.get("machine") or "",
            "slot": payload.get("slot") or "",
            "threads": payload.get("threads"),
            "mem": payload.get("mem") or "",
        }
        clean_headline = " ".join(str(x) for x in command)
        run_id = self.store.create_run(
            kind="flow-job" if payload.get("executor") == "flow" and kind == "manual" else kind,
            flow=payload.get("flow") or ("flow-job" if payload.get("executor") == "flow" else "shell"),
            task=payload.get("task") or clean_headline,
            source_ref=source_ref,
            revision_set_id=revision_id,
            cwd=cwd,
            command=[str(x) for x in command],
            budget=payload.get("budget") or {},
            config=cfg,
            summary={
                "headline": clean_headline,
                "source_host": source_host or None,
                "machine": cfg["machine"] or None,
                "slot": cfg["slot"] or None,
                "branch": resolved.get("branch") or None,
                "commit": (str(resolved.get("head") or "")[:9] or None),
            },
            parent_run_id=payload.get("parent_run_id"),
            status="queued",
            executor=str(payload.get("executor") or "local"),
            project=payload.get("project"),
        )
        run = self.store.get_run(run_id) or {}
        run["revision"] = resolved
        if payload.get("start", True):
            self.runner.start(run_id)
            run = self.store.get_run(run_id) or run
        return self.detail(run)

    def detail(self, run: dict[str, Any], *, include_files: bool = False) -> dict[str, Any]:
        out = dict(run)
        out["attempts"] = self.store.list_attempts(out["id"])
        out["steps"] = self.store.list_steps(out["id"])
        if out.get("kind") in {"flow-external", "flow-job"}:
            step0 = (out.get("steps") or [{}])[0]
            det = step0.get("detail") or {}
            summ = dict(out.get("summary") or {})
            machine = summ.get("machine") or det.get("machine")
            slot = summ.get("slot") or det.get("slot")
            flow_id = det.get("flow_id")
            if not summ.get("branch"):
                br = det.get("branch") or self.reconciler.resolve_branch(out.get("project") or "", det.get("commit") or summ.get("commit"))
                if br:
                    summ["branch"] = br
            if machine and slot:
                mconf = (self.machines.config().get("machines") or {}).get(machine) or {}
                sconf = (mconf.get("slots") or {}).get(slot) or {}
                if sconf:
                    summ["slot_max_threads"] = sconf.get("threads")
                    summ["slot_max_mem"] = sconf.get("mem")
                    if sconf.get("gpu") or sconf.get("gpus"):
                        summ["slot_gpu"] = sconf.get("gpu") or sconf.get("gpus")
            if out.get("status") == "running" and machine:
                beat_doc = self.machines.beat_status()
                for entry in list(beat_doc.get("machines") or []):
                    if entry.get("name") != machine:
                        continue
                    beat = entry.get("beat") or {}
                    if flow_id:
                        for c in list(beat.get("containers") or []):
                            if c.get("name") == f"cf-{flow_id}":
                                mu = float(c.get("mem_used") or 0)
                                summ["live_mem_gib"] = round(mu / (1024 ** 3), 2) if mu > 0 else None
                                summ["live_procs"] = c.get("procs")
                                break
                    if slot:
                        for bs in list(beat.get("slots") or []):
                            if bs.get("name") == slot and bs.get("busy") is not None:
                                summ["live_cpu_busy"] = round(float(bs.get("busy") or 0.0), 1)
                                break
                    break
            out["summary"] = summ
        if out.get("kind") in {"rlcr", "relay", "research"}:
            out["rounds"] = self.store.list_rounds(out["id"])
            if include_files:
                if out["kind"] == "research":
                    out["trials"] = self.store.list_trials(out["id"])
                ws = self.agents.workspace(out["id"])
                out["spec"] = ws.read_spec()
                out["spec_orig"] = ws.read_spec_orig()
                out["spec_path"] = str(ws.spec_path)
                out["tracker"] = ws.read_tracker() if out["kind"] == "rlcr" else ""
                out["steers"] = ws.list_steers()
                out["files"] = ws.list_files()
        if out.get("revision_set_id"):
            rev = self.store.get_revision_set(out["revision_set_id"])
            out["revision"] = rev.get("resolved") if rev else None
        return out

    def overview(self) -> dict[str, Any]:
        runs = [self.detail(r) for r in self.store.list_runs(limit=100)]
        counts = self.store.run_counts()
        agent_runs = [r for r in runs if r.get("kind") in {"rlcr", "relay", "research"}]
        job_runs = [r for r in runs if r.get("kind") not in {"rlcr", "relay", "research"}]
        needs_human = [r for r in agent_runs if r.get("status") == "needs_human"]
        active_agents = [r for r in agent_runs if r.get("status") in {"running", "queued", "paused", "needs_human"}]
        active_jobs = [r for r in job_runs if r.get("status") in {"running", "queued"}]
        machines = self.machines.summary()
        return {
            "total": sum(counts.values()),
            "counts": counts,
            "reconcile_since": self.store.get_meta("reconcile_since", 0),
            "needs_human": needs_human,
            "active_agents": active_agents,
            "active_jobs": active_jobs,
            "agents": agent_runs[:40],
            "jobs": job_runs[:60],
            "machines": machines,
        }

    def shutdown(self) -> None:
        self._stop.set()
        self.reconciler.stop()
        self.agents.shutdown()
        self.runner.shutdown()
        self.store.close()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CurryFlowControl/0.2"

    @property
    def app(self) -> ControlPlane:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"cf-web {self.address_string()} {fmt % args}")

    def _cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return value
        return None

    def _authorized(self, query: dict[str, list[str]]) -> bool:
        if os.environ.get("CF_WEB_AUTH") == "none":
            return True
        if self._cookie("cf_session") == self.app.key:
            return True
        if self.headers.get("X-CF-Service-Key") == self.app.key:
            return True
        return query.get("key", [None])[0] == self.app.key

    def _json(self, status: int, value: Any, *, cookie: bool = False) -> None:
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", f"cf_session={self.app.key}; Path=/; SameSite=Strict")
            self.send_header("Set-Cookie", f"cf_csrf={self.app.csrf}; Path=/; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(f"invalid JSON: {exc}")
        if not isinstance(value, dict):
            raise ValueError("JSON body must be an object")
        return value

    def _api_guard(self, query: dict[str, list[str]], write: bool = False) -> bool:
        if not self._authorized(query):
            self._json(401, {"error": "unauthorized"})
            return False
        service_key = self.headers.get("X-CF-Service-Key")
        if write and os.environ.get("CF_WEB_AUTH") == "none":
            return True
        if write and service_key == self.app.key:
            return True
        if write and self.headers.get("X-CF-CSRF") != self.app.csrf:
            self._json(403, {"error": "csrf_required"})
            return False
        return True

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/auth":
            if not self._authorized(query):
                self._json(401, {"error": "unauthorized"})
            else:
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", f"cf_session={self.app.key}; Path=/; SameSite=Strict")
                self.send_header("Set-Cookie", f"cf_csrf={self.app.csrf}; Path=/; SameSite=Strict")
                self.end_headers()
            return
        if parsed.path in {"/", "/index.html"}:
            if not self._authorized(query):
                self._json(401, {"error": "open the URL printed by cf web"})
                return
            body = (Path(__file__).parent.parent / "web/control/index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'")
            if query.get("key", [None])[0] == self.app.key:
                self.send_header("Set-Cookie", f"cf_session={self.app.key}; Path=/; SameSite=Strict")
                self.send_header("Set-Cookie", f"cf_csrf={self.app.csrf}; Path=/; SameSite=Strict")
            self.end_headers()
            self.wfile.write(body)
            return
        if not parsed.path.startswith("/api/v1/") or not self._api_guard(query):
            return
        path = parsed.path[len("/api/v1/"):].strip("/")
        if path == "session":
            self._json(200, {"csrf": self.app.csrf, "capabilities": ["run", "stop", "pause", "retry", "resume", "steer", "update_spec", "reset"]})
        elif path == "overview":
            self._json(200, self.app.overview())
        elif path == "templates":
            self._json(200, templates_payload())
        elif path == "harnesses":
            self._json(200, discover_harnesses())
        elif path == "runs":
            limit = min(int(query.get("limit", [100])[0]), 500)
            status = query.get("status", [None])[0]
            kind = query.get("kind", [None])[0]
            counts = self.app.store.run_counts()
            self._json(
                200,
                {
                    "runs": [self.app.detail(x) for x in self.app.store.list_runs(limit=limit, status=status, kind=kind)],
                    "total": sum(counts.values()),
                    "counts": counts,
                },
            )
        elif path.startswith("runs/") and path.endswith("/logs"):
            rid = path.split("/", 2)[1]
            run = self.app.store.get_run(rid)
            if not run:
                self._json(404, {"error": "not_found"})
                return
            log_path = self.app.store.root / "runs" / rid / "stdout.log"
            if log_path.is_file():
                text = log_path.read_text(errors="replace")[-1_000_000:]
                self._json(200, {"run_id": rid, "log": text, "truncated": log_path.stat().st_size > 1_000_000})
                return
            ext = self.app.runner.fetch_external_log(run)
            if ext is not None:
                self._json(200, {"run_id": rid, "log": ext[-1_000_000:], "truncated": False})
                return
            self._json(200, {"run_id": rid, "log": "", "truncated": False})
        elif path.startswith("runs/") and path.endswith("/artifact"):
            rid = path.split("/", 2)[1]
            rel = query.get("path", [""])[0]
            if not rel:
                self._json(400, {"error": "path query is required"})
                return
            content = self.app.agents.workspace(rid).read_artifact(rel)
            if content is None:
                self._json(404, {"error": "artifact_not_found"})
                return
            self._json(200, {"run_id": rid, "path": rel, "content": content})
        elif path.startswith("runs/"):
            rid = path.split("/", 2)[1]
            run = self.app.store.get_run(rid)
            if not run:
                self._json(404, {"error": "not_found"})
                return
            self._json(200, self.app.detail(run, include_files=True))
        elif path == "flows":
            self._json(200, {"flows": [{"name": x.name, "description": x.description, "source": x.source, "kind": x.kind} for x in self.app.flows.list()]})
        elif path == "queue":
            runs = self.app.store.list_runs(limit=500)
            self._json(200, {"queue": [self.app.detail(r) for r in runs if r["status"] in {"queued", "running", "blocked", "stalled", "needs_human"}]})
        elif path == "machines":
            summary = self.app.machines.summary()
            self._json(200, {**summary, "configured": self.app.machines.list()})
        elif path == "agents":
            runs = self.app.store.list_runs(limit=500)
            self._json(200, {"agents": [self.app.detail(r) for r in runs if r.get("kind") in {"agent-flow", "agent", "rlcr", "relay", "research"}]})
        elif path == "audit":
            self._json(200, {"audit": self.app.store.list_audit()})
        elif path == "artifacts":
            rid = query.get("run", [None])[0]
            if not rid:
                self._json(400, {"error": "run query is required"})
                return
            self._json(200, {"run_id": rid, "files": self.app.agents.workspace(rid).list_files()})
        elif path == "events":
            after = int(query.get("after", [0])[0])
            self._json(200, {"events": self.app.store.events_after(after), "latest": self.app.store.latest_event_seq()})
        elif path == "events/stream":
            self._stream_events(query)
        else:
            self._json(404, {"error": "not_found"})

    def _stream_events(self, query: dict[str, list[str]]) -> None:
        after_header = self.headers.get("Last-Event-ID")
        after_param = query.get("after", [None])[0]
        if after_header is not None:
            after = int(after_header)
        elif after_param is not None:
            after = int(after_param)
        else:
            # New stream subscribers start from the live tail instead of replaying history.
            after = self.app.store.latest_event_seq()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            while not self.app._stop.is_set():
                events = self.app.store.events_after(after, limit=500)
                for event in events:
                    after = int(event["seq"])
                    self.wfile.write(f"id: {after}\nevent: record\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
                if self.app._stop.wait(1.0):
                    break
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if not parsed.path.startswith("/api/v1/") or not self._api_guard(query, write=True):
            return
        try:
            body = self._body()
            path = parsed.path[len("/api/v1/"):].strip("/")
            if path == "runs":
                self._json(201, self.app.create_run(body))
                return
            if path == "system/reset":
                result = self.app.store.reset_history()
                self._json(200, result)
                return
            if path.startswith("runs/") and path.endswith("/rounds"):
                rid = path.split("/", 2)[1]
                self._json(200, self.app.agents.record_round(rid, body))
                return
            if path.startswith("runs/") and (path.endswith("/commands") or path.endswith("/command")):
                rid = path.split("/", 2)[1]
                action = str(body.get("action") or "")
                if action not in {"stop", "pause", "retry", "resume", "start", "steer", "update_spec"}:
                    raise ValueError(f"unsupported action: {action}")
                idem = str(body.get("idempotency_key") or secrets.token_hex(12))
                command = self.app.store.submit_command(
                    action,
                    run_id=rid,
                    payload=body,
                    idempotency_key=idem,
                    expected_version=body.get("expected_version"),
                )
                self._json(202, command)
                return
            self._json(404, {"error": "not_found"})
        except (ValueError, KeyError) as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            self._json(500, {"error": str(exc)})


class ThreadingControlServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def serve(host: str = "127.0.0.1", port: int = 0, *, app: ControlPlane | None = None) -> tuple[ThreadingControlServer, str]:
    app = app or ControlPlane()
    server = ThreadingControlServer((host, port), Handler)
    server.app = app  # type: ignore[attr-defined]
    actual = server.server_address[1]
    url = f"http://{host}:{actual}/?key={urllib.parse.quote(app.key)}"
    return server, url
