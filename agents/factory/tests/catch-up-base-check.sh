#!/usr/bin/env bash
# GUL-2361: the catch-up shape check compares against the work order's own base
# branch, never a hardcoded `main`. A `master` repo whose PR branch was correctly
# updated with a commit of `master` must be accepted (and merged), not given up on
# because `main` does not contain that commit.
#
#   AC-1  for a work order with base master, the catch-up shape check compares
#         against master, never main, and accepts a correct update
#
# The case lives in agents/factory/tests/test_catch_up_base.py and runs against the
# offline fake board and fake `gh` of the engine suite, in throw-away repos under
# TMPDIR. bash 3.2-safe; reads nothing outside the repository.
# Usage: bash agents/factory/tests/catch-up-base-check.sh [--ac AC-n]
set -u
# GUL-2080: an inherited GIT_DIR (a git hook, a parent tool) made the fixture repos
# write into the real checkout. Drop every repo-locating git variable first.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
TEST="$ROOT/agents/factory/tests/test_catch_up_base.py"
[ -f "$TEST" ] || { echo "ENV: missing $TEST" >&2; exit 2; }
TMP="$(mktemp -d "${TMPDIR:-/tmp}/catch-up-base-check-XXXXXX")" \
  || { echo "ENV: mktemp -d failed (TMPDIR=${TMPDIR:-unset})" >&2; exit 2; }
[ -d "$TMP" ] || { echo "ENV: mktemp -d gave no directory (TMPDIR=${TMPDIR:-unset})" >&2; exit 2; }
TMP="$(cd "$TMP" && pwd -P)" || exit 2
trap 'rm -rf "$TMP"' EXIT

ONLY=""
case "${1:-}" in
  "") ;;
  --ac) ONLY="${2:-}"; [ -n "$ONLY" ] || { echo "usage: $0 [--ac AC-n]" >&2; exit 2; } ;;
  *) echo "usage: $0 [--ac AC-n]" >&2; exit 2 ;;
esac
want() { [ -z "$ONLY" ] || [ "$ONLY" = "$1" ]; }

FAILED=0
run_case() { # AC-n TestClass
  local ac="$1" cls="$2" out="$TMP/$1.out" why
  if TMPDIR="$TMP" python3 -I "$TEST" "$cls" >"$out" 2>&1; then
    echo "$ac: PASS"
  else
    why="$(grep -E '^(FAIL|ERROR):|AssertionError|Error:' "$out" | head -3 | tr '\n' ' ')"
    [ -n "$why" ] || why="$(tail -3 "$out" | tr '\n' ' ')"
    echo "$ac: FAIL $(printf '%s' "$why" | cut -c1-400)"
    FAILED=1
  fi
}

if want AC-1; then run_case AC-1 CatchUpBase; fi
[ "$FAILED" -eq 0 ] && exit 0
exit 1
