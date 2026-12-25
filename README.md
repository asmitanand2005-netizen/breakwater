# Breakwater

An LLM and MCP gateway in Python. Work in progress; see [STATUS.md](STATUS.md) and [PLAN.md](PLAN.md).

```bash
./scripts/bootstrap.sh   # uv, make and the locked environment, all inside the repo
source env.sh
make check               # lint, types, tests
make bench-smoke         # 20 s harness sanity run (needs Docker)
```
