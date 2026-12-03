#!/usr/bin/env bash
# GUL-2613: an accepted spec-gate card must start the work order whatever status it
# sits in, and an unusable card must be refused out loud instead of vanishing.
#
#   AC-1  an accepted spec-gate card on the current spec revision starts the order in
#         backlog, todo, in_progress, in_review or blocked, never in done or cancelled
#   AC-2  a pending spec-gate card with no target, a wrong key or an older revisionId
#         is withdrawn once with one 'cannot start' comment; a correct pending card is
#         untouched; a dry pickup writes nothing
#   AC-3  an accepted spec-gate card with an unusable target does not start the order
#         and gets exactly one 'cannot start' comment across two ticks
#
# The cases live in agents/factory/tests/test_spec_gate_pickup.py, which drives
# agents/factory/engine.py through the offline fake board of test_engine.py in
# throw-away git repos under TMPDIR. No network, no real board, and nothing read
# outside the repository or the temp tree: the Air and CI give the same answer.
# bash 3.2-safe.
# Usage: bash agents/factory/tests/spec-gate-pickup-check.sh [--ac AC-n]
set -u
# GUL-2080: tests build throw-away git repos; an inherited GIT_DIR (a hook, a parent
# tool) would point them at the real checkout.
# GIT_CONFIG_COUNT carries `git -c` pairs from an outer tool; an inherited
# user.useconfigonly=true makes every fixture commit fail.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL \
  GIT_CONFIG_COUNT
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
TEST="$ROOT/agents/factory/tests/test_spec_gate_pickup.py"
[ -f "$TEST" ] || { echo "ENV: missing $TEST" >&2; exit 2; }
TMP="$(mktemp -d "${TMPDIR:-/tmp}/spec-gate-pickup-check-XXXXXX")" \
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

if want AC-1; then run_case AC-1 AcceptedCardPickup; fi
if want AC-2; then run_case AC-2 PendingCards; fi
if want AC-3; then run_case AC-3 AcceptedUnusableTarget; fi
[ "$FAILED" -eq 0 ] && exit 0
exit 1
