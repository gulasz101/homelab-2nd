#!/usr/bin/env bash
# GUL-2864: a PR that conflicts with its base gets ONE conflict round, not a stall.
#
#   AC-1  a gate that fails only because the PR is CONFLICTING starts one conflict
#         round on the order's own base: the engine merges the base locally (markers
#         in the worktree) and opens a [conflict] Builder issue; nothing is pushed
#   AC-2  the conflict judge refuses leftover markers and edited frozen tests, and a
#         clean resolution is pushed as one merge commit and goes back to review
#   AC-3  a frozen-test conflict, a spent round limit, maxConflictRounds 0, another
#         gate reason, and a failed round each stall with a plain reason and leave
#         nothing half-merged
#   AC-4  ENGINE.md and engine.json document the conflict round rule
#
# The cases live in agents/factory/tests/test_conflict_round.py and run against the
# offline fake board, fake `gh` and throw-away repos of the engine suite under
# TMPDIR. bash 3.2-safe; reads nothing outside the repository.
# Usage: bash agents/factory/tests/conflict-round-check.sh [--ac AC-n]
set -u
# GUL-2080: an inherited GIT_DIR (a git hook, a parent tool) made the fixture repos
# write into the real checkout. Drop every repo-locating git variable first.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
TEST="$ROOT/agents/factory/tests/test_conflict_round.py"
[ -f "$TEST" ] || { echo "ENV: missing $TEST" >&2; exit 2; }
TMP="$(mktemp -d "${TMPDIR:-/tmp}/conflict-round-check-XXXXXX")" \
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

if want AC-1; then run_case AC-1 ConflictRound; fi
if want AC-2; then run_case AC-2 ConflictJudge; fi
if want AC-3; then run_case AC-3 ConflictStalls; fi
if want AC-4; then run_case AC-4 ConflictDocs; fi
[ "$FAILED" -eq 0 ] && exit 0
exit 1
