#!/usr/bin/env bash
# GUL-2645 (re-filed GUL-2614): a stalled work order resumes on a newly accepted spec
# revision — same GUL number, same state file, same branch — instead of the PM
# re-filing it under a new one.
#
#   AC-1  a work order stalled at the baseline resumes on a newly accepted spec
#         revision with the same GUL number, state file and branch, keeps the old
#         frozen spec, and stops after maxResumes
#   AC-2  a work order stalled mid-flight without a PR resumes on its branch: old
#         stage issues closed as superseded, leftovers stashed, fresh attempts and
#         stall ladder, librarian skipped when docs-ready covers the inventory, red
#         briefed on the existing red commit, baseline checked on baseSha
#   AC-3  no resume for active or finished orders, stale or agent-accepted cards;
#         one refusal comment per revision for an open PR, a changed repo or base,
#         or a spec that fails lint; orders without a state file start as before
#   AC-4  ENGINE.md documents the resume, and a stalled order's stall issue and
#         unblock note tell the owner how to resume it
#
# The cases live in agents/factory/tests/test_resume.py and run against the offline
# fake board of the engine suite, in throw-away repos under TMPDIR. bash 3.2-safe;
# reads nothing outside the repository.
# Usage: bash agents/factory/tests/resume-check.sh [--ac AC-n]
set -u
# GUL-2080: an inherited GIT_DIR (a git hook, a parent tool) made the fixture repos
# write into the real checkout. Drop every repo-locating git variable first.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
TEST="$ROOT/agents/factory/tests/test_resume.py"
[ -f "$TEST" ] || { echo "ENV: missing $TEST" >&2; exit 2; }
TMP="$(mktemp -d "${TMPDIR:-/tmp}/resume-check-XXXXXX")" \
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

if want AC-1; then run_case AC-1 ResumeBaseline; fi
if want AC-2; then run_case AC-2 ResumeMidFlight; fi
if want AC-3; then run_case AC-3 ResumeRefused; fi
if want AC-4; then run_case AC-4 ResumeDocs; fi
[ "$FAILED" -eq 0 ] && exit 0
exit 1
