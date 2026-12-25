#!/usr/bin/env bash
# Installs the third-party MCP servers used by scripts/mcp_e2e.py into .tools, pinned and without root.
set -euo pipefail
cd "$(dirname "$0")/.." && source env.sh
T=$(readlink -f .tools)
NODE=v26.15.1
if [ ! -x "$T/node/bin/node" ]; then
  f=node-$NODE-linux-x64.tar.xz
  curl -fsS -o "$T/$f" "https://nodejs.org/dist/$NODE/$f"
  (cd "$T" && curl -fsS "https://nodejs.org/dist/$NODE/SHASUMS256.txt" | grep " $f\$" | sha256sum -c --quiet)
  mkdir -p "$T/node" && tar xJf "$T/$f" -C "$T/node" --strip-components=1 && rm "$T/$f"
fi
(cd deploy/mcp-servers && npm ci --ignore-scripts --no-audit --no-fund --silent && npx playwright install chromium-headless-shell >/dev/null)
uv venv -q --allow-existing -p 3.12 "$T/mcp-fetch"
uv pip sync -q -p "$T/mcp-fetch/bin/python" --require-hashes deploy/mcp-servers/fetch.txt
# The browser needs a few system libraries. Without root: fetch Ubuntu's signed packages and unpack them here.
if ldd "$(find "$T/browsers" -name chrome-headless-shell -type f | head -1)" | grep -q 'not found'; then
  mkdir -p "$T/debs" "$T/syslib"
  (cd "$T/debs" && apt-get download -qq libnss3 libnspr4 libasound2t64)
  for d in "$T"/debs/*.deb; do dpkg-deb -x "$d" "$T/syslib"; done
fi
echo ready
