#!/bin/bash
# ---------------------------------------------------------------------------
# vault-backup.sh — restic backup of the Obsidian vault and ~/image-studio to
# OMV MinIO (bucket paperclip-backups), run nightly by launchd in the system
# domain (ADR-107). Same shape as hermes-state-backup.sh: system LaunchDaemon,
# UserName=paperclip, HOME set, endpoint is the 127.0.0.1:9000 loopback relay
# (ADR-079 — a launchd-spawned binary may not open LAN sockets directly).
#
# Why restic and not rsync/Syncthing: the vault was the largest unprotected
# asset on the Air. Syncthing between the two Macs is a COPY, not a backup —
# one `rm` propagates. Restic gives encrypted, deduplicated, versioned
# snapshots on the only durable store, plus `restic check` and a restore drill
# (docs/adr/pending/vault-and-image-studio-backups-restic-to-omv.md).
#
#   vault-backup.sh                 # backup both trees, forget+check policy
#   vault-backup.sh --dry-run       # show what would be sent, touch nothing
#   vault-backup.sh --verify-only   # check repo, no backup
#
# Since GUL-2498 it also ships the newest Paperclip DB dump
# (~/.paperclip/instances/default/data/backups/paperclip-*.sql.gz, ~330 MB, written
# daily ~09:33) under the restic tag paperclip-db, keeps the newest 7 dumps on the
# Air, and writes ~/.config/vault-backup/last-db-run for the watchdog. The board
# used to exist on this one SSD only.
#
# Credentials live in ~/.config/vault-backup/minio.env (0600, host-only, never
# in the repo): MINIO_ENDPOINT, MINIO_BUCKET, MINIO_ACCESS_KEY, MINIO_SECRET_KEY,
# RESTIC_PASSWORD.
# ---------------------------------------------------------------------------
set -uo pipefail

ENV_FILE="${VAULT_BACKUP_ENV:-$HOME/.config/vault-backup/minio.env}"
VAULT_DIR="${VAULT_BACKUP_VAULT:-$HOME/vault}"
STUDIO_DIR="${VAULT_BACKUP_STUDIO:-$HOME/image-studio}"
PAPERCLIP_DB_DIR="${PAPERCLIP_DB_DIR:-$HOME/.paperclip/instances/default/data/backups}"
PAPERCLIP_DB_KEEP="${PAPERCLIP_DB_KEEP:-7}"
LOG_DIR="$HOME/Library/Logs/homelab"
LOG="$LOG_DIR/vault-backup.log"
STATUS="$HOME/.config/vault-backup/last-run"
DB_STATUS="$HOME/.config/vault-backup/last-db-run"
LOCK="$HOME/.config/vault-backup/.lock"
MODE="backup"

for arg in "$@"; do
  case "$arg" in
    --dry-run)     MODE="dry-run" ;;
    --verify-only) MODE="verify" ;;
    -h|--help)     sed -n '2,28p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

die() { printf 'FATAL: %s\n' "$*" >&2; exit 1; }
# GUL-1577: never as root. A sudo'd run keeps HOME=/Users/paperclip on macOS, so
# restic writes root-owned files into paperclip's cache, and every later nightly
# run (as paperclip) fails on them. That happened 2026-11-12, and the job then failed 3 nights.
if [ "$(id -u)" = "0" ]; then
  printf 'FATAL: do not run vault-backup.sh as root; use: sudo -u paperclip %s %s\n' "$0" "$*" >&2
  exit 2
fi
# GUL-1572: the agent-rules snapshot takes its file list from homelab-lib.sh, which is
# installed next to this script (/usr/local/libexec/homelab) and sits next to it in the repo.
LIB="$(cd "$(dirname "$0")" && pwd)/homelab-lib.sh"
[ -r "$LIB" ] || { printf 'FATAL: %s not found (agent_rules_files)\n' "$LIB" >&2; exit 1; }
# shellcheck source=homelab-lib.sh
. "$LIB"

[ -r "$ENV_FILE" ] || die "missing credentials file $ENV_FILE"
# shellcheck disable=SC1090
set -a; . "$ENV_FILE"; set +a
: "${MINIO_ENDPOINT:?}" "${MINIO_BUCKET:?}" "${MINIO_ACCESS_KEY:?}" "${MINIO_SECRET_KEY:?}" "${RESTIC_PASSWORD:?}"
export RESTIC_REPOSITORY="${RESTIC_REPOSITORY:-s3:${MINIO_ENDPOINT}/${MINIO_BUCKET}/restic}"
export RESTIC_PASSWORD
export AWS_ACCESS_KEY_ID="$MINIO_ACCESS_KEY"
export AWS_SECRET_ACCESS_KEY="$MINIO_SECRET_KEY"
export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-us-east-1}"

mkdir -p "$LOG_DIR"
exec >>"$LOG" 2>&1
say() { printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"; }

# One run at a time: a kickstart from an install must not race the nightly run.
exec 9>"$LOCK"
if ! /usr/bin/lockf -s -t 0 9; then
  say "another run holds the lock, exiting"
  exit 75
fi

say "=== start mode=$MODE repo=$RESTIC_REPOSITORY"
db_rc=0; db_note=""

if ! restic cat config >/dev/null 2>&1; then
  say "repository not initialised, running restic init"
  restic init || die "restic init failed"
fi

if [ "$MODE" != "dry-run" ]; then
  # 1. the vault, as one snapshot
  restic backup --tag vault --host paperclip --exclude-caches \
    --exclude "$VAULT_DIR/.trash" \
    --exclude "$VAULT_DIR/.obsidian/workspace.json" \
    --exclude "$VAULT_DIR/.obsidian/workspace-mobile.json" \
    "$VAULT_DIR" || die "vault backup failed"

  # 2. ~/image-studio: the backlog (queue.json, cards, briefs, handoffs, audit)
  #    is the part that cannot be regenerated. tmp/, cache/ and .venv-imgcheck/
  #    are throwaway (a fresh virtualenv and re-downloaded assets).
  restic backup --tag image-studio --host paperclip \
    --exclude "$STUDIO_DIR/.venv-imgcheck" \
    --exclude "$STUDIO_DIR/cache" \
    --exclude "$STUDIO_DIR/tmp" \
    "$STUDIO_DIR" || die "image-studio backup failed"
  # 3. the agents' rule files (GUL-1572): the Hermes SOUL.md personas are personal
  #    and stay out of the public repo, so these snapshots ARE their history. The
  #    Paperclip AGENTS.md bundles are in git too; this copy is what actually ran.
  rules=()
  while IFS= read -r f; do rules+=("$f"); done < <(agent_rules_files "$HOME")
  if [ "${#rules[@]}" -gt 0 ]; then
    restic backup --tag agent-rules --host paperclip "${rules[@]}" || die "agent-rules backup failed"
  else
    say "WARN no agent rule files found under $HOME"
  fi
  # 4. the newest Paperclip DB dump (GUL-2498). The dump is written at ~09:33 and
  #    this job runs at 02:40, so the newest existing file is yesterday morning's
  #    (~17 h old) — do NOT wait for today's. gzip -t first: shipping a truncated
  #    dump offsite is worse than shipping none, because it looks like a backup.
  dump="$(paperclip_db_newest "$PAPERCLIP_DB_DIR")"
  if [ -z "$dump" ]; then
    db_rc=1; db_note="fail no-dump $PAPERCLIP_DB_DIR"
    say "FAIL paperclip-db: no paperclip-*.sql.gz in $PAPERCLIP_DB_DIR"
  elif ! gzip -t "$dump" >/dev/null 2>&1; then
    db_rc=1; db_note="fail gzip-corrupt $(basename "$dump")"
    say "FAIL paperclip-db: $(basename "$dump") does not pass gzip -t"
  elif restic backup --tag paperclip-db --host paperclip "$dump"; then
    snap_id=$(restic snapshots --tag paperclip-db --latest 1 --json 2>/dev/null |
      /usr/bin/python3 -c 'import json,sys; s=json.load(sys.stdin); print(s[0]["id"][:8] if s else "")' 2>/dev/null)
    db_rc=0; db_note="ok ${snap_id:-unknown} $(basename "$dump")"
    say "paperclip-db ok $(basename "$dump") -> snapshot ${snap_id:-unknown}"
  else
    db_rc=1; db_note="fail restic-backup $(basename "$dump")"
    say "FAIL paperclip-db: restic backup of $(basename "$dump") failed"
  fi
fi

# ---- local retention of the dumps (GUL-2498) --------------------------------
# Newest PAPERCLIP_DB_KEEP (7) stay on the Air; the rest go. Only after the
# offsite copy succeeded this run — a failed restic must not delete the only
# other copy. The dump dir had 9 files / ~2.8 GB before this.
if [ "$MODE" = "dry-run" ]; then
  paperclip_db_prune_local "$PAPERCLIP_DB_DIR" "$PAPERCLIP_DB_KEEP" 1 |
    while IFS= read -r line; do say "local-dumps $line"; done
elif [ "$db_rc" -eq 0 ]; then
  paperclip_db_prune_local "$PAPERCLIP_DB_DIR" "$PAPERCLIP_DB_KEEP" 0 |
    while IFS= read -r line; do say "local-dumps $line"; done
  printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$db_note" >"$DB_STATUS"
else
  # leave the local history alone but say so: the watchdog watches this file's age,
  # and a fail line keeps it fresh-ish while still reading as not-ok
  printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$db_note" >"$DB_STATUS"
  say "local-dumps kept (offsite copy failed this run)"
fi

# 3. retention: 7 daily + 4 weekly, prune only on Sunday so the nightly run stays
#    short. Never prune on the same run as the first successful backup of a tree.
restic forget --keep-daily 7 --keep-weekly 4 >/dev/null || say "WARN forget failed"
# the paperclip-db snapshots get the same policy, stated for the tag so the next
# reader does not have to reason about restic's per-group forget
restic forget --tag paperclip-db --keep-daily 7 --keep-weekly 4 >/dev/null || say "WARN forget failed (paperclip-db)"
if [ "$(date +%u)" = "7" ]; then
  say "sunday: prune + full structural check"
  restic prune || say "WARN prune failed"
  restic check || say "WARN check failed"
fi

snap=$(restic snapshots --latest 1 --json | /usr/bin/python3 -c 'import json,sys; s=json.load(sys.stdin); print(",".join("%s@%s" % (x["id"][:8], x["time"][:19]) for x in s))' 2>/dev/null)
say "=== ok last snapshots: ${snap:-unknown}"
printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "ok ${snap:-unknown}" > "$STATUS"
# The vault status above describes the vault/studio/rules run and stays "ok" even
# when the DB step failed — check 5c keeps its old meaning. The DB has its own
# status file and its own watchdog check, and a failed DB step still exits non-zero
# so launchd records it (ADR-080: exit code, not log).
if [ "$db_rc" -ne 0 ]; then
  say "=== done with errors: paperclip-db ${db_note}"
  exit 1
fi
say "=== done"
