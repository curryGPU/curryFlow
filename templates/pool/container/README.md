# Pool Container Image (Pure-Docker Per-Job Scheduling)

Every Linux machine in the pool builds **one base image** (`curry-pool-24.04`) and has **zero resident pool containers
and zero remote `executor` scripts**.

When `flow run` starts a job, `flow` connects over SSH, takes an atomic `flock` on the machine's Docker allocator,
slices free NUMA/L3-aligned `--cpuset-cpus` and `--memory` from the machine's authorized pool in `machines.json`, and
launches a dedicated per-job Docker container (`docker run -d --init ... curry-pool-24.04`). Inside the container,
`std::thread::available_parallelism()` / `sched_getaffinity(0)` sees *only* that job's assigned CPUs, so every software
manages its own execution threads without cross-process IPC or interference.

Mounts inside each per-job container:

    host                               container
    <work_tree_dir>            rw  ->  same path          isolated work tree + incremental .build/ cache
    <deps_dir>/cache           rw  ->  same path          shared dependency cache (CF_DEPS_CACHE)
    <deps_dir>/tools           ro  ->  /opt/tools         shared Rust & Verilator toolchains
    ~/.ssh                     ro  ->  /opt/cf-ssh        host ssh keys for git
    ~/curryflow/etc/passwd     ro  ->  /etc/passwd        host user uid/gid mapping

Scripts:

- `Dockerfile` + `packages.txt` + `make-image.sh`: build `curry-pool-24.04` (Ubuntu 24.04 + build/sim packages).
- `make-tools.sh`: install `rust-1.95` and build `verilator-5.052` into `<deps>/tools`.
