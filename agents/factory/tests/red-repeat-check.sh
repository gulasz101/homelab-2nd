#!/usr/bin/env bash
# GUL-2930: the red gate runs every AC check more than once, so one flaky FAIL
# cannot pass red.
#
#   AC-1  a check that FAILs once and then PASSes does not pass red, and the
#         reason names the run and says flaky
#   AC-2  a check that always FAILs passes red after exactly --repeats runs,
#         default 2
#   AC-3  the engine passes redRepeats from engine.json, default 2, to check-red
#   AC-4  ENGINE.md and engine.json document redRepeats
#
# The cases live in agents/factory/tests/test_red_repeat.py: throw-away git repos
# and the real factory.py/engine.py under TMPDIR. bash 3.2-safe; reads nothing
# outside the repository. Usage: bash agents/factory/tests/red-repeat-check.sh [--ac AC-n]
set -u
# GUL-2080: an inherited GIT_DIR (a git hook, a parent tool) made the fixture repos
# write into the real checkout. Drop every repo-locating git variable first.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
TEST="$ROOT/agents/factory/tests/test_red_repeat.py"
[ -f "$TEST" ] || { echo "ENV: missing $TEST" >&2; exit 2; }
TMP="$(mktemp -d "${TMPDIR:-/tmp}/red-repeat-check-XXXXXX")" \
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

if want AC-1; then run_case AC-1 RedFlaky; fi
if want AC-2; then run_case AC-2 RedRepeats; fi
if want AC-3; then run_case AC-3 EngineRepeats; fi
if want AC-4; then run_case AC-4 RedRepeatDocs; fi
[ "$FAILED" -eq 0 ] && exit 0
exit 1
