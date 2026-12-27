#!/usr/bin/env python3
"""CurryFlow daemon frontend for Orca-launched monitor agents.

This replaces the former pi/model-node chat service. The chat process is a client of
cf daemon. It provides run monitoring and control APIs, and uses agy as the only
Agent provider when an answer needs an Agent.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PORT = int(os.environ.get("CF_CHAT_PORT", "8767"))
DATA = Path(os.environ.get("CF_CHAT_HOME", str(Path.home() / "curry-chat")))
CONV = DATA / "conversations"
MAX_BODY = 4 * 1024 * 1024


def now() -> int:
    return int(time.time())


def read_chat_env() -> dict[str, str]:
    result: dict[str, str] = {}
    path = DATA / "chat.env"
    if not path.is_file():
        return result
    for line in path.read_text(errors="ignore").splitlines():
        key, sep, value = line.partition("=")
        if sep and key and not key.startswith("#"):
            result[key.strip()] = value.strip()
    return result


def daemon_config() -> tuple[str, str]:
    env = read_chat_env()
    url = env.get("CF_DAEMON_URL") or os.environ.get("CF_DAEMON_URL", "http://127.0.0.1:43123")
    key = env.get("CF_DAEMON_KEY") or os.environ.get("CF_DAEMON_KEY", "")
    if not key:
        key_file = Path(os.environ.get("CF_HOME", str(Path.home() / ".local/state/curryflow"))) / "web.key"
        if key_file.is_file():
            key = key_file.read_text().strip()
    return url.rstrip("/"), key


def daemon_request(method: str, path: str, body: dict[str, Any] | None = None, timeout: int = 30) -> tuple[int, dict[str, Any]]:
    base, key = daemon_config()
    url = base + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
        headers["X-CF-Service-Key"] = key
    if key:
        separator = "&" if "?" in url else "?"
        url += separator + urllib.parse.urlencode({"key": key})
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode(errors="replace")
            return response.status, json.loads(raw or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            payload = json.loads(raw or "{}")
        except ValueError:
            payload = {"error": raw[:500]}
        return exc.code, payload
    except (OSError, urllib.error.URLError) as exc:
        return 503, {"error": f"daemon unavailable: {type(exc).__name__}"}


def daemon_stream(path: str):
    base, key = daemon_config()
    url = base + path
    if key:
        separator = "&" if "?" in url else "?"
        url += separator + urllib.parse.urlencode({"key": key})
    request = urllib.request.Request(url, headers={"Accept": "text/event-stream"}, method="GET")
    return urllib.request.urlopen(request, timeout=30)


def daemon_context() -> dict[str, Any]:
    def compact_run(run: dict[str, Any]) -> dict[str, Any]:
        return {key: run.get(key) for key in ("id", "status", "kind", "flow", "task", "source_ref", "executor", "project", "error", "updated_at")}

    context: dict[str, Any] = {}
    status, payload = daemon_request("GET", "/api/v1/runs?limit=40")
    context["runs"] = {"runs": [compact_run(row) for row in payload.get("runs", [])]} if status == 200 else {"error": payload.get("error", status)}
    status, payload = daemon_request("GET", "/api/v1/queue")
    context["queue"] = {"queue": [compact_run(row) for row in payload.get("queue", [])]} if status == 200 else {"error": payload.get("error", status)}
    status, payload = daemon_request("GET", "/api/v1/machines")
    if status == 200:
        configured = []
        for machine in payload.get("configured", []):
            pool = machine.get("pool") or {}
            configured.append({"name": machine.get("name"), "host": machine.get("host"), "runtime": machine.get("runtime"),
                               "closed": machine.get("closed"), "cpus": pool.get("cpus"), "mem": pool.get("mem"),
                               "gpus": pool.get("gpus"), "slots": sorted((machine.get("slots") or {}).keys())})
        runtime = payload.get("runtime") or {}
        context["machines"] = {"configured": configured, "runtime": {
            "available": runtime.get("available"), "running": len(runtime.get("running") or []),
            "done": len(runtime.get("done") or []), "unreachable": runtime.get("unreachable", []),
            "queue": len(runtime.get("queue") or []), "alerts": runtime.get("alerts", [])}}
    else:
        context["machines"] = {"error": payload.get("error", status)}
    status, payload = daemon_request("GET", "/api/v1/agents")
    context["agents"] = {"agents": [compact_run(row) for row in payload.get("agents", [])]} if status == 200 else {"error": payload.get("error", status)}
    context["at"] = now()
    return context


def load_conv(cid: str) -> dict[str, Any]:
    path = CONV / f"{cid}.json"
    return json.loads(path.read_text())


def save_conv(conv: dict[str, Any]) -> None:
    CONV.mkdir(parents=True, exist_ok=True)
    conv["updated"] = now()
    path = CONV / f"{conv['id']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(conv, ensure_ascii=False, indent=2))
    tmp.replace(path)


def list_convs() -> list[dict[str, Any]]:
    CONV.mkdir(parents=True, exist_ok=True)
    rows = []
    for path in CONV.glob("*.json"):
        try:
            conv = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        rows.append({"id": conv["id"], "title": conv.get("title", "Monitor"), "updated": conv.get("updated", 0),
                     "n": len(conv.get("messages", [])), "mode": conv.get("mode", "monitor")})
    return sorted(rows, key=lambda row: -row["updated"])


class AgyProvider:
    def __init__(self):
        self.binary = os.environ.get("CF_AGY_BIN", str(Path.home() / ".local/bin/agy"))

    def status(self) -> dict[str, Any]:
        return {"provider": "agy", "binary": self.binary, "available": Path(self.binary).is_file() or bool(__import__("shutil").which(self.binary))}

    def ask(self, prompt: str, cwd: str, conversation_id: str | None = None) -> tuple[bool, str, dict[str, Any]]:
        command = [self.binary, f"--print={prompt}", "--output-format", "json", "--dangerously-skip-permissions",
                   "--print-timeout", os.environ.get("CF_AGY_TIMEOUT", "600s")]
        if conversation_id:
            command += ["--conversation", conversation_id]
        try:
            completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=660)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"agy provider error: {type(exc).__name__}", {"provider": "agy", "error": str(exc)}
        output = (completed.stdout or "").strip()
        try:
            payload = json.loads(output or "{}")
        except ValueError:
            payload = {"response": output}
        if completed.returncode != 0 or payload.get("status") == "ERROR" or payload.get("error"):
            error = payload.get("error") or (completed.stderr or output)[-1000:] or f"agy exit {completed.returncode}"
            return False, str(error), {"provider": "agy", "payload": payload}
        text = payload.get("response") or payload.get("text") or output
        return True, str(text), {"provider": "agy", "payload": payload}


AGY = AgyProvider()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: Any) -> None:
        pass

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)

    def send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> dict[str, Any]:
        size = int(self.headers.get("Content-Length", "0"))
        if size > MAX_BODY:
            raise ValueError("request too large")
        value = json.loads(self.rfile.read(size) or b"{}")
        if not isinstance(value, dict):
            raise ValueError("body must be an object")
        return value

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/")
        try:
            if path == "" or path == "/":
                return self.send_json(200, {"service": "curryflow-chat", "provider": AGY.status(), "daemon": daemon_config()[0]})
            if path == "/convs":
                return self.send_json(200, list_convs())
            if path == "/provider":
                return self.send_json(200, AGY.status())
            if path == "/context":
                return self.send_json(200, daemon_context())
            if path.startswith("/convs/"):
                return self.send_json(200, load_conv(path.split("/", 2)[2]))
            if path.startswith("/cf/"):
                return self.cf_get(path, parsed.query)
            return self.send_json(404, {"error": "not found"})
        except FileNotFoundError:
            self.send_json(404, {"error": "conversation not found"})
        except Exception as exc:
            self.send_json(500, {"error": str(exc)})

    def cf_get(self, path: str, query: str) -> None:
        mapping = {"/cf/runs": "/api/v1/runs?limit=100", "/cf/queue": "/api/v1/queue",
                   "/cf/machines": "/api/v1/machines", "/cf/agents": "/api/v1/agents",
                   "/cf/audit": "/api/v1/audit"}
        if path in mapping:
            status, payload = daemon_request("GET", mapping[path])
            return self.send_json(status, payload)
        if path == "/cf/events":
            status, payload = daemon_request("GET", "/api/v1/events?after=0")
            return self.send_json(status, payload)
        if path == "/cf/events/stream":
            try:
                upstream = daemon_stream("/api/v1/events/stream?after=0")
            except (OSError, urllib.error.URLError) as exc:
                return self.send_json(503, {"error": f"daemon stream unavailable: {type(exc).__name__}"})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                while True:
                    chunk = upstream.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                upstream.close()
            return
        if path.startswith("/cf/runs/"):
            rid = path.split("/", 3)[3]
            status, payload = daemon_request("GET", f"/api/v1/runs/{urllib.parse.quote(rid)}")
            return self.send_json(status, payload)
        self.send_json(404, {"error": "unknown control route"})

    def do_POST(self) -> None:
        try:
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            body = self.body()
            if path == "/convs":
                cid = secrets.token_hex(6)
                conv = {"id": cid, "title": str(body.get("title") or "CurryFlow monitor")[:100],
                        "mode": "monitor", "created": now(), "updated": now(), "messages": []}
                save_conv(conv)
                return self.send_json(201, conv)
            if path.startswith("/convs/") and path.endswith("/send"):
                return self.send_message(path.split("/")[2], body)
            if path.startswith("/cf/"):
                return self.cf_post(path, body)
            return self.send_json(404, {"error": "not found"})
        except (ValueError, KeyError) as exc:
            self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            self.send_json(500, {"error": str(exc)})

    def cf_post(self, path: str, body: dict[str, Any]) -> None:
        if path == "/cf/runs":
            status, payload = daemon_request("POST", "/api/v1/runs", body)
            return self.send_json(status, payload)
        if path.startswith("/cf/runs/") and path.endswith("/command"):
            rid = path.split("/", 3)[3]
            action = str(body.get("action") or "")
            request = {"action": action, "idempotency_key": body.get("idempotency_key") or f"chat-{rid}-{now()}",
                       "expected_version": body.get("expected_version")}
            status, payload = daemon_request("POST", f"/api/v1/runs/{urllib.parse.quote(rid)}/commands", request)
            return self.send_json(status, payload)
        self.send_json(404, {"error": "unknown control route"})

    def send_message(self, cid: str, body: dict[str, Any]) -> None:
        conv = load_conv(cid)
        text = str(body.get("text") or "").strip()
        if not text:
            raise ValueError("message is empty")
        context = daemon_context()
        prompt = (
            "你是 CurryFlow 的监控与问答 Agent。当前回答基于 daemon 状态。\n"
            "用户的运行、队列、机器和 Agent 状态如下，回答时以这些状态为准。\n"
            + json.dumps(context, ensure_ascii=False) + "\n用户问题：" + text
        )
        conv.setdefault("messages", []).append({"role": "user", "text": text, "at": now()})
        conv["messages"].append({"role": "context", "context": context, "at": now()})
        save_conv(conv)
        if os.environ.get("CF_CHAT_ENABLE_AGY") == "1":
            ok, answer, meta = AGY.ask(prompt, str(body.get("cwd") or os.getcwd()), conv.get("agy_conversation_id"))
        else:
            ok = True
            answer = "我已读取 CurryFlow 当前状态。\n\n" + json.dumps(context, ensure_ascii=False, indent=2)
            meta = {"provider": "daemon-context"}
        if isinstance(meta.get("payload"), dict) and meta["payload"].get("conversation_id"):
            conv["agy_conversation_id"] = meta["payload"]["conversation_id"]
        conv["messages"].append({"role": "assistant", "text": answer, "provider": meta.get("provider", "daemon-context"), "ok": ok, "at": now()})
        save_conv(conv)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        for event in ({"type": "context", "context": context}, {"type": "text", "text": answer, "ok": ok}, {"type": "done", "provider": "agy"}):
            self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()


def main() -> None:
    CONV.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"curryflow-chat listening on http://127.0.0.1:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
