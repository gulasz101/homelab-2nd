#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2859: the Hindsight mental-model refresh rides `hindsight-refresh-local`
# (the M1 Max llama-server, `qwen3.6-35b-a3b`, thinking off), and the hindsight
# gate must reject the dead free Go route the lane rode before.
#
# The refresh lane is a structured-output call at production size, so the free
# Go tier cannot carry it: those models spend the 16,000-token cap on reasoning
# and return empty content, and the plan no longer serves four ids the hub still
# routes. Measured on a real 10,528-token replay out of `llm_requests`: 3/3
# schema-valid JSON, 0 bytes of reasoning, 263-625 s, zero tokens (GUL-2859,
# 2026-12-06).
#
# Owns AC-1, AC-2, AC-4, AC-6:
#   AC-1  the gate expects `hindsight-refresh-local` and REJECTS the dead route - the arms
#         of its `case` are lifted out and replayed here against both names;
#   AC-2  the gate is green on this tree and names `hindsight-refresh-local` as measured;
#   AC-4  no live reference to the dead route in apps/ or docs/, bar the
#         generated archive pair, the append-only ADR and PR #324's own route
#         line (each exemption printed with its reason, so it is auditable);
#   AC-6  no cluster call and no cluster path inside this change.
#
# Diagnostics never start with `AC-`; the work order's check strings own those
# lines. Exit 0 = pass, 1 = fail, 2 = setup error. bash 3.2 (macOS) compatible.
# Usage: bash apps/llm-hub/tests/refresh-repoint-check.sh [--ac 1,2,4,6]
# ---------------------------------------------------------------------------
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
RENDER_CHECK="$ROOT/apps/hindsight/tests/render-check.sh"
HUB_REFS="$ROOT/apps/llm-hub/scripts/hub_refs.py"
NEW_ROUTE='hindsight-refresh-local'
MEASURE='GUL-2859'
# Composed, never spelled: AC-4 greps apps/ and docs/ for the literal, and a
# check that spelled it would report itself as a live consumer. Same trick for
# the cluster strings AC-6 scans for.
DEAD_ROUTE='longcat-2.5''-free-go'
CLUSTER_CALLS='kube[ ]ctl|flux[ _]reconcile'
CLUSTER_PATHS='^(clusters/|infrastructure/flux/)'

fail=0
ok()   { printf '  ok    %s\n' "$1"; }
bad()  { printf '  FAIL  %s\n' "$1"; fail=1; }
note() { printf '  note  %s\n' "$1"; }
head1() { printf '\n== %s\n' "$1"; }

WORK=$(mktemp -d "${TMPDIR:-/tmp}/refresh-repoint-XXXXXX" 2>/dev/null) && [ -d "$WORK" ] || {
  printf 'ENV: TMPDIR %s is not writable (mktemp -d failed)\n' "${TMPDIR:-unset}" >&2
  exit 2
}
trap 'rm -rf "$WORK"' EXIT

WANTED=""
while [ $# -gt 0 ]; do
  case "$1" in
    --ac) WANTED="$WANTED ${2:-}"; shift 2 ;;
    --ac=*) WANTED="$WANTED ${1#--ac=}"; shift ;;
    all|[0-9]*) WANTED="$WANTED $1"; shift ;;
    *) printf 'usage: bash %s [--ac 1,2,4,6]\n' "$0" >&2; exit 2 ;;
  esac
done
want() {
  [ -z "${WANTED// /}" ] && return 0
  local id
  for id in $(printf '%s' "$WANTED" | tr ',' ' '); do
    [ "$id" = "$1" ] && return 0
  done
  return 1
}

# ---------------------------------------------------------------------------
# AC-1
# ---------------------------------------------------------------------------
# The `case "$REFRESH_MODEL_NOW" in ... esac` block is lifted out of the gate and
# replayed with ok/bad stubbed, so this asserts the arm logic itself and not the
# wording of a comment.
EXTRACT="$WORK/refresh-case.sh"
[ -f "$RENDER_CHECK" ] && awk '/^case "\$REFRESH_MODEL_NOW" in/{f=1} f{print} f && /^esac$/{exit}' \
  "$RENDER_CHECK" > "$EXTRACT"
replay() { # replay <model> -> "OK <msg>" | "BAD <msg>" | NO-CASE-BLOCK
  [ -s "$EXTRACT" ] || { printf 'NO-CASE-BLOCK\n'; return 0; }
  bash -c '
    REFRESH_MODEL_NOW="$1"
    ok()  { printf "OK %s\n" "$1"; }
    bad() { printf "BAD %s\n" "$1"; }
    . "$2"
  ' refresh-case "$1" "$EXTRACT" 2>&1
}

ac1() {
  head1 "AC-1: the hindsight gate rejects the dead refresh pin"
  [ -f "$RENDER_CHECK" ] || { bad "apps/hindsight/tests/render-check.sh is missing"; return; }
  if grep -qF "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_MODEL: $NEW_ROUTE" "$RENDER_CHECK"; then
    ok "render-check expects the refresh pin to be $NEW_ROUTE"
  else
    bad "render-check does not expect 'HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_MODEL: $NEW_ROUTE'"
  fi
  [ -s "$EXTRACT" ] || { bad "no refresh-model 'case ... esac' block found in render-check"; return; }
  ok "the refresh-model case block is present and replayable"

  out=$(replay "$DEAD_ROUTE")
  case "$out" in
    OK*) bad "the gate ACCEPTS the dead route '$DEAD_ROUTE' as the refresh model" ;;
    BAD*"$NEW_ROUTE"*) ok "the gate rejects the dead route and names $NEW_ROUTE" ;;
    BAD*) bad "the gate rejects the dead route but its message never names $NEW_ROUTE: ${out#BAD }" ;;
    *) bad "replaying the case against '$DEAD_ROUTE' produced no verdict: $out" ;;
  esac
  out=$(replay "$NEW_ROUTE")
  case "$out" in
    OK*GUL-2859*) ok "the gate accepts $NEW_ROUTE and cites GUL-2859 as the measurement" ;;
    OK*) bad "the gate accepts $NEW_ROUTE without citing GUL-2859 as the measurement" ;;
    *) bad "the gate does not accept the measured route $NEW_ROUTE: $out" ;;
  esac
  out=$(replay 'iceman-contributor-free-go')
  case "$out" in
    BAD*structured*) ok "the gate still refuses iceman for a refresh (400 on structured output)" ;;
    *) bad "the gate no longer refuses iceman-contributor-free-go as a refresh primary: $out" ;;
  esac
  out=$(replay 'gpt-oss-120b-ollama')
  case "$out" in
    BAD*) ok "the gate still refuses the unmeasured -ollama route" ;;
    *) bad "the gate accepts the unmeasured route gpt-oss-120b-ollama: $out" ;;
  esac
}

# ---------------------------------------------------------------------------
# AC-2
# ---------------------------------------------------------------------------
ac2() {
  head1 "AC-2: the hindsight gate is green and names $NEW_ROUTE as measured"
  [ -f "$RENDER_CHECK" ] || { bad "apps/hindsight/tests/render-check.sh is missing"; return; }
  bash "$RENDER_CHECK" > "$WORK/render.txt" 2>&1
  rc=$?
  if [ "$rc" -eq 0 ]; then
    ok "bash apps/hindsight/tests/render-check.sh exits 0"
  else
    bad "bash apps/hindsight/tests/render-check.sh exits $rc - the gate is not green"
    grep -m3 'FAIL' "$WORK/render.txt" | sed 's/^/        /'
  fi
  if grep -qF "HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_MODEL = $NEW_ROUTE" "$WORK/render.txt"; then
    ok "the gate reads '$NEW_ROUTE' back out of the rendered container"
  else
    bad "the gate's output never confirms '$NEW_ROUTE' as the rendered refresh pin"
    grep -m3 'REFRESH_LLM_MODEL' "$WORK/render.txt" | sed 's/^/        /'
  fi
  if grep -qF "refresh model '$NEW_ROUTE'" "$WORK/render.txt" && grep -qF 'GUL-2859' "$WORK/render.txt"; then
    ok "the gate names $NEW_ROUTE as the measured refresh route (GUL-2859)"
  else
    bad "the gate does not name '$NEW_ROUTE' as the measured refresh route with its GUL-2859 measurement"
  fi
}

# ---------------------------------------------------------------------------
# AC-4
# ---------------------------------------------------------------------------
ac4() {
  head1 "AC-4: no live reference to the dead route in apps/ or docs/"
  grep -rnIF -- "$DEAD_ROUTE" "$ROOT/apps" "$ROOT/docs" > "$WORK/hits.txt" 2>/dev/null
  if [ ! -s "$WORK/hits.txt" ]; then
    ok "no reference to the dead route anywhere in apps/ or docs/"
    return
  fi
  while IFS= read -r hit; do
    file=${hit%%:*}; rest=${hit#*:}; line=${rest%%:*}; rel=${file#"$ROOT"/}
    text=$(sed -n "${line}p" "$file" 2>/dev/null)
    case "$rel" in
      apps/llm-hub/retired-models.yaml|docs/llm-hub-retired-models.md)
        note "allowed, generated archive: $rel:$line" ;;
      docs/adr/adr-094-hindsight-reflect-on-paid-ollama-route.md)
        note "allowed, append-only ADR history: $rel:$line" ;;
      apps/llm-hub/litellm-helm-release.yaml)
        case "$text" in
          *"- model_name: $DEAD_ROUTE"*) note "allowed, PR #324 deletes this route definition: $rel:$line" ;;
          *) bad "live consumer reference: $rel:$line: $text" ;;
        esac ;;
      *) bad "live consumer reference: $rel:$line: $text" ;;
    esac
  done < "$WORK/hits.txt"
}

# ---------------------------------------------------------------------------
# AC-6
# ---------------------------------------------------------------------------
ac6() {
  head1 "AC-6: this change carries no cluster path and no cluster call"
  if [ -f "$HUB_REFS" ]; then
    ok "apps/llm-hub/scripts/hub_refs.py exists (the consumer scan module)"
  else
    bad "apps/llm-hub/scripts/hub_refs.py does not exist - the consumer scan is missing"
  fi
  for rel in apps/llm-hub/scripts/hub_refs.py apps/llm-hub/tests/test_hub_refs.py \
             apps/llm-hub/tests/hub-refs-check.sh apps/llm-hub/tests/refresh-repoint-check.sh; do
    f="$ROOT/$rel"
    [ -f "$f" ] || continue
    if grep -nE -- "$CLUSTER_CALLS" "$f" > "$WORK/cluster.txt" 2>/dev/null; then
      bad "$rel shells out to a cluster:"; sed 's/^/        /' "$WORK/cluster.txt"
    else
      ok "$rel makes no cluster call"
    fi
  done
  ( cd "$ROOT" && { git diff --name-only HEAD; git ls-files --others --exclude-standard; } ) \
    > "$WORK/changed.txt" 2>/dev/null
  if grep -qE -- "$CLUSTER_PATHS" "$WORK/changed.txt"; then
    bad "the change touches a cluster path:"
    grep -E -- "$CLUSTER_PATHS" "$WORK/changed.txt" | sed 's/^/        /'
  else
    ok "no path under clusters/ or infrastructure/flux/ is in the working-tree diff"
  fi
}

if want 1; then ac1; fi
if want 2; then ac2; fi
if want 4; then ac4; fi
if want 6; then ac6; fi

# With --ac the callers own the AC line; bare, this is a discovered check and
# settles its own verdict in one line.
[ -n "${WANTED// /}" ] && exit "$fail"
printf '\nrefresh-repoint-check: %s\n' "$([ "$fail" -eq 0 ] && echo PASS || echo FAIL)"
exit "$fail"
