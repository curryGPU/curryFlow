#!/bin/bash
# bootstrap-colab.sh: idempotently prepares a fresh (or 24h-recycled) Google Colab Ubuntu 24.04 CPU runtime
# for curryFlow jobs. Installs Rust 1.95.0 (verified sha256) and minimal native build tools into /opt/tools.
set -euo pipefail
mkdir -p /content/deps/cache /content/cf/c0 /opt/tools/bin ~/curryflow/mirror ~/curryflow/colab-job

if ! command -v mold >/dev/null 2>&1 || ! command -v ccache >/dev/null 2>&1 || ! command -v zstd >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq >/dev/null
  apt-get install -y -qq --no-install-recommends \
    ccache mold numactl pkg-config python3-yaml zstd libzstd-dev libncurses6 >/dev/null
fi

if [ ! -x /opt/tools/rust-1.95/bin/rustc ]; then
  W=$(mktemp -d)
  trap 'rm -rf "$W"' EXIT
  R=rust-1.95.0-x86_64-unknown-linux-gnu.tar.xz
  curl -sSL --max-time 600 -o "$W/rust.tar.xz" "https://static.rust-lang.org/dist/$R"
  [ "$(sha256sum "$W/rust.tar.xz" | cut -c1-64)" = 2e0338f18ecbaa4a0f631b9e80e8b8e26bb6fe77dd5454fba8a70cf96c1e84a1 ] \
      || { echo "bootstrap-colab.sh: $R sha256 mismatch" >&2; exit 1; }
  tar -xJf "$W/rust.tar.xz" -C "$W"
  "$W"/rust-1.95.0-x86_64-unknown-linux-gnu/install.sh --prefix=/opt/tools/rust-1.95 --disable-ldconfig \
      --without=rust-docs,rust-docs-json-preview >/dev/null
  rm -rf "$W"
  trap - EXIT
fi

cd /opt/tools/bin
for f in ../rust-1.95/bin/*; do
  [ -e "$f" ] && ln -sfn "$f" "$(basename "$f")"
done

/opt/tools/bin/rustc --version
