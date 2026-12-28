# curryFlow: Multi-Machine Pool Scheduler, Unified Control Plane & Out-of-Tree Agent Orchestration

A lightweight, zero-remote-daemon engineering infrastructure uniting a **pure-Docker topology-aware machine pool (`flow` / `beat` / `status`)**, a **unified control plane (`cf daemon` + mobile-ready Web console)**, **out-of-tree long-horizon Agent orchestration (`RLCR` & `Relay`)**, and **single-source engineering docs (`curryPlan`)**.

[中文](README.md) | **English** | [Website (currygpu.com)](https://currygpu.com) | [Zhihu Column](https://www.zhihu.com/column/c_2045062272595318728)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Version: v0.3.1](https://img.shields.io/badge/Version-v0.3.1-008080.svg)](VERSION)
[![Runtime: Pure Docker](https://img.shields.io/badge/Runtime-Pure%20Docker%20(Zero%20Daemon)-2496ED.svg)](templates/pool/flow)
[![Topology: NUMA & L3](https://img.shields.io/badge/Topology-NUMA%20%7C%20L3%20CCD%20%7C%20Cores-orange.svg)](templates/pool/beat)
[![Website: currygpu.com](https://img.shields.io/badge/Website-currygpu.com-1D428A.svg)](https://currygpu.com)
[![Zhihu: Column](https://img.shields.io/badge/Zhihu-Column-0066FF.svg)](https://www.zhihu.com/column/c_2045062272595318728)

---

## Highlights (`v0.3.1`)

`curryFlow` eliminates noisy-neighbor collisions, repository pollution, and blind multi-agent loops across heterogeneous CPU/GPU fleets:

1. **Unified Control Plane (`cf daemon` + Mobile-Ready Web UI)**
   - **Real-Time Fleet Telemetry**: Merges per-minute `beat` heartbeats (`status.json`) with live `flow` state to display actual host CPU busy cores, load average, host RAM usage, per-GPU utilization & VRAM, disk free space, heartbeat freshness, and host alerts—while keeping sensitive machine config (`env`, `ssh`, `proxy`) strictly server-side.
   - **Per-Job Resource Overhead & Command Breakdown**: Every job displays requested threads/CPU affinity, slot resource ceilings (`slot_max_threads` / `slot_max_mem`), live container CPU/RAM/process count while running, historical cgroup peak memory vs. quota after completion, plain-language parameter breakdowns for complex shell/`cargo`/`ci/accept` commands, working one-click copy, and fast cached log viewing.
   - **Status-Grouped Views & Clean Baselines**: Jobs are grouped cleanly by `Running/Queued → Failed → Passed → Cancelled`; `cf reset` sets a `reconcile_since` baseline cutoff so stale historical jobs never flood the dashboard.
   - **Desktop + Phone/Tablet Ergonomics**: Styled with the `currygpu.com` palette (deep navy `#0A1428`, royal blue `#1D428A`, gold `#FFC72C`, light/dark themes), responsive 5-tab mobile bottom bar, live-tail SSE streaming, and a transparent public proxy (`site/control/server.py`).

2. **Zero-Repo-Pollution Long-Horizon Agent Orchestration (`RLCR` & `Relay`)**
   - **Out-of-Tree `spec.md` Workspace**: Task specs (`plan.md` / `tracker.md` for `RLCR`, `TASK.md` for `Relay`), version history (`spec.orig.md` + `spec.history/`), steer queues, and round artifacts live exclusively under `~/.local/state/curryflow/runs/<run-id>/`—never inside target git repositories. Each turn injects the latest spec inline into the agent prompt, backed by a pre-commit git hygiene guard (`sanitize_git_worktree`) that quarantines any stray orchestration files before commit.
   - **`RLCR` (Plan-Driven Loop)**: One persistent Builder advances against explicit acceptance criteria while a fresh read-only Reviewer evaluates every round (`ADVANCED` / `STALLED` / `REGRESSED` / `COMPLETE` + AC coverage), automatically triggering drift recovery after 2 stalls and pausing in `needs_human` after 3 stalls.
   - **`Relay` (Multi-Model Fresh-Session Relay)**: 2–3 models (`claude`, `codex`, `agy`, etc.) take turns in fresh sessions with hard per-turn timeouts, automatic acceptance gating, archive-branch rollback on failure (`REVERTED`), and a compact Measured Facts table.
   - **Bidirectional Control**: Launch, pause, resume, live-edit `spec.md` (applied next turn), or inject human `Steer` guidance from Web/CLI—or sync chat-driven runs via `--external-only` + `record`.

3. **Zero-Daemon Pure-Docker Topology Scheduler (`flow` / `beat` / `status`)**
   - Coordinates job slots over SSH + remote `flock` with no persistent remote executor daemon.
   - Dynamically slices NUMA-, L3-CCD-, and physical-core-aligned `cpuset` partitions from each machine's authorized pool into ephemeral Docker containers (and low-priority native processes on `"runtime": "native"` Macs); `flow cancel` cleanly reaps the entire cgroup process tree.

4. **Staged `.build/` Hygiene Gate (`ci/accept`), Single-Source Docs (`curryPlan`) & Unified Skill (`SKILL.md`)**
   - `ci/accept` audits working-tree cleanliness around every stage and supports `--plan <files>` risk-tiered selection.
   - `SKILL.md` serves as the single unified skill entry point covering machine pool scheduling, control plane operation, `RLCR`, and `Relay`.

---

## Architecture

```text
  Web Console (Desktop / Mobile PWA) · CLI (bin/cf) · Coding Agent (SKILL.md)
         │
         ▼
  ┌──────────────────────────────────────────────────────────────────────┐
  │  Local Control Plane: cf daemon (SQLite · Durable Commands · SSE)    │
  │  ├─ Out-of-tree run store: ~/.local/state/curryflow/runs/<run-id>/   │
  │  │    spec.md / spec.orig.md / tracker.md / steer.jsonl / rounds/    │
  │  ├─ Built-in Flow Runtime: RLCR (Builder + Fresh Reviewer) & Relay   │
  │  ├─ FlowReconciler: job sync + peak memory (guarded by baseline ts)  │
  │  └─ MachineInventory: sanitized topology + live beat telemetry       │
  └───────────────────────────────┬──────────────────────────────────────┘
                                  │
       ┌──────────────────────────┴──────────────────────────┐
       ▼                                                     ▼
  Machine Pool (flow · SSH + flock · Zero remote daemon)  curryPlan Site
  ├─ Linux: NUMA/L3-aligned ephemeral Docker containers   ├─ Aggregates beat status.json
  ├─ macOS: native low-priority supervised processes      ├─ Public control proxy (site/control)
  └─ Exit/cancel reaps entire cgroup tree cleanly         └─ Auto-syncs repo docs/*.html + Web Push
```

---

## Quick Start

### 1. Clone & Link the Unified Skill

```bash
git clone https://github.com/curryGPU/curryFlow.git ~/code/curryFlow

# Optional: register the single unified curryflow skill
mkdir -p ~/.agents/skills
ln -s ~/code/curryFlow ~/.agents/skills/curryflow
```

### 2. Run the Control Plane & CLI

```bash
cd ~/code/curryFlow

# Launch local Web Control UI (binds 127.0.0.1 by default)
./bin/cf web

# Or run headless daemon (e.g. behind site/control/server.py)
CF_HOME=~/.local/state/curryflow ./bin/cf daemon --host 127.0.0.1 --port 43123

# Submit a machine-pool job
./bin/cf run --executor flow --project demo --source here -- ci/accept --stage syntax

# Launch out-of-tree RLCR or Relay orchestration
./bin/cf rlcr start --name feat-x --project demo --cwd /path/to/repo \
  --builder claude --reviewer codex --accept "./ci/accept" --spec-file /tmp/plan.md
./bin/cf relay start --name perf-opt --project demo --cwd /path/to/repo \
  --agents codex,agy --turn-minutes 20 --max-rounds 10 --accept "./ci/accept" --spec-file /tmp/task.md

# Inspect runs or reset baseline history
./bin/cf status
./bin/cf inspect <RUN-ID>
./bin/cf reset
```

### Research

Compare parallel proposals from the same Git commit. Measurements run serially. The selected patch must also beat the original baseline on held-out inputs. Adapt the [configuration template](templates/research.json) to your own project and run it from the web console or CLI. Inspect `summary.decision` for `WINNER` before using a patch. See the [research guide in Chinese](RESEARCH.md).

```sh
./bin/cf research start --cwd /path/to/project --config /path/to/research.json
./bin/cf inspect <RUN-ID>
```

### 3. Initialize Your Private Machine Pool (`machines`)

Keep hostnames, SSH aliases, authorized pools, and project paths **out of this public repo** inside your private `machines` repository (e.g., `~/curryflow/machines`):

```bash
mkdir -p ~/curryflow/machines
cp ~/code/curryFlow/templates/pool/{flow,beat,status,mac-agents} ~/curryflow/machines/
chmod +x ~/curryflow/machines/{flow,beat,status,mac-agents}
```

Build the standard Ubuntu 24.04 container image on each Linux compute node:

```bash
cd ~/code/curryFlow/templates/pool/container
./make-image.sh
./make-tools.sh --deps-dir ~/deps
```

Discover host topology with `beat --probe`, register nodes in `machines/machines.json`, and run pool jobs directly via `flow` (automatically reconciled into the control plane):

```bash
cd ~/curryflow/machines

./flow run --machine epyc-01 --slot s0 --project demo --threads 32 --mem 128GiB --here -- ci/accept --stage build
./flow run --project demo --threads 16 --mem 32GiB --here -- ci/accept
./flow ls
./flow log epyc-01:<job-id> -n 200
./flow cancel epyc-01:<job-id>
```

### 4. Bootstrap `ci/accept` & Docs in a Project

```bash
cp ~/code/curryFlow/templates/ci/accept ./ci/accept
cp ~/code/curryFlow/templates/project/publish-docs ./tools/publish-docs
cp ~/code/curryFlow/templates/project/AGENTS.md ./AGENTS.md
chmod +x ./ci/accept ./tools/publish-docs

./tools/publish-docs --check
```

---

## Core Components

| Component | Path | Highlights |
| :--- | :--- | :--- |
| **Control Plane Core** | [`cf/`](cf/) | `store.py` (SQLite runs/rounds/commands/audit/meta), `agents.py` (out-of-tree `spec.md`, git-hygiene guard, RLCR & Relay engines), `machines.py` (sanitized inventory + live `beat` telemetry), `reconcile.py` (baseline-filtered job & peak-memory sync), `runtime.py`, `server.py`, `cli.py` |
| **Web Console & Proxy** | [`web/control/index.html`](web/control/index.html) & [`site/control/`](site/control/) | `currygpu.com`-themed light/dark UI, 5-tab mobile nav, live host & per-job resource bars, command breakdown, online `spec.md`/Steer editor, and transparent proxy (`site/control/server.py`) |
| **Topology Scheduler** | [`templates/pool/flow`](templates/pool/flow) | SSH + `flock` NUMA/L3 container scheduler on Linux, native supervised runner on Macs, automatic queue & peak memory tracking |
| **Heartbeat & Status** | [`templates/pool/beat`](templates/pool/beat) & [`status`](templates/pool/status) | Per-minute CPU busy, load, RAM, swap, disk, GPU, and container telemetry; `beat --probe` topology discovery |
| **Standard Container** | [`templates/pool/container/`](templates/pool/container/) | Unified Ubuntu 24.04 build/sim image and offline `/opt/tools` toolchain scripts |
| **Acceptance & Docs** | [`templates/ci/accept`](templates/ci/accept), [`site/`](site/), [`bin/planpub`](bin/planpub) | `.build/`-isolated staged acceptance, `curryPlan` PWA shell (`sw.js`), comments/Web Push (`server/`), and `bwrap` read-only code Q&A bridge (`dsh/`) |
| **Unified Agent Skill** | [`SKILL.md`](SKILL.md) & [`curryplan.md`](curryplan.md) | Single skill covering fleet scheduling, control plane, RLCR, Relay, and single-source docs |

---

## Security & Privacy Model

- **Zero secrets in Git**: GitHub tokens live in `~/.config/curryflow/github-token` (`chmod 600`); write commands require session/service key, CSRF token, idempotency key, and optimistic version check.
- **Sanitized telemetry**: `cf/machines.py` strips `env`, `ssh`, `proxy`, and host addresses before serving topology to browsers.
- **Zero orchestration debris in repos**: All `RLCR`/`Relay` specs, trackers, steer logs, and round outputs stay under `~/.local/state/curryflow/runs/`, enforced by `sanitize_git_worktree` before every commit.

---

## Verification & Tests

```bash
# Run unit tests (control plane, out-of-tree RLCR/Relay, git hygiene, telemetry merge, reconcile)
python3 -m unittest discover -s tests -v

# Run docs, syntax, and privacy acceptance gates
./ci/accept
```

---

## Directory Structure

```text
.
├── LICENSE                     # MIT License
├── VERSION                     # Semantic version (0.3.1)
├── README.md                   # Chinese README
├── README_EN.md                # English README
├── SKILL.md                    # Unified curryFlow skill (pool + control + RLCR + Relay)
├── curryplan.md                # curryPlan docs layout, sync & push guide
├── bin/
│   ├── cf                      # CurryFlow control plane CLI
│   └── planpub                 # Standalone page publisher
├── cf/
│   ├── agents.py               # Out-of-tree spec.md, git-hygiene guard, RLCR & Relay engines
│   ├── ci.py                   # Project ci/accept --plan adapter
│   ├── cli.py                  # CLI commands (web/daemon/run/rlcr/relay/reset/...)
│   ├── flows.py                # @flow decorator & FlowRegistry
│   ├── machines.py             # Sanitized machine inventory & live beat telemetry
│   ├── reconcile.py            # Baseline-guarded flow job & peak memory reconciler
│   ├── runtime.py              # Local & machine-pool job runner + log cache
│   ├── server.py               # REST API, live-tail SSE & durable command broker
│   └── store.py                # SQLite persistence (runs/rounds/steps/commands/audit/meta)
├── web/
│   └── control/index.html      # Single-source desktop/mobile control UI
├── tests/                      # Unit test suite
├── ci/
│   └── accept                  # Staged self-check (docs, syntax, privacy lint)
├── docs/
│   ├── pages.json              # Architecture page manifest
│   ├── control/index.html      # Control plane architecture doc
│   └── flow/index.html         # Pool scheduler architecture doc
├── tools/
│   └── publish-docs            # Repo docs validator & publisher
├── templates/
│   ├── ci/accept               # Project-level staged acceptance skeleton
│   ├── project/                # AGENTS.md / .gitignore / publish-docs templates
│   ├── curryplan/              # Page / plan / fleet dashboard skeletons
│   └── pool/                   # flow / beat / status / mac-agents & Docker image
└── site/
    ├── control/                # Public control proxy (server.py) & synced page (public.html)
    ├── shell/                  # curryPlan PWA shell, theme kit & Service Worker (sw.js)
    ├── server/                 # Comments, Q&A & Web Push (RFC 8291/8292) server
    ├── dsh/                    # bwrap read-only sandboxed code Q&A bridge
    └── test/                   # End-to-end Web Push test suite
```

---

## Contributing

1. Run `python3 -m unittest discover -s tests -v` and `./ci/accept` before submitting.
2. Never commit real server IPs, private domains, SSH hostnames, personal home paths, internal project codenames, or secrets.

---

## Links

- **Official Website**: [https://currygpu.com](https://currygpu.com)
- **Zhihu Column (Chinese)**: [https://www.zhihu.com/column/c_2045062272595318728](https://www.zhihu.com/column/c_2045062272595318728)

---

## License

Released under the **[MIT License](LICENSE)**.
