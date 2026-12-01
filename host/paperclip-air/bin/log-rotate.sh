#!/bin/bash
# ---------------------------------------------------------------------------
# log-rotate.sh — rotate the Air's launchd log files IN PLACE (GUL-2497).
#
#   bash log-rotate.sh                 # rotate what is due (this is the daemon)
#   bash log-rotate.sh --dry-run       # say what would rotate, touch nothing
#   bash log-rotate.sh --force         # rotate every non-empty *.log now
#   bash log-rotate.sh --status        # size, age, generations, due?
#   bash log-rotate.sh --self-test     # prove the semantics on a temp dir (CI)
#   bash log-rotate.sh --dir <path>    # another directory (tests, a restore)
#
# Tuning, by environment (the daemon uses the defaults):
#   LOG_ROTATE_MAX_BYTES=104857600     rotate at 100 MiB
#   LOG_ROTATE_STALE_SECONDS=72000     or when nothing has written for 20 h ...
#   LOG_ROTATE_MIN_STALE_BYTES=1048576 ... and the file is over 1 MiB
#   LOG_ROTATE_GENERATIONS=7           keep .0.gz ... .6.gz
#
# WHY copy + gzip + truncate, and never a rename:
# every file under ~/Library/Logs/homelab is a StandardOutPath/StandardErrorPath
# of a system LaunchDaemon (ADR-107). launchd opens it once, O_APPEND, and never
# reopens it. Rename the file — what newsyslog does — and the daemon keeps
# writing into the renamed inode: the live path stops growing, the rotated file
# grows forever, and `ls -lh` on the live file lies to you. macOS newsyslog has
# no copytruncate flag (FreeBSD's has `C`; Darwin's does not), so the copy is
# ours to write.
#
# Order, and why this order:
#   1. head -c <size> | gzip   — snapshot the live bytes straight into the new
#                                generation. No 2x disk copy of a 2 GB file.
#   2. gzip -t                 — a generation that does not read back is not a
#                                generation; abort with the live file untouched.
#   3. tail the delta          — whatever the daemon appended while gzipping
#                                goes on as a second gzip member (concatenated
#                                members are valid gzip). This shrinks the loss
#                                window from "gzip time" to "milliseconds".
#   4. shift generations       — drop .6.gz, .5->.6 ... .0->.1, install the new
#                                .0.gz. Done AFTER the gzip verifies, so a
#                                failure never costs you the oldest generation.
#   5. `: > file`              — truncate IN PLACE. Safe with O_APPEND: the next
#                                write goes to the end of the file, which is now
#                                0, so the same fd keeps logging into the live
#                                path. (A non-append writer left at offset N
#                                would leave a sparse hole; O_APPEND makes the
#                                offset irrelevant. This is the whole trick.)
#
# Residual loss: bytes written between step 3's read and step 5's truncate — a
# few milliseconds, one partial line. Logs, not a ledger. The run prints the
# live file's size after the truncate every time: if that number is not small,
# the truncate did not take and the next run says so again.
#
# Rotation rule: size >= 100 MiB, OR nothing written for 20 h and over 1 MiB.
# The 20 h rule is deliberately not "calendar day": a file nobody has touched
# since yesterday is stale whatever the clock says, and a calendar rule would
# chop a busy 30 MB log at midnight for no reason. Empty and never-written
# files are left alone — nine empty logs must not become nine empty .gz files.
#
# Install (person or agent, from a merged main checkout):
#   sudo ./bin/homelab-install-scheduled-jobs.sh
# Prove it:
#   sudo launchctl print system/com.gulasz101.log-rotate | head -20
#   tail -5 ~/Library/Logs/homelab/log-rotate.launchd.log
#   ls -lh ~/Library/Logs/homelab/paperclip.log*   # live small, .0.gz big
# ---------------------------------------------------------------------------
set -uo pipefail

LOG_DIR="${HOME:-/Users/paperclip}/Library/Logs/homelab"
MAX_BYTES="${LOG_ROTATE_MAX_BYTES:-104857600}"          # 100 MiB
STALE_SECONDS="${LOG_ROTATE_STALE_SECONDS:-72000}"      # 20 h
MIN_STALE_BYTES="${LOG_ROTATE_MIN_STALE_BYTES:-1048576}" # 1 MiB
GENERATIONS="${LOG_ROTATE_GENERATIONS:-7}"
PROG=$(basename "$0")

# macOS ships BSD stat, CI runs GNU. Pick once; both spellings are ugly.
if stat -c %s "$0" >/dev/null 2>&1; then STAT_FLAVOUR=gnu; else STAT_FLAVOUR=bsd; fi
fsize() { if [ "$STAT_FLAVOUR" = gnu ]; then stat -c %s "$1"; else stat -f %z "$1"; fi; }
fmtime() { if [ "$STAT_FLAVOUR" = gnu ]; then stat -c %Y "$1"; else stat -f %m "$1"; fi; }

say()  { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'FATAL: %s\n' "$*" >&2; exit 1; }

human() {
  awk -v b="${1:-0}" 'BEGIN{
    if      (b >= 1073741824) printf "%.1fG", b/1073741824;
    else if (b >= 1048576)    printf "%.1fM", b/1048576;
    else if (b >= 1024)       printf "%.0fK", b/1024;
    else                      printf "%dB", b }'
}

MODE=apply
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)     MODE=dry-run ;;
    --force)       MODE=force ;;
    --status)      MODE=status ;;
    --self-test)   MODE=self-test ;;
    --dir)         shift; [ $# -gt 0 ] || die "--dir needs a path"; LOG_DIR="$1" ;;
    -h|--help)     sed -n '2,62p' "$0"; exit 0 ;;
    *)             die "unknown argument: $1 (try --help)" ;;
  esac
  shift
done

# due <file> <size> <age-seconds> -> prints the reason, empty when not due.
due() {
  local f=$1 size=$2 age=$3
  if [ "$MODE" = force ]; then printf 'forced'; return; fi
  if [ "$size" -ge "$MAX_BYTES" ]; then printf 'size'; return; fi
  if [ "$age" -ge "$STALE_SECONDS" ] && [ "$size" -ge "$MIN_STALE_BYTES" ]; then
    printf 'stale'; return
  fi
  printf ''
}

generations_of() { # $1 = live file -> count of .N.gz siblings
  local n=0 i
  for ((i = 0; i < GENERATIONS; i++)); do [ -f "$1.$i.gz" ] && n=$((n + 1)); done
  printf '%s' "$n"
}

rotate_one() { # $1 = live file; returns 0 on rotation, 1 on refusal
  local f=$1 size0 size1 base gz_new i prev
  base=$(basename "$f")
  size0=$(fsize "$f") || { warn "$base: cannot stat"; return 1; }
  [ "${size0:-0}" -gt 0 ] || return 1
  gz_new="$f.0.gz.new"

  # 1. snapshot the live bytes into the new generation, streaming (no 2x disk).
  if ! head -c "$size0" "$f" 2>/dev/null | gzip -9 > "$gz_new" 2>/dev/null; then
    warn "$base: copy/gzip failed — live file untouched"; rm -f "$gz_new"; return 1
  fi
  # 2. a generation we cannot read back is not a generation.
  if [ ! -s "$gz_new" ] || ! gzip -t "$gz_new" 2>/dev/null; then
    warn "$base: gzip verification failed — live file untouched"; rm -f "$gz_new"; return 1
  fi
  # 3. the delta: what the daemon wrote while we were gzipping, as a second
  #    member. Bounded by one gzip pass, so it stays small.
  size1=$(fsize "$f") || size1=$size0
  if [ "${size1:-0}" -gt "$size0" ]; then
    if tail -c +"$((size0 + 1))" "$f" 2>/dev/null \
         | head -c "$((size1 - size0))" 2>/dev/null \
         | gzip -9 >> "$gz_new" 2>/dev/null; then
      gzip -t "$gz_new" 2>/dev/null || {
        warn "$base: delta member corrupted the generation — live file untouched"
        rm -f "$gz_new"; return 1; }
    else
      warn "$base: delta copy failed — continuing, that tail is in the log only"
    fi
  fi
  # 4. shift the generations, oldest out, then install the new .0.gz. Done after
  #    the verification above: a failed gzip must never cost the oldest copy.
  i=$((GENERATIONS - 1))
  rm -f "$f.$i.gz"
  while [ "$i" -gt 0 ]; do
    prev=$((i - 1))
    [ -f "$f.$prev.gz" ] && mv -f "$f.$prev.gz" "$f.$i.gz"
    i=$prev
  done
  mv -f "$gz_new" "$f.0.gz" || { warn "$base: could not install .0.gz"; return 1; }
  # 5. truncate in place. This is the line the whole script exists for.
  if ! : > "$f" 2>/dev/null; then
    warn "$base: could NOT truncate in place — rotated copy is .0.gz, live file still full"
    return 1
  fi
  say "rotated $base $(human "$size0") -> $base.0.gz$( [ "${size1:-0}" -gt "$size0" ] && printf ' (+%s late)' "$(human "$((size1 - size0))")" )"
  say "        live now $(human "$(fsize "$f")"), generations $(generations_of "$f")/$GENERATIONS"
  return 0
}

do_status() {
  local f size age n d
  [ -d "$LOG_DIR" ] || die "no such directory: $LOG_DIR"
  say "directory: $LOG_DIR   (max $(human "$MAX_BYTES"), stale after $((STALE_SECONDS / 3600))h, keep $GENERATIONS)"
  printf '%-52s %10s %8s %5s  %s\n' file size age_h gens due
  local now; now=$(date +%s)
  for f in "$LOG_DIR"/*.log; do
    [ -f "$f" ] || [ -L "$f" ] || continue
    size=$(fsize "$f") || continue
    age=$(( now - $(fmtime "$f") ))
    n=$(generations_of "$f")
    d=$(due "$f" "$size" "$age")
    printf '%-52s %10s %8s %5s  %s\n' "$(basename "$f")" "$(human "$size")" "$((age / 3600))" "$n" "${d:--}"
  done
  say ""
  say "rotated total: $(find "$LOG_DIR" -maxdepth 1 -name '*.gz' 2>/dev/null | wc -l | tr -d ' ') generation files"
}

do_apply() {
  local f size age why rotated=0 skipped=0 blocked=0 now
  [ -d "$LOG_DIR" ] || die "no such directory: $LOG_DIR"
  now=$(date +%s)
  for f in "$LOG_DIR"/*.log; do
    [ -e "$f" ] || continue
    [ -L "$f" ] && continue                      # a symlink is somebody's pointer, not a log
    size=$(fsize "$f") || continue
    [ "$size" -gt 0 ] || { skipped=$((skipped + 1)); continue; }
    age=$(( now - $(fmtime "$f") ))
    why=$(due "$f" "$size" "$age")
    [ -n "$why" ] || { skipped=$((skipped + 1)); continue; }
    if [ ! -w "$f" ]; then
      # root-owned leftovers from a past one-off run. Report, never fail: one
      # unwritable file must not stop the rotation of the other twenty.
      warn "$(basename "$f") $(human "$size") is not writable by $(id -un) — skipped (rotate it as root by hand, then chown it to the appliance user)"
      blocked=$((blocked + 1)); continue
    fi
    if [ "$MODE" = dry-run ]; then
      say "would rotate $(basename "$f") $(human "$size") ($why)"
      rotated=$((rotated + 1)); continue
    fi
    rotate_one "$f" && rotated=$((rotated + 1))
  done
  say "log-rotate: $MODE — $rotated rotated, $skipped not due/empty, $blocked unwritable in $LOG_DIR"
  return 0
}

# ---- self-test: the semantics, on a temp dir, with a writer holding O_APPEND --
# Runs on Linux CI and on the Air. This is the test the issue asked for: the
# live file must grow again after the rotation and the .0.gz must not.
ST_TD=""
ST_WRITER=""
st_cleanup() {
  [ -n "$ST_WRITER" ] && kill "$ST_WRITER" 2>/dev/null
  [ -n "$ST_TD" ] && rm -rf "$ST_TD" 2>/dev/null
  return 0
}

self_test() {
  local fails=0 before live gz_after live_now base have dry_before td
  td=$(mktemp -d 2>/dev/null) || die "mktemp failed"
  ST_TD=$td
  trap st_cleanup EXIT
  assert() { if eval "$1"; then say "  ok   $2"; else say "  FAIL $2"; fails=$((fails + 1)); fi; }

  say "self-test in $td"

  # 1. a writer with a long-lived O_APPEND fd — exactly like launchd. >> opens
  #    with O_APPEND and bash keeps the fd for the whole loop, forever.
  : > "$td/svc.log"
  (
    i=0
    while :; do
      printf 'line %04d padding-padding-padding-padding-padding\n' "$i" >> "$td/svc.log"
      i=$((i + 1))
      sleep 0.02
    done
  ) &
  ST_WRITER=$!
  sleep 0.5
  before=$(fsize "$td/svc.log")
  assert "[ '$before' -gt 100 ]" "writer filled the live file ($(human "$before"))"

  LOG_ROTATE_MAX_BYTES=64 bash "$0" --dir "$td" >/dev/null 2>&1
  assert "[ -f '$td/svc.log.0.gz' ]" "created svc.log.0.gz"
  assert "gzip -t '$td/svc.log.0.gz' 2>/dev/null" ".0.gz is a valid gzip"
  assert "gunzip -c '$td/svc.log.0.gz' 2>/dev/null | grep -q '^line 0000 '" ".0.gz starts at the beginning of the log"
  live=$(fsize "$td/svc.log")
  assert "[ '$live' -lt '$before' ]" "live file shrank after rotation ($(human "$before") -> $(human "$live"))"
  gz_after=$(fsize "$td/svc.log.0.gz")
  sleep 0.5
  live_now=$(fsize "$td/svc.log")
  assert "[ '$live_now' -gt '$live' ]" "the OPEN fd kept writing to the live path ($(human "$live") -> $(human "$live_now"))"
  assert "[ '$(fsize "$td/svc.log.0.gz")' -eq '$gz_after' ]" "the .0.gz did not grow after the rotation"
  kill "$ST_WRITER" 2>/dev/null; wait "$ST_WRITER" 2>/dev/null; ST_WRITER=""

  # 2. the generation cap: nine rotations leave exactly GENERATIONS files.
  : > "$td/cap.log"
  base=0
  while [ "$base" -lt 900 ]; do
    printf 'cap line %03d xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx\n' "$base" >> "$td/cap.log"
    base=$((base + 1))
  done
  base=0
  while [ "$base" -lt 9 ]; do
    bash "$0" --dir "$td" --force >/dev/null 2>&1
    printf 'cap line again %03d yyyyyyyyyyyyyyyyyyyyyyyyyy\n' "$base" >> "$td/cap.log"
    base=$((base + 1))
  done
  bash "$0" --dir "$td" --force >/dev/null 2>&1
  local have; have=$(find "$td" -maxdepth 1 -name 'cap.log.[0-9].gz' | wc -l | tr -d ' ')
  assert "[ '$have' -eq '$GENERATIONS' ]" "kept $GENERATIONS generations of cap.log (found $have)"
  assert "[ ! -f '$td/cap.log.$GENERATIONS.gz' ]" "no generation beyond .$((GENERATIONS - 1)).gz"

  # 3. the stale rule: an old 2 MiB file rotates without --force, a fresh one
  #    does not, and non-*.log files are never touched.
  dd if=/dev/zero of="$td/stale.log" bs=1024 count=2048 2>/dev/null
  touch -t 202001010000 "$td/stale.log"
  : > "$td/fresh.log"; printf 'fresh\n' >> "$td/fresh.log"
  : > "$td/data.jsonl"; printf '{}\n' >> "$td/data.jsonl"
  bash "$0" --dir "$td" >/dev/null 2>&1
  assert "[ -f '$td/stale.log.0.gz' ]" "stale 2 MiB log rotated on the age rule"
  assert "[ ! -f '$td/fresh.log.0.gz' ]" "a fresh small log was left alone"
  assert "[ ! -f '$td/data.jsonl.0.gz' ]" "*.jsonl is not a log and was not rotated"

  # 4. --dry-run must not touch anything.
  printf 'more\n' >> "$td/fresh.log"
  local dry_before; dry_before=$(fsize "$td/fresh.log")
  bash "$0" --dir "$td" --force --dry-run >/dev/null 2>&1
  assert "[ '$(fsize "$td/fresh.log")' -eq '$dry_before' ]" "--dry-run left the live file alone"

  if [ "$fails" -eq 0 ]; then
    say "self-test: PASS"
    return 0
  fi
  say "self-test: FAIL ($fails assertion(s))"
  return 1
}

case "$MODE" in
  dry-run|force|apply) do_apply ;;
  status)              do_status ;;
  self-test)           self_test ;;
esac
