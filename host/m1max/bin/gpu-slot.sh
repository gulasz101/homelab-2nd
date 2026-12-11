#!/bin/bash
# ---------------------------------------------------------------------------
# gpu-slot.sh — one GPU slot on the M1 Max, shared by the local LLM and the local
# image engines (GUL-1431).
#
# The M1 Max has 32 GB. Qwen4-35B-A3B served by Strata-Metal `strata`
# (launchd com.gulasz101.strata-chat, host/m1max/bin/strata-chat.sh) since
# ADR-138: GSQ-RCO IQ3_S 16.6 GB, PLE table 11.5 GB on SSD, 11.5 GB arena,
# 524288 context with MFlashKV. It replaces llama.cpp `llama-server`
# (com.gulasz101.llama-chat, b13032, 64k, ~21 GB), which stays installed but
# unloaded as the rollback. One Ideogram 4 job needs about 17-18 GB. Both
# together would push the box past the GPU limit, so they take turns, and the
# owner ruled that images win:
#
#   begin <engine>  called by the ideogram4-local worker before a LOCAL job
#                   (ideogram4, flux2-klein). Writes the marker, waits for
#                   running LLM requests to finish (max GPU_SLOT_DRAIN_SECS),
#                   then stops llama-server. Exit 0 even if the drain timed out:
#                   the image job runs anyway.
#   end             called by the worker after the job, success or not.
#                   Removes the marker and loads the model again.
#   keep            run by launchd every 2 minutes. Loads the model when no image
#                   job holds the slot and it is not loaded (after a reboot, a
#                   crashed worker, a failed `end`). Clears a stale marker
#                   whose worker PID is dead or older than GPU_SLOT_MAX_SECS.
#   status          one line: loaded or not, which model is resident, marker or not.
#   use <key> [ctx] [parallel] [identifier]
#                   switch the resident model, i.e. the one the keeper keeps
#                   loaded. <key> is a model under ~/models — either a file stem
#                   (~/models/<key>.gguf plus ~/models/<key>.mmproj.gguf) or a
#                   directory (~/models/<key>/ with weights, engram, mtp, mmproj;
#                   GUL-2877); identifier is the
#                   API alias. Stops the current one first and refuses while an
#                   image job holds the slot (exit 75). Recorded in
#                   $STATE_DIR/resident so a reboot keeps it switched.
#   release         drop the switch and load the default model back.
#   run <engine> -- <command...>
#                   THE way for an agent to run a local image job (e.g. the
#                   SOU FLUX generator). Waits until no other job holds the GPU
#                   (an exclusive job lock, and no live image-studio marker),
#                   then begin, runs the command, end — end always runs, also on
#                   Ctrl-C/kill. Keeps the marker fresh while the command runs,
#                   so the keeper never reloads the LLM under a long job. Exits
#                   with the command's code, or 75 after GPU_SLOT_WAIT_SECS of
#                   waiting. `begin` alone does not queue: a second `begin`
#                   overwrites the marker and the first `end` reloads the LLM
#                   under the second job (2026-11-30 post-mortem).
#
# Only ONE model may be resident, and the homelab's LiteLLM routes are written
# for the default one. llama-server answers any model name with the model it
# runs, so switching the resident model changes what every local route
# returns — and a model with no `mmproj.gguf` in its directory breaks Karakeep's
# image tagging (the qwen4-35b-a3b-local-nothink route needs vision). Use `use`
# for a session, `release` when you are done, and check `status` before blaming
# the cluster.
#
# "Loaded" means llama-server answers on $LLAMA_URL: /slots tells idle from
# generating (any slot is_processing), a 503 means it is still loading the
# model. Unload = `launchctl bootout` of the agent, load = `launchctl bootstrap`.
# While it is stopped every request gets "connection refused" at once, and
# LiteLLM's fallback chain for the local routes moves the call to the cloud.
#
# Loads are serialised with a mkdir lock. launchd itself refuses a second
# bootstrap of the same label, so two loads cannot make two servers, but the
# lock keeps a load and an unload from interleaving.
#
# Written for bash 3.2 (macOS /bin/bash): no associative arrays, no mapfile.
# ---------------------------------------------------------------------------
set -uo pipefail

LAUNCHCTL="${LAUNCHCTL:-/bin/launchctl}"
CURL="${CURL:-/usr/bin/curl}"
# The chat LLM that owns the slot. ADR-138: that is Strata-Metal
# (com.gulasz101.strata-chat) now, not llama.cpp. The llama.cpp agent
# (com.gulasz101.llama-chat) stays installed but unloaded as the rollback:
# drive it with LLAMA_LABEL=com.gulasz101.llama-chat and LLAMA_URL as before.
LLAMA_LABEL="${LLAMA_LABEL:-com.gulasz101.strata-chat}"
LLAMA_PLIST="${LLAMA_PLIST:-$HOME/Library/LaunchAgents/$LLAMA_LABEL.plist}"
LLAMA_URL="${LLAMA_URL:-http://127.0.0.1:1234}"
LAUNCH_DOMAIN="${LAUNCH_DOMAIN:-gui/$(id -u)}"
LOAD_WAIT_SECS="${GPU_SLOT_LOAD_WAIT_SECS:-180}"
DEFAULT_KEY="${GPU_SLOT_MODEL_KEY:-qwen4-35b-a3b}"
DEFAULT_CONTEXT="${GPU_SLOT_CONTEXT:-65536}"
DEFAULT_PARALLEL="${GPU_SLOT_PARALLEL:-2}"
STATE_DIR="${GPU_SLOT_STATE_DIR:-$HOME/Library/Application Support/gpu-slot}"
LOG_FILE="${GPU_SLOT_LOG:-$HOME/Library/Logs/homelab/gpu-slot.log}"
DRAIN_SECS="${GPU_SLOT_DRAIN_SECS:-90}"
MAX_SECS="${GPU_SLOT_MAX_SECS:-3600}"
POLL_SECS="${GPU_SLOT_POLL_SECS:-3}"
WAIT_SECS="${GPU_SLOT_WAIT_SECS:-7200}"

MARKER="$STATE_DIR/image-job"
LOAD_LOCK="$STATE_DIR/load.lock"
JOB_LOCK="$STATE_DIR/job.lock"
# The model that owns the slot when no image job does: "<key> <identifier>
# <context> <parallel>". Absent = the built-in default (see DEFAULT_*). Written
# by `use`, removed by `release`. The keeper reads it, so a switched model stays
# switched across a reboot instead of being replaced by the default.
RESIDENT_FILE="$STATE_DIR/resident"

mkdir -p "$STATE_DIR" "$(dirname "$LOG_FILE")"
log() { printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >>"$LOG_FILE"; }

# Env override wins (tests), then the resident file, then the built-in default.
read_resident() {
  local k='' i='' c='' p=''
  if [ -f "$RESIDENT_FILE" ]; then
    read -r k i c p <"$RESIDENT_FILE" || true
  fi
  MODEL_KEY="${GPU_SLOT_MODEL_KEY:-${k:-$DEFAULT_KEY}}"
  IDENTIFIER="${GPU_SLOT_IDENTIFIER:-${i:-$MODEL_KEY}}"
  CONTEXT="${GPU_SLOT_CONTEXT:-${c:-$DEFAULT_CONTEXT}}"
  PARALLEL="${GPU_SLOT_PARALLEL:-${p:-$DEFAULT_PARALLEL}}"
}
read_resident


# Prints the server's status ("idle", "generating", "loading") or nothing when
# it does not answer. llama-server serves one model, so there is no identifier
# to look up: whatever answers on $LLAMA_URL is the resident model.
model_status() {
  local out code
  out=$("$CURL" -s --max-time 3 -w '\n%{http_code}' "$LLAMA_URL/slots" 2>/dev/null)
  code=$(printf '%s\n' "$out" | tail -n 1)
  case "$code" in
    200) printf '%s\n' "$out" | sed '$d' | python3 -c '
import json, sys
try:
    slots = json.load(sys.stdin)
except Exception:
    print("unknown"); sys.exit(0)
print("generating" if any(s.get("is_processing") for s in slots) else "idle")
' ;;
    503) echo loading ;;
    ''|000) ;;
    *) echo unknown ;;
  esac
}

is_loaded() { [ -n "$(model_status)" ]; }

marker_pid() { [ -f "$MARKER" ] && awk '{print $1}' "$MARKER"; }
marker_age() {
  local started
  started=$(awk '{print $3}' "$MARKER" 2>/dev/null)
  [ -n "$started" ] || { echo 0; return; }
  echo $(( $(date +%s) - started ))
}

marker_is_live() {
  [ -f "$MARKER" ] || return 1
  local pid age
  pid=$(marker_pid)
  age=$(marker_age)
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && [ "$age" -lt "$MAX_SECS" ]; then
    return 0
  fi
  return 1
}

# LOCK_HELD lets the EXIT trap of `run` give the lock back when the job is
# killed while begin is still stopping the server: otherwise its own `end`
# waits up to 5 minutes for a lock nobody will release (GUL-2643, found by
# the test once a stop started taking ~2 s instead of milliseconds).
LOCK_HELD=0
take_load_lock() {
  local waited=0
  while ! mkdir "$LOAD_LOCK" 2>/dev/null; do
    # A lock older than 5 minutes belongs to a dead caller: a load takes
    # 10-30 s for the model.
    if [ -n "$(find "$LOAD_LOCK" -maxdepth 0 -mmin +5 2>/dev/null)" ]; then
      log "load lock is stale, removing"
      rmdir "$LOAD_LOCK" 2>/dev/null
      continue
    fi
    [ "$waited" -ge 300 ] && return 1
    sleep 1
    waited=$((waited + 1))
  done
  LOCK_HELD=1
  return 0
}
drop_load_lock() { LOCK_HELD=0; rmdir "$LOAD_LOCK" 2>/dev/null; return 0; }

# Waits until model_status is (not) empty, up to $2 seconds.
wait_status() {
  local want="$1" limit="$2" waited=0 st
  while :; do
    st=$(model_status)
    if [ "$want" = up ] && [ -n "$st" ] && [ "$st" != loading ]; then return 0; fi
    if [ "$want" = down ] && [ -z "$st" ]; then return 0; fi
    [ "$waited" -ge "$limit" ] && return 1
    sleep 1
    waited=$((waited + 1))
  done
}

load_model() {
  take_load_lock || { log "FAIL could not take the load lock"; return 1; }
  if is_loaded; then
    drop_load_lock
    return 0
  fi
  log "loading $MODEL_KEY as $IDENTIFIER (ctx $CONTEXT, parallel $PARALLEL)"
  # bootstrap fails with "5: Input/output error" for a moment after a bootout
  # (launchd is still tearing the old job down; measured 2026-12-03), so retry.
  # When the label is already loaded (e.g. crash-looping), kickstart it instead.
  local tries=0
  until "$LAUNCHCTL" bootstrap "$LAUNCH_DOMAIN" "$LLAMA_PLIST" >/dev/null 2>&1; do
    if "$LAUNCHCTL" print "$LAUNCH_DOMAIN/$LLAMA_LABEL" >/dev/null 2>&1; then
      "$LAUNCHCTL" kickstart "$LAUNCH_DOMAIN/$LLAMA_LABEL" >/dev/null 2>&1
      break
    fi
    tries=$((tries + 1))
    if [ "$tries" -ge 20 ]; then
      log "FAIL launchctl bootstrap kept failing ($tries tries)"
      break
    fi
    sleep 1
  done
  wait_status up "$LOAD_WAIT_SECS"
  local rc=$?
  drop_load_lock
  if [ "$rc" -ne 0 ]; then
    log "FAIL llama-server did not come up on $LLAMA_URL within ${LOAD_WAIT_SECS}s"
    return 1
  fi
  log "ok   $IDENTIFIER loaded"
  return 0
}

unload_model() {
  take_load_lock || { log "FAIL could not take the load lock"; return 1; }
  "$LAUNCHCTL" bootout "$LAUNCH_DOMAIN/$LLAMA_LABEL" >/dev/null 2>&1
  wait_status down 30
  local rc=$? waited=0
  # bootout returns before launchd has dropped the job; wait for that too, so
  # the next bootstrap does not hit the teardown window.
  while "$LAUNCHCTL" print "$LAUNCH_DOMAIN/$LLAMA_LABEL" >/dev/null 2>&1 && [ "$waited" -lt 30 ]; do
    sleep 1
    waited=$((waited + 1))
  done
  drop_load_lock
  if [ "$rc" -ne 0 ]; then
    log "FAIL llama-server still answers on $LLAMA_URL after bootout"
    return 1
  fi
  log "ok   $IDENTIFIER unloaded"
  return 0
}

cmd_begin() {
  local engine="${1:-unknown}" owner="${GPU_SLOT_OWNER_PID:-$PPID}" waited=0 st
  printf '%s %s %s\n' "$owner" "$engine" "$(date +%s)" >"$MARKER"
  log "begin engine=$engine owner_pid=$owner"
  # Drain: let requests that are already running finish, up to DRAIN_SECS.
  # New requests keep coming, so this is a best effort; images win at the end.
  while :; do
    st=$(model_status)
    [ -z "$st" ] && break
    [ "$st" = "idle" ] && break
    if [ "$waited" -ge "$DRAIN_SECS" ]; then
      log "drain timed out after ${waited}s (status $st); unloading anyway"
      break
    fi
    sleep "$POLL_SECS"
    waited=$((waited + POLL_SECS))
  done
  unload_model
  return 0
}

cmd_end() {
  rm -f "$MARKER"
  log "end"
  load_model
}

cmd_keep() {
  if [ -f "$MARKER" ]; then
    if marker_is_live; then
      return 0
    fi
    log "stale marker (pid $(marker_pid), age $(marker_age)s), removing"
    rm -f "$MARKER"
  fi
  if is_loaded; then
    return 0
  fi
  log "keeper: $IDENTIFIER is not loaded and no image job holds the slot"
  load_model
}

cmd_status() {
  local st
  st=$(model_status)
  if [ -f "$MARKER" ]; then
    printf 'model=%s resident=%s marker=%s\n' "${st:-not-loaded}" "$MODEL_KEY" "$(cat "$MARKER")"
  else
    printf 'model=%s resident=%s marker=none\n' "${st:-not-loaded}" "$MODEL_KEY"
  fi
}

# Switch the resident model (the one the keeper keeps loaded). Used when the
# owner wants a different model than the default in the slot — e.g. a coding
# model for a session. Unloads what is loaded first: two models of this size on
# 32 GB is exactly the OOM the slot exists to prevent.
cmd_use() {
  local key="${1:-}" ctx="${2:-$DEFAULT_CONTEXT}" par="${3:-1}" ident="${4:-}"
  if [ -z "$key" ]; then
    echo "usage: gpu-slot.sh use <model-key> [context] [parallel] [identifier]" >&2
    return 64
  fi
  [ -n "$ident" ] || ident="$key"
  if marker_is_live; then
    log "refuse use $key: an image job holds the slot"
    echo "an image job holds the GPU slot; try again when it is done" >&2
    return 75
  fi
  unload_model
  printf '%s %s %s %s\n' "$key" "$ident" "$ctx" "$par" >"$RESIDENT_FILE"
  read_resident
  log "resident model -> $key (ident $IDENTIFIER, ctx $CONTEXT, parallel $PARALLEL)"
  load_model
}

# Back to the default resident model. The keeper keeps it from then on.
cmd_release() {
  if marker_is_live; then
    log "refuse release: an image job holds the slot"
    echo "an image job holds the GPU slot; try again when it is done" >&2
    return 75
  fi
  unload_model
  rm -f "$RESIDENT_FILE"
  read_resident
  log "resident model -> default $MODEL_KEY (ctx $CONTEXT, parallel $PARALLEL)"
  load_model
}

# Queue for local image jobs: one at a time, begin/end around the command.
job_lock_owner() { cat "$JOB_LOCK/pid" 2>/dev/null; }
job_lock_is_stale() {
  local owner
  owner=$(job_lock_owner)
  if [ -n "$owner" ]; then
    kill -0 "$owner" 2>/dev/null && return 1
    return 0
  fi
  # Lock without a pid: its owner died between mkdir and writing the pid.
  [ -n "$(find "$JOB_LOCK" -maxdepth 0 -mmin +2 2>/dev/null)" ]
}

cmd_run() {
  local engine="${1:-}" waited=0 rc
  [ $# -gt 0 ] && shift
  [ "${1:-}" = "--" ] && shift
  if [ -z "$engine" ] || [ $# -eq 0 ]; then
    echo "usage: gpu-slot.sh run <engine> -- <command...>" >&2
    return 64
  fi
  while :; do
    if mkdir "$JOB_LOCK" 2>/dev/null; then
      echo $$ >"$JOB_LOCK/pid"
      # An image-studio job uses begin/end without the lock: wait for it too.
      if marker_is_live; then
        rm -rf "$JOB_LOCK"
      else
        break
      fi
    elif job_lock_is_stale; then
      log "stale job lock (pid $(job_lock_owner)), removing"
      rm -rf "$JOB_LOCK"
      continue
    fi
    if [ "$waited" -ge "$WAIT_SECS" ]; then
      log "run $engine gave up after ${waited}s waiting for the GPU slot"
      echo "gpu-slot: GPU busy for ${waited}s (job lock pid $(job_lock_owner), marker $(marker_pid)); giving up" >&2
      return 75
    fi
    if [ $((waited % 60)) -eq 0 ]; then
      log "run $engine waiting for the GPU slot (job lock pid $(job_lock_owner), marker $(marker_pid))"
      echo "gpu-slot: waiting for the GPU slot, another image job is running..." >&2
    fi
    sleep "$POLL_SECS"
    waited=$((waited + POLL_SECS))
  done
  log "run $engine pid $$ got the slot after ${waited}s: $*"
  # Globals, not locals: the EXIT trap runs after this function has returned.
  RUN_HB=''
  RUN_CHILD=''
  # The command runs in the background and we `wait` for it: bash defers a
  # trap until a FOREGROUND child exits, so a killed run would otherwise keep
  # the slot until the job finished on its own. The signal goes to the job too.
  trap '[ -n "${RUN_CHILD:-}" ] && kill -TERM "$RUN_CHILD" 2>/dev/null; exit 130' INT
  trap '[ -n "${RUN_CHILD:-}" ] && kill -TERM "$RUN_CHILD" 2>/dev/null; exit 143' TERM HUP
  trap '[ -n "${RUN_HB:-}" ] && kill "$RUN_HB" 2>/dev/null; [ "$LOCK_HELD" = 1 ] && drop_load_lock; cmd_end; rm -rf "$JOB_LOCK"' EXIT
  GPU_SLOT_OWNER_PID=$$ cmd_begin "$engine"
  # Heartbeat: re-stamp the marker so a job longer than GPU_SLOT_MAX_SECS
  # is not mistaken for a stale one by the keeper.
  # Own fds closed, short sleeps: it must not hold the caller's pipe open,
  # and it must die promptly when killed.
  ( trap 'exit 0' TERM
    n=0
    while :; do
      sleep 5 & wait $!
      n=$((n + 5))
      if [ $((n % 60)) -eq 0 ] && [ -f "$MARKER" ]; then
        printf '%s %s %s\n' "$$" "$engine" "$(date +%s)" >"$MARKER"
      fi
    done ) </dev/null >/dev/null 2>&1 &
  RUN_HB=$!
  "$@" &
  RUN_CHILD=$!
  wait "$RUN_CHILD"
  rc=$?
  log "run $engine pid $$ finished rc=$rc"
  return "$rc"
}

case "${1:-}" in
  begin)   shift; cmd_begin "$@" ;;
  end)     cmd_end ;;
  keep)    cmd_keep ;;
  status)  cmd_status ;;
  use)     shift; cmd_use "$@" ;;
  release) cmd_release ;;
  run)     shift; cmd_run "$@"; exit $? ;;
  *) echo "usage: gpu-slot.sh begin <engine> | end | keep | status | use <model-key> [context] [parallel] [identifier] | release | run <engine> -- <command...>" >&2; exit 64 ;;
esac
