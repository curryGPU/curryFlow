from __future__ import annotations

import argparse
import json
import os
import sys
import time
import webbrowser
from pathlib import Path

from .runtime import LocalRunner, RevisionResolver
from .ci import CIAdapter
from .flows import FlowRegistry
from .server import ControlPlane, serve
from .store import Store


def pretty(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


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
    run = sub.add_parser("run", help="create and run a local command")
    run.add_argument("--source", dest="source_ref", default="here")
    run.add_argument("--cwd", default=".")
    run.add_argument("--kind", default="manual")
    run.add_argument("--executor", choices=["local", "flow"], default="local")
    run.add_argument("--project")
    run.add_argument("--flow")
    run.add_argument("--task")
    run.add_argument("--detach", action="store_true")
    run.add_argument("command", nargs=argparse.REMAINDER)
    for name in ("status", "events"):
        q = sub.add_parser(name)
        if name == "status":
            q.add_argument("--limit", type=int, default=100)
            q.add_argument("--status")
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
        if args.sub == "flow":
            if args.flow_sub == "list":
                pretty({"flows": [spec.__dict__ | {"function": None} for spec in FlowRegistry().list()]})
                return 0
        if args.sub == "ci":
            adapter = CIAdapter(store)
            if args.ci_sub == "plan":
                pretty({"stages": adapter.plan(str(Path(args.cwd).expanduser().resolve()), args.changed)})
                return 0
            result = adapter.run(cwd=str(Path(args.cwd).expanduser().resolve()), source_ref=args.source, project=args.project,
                                 changed=args.changed, executor=args.executor, selected=args.stage, wait=True)
            pretty(result)
            return 0
        if args.sub == "run":
            command = list(args.command)
            if command and command[0] == "--":
                command = command[1:]
            if not command:
                raise SystemExit("cf run needs a command after --")
            cwd = str(Path(args.cwd).expanduser().resolve())
            revision_id, _ = RevisionResolver(store).resolve(args.source_ref, cwd)
            rid = store.create_run(kind=args.kind, flow=args.flow, task=args.task, source_ref=args.source_ref,
                                   revision_set_id=revision_id, cwd=cwd, command=command, status="queued", executor=args.executor, project=args.project)
            runner.start(rid)
            print(rid)
            if not args.detach:
                pretty(wait_run(store, rid))
            return 0
        if args.sub == "status":
            pretty({"runs": store.list_runs(args.limit, args.status)})
            return 0
        if args.sub == "inspect":
            run = store.get_run(args.run_id)
            if not run:
                raise SystemExit(f"unknown run {args.run_id}")
            run["attempts"] = store.list_attempts(args.run_id)
            run["steps"] = store.list_steps(args.run_id)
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
            pretty(runner.stop(args.run_id))
            return 0
        if args.sub == "retry":
            pretty(runner.retry(args.run_id))
            return 0
        if args.sub == "resume":
            pretty(runner.retry(args.run_id))
            return 0
        return 2
    finally:
        store.close()
