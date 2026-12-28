from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from subprocess import SubprocessError
from typing import Any

from .agents import AgentFlowRunner
from .ci import CIAdapter
from .flows import FlowRegistry
from .machines import is_local_host
from .runtime import LocalRunner, RevisionResolver
from .server import ControlPlane, serve
from .store import Store


def pretty(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _daemon_call(method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = 15.0) -> Any | None:
    """Talk to a running cf daemon (local or CF_API_URL); returns None if unreachable."""
    if os.environ.get("CF_CLI_DIRECT") == "1":
        return None
    base = (os.environ.get("CF_API_URL") or os.environ.get("CF_DAEMON_URL") or "http://127.0.0.1:43123").rstrip("/")
    url = f"{base}/api/v1/{path.lstrip('/')}"
    key = (os.environ.get("CF_WEB_KEY") or "").strip()
    if not key:
        kf = Path(os.environ.get("CF_HOME", Path.home() / ".local/state/curryflow")) / "web.key"
        if kf.is_file():
            try:
                key = kf.read_text(encoding="utf-8").strip()
            except OSError:
                key = ""
    headers: dict[str, str] = {}
    if key:
        headers["X-CF-Service-Key"] = key
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            err = json.loads(body).get("error") or body
        except ValueError:
            err = body or str(exc)
        raise SystemExit(f"daemon error ({exc.code}): {err}")
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


def _read_text_arg(text: str | None, file_path: str | None) -> str | None:
    if file_path:
        return Path(file_path).expanduser().read_text(encoding="utf-8")
    return text


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cf", description="CurryFlow control plane")
    sub = p.add_subparsers(dest="sub", required=True)

    web = sub.add_parser("web", help="start the Web control plane")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=0)
    web.add_argument("--no-open", action="store_true")

    for daemon_name in ("serve", "daemon"):
        serve_p = sub.add_parser(daemon_name, help="start the daemon without opening a browser")
        serve_p.add_argument("--host", default="127.0.0.1")
        serve_p.add_argument("--port", type=int, default=0)

    sub.add_parser("reset", help="clear control plane history and set a fresh reconcile baseline")

    run = sub.add_parser("run", help="create and run a local or machine-pool command")
    run.add_argument("--source", dest="source_ref", default="here")
    run.add_argument("--source-host", default="", help="machine holding the source repository (e.g. macmini2, aimax)")
    run.add_argument("--cwd", default=".")
    run.add_argument("--kind", default="manual")
    run.add_argument("--executor", choices=["local", "flow"], default="local")
    run.add_argument("--project")
    run.add_argument("--machine")
    run.add_argument("--slot")
    run.add_argument("--threads", type=int)
    run.add_argument("--mem")
    run.add_argument("--flow")
    run.add_argument("--task")
    run.add_argument("--detach", action="store_true")
    run.add_argument("command", nargs=argparse.REMAINDER)

    research = sub.add_parser("research", help="compare isolated candidates with a frozen baseline")
    start = research.add_subparsers(dest="action", required=True).add_parser("start")
    start.add_argument("--cwd", default=".")
    start.add_argument("--config", required=True, type=Path, help="research JSON with hypotheses and benchmark commands")

    for mode in ("rlcr", "relay"):
        ap = sub.add_parser(mode, help=f"manage out-of-tree {mode} runs")
        asub = ap.add_subparsers(dest="agent_sub", required=True)

        st = asub.add_parser("start", help=f"create (and optionally start) a {mode} run")
        st.add_argument("--name", required=True)
        st.add_argument("--host", default="", help="machine where the agent & repo run (e.g. macmini2, aimax)")
        st.add_argument("--cwd", default=".")
        st.add_argument("--project")
        st.add_argument("--branch")
        st.add_argument("--spec")
        st.add_argument("--spec-file")
        st.add_argument("--accept", dest="accept_cmd", default="")
        st.add_argument("--accept-executor", choices=["local", "flow"], default="flow")
        st.add_argument("--accept-machine", default="", help="machine pool target for acceptance (can differ from --host)")
        st.add_argument("--accept-slot", default="")
        st.add_argument("--accept-threads", type=int)
        st.add_argument("--accept-mem", default="")
        st.add_argument("--max-rounds", type=int, default=12 if mode == "rlcr" else 10)
        st.add_argument("--turn-minutes", type=int, default=30 if mode == "rlcr" else 20)
        st.add_argument("--stall-limit", type=int, default=3)
        st.add_argument("--external-only", action="store_true", help="register run for chat-skill syncing without daemon loop")
        st.add_argument("--no-start", action="store_true")
        if mode == "rlcr":
            st.add_argument("--builder", default="orca:antigravity:gemini-4-neon@high")
            st.add_argument("--reviewer", default="codex")
            st.add_argument("--full-review-every", type=int, default=5)
        else:
            st.add_argument("--agents", default="codex,orca:antigravity:gemini-4-neon@high", help="comma-separated agent roles")

        rec = asub.add_parser("record", help=f"record/update one {mode} round from an external session")
        rec.add_argument("run_id")
        rec.add_argument("--round", dest="round_no", type=int, required=True)
        rec.add_argument("--agent", required=True)
        rec.add_argument("--role", default=mode)
        rec.add_argument("--status", default="done")
        rec.add_argument("--verdict")
        rec.add_argument("--commit", dest="commit_sha")
        rec.add_argument("--archive-branch")
        rec.add_argument("--summary")
        rec.add_argument("--feedback")
        rec.add_argument("--phase")
        rec.add_argument("--run-status")
        rec.add_argument("--needs-human-reason")
        rec.add_argument("--ac-done", type=int)
        rec.add_argument("--ac-total", type=int)
        rec.add_argument("--timed-out", action="store_true")

        sp = asub.add_parser("spec", help="print or update out-of-tree spec.md")
        sp.add_argument("run_id")
        sp.add_argument("--set")
        sp.add_argument("--set-file")

        sr = asub.add_parser("steer", help="queue a human steer instruction for the next round")
        sr.add_argument("run_id")
        sr.add_argument("message")
        sr.add_argument("--resume", action="store_true")

        for act in ("pause", "resume", "stop"):
            ac = asub.add_parser(act)
            ac.add_argument("run_id")

    for name in ("status", "events"):
        q = sub.add_parser(name)
        if name == "status":
            q.add_argument("--limit", type=int, default=100)
            q.add_argument("--status")
            q.add_argument("--kind")
        else:
            q.add_argument("--after", type=int, default=0)

    inspect = sub.add_parser("inspect")
    inspect.add_argument("run_id")
    for name in ("stop", "retry", "resume"):
        q = sub.add_parser(name)
        q.add_argument("run_id")

    flow_cmd = sub.add_parser("flow", help="list installed CurryFlow definitions")
    flow_cmd_sub = flow_cmd.add_subparsers(dest="flow_sub", required=True)
    flow_cmd_sub.add_parser("list")

    ci = sub.add_parser("ci", help="plan and run a project's ci/accept stages")
    ci_sub = ci.add_subparsers(dest="ci_sub", required=True)
    plan = ci_sub.add_parser("plan")
    plan.add_argument("--cwd", default=".")
    plan.add_argument("--changed", nargs="*")
    ci_run = ci_sub.add_parser("run")
    ci_run.add_argument("--cwd", default=".")
    ci_run.add_argument("--project", required=True)
    ci_run.add_argument("--source", default="here")
    ci_run.add_argument("--executor", choices=["local", "flow"], default="flow")
    ci_run.add_argument("--stage", action="append")
    ci_run.add_argument("--changed", nargs="*")

    rev = sub.add_parser("resolve")
    rev.add_argument("source", nargs="?", default="here")
    rev.add_argument("--cwd", default=".")
    return p


def wait_run(store: Store, run_id: str) -> dict:
    while True:
        run = store.get_run(run_id) or {}
        if run.get("status") not in {"queued", "running"}:
            return run
        time.sleep(0.25)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.sub in {"web", "serve", "daemon"}:
        app = ControlPlane()
        server, url = serve(args.host, args.port, app=app)
        print(url if args.sub == "web" else f"CurryFlow daemon listening at {url.split('/?')[0]}", flush=True)
        if args.sub == "web" and not args.no_open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            app.shutdown()
        return 0

    store = Store()
    try:
        runner = LocalRunner(store)
        agents = AgentFlowRunner(store)
        if args.sub == "reset":
            remote = _daemon_call("POST", "system/reset", {})
            pretty(remote if remote is not None else store.reset_history())
            return 0
        if args.sub == "research":
            try:
                cfg = json.loads(args.config.read_text(encoding="utf-8"))
                if not isinstance(cfg, dict):
                    raise ValueError("expected a JSON object")
                run = agents.create_agent_run({**cfg, "kind": "research", "cwd": args.cwd, "start": True})
                try:
                    result = agents.wait(run["id"])
                except KeyboardInterrupt:
                    agents.stop(run["id"])
                    agents.wait(run["id"])
                    return 130
            except (OSError, ValueError, RuntimeError, SubprocessError) as exc:
                print(f"cf research: {exc}", file=sys.stderr)
                return 2
            pretty(result)
            return {"passed": 0, "skipped": 77}.get(result["status"], 1)
        if args.sub in {"rlcr", "relay"}:
            if args.agent_sub == "start":
                host = str(args.host or "").strip()
                cwd_val = args.cwd
                if not host or is_local_host(host):
                    cwd_val = str(Path(args.cwd).expanduser().resolve())
                payload = {
                    "kind": args.sub,
                    "name": args.name,
                    "host": host,
                    "cwd": cwd_val,
                    "project": args.project,
                    "branch": args.branch,
                    "spec": _read_text_arg(args.spec, args.spec_file),
                    "accept_cmd": args.accept_cmd,
                    "accept_executor": args.accept_executor,
                    "accept_machine": args.accept_machine,
                    "accept_slot": args.accept_slot,
                    "accept_threads": args.accept_threads,
                    "accept_mem": args.accept_mem,
                    "max_rounds": args.max_rounds,
                    "turn_minutes": args.turn_minutes,
                    "stall_limit": args.stall_limit,
                    "external_only": args.external_only,
                    "start": not args.no_start and not args.external_only,
                }
                if args.sub == "rlcr":
                    payload["builder"] = args.builder
                    payload["reviewer"] = args.reviewer
                    payload["full_review_every"] = args.full_review_every
                else:
                    payload["agents"] = args.agents
                remote = _daemon_call("POST", "runs", payload, timeout=30.0)
                if remote is not None:
                    pretty(remote)
                    return 0
                if payload["start"]:
                    raise SystemExit("cf daemon 未运行，无法托管后台循环；请先启动 `cf daemon --port 43123`（或加上 --no-start / --external-only）。")
                pretty(agents.create_agent_run(payload))
                return 0
            if args.agent_sub == "record":
                payload = {
                    "round_no": args.round_no,
                    "agent": args.agent,
                    "role": args.role,
                    "status": args.status,
                    "verdict": args.verdict,
                    "commit_sha": args.commit_sha,
                    "archive_branch": args.archive_branch,
                    "summary": args.summary,
                    "feedback": args.feedback,
                    "phase": args.phase,
                    "run_status": args.run_status,
                    "needs_human_reason": args.needs_human_reason,
                    "ac_done": args.ac_done,
                    "ac_total": args.ac_total,
                    "timed_out": args.timed_out,
                }
                remote = _daemon_call("POST", f"runs/{urllib.parse.quote(args.run_id)}/rounds", payload)
                pretty(remote if remote is not None else agents.record_round(args.run_id, payload))
                return 0
            if args.agent_sub == "spec":
                new_text = _read_text_arg(args.set, args.set_file)
                if new_text is not None:
                    remote = _daemon_call(
                        "POST",
                        f"runs/{urllib.parse.quote(args.run_id)}/commands",
                        {"action": "update_spec", "content": new_text},
                    )
                    pretty(remote if remote is not None else agents.update_spec(args.run_id, new_text, actor="cli"))
                else:
                    remote = _daemon_call("GET", f"runs/{urllib.parse.quote(args.run_id)}")
                    if remote is not None and "spec" in remote:
                        print(remote["spec"])
                    else:
                        print(agents.workspace(args.run_id).read_spec())
                return 0
            if args.agent_sub == "steer":
                remote = _daemon_call(
                    "POST",
                    f"runs/{urllib.parse.quote(args.run_id)}/commands",
                    {"action": "steer", "message": args.message, "auto_resume": args.resume},
                )
                pretty(remote if remote is not None else agents.steer(args.run_id, args.message, actor="cli", auto_resume=args.resume))
                return 0
            if args.agent_sub in {"pause", "resume", "stop"}:
                remote = _daemon_call(
                    "POST",
                    f"runs/{urllib.parse.quote(args.run_id)}/commands",
                    {"action": args.agent_sub},
                )
                if remote is not None:
                    pretty(remote)
                else:
                    fn = getattr(agents, args.agent_sub)
                    pretty(fn(args.run_id))
                return 0
        if args.sub == "flow":
            if args.flow_sub == "list":
                pretty({"flows": [spec.__dict__ | {"function": None} for spec in FlowRegistry().list()]})
                return 0
        if args.sub == "ci":
            adapter = CIAdapter(store)
            if args.ci_sub == "plan":
                pretty({"stages": adapter.plan(str(Path(args.cwd).expanduser().resolve()), args.changed)})
                return 0
            result = adapter.run(
                cwd=str(Path(args.cwd).expanduser().resolve()),
                source_ref=args.source,
                project=args.project,
                changed=args.changed,
                executor=args.executor,
                selected=args.stage,
                wait=True,
            )
            pretty(result)
            return 0
        if args.sub == "run":
            command = list(args.command)
            if command and command[0] == "--":
                command = command[1:]
            if not command:
                raise SystemExit("cf run needs a command after --")
            source_host = str(args.source_host or "").strip()
            cwd = args.cwd if (source_host and not is_local_host(source_host)) else str(Path(args.cwd).expanduser().resolve())
            remote = _daemon_call(
                "POST",
                "runs",
                {
                    "kind": "flow-job" if args.executor == "flow" and args.kind == "manual" else args.kind,
                    "flow": args.flow or ("flow-job" if args.executor == "flow" else "shell"),
                    "executor": args.executor,
                    "project": args.project,
                    "source_host": source_host,
                    "machine": args.machine or "",
                    "slot": args.slot or "",
                    "threads": args.threads,
                    "mem": args.mem or "",
                    "cwd": cwd,
                    "source_ref": args.source_ref,
                    "task": args.task,
                    "command": command,
                    "start": True,
                },
                timeout=30.0,
            )
            if remote is not None:
                rid = remote.get("id", "")
                print(rid)
                if not args.detach and rid:
                    while True:
                        cur = _daemon_call("GET", f"runs/{urllib.parse.quote(rid)}") or remote
                        if cur.get("status") not in {"queued", "running"}:
                            pretty(cur)
                            break
                        time.sleep(0.5)
                return 0
            revision_id, _ = RevisionResolver(store).resolve(args.source_ref, cwd, source_host=source_host or None)
            cfg = {"source_host": source_host, "machine": args.machine or "", "slot": args.slot or "", "threads": args.threads, "mem": args.mem or ""}
            rid = store.create_run(
                kind="flow-job" if args.executor == "flow" and args.kind == "manual" else args.kind,
                flow=args.flow or ("flow-job" if args.executor == "flow" else "shell"),
                task=args.task or " ".join(command),
                source_ref=args.source_ref,
                revision_set_id=revision_id,
                cwd=cwd,
                command=command,
                config=cfg,
                summary={"headline": " ".join(command), "source_host": source_host or None, "machine": args.machine, "slot": args.slot},
                status="queued",
                executor=args.executor,
                project=args.project,
            )
            runner.start(rid)
            print(rid)
            if not args.detach:
                pretty(wait_run(store, rid))
            return 0
        if args.sub == "status":
            qs = urllib.parse.urlencode({k: v for k, v in [("limit", args.limit), ("status", args.status), ("kind", args.kind)] if v is not None})
            remote = _daemon_call("GET", f"runs?{qs}")
            pretty(remote if remote is not None else {"runs": store.list_runs(args.limit, args.status, args.kind)})
            return 0
        if args.sub == "inspect":
            local = store.get_run(args.run_id)
            remote = None if local and local.get("kind") == "research" else _daemon_call(
                "GET", f"runs/{urllib.parse.quote(args.run_id)}")
            if remote is not None:
                pretty(remote)
                return 0
            run = store.get_run(args.run_id)
            if not run:
                raise SystemExit(f"unknown run {args.run_id}")
            run["attempts"] = store.list_attempts(args.run_id)
            run["steps"] = store.list_steps(args.run_id)
            run["rounds"] = store.list_rounds(args.run_id)
            if run["kind"] == "research":
                run["trials"] = store.list_trials(args.run_id)
            pretty(run)
            return 0
        if args.sub == "events":
            pretty({"events": store.events_after(args.after)})
            return 0
        if args.sub == "resolve":
            rid, resolved = RevisionResolver(store).resolve(args.source, str(Path(args.cwd).expanduser().resolve()))
            pretty({"revision_set_id": rid, "resolved": resolved})
            return 0
        if args.sub == "stop":
            run = store.get_run(args.run_id)
            pretty(agents.stop(args.run_id) if run and run.get("kind") in {"rlcr", "relay"} else runner.stop(args.run_id))
            return 0
        if args.sub in {"retry", "resume"}:
            run = store.get_run(args.run_id)
            if run and run.get("kind") == "research":
                print("Use cf research start to create an independent evaluation.", file=sys.stderr)
                return 2
            pretty(agents.resume(args.run_id) if run and run.get("kind") in {"rlcr", "relay"} else runner.retry(args.run_id))
            return 0
        return 2
    finally:
        store.close()
