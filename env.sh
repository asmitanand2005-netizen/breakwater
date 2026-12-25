# source this: puts repo-local tools on PATH and keeps every cache inside the repo
_root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Windows programs that WSL puts on PATH (npx, git, ...) are dropped: this repo stays inside Linux.
PATH="$(printf %s "$PATH" | tr ':' '\n' | grep -v '^/mnt/' | paste -sd:)"
export PATH="$_root/.tools/bin:$_root/.tools/node/bin:$PATH"
export UV_PYTHON_INSTALL_DIR="$_root/.tools/python" UV_CACHE_DIR="$_root/.tools/cache"
export npm_config_cache="$_root/.tools/cache/npm" PLAYWRIGHT_BROWSERS_PATH="$_root/.tools/browsers"
