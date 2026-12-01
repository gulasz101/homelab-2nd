#!/usr/bin/env bash
# engine-doc-check.sh — acceptance checks for GUL-2515: ENGINE.md must describe
# the factory that runs today, not the paused crew and the unexplained STOP path.
#
#   AC-1  ENGINE.md no longer says the crew is paused until burn-in; the
#         agent-paused rule (no stage issue while the stage agent is paused or
#         terminated) is still documented
#   AC-2  ENGINE.md says why the STOP default sits under the Majster directory
#         (the guard self-test writes STOP there too)
#
# Read-only: it reads agents/factory/ENGINE.md from the repo root and nothing
# else. No $HOME, no ~, no /Users or /home, no network, no temp dir, so it gives
# the same answer on the Air and on a fresh CI checkout at another path.
# bash 3.2-safe; the work is done by the embedded python3 -I program below.
#
# Usage: bash agents/factory/tests/engine-doc-check.sh [--ac AC-1|AC-2]
#        (no argument runs both, as scripts/check.sh does)
set -u
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"

AC=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --ac)
      if [ "$#" -lt 2 ]; then
        echo "usage: $0 [--ac AC-1|AC-2]" >&2
        exit 2
      fi
      AC="$2"
      shift 2
      ;;
    --ac=*)
      AC="${1#--ac=}"
      shift
      ;;
    *)
      echo "usage: $0 [--ac AC-1|AC-2]" >&2
      exit 2
      ;;
  esac
done

case "$AC" in
  ""|AC-1|AC-2) ;;
  *)
    echo "engine-doc-check: unknown --ac '$AC' (want AC-1 or AC-2)" >&2
    exit 2
    ;;
esac

exec python3 -I - "$ROOT" "$AC" <<'PY'
import os
import re
import sys

DOC_REL = "agents/factory/ENGINE.md"
# The STOP default the code uses (engine.py: FACTORY_STOP, else this path). It is
# a literal on purpose: the doc has to name the path it explains.
STOP_DEFAULT = "~/paperclip-agents/majster/factory/STOP"

# A sentence that claims the pause is in force. Each is a shape the stale note
# takes ("The crew is paused until burn-in; ..."), not a ban on the word paused:
# the agent-paused rule itself is required below and uses it freely.
PAUSE_CLAIMS = (
    r"\bcrew\b[^.]{0,100}\bpaused\b",
    r"\bpaused\b[^.]{0,60}\bburn[-\s]?in\b",
    r"\bburn[-\s]?in\b[^.]{0,60}\bpaused\b",
    r"\bpaused\s+(?:until|till)\b",
)
NEGATION = re.compile(r"\b(?:no longer|not|never|isn't|aren't|is not|are not)\b",
                      re.I)

SELFTEST = re.compile(r"self[-\s]?test", re.I)
STOP_TOKEN = re.compile(r"\bSTOP\b|" + re.escape(STOP_DEFAULT))
# How the doc can say the self-test is another writer of that file.
WRITE_VERB = re.compile(
    r"\b(?:writ(?:e|es|ing)|wrote|written|touch(?:es|ed)?|creates?|created"
    r"|puts?|leaves?|drops?|lives?|sits?|lands?)\b", re.I)
MAJSTER = re.compile(r"majster", re.I)


def load(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def blocks(text):
    return [b for b in re.split(r"\n[ \t]*\n", text) if b.strip()]


def sentences(block):
    flat = re.sub(r"\s+", " ", block).strip()
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", flat) if s.strip()]


def quote(s):
    s = re.sub(r"\s+", " ", s).strip()
    return repr(s if len(s) <= 140 else s[:137] + "...")


def ac1(root):
    """The stale "crew is paused" note is gone; the agent-paused rule stays."""
    reasons = []
    doc = load(os.path.join(root, DOC_REL))
    if doc is None:
        return ["%s is missing" % DOC_REL]

    stale = []
    for block in blocks(doc):
        for s in sentences(block):
            if NEGATION.search(s):
                continue  # "is no longer paused" states the end of the pause
            for pattern in PAUSE_CLAIMS:
                hit = re.search(pattern, s, re.I)
                if hit:
                    stale.append(hit.group(0))
                    break
    if stale:
        reasons.append("ENGINE.md still says the crew is paused: %s" % quote(stale[0]))

    # The rule that survives: no stage issue while the stage agent is paused or
    # terminated, flagged `agent-paused`. `agent-paused` is the flag engine.py
    # writes, so it is a literal the doc has to keep.
    if "agent-paused" not in doc:
        reasons.append("ENGINE.md no longer documents the `agent-paused` flag")
    rule = False
    for block in blocks(doc):
        flat = re.sub(r"\s+", " ", block)
        if (re.search(r"\bpaused\b", flat, re.I)
                and re.search(r"\bterminated\b", flat, re.I)
                and re.search(r"\brefus", flat, re.I)):
            rule = True
            break
    if not rule:
        reasons.append("ENGINE.md no longer documents that no stage issue is "
                       "created while the stage agent is paused or terminated")
    return reasons


def ac2(root):
    """ENGINE.md says why the STOP default lives under the Majster directory."""
    reasons = []
    doc = load(os.path.join(root, DOC_REL))
    if doc is None:
        return ["%s is missing" % DOC_REL]

    if STOP_DEFAULT not in doc:
        reasons.append("ENGINE.md no longer names the STOP default %s"
                       % STOP_DEFAULT)

    why = None
    for block in blocks(doc):
        if not MAJSTER.search(block):
            continue
        for s in sentences(block):
            if SELFTEST.search(s) and STOP_TOKEN.search(s) and WRITE_VERB.search(s):
                why = s
                break
        if why is not None:
            break
    if why is None:
        reasons.append("ENGINE.md does not say why the STOP default sits under "
                       "the Majster directory (no sentence there names the guard "
                       "self-test writing STOP)")
    return reasons


CHECKS = (("AC-1", ac1), ("AC-2", ac2))


def main(argv):
    root, wanted = argv[0], argv[1]
    todo = CHECKS if wanted == "" else [c for c in CHECKS if c[0] == wanted]
    if not todo:
        print("engine-doc-check: unknown AC %r" % wanted, file=sys.stderr)
        return 2
    failed = False
    for ac, fn in todo:
        reasons = list(dict.fromkeys(fn(root)))
        if len(reasons) > 4:
            reasons = reasons[:4] + ["and %d more" % (len(reasons) - 4)]
        if reasons:
            print("%s: FAIL %s" % (ac, "; ".join(reasons)))
            failed = True
        else:
            print("%s: PASS" % ac)
    return 1 if failed else 0


sys.exit(main(sys.argv[1:]))
PY
