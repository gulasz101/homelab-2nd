#!/usr/bin/env bash
# GUL-3022 AC-4: the whole resume suite still passes and carries the three new cases.
#
#   AC-4  `resume-check.sh` with no `--ac` (every case runs) exits 0, and
#         test_resume.py declares the cases GUL-3022 added: ResumePastExpiredCard,
#         ResumeAgentAcceptedStillRefuses and ResumeExpiredDocs.
#
# The script does not exist on the base tree, so AC-4 can go red. It runs no case
# of its own: after the fix the new cases pass and this reports PASS; before it the
# suite fails through them and this reports FAIL. bash 3.2-safe; reads only the
# repository it lives in.
# Usage: bash agents/factory/tests/resume-suite-check.sh
set -u
# GUL-2080: an inherited GIT_DIR (a git hook, a parent tool) made the fixture repos
# write into the real checkout. Drop every repo-locating git variable first.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
TEST="$ROOT/agents/factory/tests/test_resume.py"
CHECK="$ROOT/agents/factory/tests/resume-check.sh"
[ -f "$TEST" ] || { echo "AC-4: FAIL missing agents/factory/tests/test_resume.py"; exit 1; }
[ -f "$CHECK" ] || { echo "AC-4: FAIL missing agents/factory/tests/resume-check.sh"; exit 1; }

missing=""
for cls in ResumePastExpiredCard ResumeAgentAcceptedStillRefuses ResumeExpiredDocs; do
  grep -q "class $cls" "$TEST" || missing="$missing $cls"
done
if [ -n "$missing" ]; then
  echo "AC-4: FAIL the resume suite lacks the new cases:$missing"
  exit 1
fi

OUT="$(bash "$CHECK" 2>&1)"
rc=$?
if [ "$rc" -ne 0 ]; then
  why="$(printf '%s\n' "$OUT" | grep -E '^AC-[0-9]+: FAIL' | head -3 | tr '\n' ' ')"
  [ -n "$why" ] || why="$(printf '%s\n' "$OUT" | tail -3 | tr '\n' ' ')"
  echo "AC-4: FAIL the resume suite does not pass: $(printf '%s' "$why" | cut -c1-400)"
  exit 1
fi
echo "AC-4: PASS"
exit 0
