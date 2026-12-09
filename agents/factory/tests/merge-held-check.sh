#!/usr/bin/env bash
# GUL-3042: the merge must re-read the spec revision and refuse while a spec-gate card
# is pending.
#
#   AC-1  the catch-up merge refuses when the issue's spec document is at a different
#         revision than the order's frozen specRevisionId, with one work-order comment
#         naming both revisions and no instruction to merge
#   AC-2  the catch-up merge refuses when a spec-gate: card on the issue is pending,
#         with one comment naming it and no merge
#   AC-3  the normal gate path refuses on both a moved spec revision and a pending
#         spec-gate card
#   AC-4  the GUL-2984 shape, a gate passed on revision A and revision B saved with a
#         pending card while the branch is behind, ends with no merge, one comment
#         naming both revisions, and no second comment on the next tick
#   AC-5  ENGINE.md's Auto-merge paragraph names the frozen revision id and the pending
#         spec-gate card
#
# The cases live in agents/factory/tests/test_merge_held.py and run against the offline
# fake board of the engine suite, in throw-away repos under TMPDIR. bash 3.2-safe;
# reads nothing outside the repository.
# Usage: bash agents/factory/tests/merge-held-check.sh [--ac AC-n]
set -u
# GUL-2080: an inherited GIT_DIR (a git hook, a parent tool) made the fixture repos
# write into the real checkout. Drop every repo-locating git variable first, plus the
# `git -c` pairs an outer tool may have left in GIT_CONFIG_COUNT.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL \
  GIT_CONFIG_COUNT
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
TEST="$ROOT/agents/factory/tests/test_merge_held.py"
[ -f "$TEST" ] || { echo "ENV: missing $TEST" >&2; exit 2; }
TMP="$(mktemp -d "${TMPDIR:-/tmp}/merge-held-check-XXXXXX")" \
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

if want AC-1; then run_case AC-1 CatchUpMovedSpec; fi
if want AC-2; then run_case AC-2 CatchUpPendingCard; fi
if want AC-3; then run_case AC-3 GateRefuses; fi
if want AC-4; then run_case AC-4 Gul2984Shape; fi
if want AC-5; then run_case AC-5 EngineDocNamesTheHold; fi
[ "$FAILED" -eq 0 ] && exit 0
exit 1
