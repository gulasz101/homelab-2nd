#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2498: the Paperclip DB dumps existed only on the Air. If that SSD died the
# whole board (every GUL issue, comment and run) died with it — vault-backup.sh
# shipped the vault, image-studio and the agent rules, but not the dumps.
#
# What this proves (portable: Linux CI and the Air's bash 3.2):
#   1. paperclip_db_newest picks the newest paperclip-*.sql.gz by name and
#      ignores everything else in the directory;
#   2. paperclip_db_prune_local keeps the newest N, reports the rest, deletes
#      nothing in dry mode, and never drops the newest file even at KEEP=1;
#   3. paperclip_db_backup_state alerts past 36 h and treats a "fail" line as
#      not-ok; vault_backup_state still uses its own 26 h line (no regression);
#   4. vault-backup.sh ships the dump under its own tag, and only prunes local
#      dumps when that copy succeeded;
#   5. watchdog check 5d exists, calls the helper and has its own alert key.
# ---------------------------------------------------------------------------
set -uo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
BIN="$HERE/bin"
RC=0
fail() { printf 'FAIL: %s\n' "$*"; RC=1; }
ok()   { printf 'ok:   %s\n' "$*"; }

WORK=$(mktemp -d "${TMPDIR:-/tmp}/gul2498.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

# shellcheck source=../bin/homelab-lib.sh
. "$BIN/homelab-lib.sh"

iso() { python3 -c 'import sys,datetime; print(datetime.datetime.fromtimestamp(int(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))' "$1"; }
NOW=$(date +%s)
D="$WORK/backups"
mkdir -p "$D"

# ---- 1. newest dump ---------------------------------------------------------
for f in paperclip-20261128-093135 paperclip-20261129-093134 paperclip-20261130-093133; do
  : >"$D/$f.sql.gz"
done
: >"$D/notes.txt"
: >"$D/paperclip-20261130-093133.sql.gz.tmp"
: >"$D/hermes-state-20261130.db"
got=$(paperclip_db_newest "$D")
[ "$got" = "$D/paperclip-20261130-093133.sql.gz" ] && ok "newest dump picked" || fail "newest gave '$got'"
got=$(paperclip_db_newest "$WORK/none")
[ -z "$got" ] && ok "no dumps -> empty" || fail "missing dir gave '$got'"

# ---- 2. local retention -----------------------------------------------------
for d in 22 23 24 25 26; do : >"$D/paperclip-202611${d}-090000.sql.gz"; done
# now: 8 dumps total (3 above + 5) + leftovers that must be ignored
out=$(paperclip_db_prune_local "$D" 7 1)
n_del=$(printf '%s\n' "$out" | grep -c '^would-delete ')
n_files=$(ls -1 "$D"/paperclip-*.sql.gz | wc -l | tr -d ' ')
[ "$n_del" = "1" ] && ok "dry run reports 1 deletion" || fail "dry run reported $n_del"
[ "$n_files" = "8" ] && ok "dry run deletes nothing" || fail "dry run left $n_files files (expected 8)"

out=$(paperclip_db_prune_local "$D" 7 0)
n_del=$(printf '%s\n' "$out" | grep -c '^deleted ')
n_files=$(ls -1 "$D"/paperclip-*.sql.gz | wc -l | tr -d ' ')
[ "$n_del" = "1" ] && ok "real run deletes 1" || fail "real run deleted $n_del"
[ "$n_files" = "7" ] && ok "7 dumps kept" || fail "kept $n_files dumps (expected 7)"
[ -f "$D/paperclip-20261130-093133.sql.gz" ] && ok "newest dump survived retention" || fail "retention deleted the newest dump"
[ -f "$D/paperclip-20261122-090000.sql.gz" ] && fail "oldest dump should be gone" || ok "oldest dump removed"

paperclip_db_prune_local "$D" 1 0 >/dev/null
[ -f "$D/paperclip-20261130-093133.sql.gz" ] && ok "KEEP=1 still keeps the newest" || fail "KEEP=1 dropped the newest"
[ "$(ls -1 "$D"/paperclip-*.sql.gz | wc -l | tr -d ' ')" = "1" ] && ok "KEEP=1 leaves one file" || fail "KEEP=1 left more than one"

# ---- 3. freshness -----------------------------------------------------------
S="$WORK/last-db-run"
printf '%s ok 91c70231 paperclip-20261129-093134.sql.gz\n' "$(iso $((NOW - 3600)))" >"$S"
got=$(paperclip_db_backup_state "$S" "$NOW"); [ "$got" = "ok 1" ] && ok "1 h old -> ok" || fail "1 h old gave '$got'"

printf '%s ok 91c70231 paperclip-20261129-093134.sql.gz\n' "$(iso $((NOW - 40*3600)))" >"$S"
got=$(paperclip_db_backup_state "$S" "$NOW"); case "$got" in "stale 40 "*) ok "40 h old -> stale" ;; *) fail "40 h old gave '$got'" ;; esac

# 30 h is inside the 36 h line but past the vault's 26 h one: the two helpers
# must not share a threshold.
printf '%s ok 91c70231 paperclip-20261129-093134.sql.gz\n' "$(iso $((NOW - 30*3600)))" >"$S"
got=$(paperclip_db_backup_state "$S" "$NOW"); [ "$got" = "ok 30" ] && ok "30 h old -> ok for the DB (36 h line)" || fail "30 h old gave '$got'"
got=$(vault_backup_state "$S" "$NOW"); case "$got" in "stale 30 "*) ok "30 h old -> stale for the vault (26 h line)" ;; *) fail "vault 30 h gave '$got'" ;; esac

# a fail line is never "ok", however fresh
printf '%s fail restic-backup paperclip-20261130-093133.sql.gz\n' "$(iso $((NOW - 60)))" >"$S"
got=$(paperclip_db_backup_state "$S" "$NOW"); case "$got" in unreadable*) ok "fail line -> not ok" ;; *) fail "fail line gave '$got'" ;; esac

got=$(paperclip_db_backup_state "$WORK/nope" "$NOW"); [ "$got" = "missing" ] && ok "no status file -> missing" || fail "missing file gave '$got'"

# ---- 4. the script actually does it ----------------------------------------
V="$BIN/vault-backup.sh"
grep -q -- '--tag paperclip-db' "$V" && ok "vault-backup.sh ships the dump with its own tag" || fail "vault-backup.sh has no paperclip-db snapshot"
grep -q 'paperclip_db_newest "\$PAPERCLIP_DB_DIR"' "$V" && ok "vault-backup.sh backs up the newest existing dump" || fail "vault-backup.sh does not use paperclip_db_newest"
grep -q 'gzip -t "\$dump"' "$V" && ok "vault-backup.sh refuses a corrupt dump" || fail "vault-backup.sh ships without gzip -t"
grep -q -- '--tag paperclip-db --keep-daily 7 --keep-weekly 4' "$V" && ok "restic retention covers the paperclip-db tag" || fail "no forget policy for paperclip-db"
grep -q 'last-db-run' "$V" && ok "vault-backup.sh writes last-db-run" || fail "no last-db-run status file"
# the local prune must sit behind the offsite result, never before it
awk '/^elif \[ "\$db_rc" -eq 0 \]; then/{f=1} /paperclip_db_prune_local "\$PAPERCLIP_DB_DIR" "\$PAPERCLIP_DB_KEEP" 0/{if(f) print "ok"} ' "$V" | grep -q ok \
  && ok "local prune only after a successful offsite copy" || fail "local prune is not gated on db_rc"

# ---- 5. watchdog ------------------------------------------------------------
W="$BIN/hermes-memory-watchdog.sh"
grep -q 'paperclip_db_backup_state "\${DB_STATUS}"' "$W" && ok "watchdog check 5d calls paperclip_db_backup_state" || fail "check 5d does not call the helper"
grep -q 'maybe_alert "paperclip-db-backup-stale"' "$W" && ok "check 5d has its own alert key" || fail "check 5d has no alert key"

exit "$RC"
