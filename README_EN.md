# curryFlow: Pure-Docker Topology-Aware Multi-Machine Pool Scheduler & Single-Source Docs Workflow

A zero-daemon, pure-Docker multi-machine job scheduler over `SSH + flock`, paired with a staged workspace-hygiene acceptance framework (`ci/accept`) and a single-source engineering docs & fleet dashboard (`curryPlan`).

[中文](README.md) | **English** | [Website (currygpu.com)](https://currygpu.com) | [Zhihu Column](https://www.zhihu.com/column/c_2045062272595318728)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Version: v0.2.0](https://img.shields.io/badge/Version-v0.2.0-008080.svg)](VERSION)
[![Runtime: Pure Docker](https://img.shields.io/badge/Runtime-Pure%20Docker%20(Zero%20Daemon)-2496ED.svg)](templates/pool/flow)
[![Topology: NUMA & L3](https://img.shields.io/badge/Topology-NUMA%20%7C%20L3%20CCD%20%7C%20Cores-orange.svg)](templates/pool/beat)
[![Website: currygpu.com](https://img.shields.io/badge/Website-currygpu.com-1D428A.svg)](https://currygpu.com)
[![Zhihu: Column](https://img.shields.io/badge/Zhihu-Column-0066FF.svg)](https://www.zhihu.com/column/c_2045062272595318728)

---

## Overview

Running heavy builds, RTL simulations, regression suites, and multi-agent development across a heterogeneous fleet of shared servers (multi-socket EPYC/Xeon nodes, multi-GPU workstations, lab hosts) typically suffers from four recurring pain points:

1. **Noisy-neighbor CPU & OOM collisions**: Bare-metal jobs easily exhaust host RAM (triggering OOM kills) or scatter threads across NUMA/L3 boundaries, degrading every other workload on shared machines.
2. **Heavyweight orchestrator overhead**: Full Slurm or Kubernetes clusters require root-managed persistent daemons and complex networking that rarely fit small-to-medium research/engineering fleets across lab networks.
3. **Dirty working trees**: Ad-hoc build outputs pollute source directories, breaking reproducibility and cross-machine syncing.
4. **Documentation drift**: Architecture notes, TODO trackers, and fleet status pages rot in external wikis as soon as code moves forward.

`curryFlow` (`v0.2.0`) solves these with a lightweight, self-contained, daemon-free toolchain:

- **Zero-Daemon Pure-Docker Topology Scheduling (`flow`)**: Coordinates job slots via SSH + a single remote `flock` ledger, dynamically slicing NUMA-, L3-CCD-, and physical-core-aligned `cpuset` partitions from each host's authorized CPU pool to launch ephemeral Docker containers. Containers release resources automatically on exit, and `flow cancel` cleanly reaps the entire cgroup process tree with zero orphan processes.
- **Strict Shared-Host Resource Boundaries**: Each node declares its authorized `pool.cpus`, aggregate `pool.mem` ceiling, and exclusive `pool.gpus` in your private `machines` inventory. `flow` guarantees non-overlapping CPU sets and bounded memory sums across concurrent jobs, supporting both named slot presets (`--slot s0`) and ad-hoc dynamic sizing (`--threads N --mem X`).
- **One-Minute Heartbeat & Alerting (`beat` / `status`)**: Lightweight cron / macOS LaunchDaemon heartbeats report CPU load, RAM, swap pressure, disk usage, and live container snapshots every minute; `beat --probe` auto-discovers physical Socket/NUMA/L3/SMT topology.
- **Staged Acceptance & `.build/` Hygiene Gate (`ci/accept`)**: Every onboarded repository shares a staged acceptance harness that audits the working tree before and after every stage, failing immediately if any build or test artifact escapes `.build/`. Supports `--plan <files>` risk-tiered stage selection.
- **Single-Source Engineering Docs & Dashboard (`curryPlan`)**: Repository-owned `docs/*.html` pages are statically validated (`tools/publish-docs --check`) and synced automatically to a lightweight static web shell (`site/`) with inline review comments, Web Push notifications (RFC 8291/8292), and optional read-only code Q&A bridges.
- **Agent-Native Workflow Specification (`SKILL.md`)**: Ready-to-link skill specification defining coordinator boundaries (local coding agents read/edit a single worktree while all heavy builds/sims/tests run in isolated remote containers).
- **Native Jobs on Macs (`"runtime": "native"`)**: No Docker and no virtual machine on a Mac. `flow` keeps the same commands and the same ledger of threads and memory, and runs the command directly in the slot's work tree at low priority. A supervisor that does not depend on the SSH connection ends everything the job started at its timeout or above its memory. What exists only on Linux (NVIDIA's nvcc, other images, GPUs, `--isolated`) is not available there.

---

## Architecture

```text
  Local Dev Machine / Coding Agent Coordinator (single-worktree edits only)
       │
       ├── 1. flow run --machine <node> --threads 32 --mem 128GiB -- <cmd>
       │        │   (SSH + remote flock ledger · Zero remote daemon)
       │        ▼
       │   ┌──────────────────────────────────────────────────────────┐
       │   │  Target Compute Node (Shared Host / Server / GPU Box)    │
       │   │  • Authorized budget: pool.cpus / pool.mem / pool.gpus   │
       │   │  • Topology-aware cpuset: NUMA + L3 CCD + physical core  │
       │   │  • Ephemeral Docker container: --cpuset-cpus / --memory  │
       │   │    ├─ Workspace mount + read-only /opt/tools + dep cache │
       │   │    └─ Exit / cancel reaps entire cgroup tree cleanly     │
       │   └──────────────────────────────────────────────────────────┘
       │
       ├── 2. beat (1-min cron / LaunchDaemon) ──▶ status ──▶ Fleet Dashboard
       │        • Reports CPU, RAM, swap, disk, running containers & alerts
       │
       └── 3. Repo docs/*.html ──▶ tools/publish-docs --check ──▶ curryPlan Site
                • Code & design docs stay single-source · Comments & Web Push
```

---

## Core Components

| Component | Path | Highlights |
| :--- | :--- | :--- |
| **Topology Scheduler** | [`templates/pool/flow`](templates/pool/flow) | Remote job runner: a Docker container per job on Linux, a plain process on a Mac (`run` / `wait` / `log` / `cancel` / `ls`) with `--here` local diff sync, `--no-wait` detached execution, `--slot` presets, and dynamic `--threads`/`--mem`/`--gpu` |
| **Heartbeat & Topology Probe** | [`templates/pool/beat`](templates/pool/beat) | Per-minute host telemetry, swap/memory/disk alerts, container inventory, and `beat --probe` topology discovery |
| **Fleet Status Aggregator** | [`templates/pool/status`](templates/pool/status) | Merges host heartbeats into `status.json` for the fleet dashboard |
| **macOS Heartbeat Agent** | [`templates/pool/mac-agents`](templates/pool/mac-agents) | Installs/manages `com.curryflow.beat` LaunchDaemon on Macs |
| **Standard Build Container** | [`templates/pool/container/`](templates/pool/container/) | Unified Ubuntu 24.04 build/sim image (`Dockerfile`, `make-image.sh`, `make-tools.sh`, `bootstrap-colab.sh`) with read-only pinned `/opt/tools` |
| **Staged Acceptance Template** | [`templates/ci/accept`](templates/ci/accept) | Project-level `ci/accept` skeleton enforcing `.build/` output isolation and `--plan` risk-based stage selection |
| **Docs Validator & Publisher** | [`templates/project/publish-docs`](templates/project/publish-docs) & [`bin/planpub`](bin/planpub) | Validates `docs/pages.json`, HTML metadata, and relative links; syncs pages to `curryPlan` |
| **Dashboard & Web Site** | [`site/`](site/) & [`templates/curryplan/`](templates/curryplan/) | Static dashboard shell (`shell/`), comments/Web Push backend (`server/`), local model chat bridge (`chat/`), and `bwrap` read-only code Q&A bridge (`dsh/`) |
| **Agent Workflow Skill** | [`SKILL.md`](SKILL.md) & [`curryplan.md`](curryplan.md) | Complete multi-machine workflow rules and visual-first documentation guidelines for AI agents |

---

## Quick Start

### 1. Clone & Optional Agent Skill Link

```bash
git clone https://github.com/curryGPU/curryFlow.git ~/code/curryFlow

# Optional: register as a Coding Agent skill
mkdir -p ~/.agents/skills
ln -s ~/code/curryFlow ~/.agents/skills/curryflow
```

### 2. Initialize Your Private Machine Pool Inventory (`machines`)

Keep private hostnames, SSH aliases, authorized CPU budgets, and project paths **out of this public repo** inside your own private `machines` repository (e.g. `~/curryflow/machines`):

```bash
mkdir -p ~/curryflow/machines
cp ~/code/curryFlow/templates/pool/{flow,beat,status,mac-agents} ~/curryflow/machines/
chmod +x ~/curryflow/machines/{flow,beat,status,mac-agents}
```

Build the standard container image (and optional read-only `/opt/tools` toolchain directory) on each compute host:

```bash
cd ~/code/curryFlow/templates/pool/container
./make-image.sh
# Optional: install pinned offline toolchains into ~/deps/tools
./make-tools.sh --deps-dir ~/deps
```

Register nodes in your private `machines/machines.json` (use `beat --probe` to inspect physical topology):

```json
{
  "machines": {
    "epyc-01": {
      "ssh": "epyc-01",
      "pool": {
        "cpus": "0-63",
        "mem": "256GiB",
        "gpus": [],
        "image": "curry-pool-24.04"
      },
      "slots": {
        "s0": { "threads": 32, "mem": "128GiB" }
      }
    }
  },
  "projects": {
    "demo": {
      "repo": "git@github.com:your-org/demo.git",
      "home": "~/code/demo"
    }
  }
}
```

### 3. Schedule Container Jobs

```bash
cd ~/curryflow/machines

# Allocate NUMA/L3-aligned cores dynamically and run staged acceptance with local edits
./flow run --machine epyc-01 --threads 32 --mem 128GiB --project demo --here -- ci/accept --stage build

# Detached background job using a named slot preset (survives SSH disconnects)
./flow run --machine epyc-01 --slot s0 --project demo --here --no-wait -- ci/accept

# Inspect fleet jobs, stream logs, wait, or cleanly kill the container cgroup tree
./flow ls
./flow log epyc-01:<job-id> -n 200
./flow wait epyc-01:<job-id>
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

## Security & Privacy Model

`curryFlow` enforces a strict boundary between **public infrastructure code** and **private deployment state**:

- **No credentials in Git**: GitHub tokens live strictly in `~/.config/curryflow/github-token` (`chmod 600`) and are bind-mounted read-only into containers at `/run/cf-gh-token` rather than passed on command lines.
- **No hostnames or URLs in Git**: Deployment targets live in untracked `~/.config/curryflow/local.env` (`CURRYPLAN_SSH`, `CURRYPLAN_URL`) and your private `machines` repo.
- **Externalized site config**: `site/server/` loads passwords (`auth.env`), VAPID keys (`vapid.pem`), notification keys (`notify.key`), and project code descriptors (`code-names.json`) from its runtime data directory; `site/dsh/` loads repository mappings from `DSH_CODE_MAP` / `DSH_CODE_DIRS` or untracked `code.json`.

---

## Self-Check & Verification

Run the built-in acceptance script from the repository root to verify documentation hygiene, shell/Python syntax, and privacy compliance:

```bash
./ci/accept
```

---

## Directory Structure

```text
.
├── LICENSE                     # MIT License
├── VERSION                     # Semantic version (0.2.0)
├── README.md                   # Chinese README
├── README_EN.md                # English README
├── SKILL.md                    # Multi-machine & Agent workflow specification
├── curryplan.md                # curryPlan docs layout, sync & push guide
├── bin/
│   └── planpub                 # Standalone page publisher
├── ci/
│   └── accept                  # Staged self-check (docs, syntax, privacy lint)
├── docs/
│   ├── pages.json              # curryFlow architecture page manifest
│   └── flow/index.html         # curryFlow architecture overview page
├── tools/
│   └── publish-docs            # Repo docs validator & publisher
├── templates/
│   ├── ci/accept               # Project-level staged acceptance skeleton
│   ├── project/                # AGENTS.md / .gitignore / publish-docs templates
│   ├── curryplan/              # Page / plan / fleet dashboard / chat skeletons
│   └── pool/                   # flow / beat / status / mac-agents & Docker image
└── site/
    ├── shell/                  # Static dashboard UI, theme kit & Service Worker
    ├── server/                 # Comments, Q&A & Web Push (RFC 8291/8292) server
    ├── chat/                   # Local multimodal model & agent chat bridge
    ├── dsh/                    # bwrap read-only sandboxed code Q&A bridge
    └── test/                   # End-to-end Web Push & chat test suites
```

---

## Contributing

Issues and Pull Requests are welcome:

1. Run `./ci/accept` before submitting to verify documentation metadata, script syntax, and privacy checks.
2. Never include real server IPs, private domains, SSH aliases, personal home paths, internal project codenames, or secrets in commits, configs, or tests.

---

## Links

- **Official Website**: [https://currygpu.com](https://currygpu.com)
- **Zhihu Column (Chinese)**: [https://www.zhihu.com/column/c_2045062272595318728](https://www.zhihu.com/column/c_2045062272595318728)

---

## License

Released under the **[MIT License](LICENSE)**.
