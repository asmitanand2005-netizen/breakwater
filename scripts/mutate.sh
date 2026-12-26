#!/usr/bin/env bash
# Breaks one thing at a time and checks that some test fails. Uses a throwaway copy of the tree.
# Input lines: file|python regex|replacement|tests
cd "$(dirname "$0")/.." && source env.sh
tmp=$(mktemp -d .tools/mutate.XXXX); trap 'rm -rf "$tmp"' EXIT
run() {
  local d="$tmp/$1"; mkdir "$d" || return; git archive HEAD | tar x -C "$d"
  mkdir "$d/.tools"; ln -s "$(readlink -f .tools)/detector" "$d/.tools/detector"
  IFS='|' read -r file pattern repl tests <<<"$2"
  local args; eval "args=($tests)"  # they may hold quotes, and come from our own lists
  # Four runs at a time are slow: only a mutation that names a timing test is judged by it.
  [[ $tests == *" -k "* ]] || args+=(-m "not timing")
  python3 - "$d/$file" "$pattern" "$repl" <<'P' || { echo "NO MATCH  $2"; return; }
import re, sys
s = open(sys.argv[1]).read(); n, k = re.subn(sys.argv[2], sys.argv[3], s, count=1)
open(sys.argv[1], "w").write(n); sys.exit(k != 1)
P
  if (cd "$d" && PYTHONPATH=src:. "$OLDPWD/.venv/bin/python" -m pytest -q -x -n 2 --timeout=60 -p no:cacheprovider "${args[@]}" >out.txt 2>&1)
  then echo "SURVIVED  $2"
  elif grep -q "^FAILED" "$d/out.txt"; then echo "caught    $2  <- $(grep -m1 -oE '^FAILED [^ ]+' "$d/out.txt")"
  # A set-up that breaks proves nothing about the tests: look at it by hand.
  else echo "NO TEST FAILED  $2  <- $(grep -m1 "^ERROR\|^E  " "$d/out.txt" || tail -1 "$d/out.txt")"; fi
}
mkdir "$tmp/0"; git archive HEAD | tar x -C "$tmp/0"; mkdir "$tmp/0/.tools"; ln -s "$(readlink -f .tools)/detector" "$tmp/0/.tools/detector"
(cd "$tmp/0" && PYTHONPATH=src:. "$OLDPWD/.venv/bin/python" -m pytest -q -p no:cacheprovider >out.txt 2>&1) ||
  { echo "The tests fail without any change, so nothing can be learnt:"; tail -5 "$tmp/0/out.txt"; exit 1; }
i=0; while read -r line; do [ -n "$line" ] && { i=$((i + 1)); run $i "$line" & (( i % 4 == 0 )) && wait; }; done; wait
