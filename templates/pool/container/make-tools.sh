#!/bin/bash
# make-tools.sh [--deps-dir DIR] [--cpus SPEC] [--skip-verilator]: fills <deps>/tools on this machine (Linux or
# macOS Docker/Colima), mounted read-only at /opt/tools inside each per-job curry-pool-24.04 container:
#   rust-1.95          standalone Linux Rust toolchain (x86_64 or aarch64 matching container architecture)
#   verilator-5.052    built inside curry-pool-24.04 against container glibc
#   bin/               symlinks to current tool binaries
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
here=$(cd "$(dirname "$0")" && pwd)
deps_dir="$HOME/deps"
cpus=""
skip_verilator=0

while [ $# -gt 0 ]; do
  case "$1" in
    --deps-dir) deps_dir=$2; shift 2 ;;
    --cpus) cpus=$2; shift 2 ;;
    --skip-verilator) skip_verilator=1; shift ;;
    *) cpus=$1; shift ;;
  esac
done

T="$deps_dir/tools"
mkdir -p "$T/bin"

run_docker() {
  if docker info >/dev/null 2>&1; then
    docker "$@"
  else
    sg docker -c "$(printf '%q ' docker "$@")"
  fi
}

uid=$(id -u)
gid=$(id -g)
cpu_flag=()
[ -n "$cpus" ] && cpu_flag=(--cpuset-cpus "$cpus")

ctr_arch=$(run_docker run --rm curry-pool-24.04 uname -m | tr -d '\r\n')
case "$ctr_arch" in
  x86_64)
    rust_triple="x86_64-unknown-linux-gnu"
    rust_sha="2e0338f18ecbaa4a0f631b9e80e8b8e26bb6fe77dd5454fba8a70cf96c1e84a1"
    ;;
  aarch64|arm64)
    rust_triple="aarch64-unknown-linux-gnu"
    rust_sha="094c9c36531911c5cc7dd6ab2d3069ab8dcd744d6239b0bda1387b243dfc391e"
    ;;
  *)
    echo "make-tools.sh: unsupported container arch $ctr_arch" >&2
    exit 1
    ;;
esac

if [ ! -f "$T/rust-1.95/bin/rustc" ]; then
  rm -rf "$T/.rust-tmp"; mkdir -p "$T/.rust-tmp"
  R="rust-1.95.0-${rust_triple}.tar.xz"
  if [ -f "$here/dist/$R" ]; then
    cp "$here/dist/$R" "$T/.rust-tmp/rust.tar.xz"
  else
    curl -sSL --max-time 900 -o "$T/.rust-tmp/rust.tar.xz" "https://static.rust-lang.org/dist/$R"
  fi
  run_docker run --rm --init ${cpu_flag[@]+"${cpu_flag[@]}"} -u "$uid:$gid" \
      -v "$T:/opt/tools" -w /opt/tools/.rust-tmp \
      curry-pool-24.04 sh -c "
        set -e
        [ \"\$(sha256sum rust.tar.xz | cut -c1-64)\" = \"$rust_sha\" ] || { echo 'sha256 mismatch' >&2; exit 1; }
        tar -xJf rust.tar.xz
        ./rust-1.95.0-${rust_triple}/install.sh --prefix=/opt/tools/rust-1.95 --disable-ldconfig \
            --without=rust-docs,rust-docs-json-preview >/dev/null
      "
  rm -rf "$T/.rust-tmp"
fi

if [ "$skip_verilator" -eq 0 ] && [ ! -f "$T/verilator-5.052/bin/verilator" ]; then
  rm -rf "$T/.src"; mkdir -p "$T/.src/tmp"
  git -c advice.detachedHead=false clone -q --depth 1 --branch v5.052 https://github.com/verilator/verilator.git "$T/.src/verilator"
  run_docker run --rm --init ${cpu_flag[@]+"${cpu_flag[@]}"} -u "$uid:$gid" \
      -v "$T:/opt/tools" -w /opt/tools/.src/verilator \
      -e HOME=/opt/tools/.src/tmp -e TMPDIR=/opt/tools/.src/tmp \
      curry-pool-24.04 sh -c '
        set -e
        autoconf && ./configure --prefix=/opt/tools/verilator-5.052 > ../tmp/vconf.log 2>&1
        make -j"$(nproc)" > ../tmp/vmake.log 2>&1 && make install > ../tmp/vinst.log 2>&1' \
      || { tail -20 "$T/.src/tmp"/v*.log 2>/dev/null; exit 1; }
  rm -rf "$T/.src"
fi

rm -rf "$T/engine-mgr" "$T/bin/curry-engine-mgr"

cd "$T/bin"
for f in ../rust-1.95/bin/* ../verilator-5.052/bin/*; do
  [ -e "$f" ] && ln -sfn "$f" "$(basename "$f")"
done
ls "$T"; ls "$T/bin" | tr '\n' ' '; echo
