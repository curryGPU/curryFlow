from __future__ import annotations

import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .runtime import LocalRunner, RevisionResolver
from .machines import MachineInventory
from .reconcile import FlowReconciler
from .flows import FlowRegistry
from .store import Store


class ControlPlane:
    def __init__(self, store: Store | None = None):
        self.store = store or Store()
        self.resolver = RevisionResolver(self.store)
        self.runner = LocalRunner(self.store)
        self.machines = MachineInventory()
        self.flows = FlowRegistry()
        self.reconciler = FlowReconciler(self.store)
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
                expected = command.get("expected_version")
                if expected is not None and run_id:
                    current = self.store.get_run(run_id)
                    if not current or current["version"] != expected:
                        raise ValueError(f"version conflict for {run_id}")
                if action == "stop" and run_id:
                    result = self.runner.stop(run_id)
                elif action in {"retry", "resume"} and run_id:
                    result = self.runner.retry(run_id)
                elif action == "start" and run_id:
                    result = self.runner.start(run_id)
                else:
                    raise ValueError(f"unsupported command {action}")
                self.store.add_audit("web", action, run_id, {"command_id": command["id"]})
                self.store.finish_command(command["id"], status="done", result=result)
            except Exception as exc:
                self.store.finish_command(command["id"], status="failed", result={"error": str(exc)})

    def create_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        cwd = str(Path(payload.get("cwd") or os.getcwd()).expanduser().resolve())
        source_ref = str(payload.get("source_ref") or "here")
        revision_id, resolved = self.resolver.resolve(source_ref, cwd)
        command = payload.get("command")
        if isinstance(command, str):
            command = ["/bin/sh", "-lc", command]
        if not isinstance(command, list) or not command:
            raise ValueError("command must be a non-empty list or string")
        run_id = self.store.create_run(
            kind=str(payload.get("kind") or "manual"), flow=payload.get("flow"), task=payload.get("task"),
            source_ref=source_ref, revision_set_id=revision_id, cwd=cwd, command=[str(x) for x in command],
            budget=payload.get("budget") or {}, parent_run_id=payload.get("parent_run_id"), status="queued",
            executor=str(payload.get("executor") or "local"), project=payload.get("project"),
        )
        run = self.store.get_run(run_id) or {}
        run["revision"] = resolved
        if payload.get("start", True):
            self.runner.start(run_id)
            run = self.store.get_run(run_id) or run
        return self.detail(run)

    def detail(self, run: dict[str, Any]) -> dict[str, Any]:
        run = dict(run)
        run["attempts"] = self.store.list_attempts(run["id"])
        run["steps"] = self.store.list_steps(run["id"])
        if run.get("revision_set_id"):
            rev = self.store.get_revision_set(run["revision_set_id"])
            run["revision"] = rev.get("resolved") if rev else None
        return run

    def shutdown(self) -> None:
        self._stop.set()
        self.reconciler.stop()
        self.runner.shutdown()
        self.store.close()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "CurryFlowControl/0.1"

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
        if parsed.path == "/" or parsed.path == "/index.html":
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
        path = parsed.path.removeprefix("/api/v1/").strip("/")
        if path == "session":
            self._json(200, {"csrf": self.app.csrf, "capabilities": ["run", "stop", "retry", "resume"]})
        elif path == "runs":
            limit = min(int(query.get("limit", [100])[0]), 500)
            status = query.get("status", [None])[0]
            counts = self.app.store.run_counts()
            self._json(200, {"runs": [self.app.detail(x) for x in self.app.store.list_runs(limit=limit, status=status)],
                             "total": sum(counts.values()), "counts": counts})
        elif path.startswith("runs/") and path.endswith("/logs"):
            rid = path.split("/", 2)[1]
            log_path = self.app.store.root / "runs" / rid / "stdout.log"
            if not log_path.is_file():
                self._json(404, {"error": "log_not_found"})
                return
            text = log_path.read_text(errors="replace")[-2_000_000:]
            self._json(200, {"run_id": rid, "log": text, "truncated": log_path.stat().st_size > 2_000_000})
        elif path.startswith("runs/"):
            rid = path.split("/", 2)[1]
            run = self.app.store.get_run(rid)
            self._json(200, self.app.detail(run) if run else {"error": "not_found"})
        elif path == "flows":
            self._json(200, {"flows": [{"name": x.name, "description": x.description, "source": x.source} for x in self.app.flows.list()]})
        elif path == "queue":
            runs = self.app.store.list_runs(limit=500)
            self._json(200, {"queue": [self.app.detail(r) for r in runs if r["status"] in {"queued", "running", "blocked", "stalled"}]})
        elif path == "machines":
            self._json(200, {"configured": self.app.machines.list(), "runtime": self.app.machines.flow_ls()})
        elif path == "agents":
            runs = self.app.store.list_runs(limit=500)
            self._json(200, {"agents": [self.app.detail(r) for r in runs if r.get("kind") in {"agent-flow", "agent", "rlcr", "relay"}]})
        elif path == "audit":
            self._json(200, {"audit": self.app.store.list_audit()})
        elif path == "artifacts":
            rid = query.get("run", [None])[0]
            if not rid:
                self._json(400, {"error": "run query is required"})
                return
            base = self.app.store.root / "runs" / rid
            files = []
            if base.is_dir():
                files = [str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()]
            self._json(200, {"run_id": rid, "files": files})
        elif path == "events":
            after = int(query.get("after", [0])[0])
            self._json(200, {"events": self.app.store.events_after(after), "latest": self.app.store.latest_event_seq()})
        elif path == "events/stream":
            self._stream_events(query)
        else:
            self._json(404, {"error": "not_found"})


    def _stream_events(self, query: dict[str, list[str]]) -> None:
        after_header = self.headers.get("Last-Event-ID")
        after = int(after_header or query.get("after", [0])[0])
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
            path = parsed.path.removeprefix("/api/v1/").strip("/")
            if path == "runs":
                self._json(201, self.app.create_run(body))
                return
            if path.startswith("runs/") and path.endswith("/commands"):
                rid = path.split("/", 2)[1]
                action = str(body.get("action") or "")
                if action not in {"stop", "retry", "resume"}:
                    raise ValueError("unsupported action")
                idem = str(body.get("idempotency_key") or secrets.token_hex(12))
                command = self.app.store.submit_command(action, run_id=rid, payload=body, idempotency_key=idem, expected_version=body.get("expected_version"))
                self._json(202, command)
                return
            self._json(404, {"error": "not_found"})
        except (ValueError, KeyError) as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            self._json(500, {"error": str(exc)})

    def do_GET_sse(self) -> None:
        return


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
