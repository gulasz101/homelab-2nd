#!/usr/bin/env bash
# old-chain-gone-check.sh — acceptance checks for GUL-2496 (re-file of GUL-2471):
# the old Majster chain is gone from agents/factory/factory.py and its docs.
#
#   bash agents/factory/tests/old-chain-gone-check.sh --ac AC-1
#   bash agents/factory/tests/old-chain-gone-check.sh --ac AC-2
#   bash agents/factory/tests/old-chain-gone-check.sh          # both, for scripts/check.sh
#
# Offline and location-independent: it reads files inside the repo only, finding
# the repo root from this script's own path. bash 3.2-safe; the work is done by
# the embedded python3 -I program below.
set -u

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
    echo "old-chain-gone-check: unknown --ac '$AC' (want AC-1 or AC-2)" >&2
    exit 2
    ;;
esac

exec python3 -I - "$ROOT" "$AC" <<'PY'
import os
import re
import sys

GONE_SUBCOMMANDS = ("start", "settle", "decide", "tick")

# The stage checks the contract keeps (CONTRACT.md point 7). engine.py calls them
# and a few of its own; they must survive the deletion.
CHECK_SUBCOMMANDS = ("lint-spec", "check-red", "check-green", "check-baseline",
                     "check-findings", "check-verdicts", "check-gate",
                     "commit", "push", "open-pr")

# Names engine.py hands to factory.py: run_factory(["check-red", ...]) and, for the
# gate, a pre-built args list. The closed set keeps prose in engine.py out of it.
ENGINE_NAMES = re.compile(
    r"\b(?:lint-spec|check-baseline|check-red|check-green|check-findings"
    r"|check-verdicts|check-gate|commit|push|open-pr)\b")

# The old stage templates: the Majster chain's five stage briefs. The engine has
# its own copy under templates/engine/.
OLD_TEMPLATES = ("red", "green", "review", "verify", "gate")

# A reference to start/settle/decide/tick as a factory subcommand, not the English
# verbs (`decides`, `starts with`, `settled merge`). CONTRACT.md is prose about
# this script, so the subcommand spellings are backticked, in a `factory …` call,
# or followed by their flags.
CONTRACT_PATTERNS = (
    r"`(?:start|settle|decide|tick)\b",
    r"\bfactory(?:\.py)?\s+(?:start|settle|decide|tick)\b",
    r"\b(?:start|settle|decide|tick)\s+--(?:apply|dry-run|recut|round|force)\b",
    r"\b--recut\b",
    r"\brecut\b",
    r"\btick\b",
    r"\bcmd_factory_(?:start|settle|decide|tick)\b",
    r"\bsettle_[a-z_]+\b",
)


def load(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def line_of(text, index):
    return text.count("\n", 0, index) + 1


def ac1(root):
    reasons = []
    factory = load(os.path.join(root, "agents", "factory", "factory.py"))
    if factory is None:
        return ["agents/factory/factory.py is missing"]

    names = set(re.findall(
        r"add_parser\(\s*[\"']([A-Za-z0-9][A-Za-z0-9_-]*)[\"']", factory))
    for gone in GONE_SUBCOMMANDS:
        if gone in names:
            reasons.append("factory.py still has the `%s` subcommand" % gone)

    hit = re.search(r"majster", factory, re.I)
    if hit:
        reasons.append("factory.py still mentions Majster (line %d)"
                       % line_of(factory, hit.start()))

    engine = load(os.path.join(root, "agents", "factory", "engine.py"))
    needed = set(CHECK_SUBCOMMANDS)
    if engine is None:
        reasons.append("agents/factory/engine.py is missing")
    else:
        needed |= set(ENGINE_NAMES.findall(engine))
    for name in sorted(needed - names):
        reasons.append("factory.py has no `%s` subcommand" % name)
    return reasons


def ac2(root):
    reasons = []
    templates = os.path.join(root, "agents", "factory", "templates")
    for name in OLD_TEMPLATES:
        if os.path.exists(os.path.join(templates, name + ".md")):
            reasons.append("old stage template agents/factory/templates/%s.md "
                           "still exists" % name)

    contract = load(os.path.join(root, "agents", "factory", "CONTRACT.md"))
    if contract is None:
        reasons.append("agents/factory/CONTRACT.md is missing")
    else:
        for pattern in CONTRACT_PATTERNS:
            hit = re.search(pattern, contract)
            if hit:
                reasons.append("CONTRACT.md still carries old-chain text %r "
                               "(line %d)" % (hit.group(0),
                                              line_of(contract, hit.start())))

    engine_doc = load(os.path.join(root, "agents", "factory", "ENGINE.md"))
    if engine_doc is None:
        reasons.append("agents/factory/ENGINE.md is missing")
    else:
        if re.search(r"until the burn[- ]in", engine_doc, re.I):
            reasons.append("ENGINE.md still says the old chain stays until the "
                           "burn-in")
        else:
            for para in re.split(r"\n\s*\n", engine_doc):
                low = para.lower()
                if ("burn-in" not in low and "burn in" not in low):
                    continue
                if ("old orchestration" in low
                        or ("factory.py" in low
                            and ("stays" in low or "in place" in low
                                 or "untouched" in low))):
                    reasons.append("ENGINE.md still says factory.py's old "
                                   "orchestration stays until the burn-in")
                    break
    return reasons


CHECKS = (("AC-1", ac1), ("AC-2", ac2))


def main(argv):
    root, wanted = argv[0], argv[1]
    todo = CHECKS if wanted == "" else [c for c in CHECKS if c[0] == wanted]
    failed = False
    for ac, fn in todo:
        reasons = list(dict.fromkeys(fn(root)))
        if len(reasons) > 6:
            reasons = reasons[:6] + ["and %d more" % (len(reasons) - 6)]
        if reasons:
            print("%s: FAIL %s" % (ac, "; ".join(reasons)))
            failed = True
        else:
            print("%s: PASS" % ac)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
PY
