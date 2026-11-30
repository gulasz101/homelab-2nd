#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FLUX fence (2026-11-30 post-mortem): FLUX runs only on the M1 Max. Watchdog
# check 11 alerts when it creeps back onto the Air.
#
# What this proves, on a fake $HOME (Linux CI and bash 3.2):
#   1. a clean home has no findings (the renamed .DISABLED venv does not count)
#   2. a recreated ~/.venvs/sou-flux is found
#   3. a FLUX model in the HF cache is found, other models are not
#   4. a running sou-flux python is found (fake pgrep)
#   5. the watchdog wires check 11 to maybe_alert
# ---------------------------------------------------------------------------
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
RC=0
fail() { printf 'FAIL: %s\n' "$*"; RC=1; }
ok()   { printf 'ok:   %s\n' "$*"; }

WORK=$(mktemp -d "${TMPDIR:-/tmp}/fluxfence.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
H="$WORK/home"
mkdir -p "$H/.venvs/sou-flux.DISABLED-use-m1max/bin" "$H/.cache/huggingface/hub/models--ResembleAI--chatterbox"
printf '#!/bin/sh\nexit 1\n' >"$WORK/pgrep-none"; chmod +x "$WORK/pgrep-none"
printf '#!/bin/sh\necho 4242\n' >"$WORK/pgrep-hit"; chmod +x "$WORK/pgrep-hit"

# shellcheck source=/dev/null
. "$HERE/bin/homelab-lib.sh"
find_() { FLUX_FENCE_PGREP="$1" flux_on_air_findings "$H"; }

# 1
out=$(find_ "$WORK/pgrep-none")
[ -z "$out" ] && ok "clean home: no findings (DISABLED venv and chatterbox ignored)" || fail "clean home reported: $out"

# 2
mkdir -p "$H/.venvs/sou-flux/bin"
out=$(find_ "$WORK/pgrep-none")
echo "$out" | grep -q "^venv .*/.venvs/sou-flux$" && ok "recreated venv is found" || fail "venv not found: $out"
rm -rf "$H/.venvs/sou-flux"

# 3
mkdir -p "$H/.cache/huggingface/hub/models--black-forest-labs--FLUX.2-klein-4B"
out=$(find_ "$WORK/pgrep-none")
echo "$out" | grep -q "^model .*FLUX.2-klein-4B$" && [ "$(echo "$out" | grep -c .)" = 1 ] \
  && ok "FLUX model found, chatterbox not" || fail "model scan: $out"
rm -rf "$H/.cache/huggingface/hub/models--black-forest-labs--FLUX.2-klein-4B"

# 4
out=$(find_ "$WORK/pgrep-hit")
echo "$out" | grep -q "^process pid 4242" && ok "running sou-flux python is found" || fail "process not found: $out"

# 5
W="$HERE/bin/hermes-memory-watchdog.sh"
grep -q 'flux_on_air_findings "${HOME}"' "$W" && grep -q 'maybe_alert "flux-on-air-' "$W" \
  && ok "watchdog check 11 calls the finder and alerts" || fail "check 11 not wired in $W"

exit "$RC"
