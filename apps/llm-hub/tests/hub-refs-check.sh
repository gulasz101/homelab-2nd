#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2358 part B: the sync's consumer scan must say WHERE, never "none".
#
# The weekly sync lists every route it cannot remove under
# "Blocked removals (still referenced)". Until this work order that block held a
# placeholder (`referenced by consumer config`) and the printed block held only
# the route name, so the operator was told a route was in use and not where.
# `apps/llm-hub/scripts/hub_refs.py` is the module that fixes it, and
# `test_hub_refs.py` is the assertion set: it builds throwaway trees in
# `mktemp -d` (a fallbacks list whose target is the dead route, one entry
# wrapping onto a second line, and a hindsight `_LLM_MODEL` pin) and asserts the
# returned `path:line` evidence, so a scan that silently reports nothing - or
# loses the line - fails here.
#
# Hermetic: python3 stdlib only, no network, no cluster, no git writes, no sops.
# bash 3.2 compatible (macOS): no associative arrays, no mapfile.
#
# Usage:  bash apps/llm-hub/tests/hub-refs-check.sh [--ac 5]
# Exit:   0 = the assertions passed, 1 = a check failed, 2 = setup error.
# ---------------------------------------------------------------------------
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
PY="$ROOT/apps/llm-hub/tests/test_hub_refs.py"

fail=0
ok()   { printf '  ok    %s\n' "$1"; }
bad()  { printf '  FAIL  %s\n' "$1"; fail=1; }
head1() { printf '\n== %s\n' "$1"; }

# GUL-2091: a dead TMPDIR makes the fixture tree land nowhere useful.
if ! command -v python3 >/dev/null 2>&1; then
  printf 'ENV: python3 is not on PATH; hub-refs-check cannot run\n' >&2
  exit 2
fi
if [ ! -f "$PY" ]; then
  bad "apps/llm-hub/tests/test_hub_refs.py is missing - nothing asserts the scan"
  printf '\n== result: FAIL\n'
  exit 1
fi

# --ac <ids> selects assertions; no argument runs all of them.
WANTED=""
while [ $# -gt 0 ]; do
  case "$1" in
    --ac) WANTED="$WANTED ${2:-}"; shift 2 ;;
    --ac=*) WANTED="$WANTED ${1#--ac=}"; shift ;;
    all|[0-9]*) WANTED="$WANTED $1"; shift ;;
    *) printf 'usage: bash %s [--ac 5]\n' "$0" >&2; exit 2 ;;
  esac
done
want() { # want <id> -> true when selected
  [ -z "${WANTED// /}" ] && return 0
  local id
  for id in $(printf '%s' "$WANTED" | tr ',' ' '); do
    [ "$id" = "$1" ] && return 0
  done
  return 1
}

# AC-5 is the whole regression: a tree with the dead route still a fallback
# target and still the hindsight refresh pin must print both `path:line`
# locations, and must not print "- none".
if want 5; then
  head1 "AC-5: the consumer scan prints file:line evidence, not 'none'"
  if python3 "$PY" red; then
    ok "the scan reports the fallback target and the hindsight pin with their lines"
  else
    bad "the consumer scan still reports none, loses the location, or hub_refs.py is absent"
  fi
  if python3 "$PY" render; then
    ok "the rendered 'Blocked removals' block carries the locations and no '- none'"
  else
    bad "the rendered 'Blocked removals' block is not evidence-shaped"
  fi
  python3 "$PY" green >/dev/null 2>&1 \
    && ok "the repointed tree drops the dead route and prints '- none' for an empty mapping" \
    || bad "the repointed tree still reports the dead route, or an empty mapping is not '- none'"
fi

printf '\n== result: %s\n' "$([ "$fail" -eq 0 ] && echo PASS || echo FAIL)"
exit "$fail"
