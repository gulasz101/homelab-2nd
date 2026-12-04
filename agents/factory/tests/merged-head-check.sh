#!/usr/bin/env bash
# The merged-head rule (GUL-2700).
#
# AC-1  merge_contains accepts a squash of a later head that descends from the
#       gated head and has the squash's tree (the PR took main in after the
#       gate, so the trees differ).
# AC-2  it still refuses a non-descendant live head, a squash that dropped part
#       of the round, and a live head equal to the gated head.
# AC-3  the engine settles that merge as done, records `mergedHead` and leaves a
#       note naming it; a merge that really did not land still stalls.
# AC-4  ENGINE.md documents the merged-head rule.
#
# Offline: throw-away git repos under TMPDIR, engine.py driven in-process. Bare
# invocation runs every AC; `--ac AC-n` runs one (scripts/check.sh discovery).
# bash 3.2-safe.
set -u
# GUL-2080: an inherited GIT_DIR made fixture repos write into the real checkout.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
# GUL-2247: the GitHub runner sets no TMPDIR at all, so an unset TMPDIR means
# "use the default", not "the environment is broken". A TMPDIR that is set but
# dead still exits 2 below.
export TMPDIR="${TMPDIR:-/tmp}"
# GUL-2091: a dead TMPDIR is a setup error, not a test result.
if [ -z "${TMPDIR:-}" ] || [ ! -d "${TMPDIR:-}" ] || [ ! -w "${TMPDIR:-}" ]; then
  echo "ENV: TMPDIR '${TMPDIR:-}' does not exist or is not writable" >&2
  exit 2
fi
exec python3 "$ROOT/agents/factory/tests/test_merged_head.py" "$@"
