#!/usr/bin/env python3
"""CurryFlow control frontend proxy for curryPlan and Orca monitor agents.

Transparently proxies /cf/* to the local CurryFlow daemon's /api/v1/* endpoints
(including SSE event streams, RLCR/Relay rounds, specs, logs, and commands).
"""
from __future__ import annotations

import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PORT = int(os.environ.get("CF_CONTROL_PORT", "8767"))
DATA = Path(os.environ.get("CF_CONTROL_HOME", str(Path.home() / "curry-control")))
CONV = DATA / "conversations"
MAX_BODY = 4 * 1024 * 1024


def now() -> int:
    return int(time.time())


def read_control_env() -> dict[str, str]:
    result: dict[str, str] = {}
    path = DATA / "control.env"
    if not path.is_file():
        return result
    for line in path.read_text(errors="ignore").splitlines():
        key, sep, value = line.partition("=")
        if sep and key and not key.startswith("#"):
            result[key.strip()] = value.strip()
    return result


def daemon_config() -> tuple[str, str]:
    env = read_control_env()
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
    if key:
        headers["X-CF-Service-Key"] = key
    if data is not None:
        headers["Content-Type"] = "application/json"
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


def daemon_stream(path: str, last_event_id: str | None = None):
    base, key = daemon_config()
    url = base + path
    headers = {"Accept": "text/event-stream"}
    if last_event_id:
        headers["Last-Event-ID"] = last_event_id
    if key:
        headers["X-CF-Service-Key"] = key
        separator = "&" if "?" in url else "?"
        url += separator + urllib.parse.urlencode({"key": key})
    request = urllib.request.Request(url, headers=headers, method="GET")
    return urllib.request.urlopen(request, timeout=300)


def daemon_context() -> dict[str, Any]:
    status, payload = daemon_request("GET", "/api/v1/overview")
    if status == 200:
        return {"at": now(), **payload}
    return {"at": now(), "error": payload.get("error", status)}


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
        rows.append(
            {
                "id": conv["id"],
                "title": conv.get("title", "Monitor"),
                "updated": conv.get("updated", 0),
                "n": len(conv.get("messages", [])),
                "mode": conv.get("mode", "monitor"),
            }
        )
    return sorted(rows, key=lambda row: -row["updated"])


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
            if path in {"", "/"}:
                return self.send_json(
                    200,
                    {
                        "service": "curryflow-control",
                        "provider": {"provider": "daemon-context", "available": True},
                        "daemon": daemon_config()[0],
                    },
                )
            if path == "/convs":
                return self.send_json(200, list_convs())
            if path == "/provider":
                return self.send_json(200, {"provider": "daemon-context", "available": True})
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
        rel = path[len("/cf/"):]
        upstream_path = f"/api/v1/{rel}" + (f"?{query}" if query else "")
        if rel == "events/stream":
            try:
                upstream = daemon_stream(upstream_path, self.headers.get("Last-Event-ID"))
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
        status, payload = daemon_request("GET", upstream_path)
        return self.send_json(status, payload)

    def do_POST(self) -> None:
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/")
            body = self.body()
            if path == "/convs":
                cid = secrets.token_hex(6)
                conv = {
                    "id": cid,
                    "title": str(body.get("title") or "CurryFlow monitor")[:100],
                    "mode": "monitor",
                    "created": now(),
                    "updated": now(),
                    "messages": [],
                }
                save_conv(conv)
                return self.send_json(201, conv)
            if path.startswith("/convs/") and path.endswith("/send"):
                return self.send_message(path.split("/")[2], body)
            if path.startswith("/cf/"):
                return self.cf_post(path, parsed.query, body)
            return self.send_json(404, {"error": "not found"})
        except (ValueError, KeyError) as exc:
            self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            self.send_json(500, {"error": str(exc)})

    def cf_post(self, path: str, query: str, body: dict[str, Any]) -> None:
        rel = path[len("/cf/"):]
        if rel.endswith("/command"):
            rel = rel + "s"
        upstream_path = f"/api/v1/{rel}" + (f"?{query}" if query else "")
        status, payload = daemon_request("POST", upstream_path, body)
        return self.send_json(status, payload)

    def send_message(self, cid: str, body: dict[str, Any]) -> None:
        conv = load_conv(cid)
        text = str(body.get("text") or "").strip()
        if not text:
            raise ValueError("message is empty")
        context = daemon_context()
        conv.setdefault("messages", []).append({"role": "user", "text": text, "at": now()})
        conv["messages"].append({"role": "context", "context": context, "at": now()})
        save_conv(conv)
        answer = "我已读取 CurryFlow 当前状态。\n\n" + json.dumps(context, ensure_ascii=False, indent=2)
        conv["messages"].append({"role": "assistant", "text": answer, "provider": "daemon-context", "ok": True, "at": now()})
        save_conv(conv)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        for event in (
            {"type": "context", "context": context},
            {"type": "text", "text": answer, "ok": True},
            {"type": "done", "provider": "daemon-context"},
        ):
            self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()


def main() -> None:
    CONV.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"curryflow-control listening on http://127.0.0.1:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
