#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2895: an OpenCode Go route may only sit behind a *stamped* fallback source.
#
# Why this exists: LiteLLM's `async_pre_call_hook` stamps `x-opencode-session`
# on a request when the ENTRY model is a Go route - a name ending in `-go`, or a
# bare name listed in OPENCODE_GO_UNSUFFIXED. The hook runs once per request,
# before routing, and the stamped header rides every hop after that, router-
# issued fallbacks included. Measured 2026-12-06 through the live router:
#
#   beam-contributor-go -> glm-5.3-flash-ollama (429 wall) -> deepseek-v4.1-flash-go
#       => 200, via deepseek-v4.1-flash (the header survives hop 3)
#   qwen3.8-flash -> deepseek-v4.1-flash
#       => 200 (bare route, listed in OPENCODE_GO_UNSUFFIXED, so it is stamped)
#   glm-5.3-flash-ollama -> deepseek-v4.1-flash-go
#       => 400 "Request is missing x-opencode-session" (GUL-2863's live failure)
#
# So the dead shape is an EDGE, not a target: a Go hop behind a non-Go entry.
# The first version of this guard banned every `-go` target outright, which
# would have deleted healthy chains - including the flat-fee subscription hop
# you want on the exact day a vendor walls you. The rule below is the measured
# one, and it reads the stamped-name set out of the hook itself instead of
# hardcoding it.
#
# GUL-3089: the hook now carries TWO sets. OPENCODE_GO_UNSUFFIXED is
# "served by Go but named without the suffix"; OPENCODE_GO_HOPPERS is "not
# served by Go, but its chain hops into it, so it must be stamped too". Both
# make an edge legal, so this guard unions them; a name in neither is still a
# FAIL, and both directions are proved on fixtures.
#
# Hermetic: two files in this repo, no network, no cluster, no sops. The rule is
# proved in both directions on throwaway fixtures, so a stale parser fails loud
# instead of silently passing.
# ---------------------------------------------------------------------------
set -uo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
RELEASE="${REPO_ROOT}/apps/llm-hub/litellm-helm-release.yaml"
HOOK="${REPO_ROOT}/apps/llm-hub/litellm-session-callbacks-configmap.yaml"

fail=0
pass() { printf 'PASS: %s\n' "$1"; }
bad()  { printf 'FAIL: %s\n' "$1"; fail=1; }

WORK=$(mktemp -d "${TMPDIR:-/tmp}/fb-edge-XXXXXX") || { bad "mktemp failed"; exit 1; }
trap 'rm -rf "$WORK"' EXIT
CHECK_PY="$WORK/check.py"

cat > "$CHECK_PY" <<'PY'
"""Fail when a Go-base fallback target sits behind an unstamped entry model."""
from __future__ import annotations

import re
import sys
from pathlib import Path

GO_MARKER = "opencode.ai/zen/go"
RE_ROUTE = re.compile(r"^ {6}- model_name:\s*\"?([A-Za-z0-9._:-]+)\"?\s*$")
RE_API_BASE = re.compile(r"^\s*api_base:\s*\"?([^\"\s]+)\"?\s*$")
RE_ENTRY = re.compile(r"^\s*- \{\"([^\"]+)\":\s*\[(.*)\]\}\s*$")
RE_NAME = re.compile(r"\"([^\"]+)\"")
RE_UNSUFFIXED = re.compile(r"OPENCODE_GO_UNSUFFIXED\s*=\s*\{([^}]*)\}")
RE_HOPPERS = re.compile(r"OPENCODE_GO_HOPPERS\s*=\s*\{([^}]*)\}")


def routes(lines: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    current: str | None = None
    for line in lines:
        m = RE_ROUTE.match(line)
        if m:
            current = m.group(1)
            out[current] = ""
            continue
        if current is not None:
            if line.strip() and not line.startswith("        "):
                current = None
                continue
            b = RE_API_BASE.match(line)
            if b and not out[current]:
                out[current] = b.group(1)
    return out


def bare_stamped_routes(path: Path) -> set[str]:
    """Every entry model the hook stamps: Go-served bare names AND routes that
    are not on Go but whose chain hops into it (GUL-3089)."""
    if not path.is_file():
        return set()
    text = path.read_text(encoding="utf-8")
    names: set[str] = set()
    for pattern in (RE_UNSUFFIXED, RE_HOPPERS):
        m = pattern.search(text)
        if m:
            names |= set(RE_NAME.findall(m.group(1)))
    return names


def main() -> int:
    release, hook = Path(sys.argv[1]), Path(sys.argv[2])
    if not release.is_file():
        print(f"FAIL {release} not found")
        return 1
    lines = release.read_text(encoding="utf-8").splitlines()
    api = routes(lines)
    if not api:
        print(f"FAIL parsed 0 route definitions out of {release} - parser is stale")
        return 1
    bare = bare_stamped_routes(hook)
    if not bare:
        print(
            f"FAIL parsed 0 stamped names out of OPENCODE_GO_UNSUFFIXED / "
            f"OPENCODE_GO_HOPPERS in {hook}"
        )
        return 1

    dead: list[tuple[str, str]] = []
    unknown: list[tuple[str, str]] = []
    entries = 0
    for line in lines:
        m = RE_ENTRY.match(line)
        if not m:
            continue
        entries += 1
        source = m.group(1)
        stamped = source.endswith("-go") or source in bare
        for target in RE_NAME.findall(m.group(2)):
            if target == source:
                continue
            if target not in api:
                unknown.append((source, target))
            elif not stamped and GO_MARKER in api[target]:
                dead.append((source, target))

    for source, target in dead:
        print(
            f"FAIL fallback {source} -> {target}: {source} is not a stamped OpenCode Go "
            f"entry model, so the fallback call reaches {target} ({GO_MARKER}) without "
            f"x-opencode-session and can only answer 400 (GUL-2863, GUL-2895)"
        )
    for source, target in unknown:
        print(f"FAIL fallback {source} -> {target}: {target} is not a route in this file")
    if dead or unknown:
        return 1
    print(
        f"OK {entries} fallback entries: Go routes allowed only behind a stamped source "
        f"({len(bare)} stamped entry models: {', '.join(sorted(bare))})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
PY

[ -f "$RELEASE" ] || { bad "missing file: $RELEASE"; exit 1; }
[ -f "$HOOK" ]    || { bad "missing file: $HOOK"; exit 1; }

# --- the real files must be clean ------------------------------------------
if out=$(python3 "$CHECK_PY" "$RELEASE" "$HOOK" 2>&1); then
  pass "no Go fallback hop behind a non-Go entry ($out)"
else
  bad "$out"
fi

# --- the rule must still fire, and fire in one direction only ---------------
FIX=$(mktemp -d "${TMPDIR:-/tmp}/fb-fixture-XXXXXX")
cat > "$FIX/release.yaml" <<'YAML'
      - model_name: go-route
        litellm_params:
          model: openai/some-model
          api_base: https://opencode.ai/zen/go/v1
      - model_name: other-route
        litellm_params:
          model: openai/other
          api_base: https://api.example.com/v1
        fallbacks:
        - {"other-route": ["go-route"]}
        - {"go-route": ["other-route"]}
YAML
cat > "$FIX/hook.yaml" <<'YAML'
    OPENCODE_GO_UNSUFFIXED = {"bare-stamped"}
YAML

if python3 "$CHECK_PY" "$FIX/release.yaml" "$FIX/hook.yaml" >/dev/null 2>&1; then
  bad "guard passed a Go hop behind the unstamped entry other-route"
else
  pass "guard rejects a Go hop behind an unstamped entry model"
fi

# stamped entry (bare name in OPENCODE_GO_UNSUFFIXED) -> Go hop is legal
sed -i.bak 's/- {"other-route": \["go-route"\]}/- {"bare-stamped": ["go-route"]}/' "$FIX/release.yaml"
if python3 "$CHECK_PY" "$FIX/release.yaml" "$FIX/hook.yaml" >/dev/null 2>&1; then
  pass "guard allows a Go hop behind a stamped entry model"
else
  bad "guard rejected a legal Go hop behind a stamped entry model"
fi

# a hop that names no route must not slip through
sed -i.bak 's/"go-route"\]/"not-a-route"]/' "$FIX/release.yaml"
if python3 "$CHECK_PY" "$FIX/release.yaml" "$FIX/hook.yaml" >/dev/null 2>&1; then
  bad "guard passed a fallback target that is not a route"
else
  pass "guard rejects a fallback target that is not a route"
fi
rm -rf "$FIX"

# --- GUL-3089: a NON-Go entry that hops into Go is legal only when the hook
# --- stamps it, and the guard must read that second set too ----------------
FIX2=$(mktemp -d "${TMPDIR:-/tmp}/fb-hopper-XXXXXX")
cat > "$FIX2/release.yaml" <<'YAML'
      - model_name: go-route
        litellm_params:
          model: openai/some-model
          api_base: https://opencode.ai/zen/go/v1
      - model_name: hopper-entry
        litellm_params:
          model: openai/hopper
          api_base: https://ollama.example.com/v1
        fallbacks:
        - {"hopper-entry": ["go-route"]}
YAML
cat > "$FIX2/hook.yaml" <<'YAML'
    OPENCODE_GO_UNSUFFIXED = {"bare-stamped"}
    OPENCODE_GO_HOPPERS = {"hopper-entry"}
YAML
if python3 "$CHECK_PY" "$FIX2/release.yaml" "$FIX2/hook.yaml" >/dev/null 2>&1; then
  pass "guard allows a Go hop from an entry listed in OPENCODE_GO_HOPPERS"
else
  bad "guard rejected a Go hop from an entry listed in OPENCODE_GO_HOPPERS"
fi

# same edge, name removed from the hopper set -> must fail again (the second
# set is what makes the edge legal, not the mere existence of the set)
cat > "$FIX2/hook.yaml" <<'YAML'
    OPENCODE_GO_UNSUFFIXED = {"bare-stamped"}
    OPENCODE_GO_HOPPERS = {"some-other-route"}
YAML
if python3 "$CHECK_PY" "$FIX2/release.yaml" "$FIX2/hook.yaml" >/dev/null 2>&1; then
  bad "guard passed a Go hop from an entry that is NOT in OPENCODE_GO_HOPPERS"
else
  pass "guard still rejects a Go hop from an entry missing from both sets"
fi
rm -rf "$FIX2"

exit "$fail"
