#!/bin/bash
# ---------------------------------------------------------------------------
# gpu-slot-check.sh — behaviour test for host/m1max/bin/gpu-slot.sh (GUL-1431).
#
# Runs the real script against a fake `launchctl` and `curl` that keep the
# running llama-server in a file, so it works in CI with no Mac. What it proves:
#   1. begin unloads the model, end loads it back, exactly one instance
#   2. begin waits for a generating model to go idle (drain), and still
#      unloads when the drain times out (images win)
#   3. keep does nothing while a live image job holds the slot
#   4. keep clears a stale marker (dead PID) and reloads the model
#   5. keep reloads after a reboot (nothing loaded, no marker)
#   6. two loads at once never create a second instance
#   7. use switches the resident model, keep then keeps that one loaded
#   8. release loads the default back and drops the switch
#   9. use refuses while an image job holds the slot
#  10. bash 3.2 parses it, no bash-4-only constructs
#  11. run: begin/command/end, exit code passed through, model back after
#  12. run: two jobs at once never overlap (the second waits for the first)
#  13. run: waits while an image-studio job (begin/end, no lock) holds the slot
#  14. run: a stale job lock (dead owner) is cleared
#  15. run: end still runs when the job is killed
#      (the fake launchctl keeps a 2 s teardown window after bootout, in which
#      bootstrap fails with 5 like the real one, so every end/use/release here
#      also proves the retry)
#  16. llama-chat.sh: default model with its mmproj, resident file wins,
#      a missing model exits 78 (launchd does not crash-loop on success codes)
#
# Exit 0 = all good. Exit 1 = at least one check failed.
# ---------------------------------------------------------------------------
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
TARGET="$HERE/bin/gpu-slot.sh"
RC=0
pass() { printf 'ok:   %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*"; RC=1; }

[ -f "$TARGET" ] || { printf 'FAIL: %s is missing\n' "$TARGET"; exit 1; }

if bash -n "$TARGET" 2>/dev/null; then pass "bash -n"; else fail "bash -n rejected the script"; fi
BASH4=$(awk '{ if ($0 !~ /^[[:space:]]*#/ && $0 ~ /declare -A|mapfile|readarray|\$\{[A-Za-z_]+(,,|\^\^)/) print FNR": "$0 }' "$TARGET")
[ -z "$BASH4" ] && pass "no bash-4-only constructs" || fail "bash-4-only syntax: $BASH4"

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

# Fake launchctl + curl (GUL-2643: llama-server under launchd, not LM Studio).
# State file: one line per running server, "alias status". `bootstrap` starts
# one after a second (a window for races) and, like launchd, refuses a label
# that is already loaded; the alias comes from the resident file like the real
# llama-chat.sh. `bootout` stops it. curl answers /slots from the state file.
cat >"$WORK/launchctl" <<'FAKE'
#!/bin/bash
S="$FAKE_STATE"; touch "$S"
# Like launchd, bootout returns at once but the job lingers for a moment
# ($S.teardown): print still finds it, and bootstrap fails with 5.
if [ -f "$S.teardown" ] && [ $(( $(date +%s) - $(cat "$S.teardown") )) -ge 2 ]; then rm -f "$S.teardown"; fi
case "$1" in
  print) { grep -q . "$S" || [ -f "$S.teardown" ]; } && exit 0; exit 113 ;;
  bootstrap)
    [ -f "$S.teardown" ] && { echo "Bootstrap failed: 5: Input/output error" >&2; exit 5; }
    ( set -o noclobber; : >"$S.booting" ) 2>/dev/null || exit 37
    if grep -q . "$S"; then rm -f "$S.booting"; exit 37; fi
    sleep 1
    k='' a=''
    [ -f "$GPU_SLOT_STATE_DIR/resident" ] && read -r k a _ <"$GPU_SLOT_STATE_DIR/resident"
    echo "${a:-${k:-$GPU_SLOT_MODEL_KEY}} idle" >>"$S"; rm -f "$S.booting"
    echo "load" >>"$S.calls" ;;
  kickstart) exit 113 ;;
  bootout) grep -q . "$S" && date +%s >"$S.teardown"; : >"$S"; echo "unload" >>"$S.calls" ;;
esac
FAKE
cat >"$WORK/curl" <<'FAKE'
#!/bin/bash
S="$FAKE_STATE"; touch "$S"
line=$(head -n 1 "$S")
[ -n "$line" ] || { printf '\n000'; exit 7; }
case "$line" in
  *generating) printf '[{"id":0,"is_processing":true}]\n200' ;;
  *) printf '[{"id":0,"is_processing":false}]\n200' ;;
esac
FAKE
chmod +x "$WORK/launchctl" "$WORK/curl"

export LAUNCHCTL="$WORK/launchctl" CURL="$WORK/curl" FAKE_STATE="$WORK/state" \
  GPU_SLOT_STATE_DIR="$WORK/slot" GPU_SLOT_LOG="$WORK/slot.log" LAUNCH_DOMAIN="gui/501" \
  GPU_SLOT_MODEL_KEY="saluki-27b" GPU_SLOT_POLL_SECS=1 GPU_SLOT_DRAIN_SECS=3 GPU_SLOT_LOAD_WAIT_SECS=10
mkdir -p "$WORK/slot"
S="$WORK/state"
slot() { bash "$TARGET" "$@"; }
instances() { grep -c . "$S" 2>/dev/null || true; }

# 1. begin/end round trip
echo "saluki-27b idle" >"$S"
GPU_SLOT_OWNER_PID=$$ slot begin ideogram4
[ "$(instances)" = "0" ] && pass "begin unloads the model" || fail "begin left $(instances) instance(s) loaded"
[ -f "$WORK/slot/image-job" ] && pass "begin writes the marker" || fail "begin wrote no marker"
slot end
[ "$(instances)" = "1" ] && pass "end loads exactly one instance" || fail "end left $(instances) instance(s)"
[ ! -f "$WORK/slot/image-job" ] && pass "end removes the marker" || fail "end left the marker"

# 2a. drain: generating -> idle within the window
echo "saluki-27b generating" >"$S"
( sleep 2; echo "saluki-27b idle" >"$S" ) &
t0=$(date +%s)
GPU_SLOT_OWNER_PID=$$ GPU_SLOT_DRAIN_SECS=20 slot begin flux2-klein
t1=$(date +%s); wait
if [ $((t1 - t0)) -ge 2 ] && [ "$(instances)" = "0" ]; then
  pass "begin waits for the running request, then unloads"
else
  fail "drain did not wait (took $((t1 - t0))s, $(instances) loaded)"
fi
slot end >/dev/null

# 2b. drain timeout: still generating, images win
echo "saluki-27b generating" >"$S"
GPU_SLOT_OWNER_PID=$$ slot begin ideogram4
[ "$(instances)" = "0" ] && pass "drain timeout still unloads (images win)" || fail "drain timeout kept the model loaded"
grep -q "drain timed out" "$WORK/slot.log" && pass "drain timeout is logged" || fail "drain timeout not logged"

# 3. keep respects a live image job
: >"$S.calls"
slot keep
[ "$(instances)" = "0" ] && [ ! -s "$S.calls" ] && pass "keep leaves the slot to a live image job" \
  || fail "keep loaded the model during a live image job"

# 4. stale marker: owner PID is dead
# A child that exits on its own: killing a forked child can run this shell's
# EXIT trap in it before exec and delete $WORK.
( trap - EXIT; exit 0 ) & dead=$!; wait "$dead" 2>/dev/null
printf '%s ideogram4 %s\n' "$dead" "$(date +%s)" >"$WORK/slot/image-job"
slot keep
[ "$(instances)" = "1" ] && [ ! -f "$WORK/slot/image-job" ] && pass "keep clears a stale marker and reloads" \
  || fail "keep did not recover from a stale marker"

# 4b. marker older than GPU_SLOT_MAX_SECS with a live PID is stale too
: >"$S"
printf '%s ideogram4 %s\n' "$$" "$(( $(date +%s) - 7200 ))" >"$WORK/slot/image-job"
GPU_SLOT_MAX_SECS=3600 slot keep
[ "$(instances)" = "1" ] && pass "keep treats a 2-hour-old marker as stale" || fail "keep trusted a 2-hour-old marker"

# 5. after a reboot: nothing loaded, no marker
: >"$S"; rm -f "$WORK/slot/image-job"
slot keep
[ "$(instances)" = "1" ] && pass "keep loads the model after a reboot" || fail "keep did not load after a reboot"

# 6. two loads at once -> still one instance
: >"$S"
slot keep & slot end & wait
[ "$(instances)" = "1" ] && pass "two concurrent loads give one instance" \
  || fail "concurrent loads gave $(instances) instances: $(cat "$S" | tr '\n' ';')"

# 7. use switches the resident model, and the keeper then keeps THAT one loaded
: >"$S"
slot use flint 65536 1
[ "$(instances)" = "1" ] && grep -q "^flint " "$S" && pass "use loads the new resident model" \
  || fail "use left $(instances) instance(s): $(tr '\n' ';' <"$S")"
: >"$S.calls"
slot keep
grep -q "load" "$S.calls" 2>/dev/null && fail "keep reloaded although the resident model was up" \
  || pass "keep leaves a switched resident model alone"
: >"$S"
slot keep
grep -q "^flint " "$S" && pass "keep loads the switched model, not the default" \
  || fail "keep loaded $(tr '\n' ';' <"$S") instead of flint"
grep -q "flint" "$WORK/slot/resident" && pass "use records the resident model" || fail "use wrote no resident file"

# 8. release returns to the default
slot release
[ "$(instances)" = "1" ] && grep -q "^saluki-27b " "$S" && pass "release loads the default back" \
  || fail "release left $(instances) instance(s): $(tr '\n' ';' <"$S")"
[ ! -f "$WORK/slot/resident" ] && pass "release removes the resident file" || fail "release left the resident file"

# 9. use refuses while a live image job holds the slot
printf '%s ideogram4 %s\n' "$$" "$(date +%s)" >"$WORK/slot/image-job"
: >"$S"
slot use flint >/dev/null 2>&1; rc=$?
[ "$rc" = "75" ] && [ "$(instances)" = "0" ] && pass "use refuses while an image job holds the slot" \
  || fail "use during an image job: rc=$rc, $(instances) instance(s) loaded"
rm -f "$WORK/slot/image-job"

# 11. run: round trip, exit code passes through, model back afterwards
: >"$S"; echo "saluki-27b idle" >"$S"; rm -rf "$WORK/slot/job.lock" "$WORK/slot/image-job"
slot run flux2-klein -- bash -c "[ -f '$WORK/slot/image-job' ] && [ \$(grep -c . '$S' || true) = 0 ] && exit 7"; rc=$?
[ "$rc" = "7" ] && pass "run holds the slot (marker set, model unloaded) and passes the exit code" \
  || fail "run: command saw the wrong slot state or rc ($rc)"
[ "$(instances)" = "1" ] && [ ! -f "$WORK/slot/image-job" ] && [ ! -d "$WORK/slot/job.lock" ] \
  && pass "run ends: model reloaded, marker and lock gone" || fail "run left state: $(instances) loaded, $(ls "$WORK/slot")"

# 12. run: two jobs at once are serialised
J="$WORK/jobs.log"; : >"$J"
job() { echo "start $1" >>"$J"; sleep 2; echo "stop $1" >>"$J"; }
export -f job; export J
slot run flux2-klein -- bash -c 'job A' & a=$!
sleep 0.5
slot run flux2-klein -- bash -c 'job B' & b=$!
wait "$a" "$b"
order=$(tr '\n' ',' <"$J")
case "$order" in
  "start A,stop A,start B,stop B,"|"start B,stop B,start A,stop A,") pass "two run jobs do not overlap ($order)" ;;
  *) fail "run jobs overlapped: $order" ;;
esac
[ "$(instances)" = "1" ] && pass "after two queued jobs exactly one instance is loaded" || fail "after two jobs: $(instances) instance(s)"

# 13. run waits for a live image-studio marker (begin without the lock)
printf '%s ideogram4 %s\n' "$$" "$(date +%s)" >"$WORK/slot/image-job"
( sleep 2; rm -f "$WORK/slot/image-job" ) &
t0=$(date +%s)
slot run flux2-klein -- true
t1=$(date +%s); wait
[ $((t1 - t0)) -ge 2 ] && pass "run waits for an image-studio job to finish" || fail "run did not wait for the image-studio marker ($((t1 - t0))s)"

# 13b. run gives up with 75 after GPU_SLOT_WAIT_SECS
printf '%s ideogram4 %s\n' "$$" "$(date +%s)" >"$WORK/slot/image-job"
GPU_SLOT_WAIT_SECS=2 slot run flux2-klein -- true 2>/dev/null; rc=$?
[ "$rc" = "75" ] && pass "run gives up with 75 when the slot stays busy" || fail "run busy timeout rc=$rc"
rm -f "$WORK/slot/image-job"

# 14. stale job lock: owner is dead
( trap - EXIT; exit 0 ) & dead=$!; wait "$dead" 2>/dev/null
mkdir -p "$WORK/slot/job.lock"; echo "$dead" >"$WORK/slot/job.lock/pid"
GPU_SLOT_WAIT_SECS=5 slot run flux2-klein -- true; rc=$?
[ "$rc" = "0" ] && grep -q "stale job lock" "$WORK/slot.log" && pass "run clears a stale job lock" || fail "stale job lock not cleared (rc=$rc)"

# 15. killed job: end still runs
: >"$S"; echo "saluki-27b idle" >"$S"
# Start the script itself, not via slot(): $! must be gpu-slot.sh, not a subshell.
bash "$TARGET" run flux2-klein -- sleep 30 & r=$!
sleep 2; kill -TERM "$r"; wait "$r" 2>/dev/null
sleep 2
[ "$(instances)" = "1" ] && [ ! -f "$WORK/slot/image-job" ] && [ ! -d "$WORK/slot/job.lock" ] \
  && pass "a killed run still ends the slot" || fail "killed run left: $(instances) loaded, $(ls "$WORK/slot")"

# 16. llama-chat.sh launcher
CHAT="$HERE/bin/llama-chat.sh"
M="$WORK/models"; mkdir -p "$M"
# Qwen4 (GUL-2877) is a directory; the old flat Qwen3.6 layout must keep working.
Q="$M/qwen4-35b-a3b"
mkdir -p "$Q"
: >"$Q/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
: >"$Q/engram.gguf_file"; : >"$Q/mtp.gguf"; : >"$Q/mmproj.gguf"
: >"$M/qwen3.6-35b-a3b.gguf"; : >"$M/qwen3.6-35b-a3b.mmproj.gguf"; : >"$M/flint.gguf"
rm -f "$WORK/slot/resident"
out=$(LLAMA_SERVER=echo LLAMA_MODELS_DIR="$M" bash "$CHAT" | tail -n 1)
case "$out" in
  *"-m $Q/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf -a qwen4-35b-a3b -c 65536 -np 2 --kv-unified"*" -ctk q8_0 -ctv q8_0 "*)
    case "$out" in
      *"--ple $Q/engram.gguf_file --load-mode mmap --lazy-mode on"*) : ;;
      *) fail "llama-chat default lost the engram/lazy flags: $out";;
    esac
    case "$out" in
      *"-md $Q/mtp.gguf --spec-type draft-mtp --spec-draft-n-max 2"*) : ;;
      *) fail "llama-chat default lost the MTP draft flags: $out";;
    esac
    case "$out" in
      *"--port 1234"*) : ;;
      *) fail "llama-chat default lost the port: $out";;
    esac
    case "$out" in
      *"--mmproj $Q/mmproj.gguf") pass "llama-chat runs the default qwen4 dir model with engram, MTP and vision" ;;
      *) fail "llama-chat default vision: $out";;
    esac ;;
  *) fail "llama-chat default args: $out" ;;
esac
echo "qwen3.6-35b-a3b qwen3.6 131072 3" >"$WORK/slot/resident"
out=$(LLAMA_SERVER=echo LLAMA_MODELS_DIR="$M" bash "$CHAT" | tail -n 1)
case "$out" in
  *"-m $M/qwen3.6-35b-a3b.gguf -a qwen3.6 -c 131072 -np 3 --kv-unified"*"--mmproj $M/qwen3.6-35b-a3b.mmproj.gguf") pass "llama-chat still runs a flat model from the resident file" ;;
  *) fail "llama-chat flat/resident args: $out" ;;
esac
echo "flint flint 65536 1" >"$WORK/slot/resident"
out=$(LLAMA_SERVER=echo LLAMA_MODELS_DIR="$M" bash "$CHAT" | tail -n 1)
case "$out" in
  *"-m $M/flint.gguf -a flint -c 65536 -np 1 "*) case "$out" in *mmproj*|*--ple*) fail "llama-chat added flags flint does not have: $out" ;; *) pass "llama-chat follows the resident file" ;; esac ;;
  *) fail "llama-chat resident args: $out" ;;
esac
echo "nope nope 1 1" >"$WORK/slot/resident"
LLAMA_SERVER=echo LLAMA_MODELS_DIR="$M" bash "$CHAT" >/dev/null 2>&1; rc=$?
[ "$rc" = "78" ] && pass "llama-chat exits 78 on a missing model" || fail "llama-chat missing model rc=$rc"
rm -f "$WORK/slot/resident"

exit "$RC"
