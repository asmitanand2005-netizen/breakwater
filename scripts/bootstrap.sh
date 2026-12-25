#!/usr/bin/env bash
# Installs uv and make under .tools/ (no sudo), then the locked Python environment.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p .tools/bin
tmp=$(mktemp -d .tools/dl.XXXX); trap 'rm -rf "$tmp"' EXIT
if [ ! -x .tools/bin/uv ]; then
  base=https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-unknown-linux-gnu.tar.gz
  curl -fsSL -o "$tmp/uv.tgz" "$base"
  (cd "$tmp" && curl -fsSL "$base.sha256" | sed 's/ .*/  uv.tgz/' | sha256sum -c -)
  tar xzf "$tmp/uv.tgz" -C "$tmp" && cp "$tmp"/uv-*/uv .tools/bin/
fi
if ! command -v make >/dev/null && [ ! -x .tools/bin/make ]; then
  (cd "$tmp" && apt-get download make && dpkg -x make_*.deb mk) && cp "$tmp/mk/usr/bin/make" .tools/bin/
fi
source env.sh
uv sync --frozen
echo "ready: run 'source env.sh', then 'make check'"
