#!/usr/bin/env bash
# Intake rules in the factory engine (GUL-2615): AC-1 .. AC-5.
#
# AC-1  a work order with a parent and an accepted spec card gets exactly one
#       'not picked up' comment naming the parent, and no state file.
# AC-2  a work order in a project of no repo gets exactly one 'not picked up'
#       comment; no spec or no accepted card gets none; a dry tick posts nothing.
# AC-3  a work order in repo A's project whose spec names repo B is refused with
#       a project reason; a correct order still starts.
# AC-4  lint-spec refuses a factory-guard-blocked path in allowedPaths or
#       builderTestPaths and accepts ordinary paths.
# AC-5  the ENGINE.md intake section says top-level and names pickup-misplaced.json.
#
# Offline: engine.py is driven in-process against a fake Paperclip API object;
# throw-away state dirs live under TMPDIR. Nothing reads $HOME or a file outside
# the repo and the temp dirs, so the Air and GitHub CI agree.
#
#   bash agents/factory/tests/intake-rules-check.sh          (all ACs)
#   bash agents/factory/tests/intake-rules-check.sh --ac AC-1 (one AC)
#
# Prints one `AC-<n>: PASS|FAIL <reason>` line per covered AC and exits 0 only
# if every covered AC passes (CONTRACT.md point 2). bash 3.2-safe.
set -u
# GUL-2080: an inherited GIT_DIR made fixture repos write into the real checkout.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
# GUL-2247: the GitHub runner sets no TMPDIR at all, so an unset TMPDIR means
# "use the default", not "the environment is broken".
export TMPDIR="${TMPDIR:-/tmp}"
# GUL-2091: a dead TMPDIR is a setup error, not a test result.
if [ ! -d "${TMPDIR}" ] || [ ! -w "${TMPDIR}" ]; then
  echo "ENV: TMPDIR '${TMPDIR}' does not exist or is not writable" >&2
  exit 2
fi
exec python3 "$ROOT/agents/factory/tests/test_intake_rules.py" "$@"
