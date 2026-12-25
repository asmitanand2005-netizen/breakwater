# source this: puts repo-local tools on PATH and keeps every cache inside the repo
_root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="$_root/.tools/bin:$PATH"
export UV_PYTHON_INSTALL_DIR="$_root/.tools/python" UV_CACHE_DIR="$_root/.tools/cache"
