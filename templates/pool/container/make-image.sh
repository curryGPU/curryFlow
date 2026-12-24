#!/bin/bash
# make-image.sh [BASE_IMAGE]: builds the Docker pool image "curry-pool-24.04" on this machine from Dockerfile and
# packages.txt. Shared toolchains (Rust, Verilator) live on the host under <deps>/tools and are mounted read-only at
# /opt/tools into each per-job Docker container launched by `flow`.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
base=${1:-${BASE_IMAGE:-ubuntu:24.04}}
D=docker; docker info >/dev/null 2>&1 || D="sg docker -c"

build_args=(--build-arg "BASE_IMAGE=$base")
for k in http_proxy https_proxy HTTP_PROXY HTTPS_PROXY no_proxy NO_PROXY; do
  if [ -n "${!k:-}" ]; then
    build_args+=(--build-arg "$k=${!k}")
  fi
done

if [ "$D" = docker ]; then
  docker build --network=host -t curry-pool-24.04 "${build_args[@]}" "$here"
  docker images curry-pool-24.04 --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}'
else
  cmd=(docker build --network=host -t curry-pool-24.04 "${build_args[@]}" "$here")
  sg docker -c "$(printf '%q ' "${cmd[@]}")"
  sg docker -c "docker images curry-pool-24.04 --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}'"
fi
