"""Runs one stdio MCP server under a memory limit: python launcher.py LIMIT_MB COMMAND [ARGS...]

The server inherits stdin and stdout, so no message passes through here. The limit covers the whole
process tree and is checked twice a second, so a fast allocation can overshoot it briefly. RLIMIT_AS
would be exact, but Node reserves far more address space than it uses and would not start.
"""

import os
import signal
import subprocess
import sys

PAGE = os.sysconf("SC_PAGE_SIZE")
CHECK_SECONDS = 0.5
KILLED = 137


def tree_rss(root: int) -> int:
    """Resident bytes of a process and all its descendants."""
    children: dict[int, list[int]] = {}
    rss: dict[int, int] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{entry}/stat") as f:
                    fields = f.read().rsplit(")", 1)[1].split()
            except OSError:
                continue  # it ended meanwhile
            children.setdefault(int(fields[1]), []).append(int(entry))
            rss[int(entry)] = int(fields[21]) * PAGE
    total, todo = 0, [root]
    while todo:
        pid = todo.pop()
        total += rss.get(pid, 0)
        todo += children.get(pid, [])
    return total


def main() -> int:
    limit = int(sys.argv[1]) * 1024 * 1024
    gateway = os.getppid()
    child = subprocess.Popen(sys.argv[2:])
    signal.signal(signal.SIGTERM, lambda *_: child.terminate())
    # Only the child may hold the pipes: when it dies the gateway must see them close.
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 1)
    while True:
        try:
            child.wait(CHECK_SECONDS)
            # What it started may still hold the pipes, and then the gateway would not notice the end.
            os.killpg(0, signal.SIGKILL)
        except subprocess.TimeoutExpired:
            if os.getppid() != gateway:
                os.killpg(0, signal.SIGKILL)  # the gateway was killed; leave no orphans
            used = tree_rss(child.pid)
            if used > limit:
                print(f"killed: {used >> 20} MB used, limit {limit >> 20} MB", file=sys.stderr, flush=True)
                os.killpg(0, signal.SIGKILL)  # this whole group, the launcher included


if __name__ == "__main__":
    sys.exit(main())
