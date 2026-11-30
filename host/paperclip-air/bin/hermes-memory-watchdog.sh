#!/bin/bash
# hermes-memory-watchdog.sh — hourly health check of Hermes memory config + state.db backups.
# H2-308. Alerts via `hermes send` to the andrzej Mattermost home channel, at most once per
# condition per 24 h. Never prints secret values.
set -euo pipefail

# Scripts historically lived in <hermes-home>/scripts; since GUL-618 this one is
# installed at /usr/local/libexec/homelab and run from a system LaunchDaemon, so an
# explicit HERMES_HOME (set by the daemon's EnvironmentVariables) wins. Without it,
# fall back to <script>/.. which is the old ~/.hermes/scripts layout.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -n "${HERMES_HOME:-}" ] && [ -d "${HERMES_HOME}" ]; then
    HERMES_HOME="$(cd "${HERMES_HOME}" && pwd)"
else
    HERMES_HOME="$(cd "${SCRIPT_DIR}/.." && pwd)"
fi
export HERMES_HOME

# Test hook: check a throwaway tree instead of the real ~/.hermes.
BASE_DIR="${HERMES_HOME_OVERRIDE:-$HERMES_HOME}"

STATE_DIR="${BASE_DIR}/state"
LOG_DIR="${BASE_DIR}/logs"
LOG_FILE="${LOG_DIR}/hermes-memory-watchdog.log"
ENV_FILE="${ENV_FILE:-$HERMES_HOME/.env}"
ALERT_STATE="${STATE_DIR}/watchdog-alerts.state"
PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3}"
HERMES_BIN="${HERMES_BIN:-$HERMES_HOME/hermes-agent/.hermes/bin/hermes}"
HINDSIGHT_API_URL="${HINDSIGHT_API_URL:-http://192.168.1.179:30239}"
HINDSIGHT_BANK="${HINDSIGHT_BANK:-hermes-andrzej}"
BACKUP_LOG="${BASE_DIR}/logs/hermes-state-backup.log"

# GUL-89: the label of the backup job, and how to interrogate launchd.
# Both are overridable so the self-test can inject a fake launchctl.
# GUL-618: the job is a system LaunchDaemon now, so the domain to ask is
# system/ first. gui/<uid> is still probed second, because a Mac where the
# conversion was rolled back would otherwise report "not scheduled at all"
# while the agent happily fires at 03:30.
BACKUP_LABEL="${BACKUP_LABEL:-com.gulasz101.hermes-state-backup}"
LAUNCHCTL_BIN="${LAUNCHCTL_BIN:-launchctl}"
# 26 h = the 24 h schedule plus 2 h of slack for a Mac that was asleep at
# 03:30 and woke up later. The watchdog cannot wake a sleeping laptop
# (ADR-071), so it may only report what it can see.
BACKUP_STALE_SECONDS="${BACKUP_STALE_SECONDS:-93600}"
# How long a started-but-unfinished backup run may still be in flight before
# it counts as failed. The mc readiness probe alone can burn 20 x 30 s.
BACKUP_RUN_INFLIGHT_GRACE_SECONDS="${BACKUP_RUN_INFLIGHT_GRACE_SECONDS:-3600}"

# GUL-641. On 2026-10-30 the Claude Code PM agent's OAuth refresh was rejected
# at 05:30; the agent sat in `error`, its ticket stayed parked, and nobody was
# told for nine hours. This daemon is the hourly thing that runs on this Mac,
# so the Claude auth check lives here. The detector itself is in homelab-lib.sh
# because the legacy watchdog (and a human) must be able to call the same one.
HERE_BIN="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -r "${HERE_BIN}/homelab-lib.sh" ]; then
    # shellcheck source=homelab-lib.sh
    . "${HERE_BIN}/homelab-lib.sh"
    CLAUDE_AUTH_CHECK=1
else
    CLAUDE_AUTH_CHECK=0
fi

# PyYAML is NOT in the Apple-signed system python, and the system python is
# the only one macOS lets a LaunchAgent take to the LAN (Local Network
# privacy - ADR-079). So config parsing gets its own interpreter: it never
# touches the network, only the profile files. If no yaml-capable python is
# found the checks below say so once instead of pretending every profile is
# broken.
YAML_PYTHON="${YAML_PYTHON:-}"
if [[ -z "${YAML_PYTHON}" ]]; then
    for cand in "${HERMES_HOME}/hermes-agent/.venv/bin/python3" /opt/homebrew/bin/python3 /usr/local/bin/python3; do
        if [[ -x "${cand}" ]] && "${cand}" -c 'import yaml' >/dev/null 2>&1; then
            YAML_PYTHON="${cand}"
            break
        fi
    done
fi
# Fall back to the system python on purpose: its missing PyYAML is then
# reported as one honest condition instead of five false "unreadable" ones.
YAML_PY="${YAML_PYTHON:-${PYTHON_BIN}}"

mkdir -p "${LOG_DIR}" "${STATE_DIR}"
touch "${ALERT_STATE}"

log() {
    echo "$(date -Iseconds) $*" >> "${LOG_FILE}"
}

alert_count=0

# Send at most one alert per condition per 24 h.
maybe_alert() {
    local condition="$1"
    local message="$2"
    local now_ts last_ts
    now_ts="$(date +%s)"
    last_ts="$(grep "^${condition}:" "${ALERT_STATE}" 2>/dev/null | tail -1 | cut -d: -f2 || true)"
    last_ts="${last_ts:-0}"
    if [[ "${last_ts}" -ge $((now_ts - 86400)) ]]; then
        log "SUPPRESSED condition=${condition} last_alert_epoch=${last_ts}"
        return 0
    fi
    log "ALERT condition=${condition}: ${message}"
    echo "${condition}:${now_ts}" >> "${ALERT_STATE}"
    alert_count=$((alert_count + 1))
    if [[ -x "${HERMES_BIN}" ]]; then
        "${HERMES_BIN}" -p andrzej send -t mattermost -s "[hermes memory watchdog]" "${message}" >> "${LOG_FILE}" 2>&1 \
            || log "WARN hermes send failed for condition=${condition}"
    else
        log "WARN hermes binary not executable at ${HERMES_BIN}"
    fi
}

# Human-runnable diagnostic for GUL-641, and the switch a drill uses to prove
# the check without waiting for the hour to come round. Prints the verdict and,
# when it is dead, the exact alert sentence. Never sends anything.
if [ "${1:-}" = "--claude-auth-only" ]; then
    if [ "${CLAUDE_AUTH_CHECK}" -ne 1 ]; then
        echo "claude-auth: unknown:homelab-lib-not-found"
        exit 0
    fi
    verdict="$(claude_auth_state)"
    echo "claude-auth: ${verdict}"
    case "${verdict}" in
        dead:*) echo "$(claude_auth_alert_message "${verdict}")" ;;
    esac
    exit 0
fi

# Same idea for the credential itself (GUL-691): does the SOPS copy still equal
# the vault's live version, is it still setup-token shaped, how old is it.
if [ "${1:-}" = "--claude-token-only" ]; then
    if ! declare -F claude_token_state >/dev/null 2>&1; then
        echo "claude-token: unknown:homelab-lib-not-found"
        exit 0
    fi
    verdict="$(claude_token_state)"
    echo "claude-token: ${verdict}"
    case "${verdict}" in
        mismatch:*|badshape:*|expired:*|expiring:*)
            echo "$(claude_token_alert_message "${verdict}")"
            ;;
    esac
    exit 0
fi

# ---- 1 + 2. provider must be hindsight; hindsight must not be disabled -------
CONFIG_PATHS=()
for profile in default andrzej florian szarik zdzislaw; do
    if [[ "${profile}" == "default" ]]; then
        CONFIG_PATHS+=("${BASE_DIR}/config.yaml")
    else
        CONFIG_PATHS+=("${BASE_DIR}/profiles/${profile}/config.yaml")
    fi
done

while IFS=$'\t' read -r profile status; do
    case "${status}" in
        ok) : ;;
        no-yaml) maybe_alert "watchdog-yaml-unavailable" "Hermes memory watchdog: no PyYAML-capable python found (tried: ${YAML_PY}) - the memory-provider and gemma checks cannot run" ;;
        missing) maybe_alert "missing-config-${profile}" "Hermes memory watchdog: config file missing for profile ${profile}" ;;
        disabled) maybe_alert "hindsight-disabled-${profile}" "Hermes memory watchdog: profile ${profile} lists hindsight under plugins.disabled" ;;
        *) maybe_alert "bad-memory-provider-${profile}" "Hermes memory watchdog: profile ${profile} memory.provider is '${status}', expected 'hindsight'" ;;
    esac
done < <("${YAML_PY}" - "${CONFIG_PATHS[@]}" <<'PY'
import sys
try:
    import yaml
except Exception:
    # No PyYAML: this is ONE broken tool, not five broken profiles. Say so
    # once (condition watchdog-yaml-unavailable) instead of blaming every
    # profile config for it.
    print("__NO_YAML__\tno-yaml")
    raise SystemExit(0)
names = ["default", "andrzej", "florian", "szarik", "zdzislaw"]
for name, path in zip(names, sys.argv[1:]):
    try:
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        print(f"{name}\tmissing")
        continue
    except Exception:
        print(f"{name}\tunreadable")
        continue
    plugins = cfg.get("plugins") or {}
    disabled = plugins.get("disabled") or []
    if isinstance(disabled, str):
        disabled = [disabled]
    if "hindsight" in [str(x) for x in disabled]:
        print(f"{name}\tdisabled")
        continue
    mem = cfg.get("memory") or {}
    provider = mem.get("provider")
    if provider == "hindsight":
        print(f"{name}\tok")
    else:
        print(f"{name}\t{provider if provider not in (None, '') else 'EMPTY'}")
PY
)

# ---- 3. zdzislaw hindsight bank_id must be hermes-careerpa -------------------
ZDZ_BANK="${BASE_DIR}/profiles/zdzislaw/hindsight/config.json"
if [[ -f "${ZDZ_BANK}" ]]; then
    if ! "${PYTHON_BIN}" -c '
import json, sys
with open(sys.argv[1]) as f:
    cfg = json.load(f)
sys.exit(0 if cfg.get("bank_id") == "hermes-careerpa" else 1)
' "${ZDZ_BANK}" 2>/dev/null; then
        maybe_alert "zdzislaw-bank-id" "Hermes memory watchdog: zdzislaw hindsight bank_id is not hermes-careerpa"
    fi
fi

# ---- 4. newest Hindsight document in the bank must be < 24 h old -------------
API_KEY="$(grep -m1 '^HINDSIGHT_API_KEY=' "${ENV_FILE}" 2>/dev/null | cut -d= -f2- || true)"
if [[ -n "${API_KEY}" ]]; then
    newest_ts="$(HINDSIGHT_URL="${HINDSIGHT_API_URL}" HINDSIGHT_BANK_ID="${HINDSIGHT_BANK}" HINDSIGHT_KEY="${API_KEY}" "${PYTHON_BIN}" - <<'PY' 2>/dev/null || true
import datetime, json, os, sys, urllib.request
url = os.environ["HINDSIGHT_URL"].rstrip("/") + "/v1/default/banks/" + os.environ["HINDSIGHT_BANK_ID"] + "/documents?limit=1&time_field=created_at"
req = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["HINDSIGHT_KEY"]})
try:
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.load(r)
except Exception:
    print(0)
    sys.exit(0)
items = data.get("items") or []
if not items:
    print(0)
    sys.exit(0)
try:
    dt = datetime.datetime.fromisoformat((items[0].get("created_at") or "").replace("Z", "+00:00"))
    print(int(dt.timestamp()))
except Exception:
    print(0)
PY
)"
    newest_ts="${newest_ts:-0}"
    now_ts="$(date +%s)"
    if [[ "${newest_ts}" -eq 0 ]]; then
        maybe_alert "hindsight-stale" "Hermes memory watchdog: could not read the newest Hindsight document in ${HINDSIGHT_BANK}"
    elif [[ $((now_ts - newest_ts)) -gt 86400 ]]; then
        maybe_alert "hindsight-stale" "Hermes memory watchdog: newest Hindsight document in ${HINDSIGHT_BANK} is older than 24h"
    fi
else
    maybe_alert "hindsight-key-missing" "Hermes memory watchdog: HINDSIGHT_API_KEY not found in ${ENV_FILE}"
fi

# ---- 5. the backup log must show success for every profile -----------------
# GUL-1573: "every profile" is read from disk (homelab-lib.sh hermes_profiles), the
# same definition the backup uses. The old fixed five never noticed that billcipher
# and matejko were not backed up. Words are matched exactly, not as substrings.
missing_backup=0
missing_list=""
if [[ ! -f "${BACKUP_LOG}" ]]; then
    missing_backup=1
    missing_list="<no backup log>"
elif declare -F hermes_backup_missing >/dev/null; then
    missing_list="$(hermes_backup_missing "${BACKUP_LOG}" "${BASE_DIR}" | tr '\n' ' ' | sed 's/ *$//')"
    [[ -n "${missing_list}" ]] && missing_backup=1
else
    # homelab-lib.sh not installed next to this script: keep the historical check.
    last_success="$(grep 'SUCCESS profiles=' "${BACKUP_LOG}" 2>/dev/null | tail -1 || true)"
    if [[ -z "${last_success}" ]]; then
        missing_backup=1
        missing_list="<no SUCCESS line>"
    else
        for p in default andrzej florian szarik zdzislaw; do
            grep -q "${p}" <<<"${last_success}" || { missing_backup=1; missing_list="${missing_list} ${p}"; }
        done
    fi
fi
if [[ "${missing_backup}" -eq 1 ]]; then
    last_line="$(grep 'SUCCESS profiles=' "${BACKUP_LOG}" 2>/dev/null | tail -1 || echo none)"
    maybe_alert "backup-missing" "Hermes memory watchdog: the state.db backup log does not show every profile succeeding (missing: ${missing_list# }; last SUCCESS line: ${last_line})"
fi

# ---- 5b. the backup JOB, not just the backup LOG ---------------------------
# GUL-89: check 5 above reads the log's *contents* - it asks "does the log show
# all five profiles succeeding". It never asked whether the JOB ran, or how it
# exited. A run that dies before its first UPLOADED line leaves the previous
# night's SUCCESS line sitting in the log, so check 5 stayed green while two
# nights of backup failed (GUL-87). launchctl was the only place the truth was
# visible. Two independent questions here, because either alone has a blind
# spot:
#
#   * launchctl: what was the exit code of the last launchd-spawned run?
#     Ground truth for the SCHEDULE, and sticky - only a later successful
#     scheduled run clears it, so a manual rescue does not hide a broken
#     schedule. This is also the only signal that survives a log that was
#     truncated, rotated or never written.
#   * the log's own timeline: did the last run start and never finish?
#     Catches a manual run that died too, and a run that died so early it
#     wrote no error line at all.
#
# The "did not run at all" case is separate: a 26 h grace, because a Mac that
# is asleep at 03:30 runs nothing until it wakes. The watchdog cannot wake a
# sleeping laptop (ADR-071) - it can only report what it can see.
launchd_print=""
launchd_domain=""
for candidate in "system" "gui/$(id -u)"; do
    if out="$("${LAUNCHCTL_BIN}" print "${candidate}/${BACKUP_LABEL}" 2>/dev/null)" && [[ -n "${out}" ]]; then
        launchd_print="${out}"
        launchd_domain="${candidate}"
        break
    fi
done
log "check5b backup_job_domain=${launchd_domain:-none}"
if [[ -z "${launchd_print}" ]]; then
    maybe_alert "backup-job-not-loaded" "Hermes memory watchdog: launchd has no job '${BACKUP_LABEL}' in system/ or gui/$(id -u) - the nightly state.db backup is not scheduled at all"
else
    backup_exit_code="$(printf '%s\n' "${launchd_print}" | awk -F'= ' '/^[[:space:]]*last exit code = /{gsub(/[^0-9-]/,"",$2); print $2; exit}')"
    backup_runs="$(printf '%s\n' "${launchd_print}" | awk -F'= ' '/^[[:space:]]*runs = /{gsub(/[^0-9]/,"",$2); print $2; exit}')"
    [[ -n "${backup_exit_code}" ]] || backup_exit_code="unknown"
    [[ -n "${backup_runs}" ]] || backup_runs="unknown"

    # Timeline of the backup log: when did a run last start, and when did one
    # last succeed. Local file read only - no yaml needed, no network.
    backup_timeline="$("${PYTHON_BIN}" - "${BACKUP_LOG}" <<'PY' 2>/dev/null || true
import datetime, sys
path = sys.argv[1]
start_ts = 0
success_ts = 0
try:
    with open(path, errors="replace") as f:
        for line in f:
            parts = line.split(" ", 1)
            if len(parts) < 2:
                continue
            raw = parts[0]
            try:
                if raw.endswith("Z"):
                    dt = datetime.datetime.fromisoformat(raw[:-1] + "+00:00")
                else:
                    dt = datetime.datetime.fromisoformat(raw)
            except ValueError:
                continue
            ts = int(dt.timestamp())
            if "Starting Hermes state.db backup" in line:
                if ts > start_ts:
                    start_ts = ts
            elif "SUCCESS profiles=" in line:
                if ts > success_ts:
                    success_ts = ts
except OSError:
    pass
print(f"{start_ts} {success_ts}")
PY
)"
    backup_start_ts=0
    backup_success_ts=0
    if [[ -n "${backup_timeline}" ]]; then
        read -r backup_start_ts backup_success_ts <<<"${backup_timeline}"
    fi
    [[ "${backup_start_ts}" =~ ^[0-9]+$ ]] || backup_start_ts=0
    [[ "${backup_success_ts}" =~ ^[0-9]+$ ]] || backup_success_ts=0
    backup_now_ts="$(date +%s)"
    log "check5b backup_exit_code=${backup_exit_code} backup_runs=${backup_runs} last_run_ts=${backup_start_ts} last_success_ts=${backup_success_ts} now=${backup_now_ts}"

    fmt_age() {
        local ts="$1"
        [[ "${ts}" -gt 0 ]] || { printf 'never'; return 0; }
        printf '%sh ago (%s)' "$(( (backup_now_ts - ts) / 3600 ))" "$(date -r "${ts}" '+%Y-%m-%d %H:%M')"
    }

    exit_is_bad=0
    if [[ "${backup_exit_code}" != "0" && "${backup_exit_code}" != "unknown" ]]; then
        exit_is_bad=1
    fi
    run_incomplete=0
    # A run in flight is not a failed run. The mc readiness probe alone can
    # burn 20 x 30 s, so a healthy run legitimately takes ~15 min; an hour is
    # well past that and still inside the hourly watchdog cadence.
    if [[ "${backup_start_ts}" -gt "${backup_success_ts}" && $(( backup_now_ts - backup_start_ts )) -gt "${BACKUP_RUN_INFLIGHT_GRACE_SECONDS}" ]]; then
        run_incomplete=1
    fi

    if [[ "${exit_is_bad}" -eq 1 || "${run_incomplete}" -eq 1 ]]; then
        why=""
        if [[ "${exit_is_bad}" -eq 1 ]]; then
            why="the last scheduled run exited ${backup_exit_code} (launchd runs=${backup_runs})"
        fi
        if [[ "${run_incomplete}" -eq 1 ]]; then
            if [[ -n "${why}" ]]; then
                why="${why}; "
            fi
            why="${why}the last run started $(fmt_age "${backup_start_ts}") and never wrote a SUCCESS line"
        fi
        maybe_alert "backup-job-failed" "Hermes memory watchdog: the nightly state.db backup FAILED - ${why}. Last successful backup: $(fmt_age "${backup_success_ts}"). state.db is the source of record for every agent conversation (ADR-071). Check ${BACKUP_LOG}"
    elif [[ ! -f "${BACKUP_LOG}" ]]; then
        : # check 5 already alerts "backup-missing" for a missing log
    elif [[ "${backup_start_ts}" -eq 0 || $(( backup_now_ts - backup_start_ts )) -gt "${BACKUP_STALE_SECONDS}" ]]; then
        maybe_alert "backup-job-not-run" "Hermes memory watchdog: the nightly state.db backup has not run in over $(( BACKUP_STALE_SECONDS / 3600 ))h (last run: $(fmt_age "${backup_start_ts}")). A Mac that is asleep at 03:30 runs nothing until it wakes, and the watchdog cannot wake a sleeping laptop (ADR-071) - check the machine was awake and that ${BACKUP_LABEL} is still loaded."
    fi
fi

# ---- 5c. the vault restic backup succeeded in the last 26 h (GUL-1577) ------
# vault-backup.sh failed three nights running (2026-11-13..15: a root-owned
# restic cache from a sudo'd verify run) and nothing noticed. Its status file is
# written only on success, so its age is the whole check.
VAULT_STATUS="${VAULT_BACKUP_STATUS:-${HOME}/.config/vault-backup/last-run}"
if declare -F vault_backup_state >/dev/null; then
    vault_state="$(vault_backup_state "${VAULT_STATUS}" "$(date +%s)")"
    log "check5c vault_backup=${vault_state}"
    case "${vault_state}" in
        ok\ *) ;;
        *) maybe_alert "vault-backup-stale" "Hermes memory watchdog: the vault restic backup has not succeeded in the last 26 h (${vault_state}). Read ~/Library/Logs/homelab/vault-backup.log on the Air." ;;
    esac
else
    log "check5c skipped: homelab-lib.sh has no vault_backup_state"
fi

# ---- 5d. the Paperclip DB dump reached OMV in the last 36 h (GUL-2498) ------
# The dumps lived only on the Air: one SSD failure and the whole board is gone.
# vault-backup.sh ships the newest dump nightly (tag paperclip-db) and writes
# ~/.config/vault-backup/last-db-run only when that step succeeded, so the file's
# age is the whole check. 36 h = one missed 02:40 run plus slack.
DB_STATUS="${PAPERCLIP_DB_STATUS:-${HOME}/.config/vault-backup/last-db-run}"
if declare -F paperclip_db_backup_state >/dev/null; then
    db_state="$(paperclip_db_backup_state "${DB_STATUS}" "$(date +%s)")"
    log "check5d paperclip_db_backup=${db_state}"
    case "${db_state}" in
        ok\ *) ;;
        *) maybe_alert "paperclip-db-backup-stale" "Hermes memory watchdog: the Paperclip DB dump has not been shipped to OMV in the last 36 h (${db_state}). The board exists only on the Air until this works. Read ~/Library/Logs/homelab/vault-backup.log (tag paperclip-db) and check ~/.paperclip/instances/default/data/backups." ;;
    esac
else
    log "check5d skipped: homelab-lib.sh has no paperclip_db_backup_state"
fi

# ---- 10. agent rule files changed since the last run (GUL-1572) -------------
# The Hermes gate exempts ~/.hermes, so an agent can rewrite any SOUL.md without
# asking; the factory guard silently restores ~/paperclip-agents/*/AGENTS.md to its
# session-start snapshot (it undid an owner fix on 2026-11-15 16:42). Neither is
# visible without this: hash every rule file hourly, alert once per distinct change.
RULES_STATE="${STATE_DIR}/agent-rules.sha256"
if declare -F agent_rules_hashes >/dev/null; then
    rules_now="$(mktemp "${STATE_DIR}/agent-rules.XXXXXX")"
    agent_rules_hashes "${HOME}" > "${rules_now}"
    if [[ -s "${RULES_STATE}" ]]; then
        rules_diff="$(agent_rules_changed "${RULES_STATE}" "${rules_now}")"
        if [[ -n "${rules_diff}" ]]; then
            rules_key="$(printf '%s' "${rules_diff}" | homelab_sha256 | cut -c1-12)"
            rules_list="$(printf '%s\n' "${rules_diff}" | sed "s#${HOME}#~#" | paste -sd ';' - | sed 's/;/; /g')"
            log "check10 agent rules moved: ${rules_list}"
            maybe_alert "agent-rules-changed-${rules_key}" "Hermes memory watchdog: agent rule files changed in the last hour: ${rules_list}. Expected after an owner deploy (homelab-install-agent-rules.sh); otherwise compare with the restic agent-rules snapshots."
        else
            log "check10 agent rules unchanged ($(wc -l < "${rules_now}" | tr -d ' ') files)"
        fi
    else
        log "check10 baseline written ($(wc -l < "${rules_now}" | tr -d ' ') files)"
    fi
    mv -f "${rules_now}" "${RULES_STATE}"
else
    log "check10 skipped: homelab-lib.sh has no agent_rules_hashes"
fi

# ---- 6. no Hindsight operation stuck in 'processing' for more than 3 h --------
# Until 2026-10-19 every API restart orphaned in-flight consolidations and left them
# 'processing' forever, blocking whole banks for days. Fixed upstream with a stable worker
# id + Recreate strategy; this is the tripwire if it regresses. Read-only over SSH.
STUCK_HOURS="${STUCK_HOURS:-3}"
# The k3s server (mimir since the 2026-11-12 node move; homelab-2nd was retired).
HINDSIGHT_DB_HOST="${HINDSIGHT_DB_HOST:-mimir}"
# No `timeout` binary guaranteed on macOS (that one is homebrew coreutils); ssh keepalives
# bound a hung session instead. One retry first: an mDNS/wifi blip must not page anyone.
read_stuck_ops() {
    ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 "${HINDSIGHT_DB_HOST}" \
        'sudo k3s kubectl -n hindsight exec -i "$(sudo k3s kubectl -n hindsight get pod -l cnpg.io/cluster=hindsight-db,cnpg.io/instanceRole=primary -o name)" -c postgres -- psql -U postgres -d hindsight -tA' \
        <<SQL 2>/dev/null || true
select count(*) from async_operations where status='processing' and updated_at < now() - interval '${STUCK_HOURS} hours';
SQL
}
stuck_ops="$(read_stuck_ops)"
stuck_ops="${stuck_ops//[^0-9]/}"
if [[ -z "${stuck_ops}" ]]; then
    sleep 10
    stuck_ops="$(read_stuck_ops)"
    stuck_ops="${stuck_ops//[^0-9]/}"
fi
# Always log the reading: a tripwire with no record of its own readings proves nothing.
log "check6 hindsight_processing_over_${STUCK_HOURS}h=${stuck_ops:-unreadable}"
if [[ -z "${stuck_ops}" ]]; then
    # Alert (deduplicated), not just a log line: a tripwire that silently cannot read is no tripwire.
    maybe_alert "hindsight-ops-unreadable" "Hermes memory watchdog: could not read Hindsight async_operations via ${HINDSIGHT_DB_HOST} (ssh/kubectl)"
elif [[ "${stuck_ops}" -gt 0 ]]; then
    maybe_alert "hindsight-stuck-ops" "Hermes memory watchdog: ${stuck_ops} Hindsight operation(s) stuck in 'processing' for over ${STUCK_HOURS}h"
fi

# ---- 7. no Gemma model anywhere in a profile config, nor serving calls --------
# Owner rule since 2026-10-19: Gemma hangs on 524s and damages skills. It sat as the default
# profile's fallback #2 for two weeks before both DeepSeek routes 429'd and it took over.
# Parsed YAML, so config comments mentioning Gemma do not count.
while IFS=$'\t' read -r profile hits; do
    if [[ "${profile}" == "__NO_YAML__" ]]; then
        maybe_alert "watchdog-yaml-unavailable" "Hermes memory watchdog: no PyYAML-capable python found (tried: ${YAML_PY}) - the memory-provider and gemma checks cannot run"
        continue
    fi
    maybe_alert "gemma-config-${profile}" "Hermes memory watchdog: profile ${profile} config names a Gemma model (${hits}); fallback chains stay on DeepSeek routes"
done < <("${YAML_PY}" - "${CONFIG_PATHS[@]}" <<'PY'
import sys
try:
    import yaml
except Exception:
    # Same honest report as check 1 - a dead tool, not a broken profile.
    print("__NO_YAML__\tno-yaml")
    raise SystemExit(0)
names = ["default", "andrzej", "florian", "szarik", "zdzislaw"]
def walk(node, path):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk(v, f"{path}[{i}]")
    elif isinstance(node, str) and "gemma" in node.lower():
        yield f"{path}={node}"
for name, path in zip(names, sys.argv[1:]):
    try:
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
    except Exception:
        continue  # check 1 already alerts on missing/unreadable configs
    hits = list(walk(cfg, ""))
    if hits:
        print(f"{name}\t{'; '.join(hits)[:300]}")
PY
)

gemma_calls="$("${PYTHON_BIN}" - "${LOG_DIR}/agent.log" <<'PY' 2>/dev/null || true
import datetime, re, sys
cutoff = (datetime.datetime.now() - datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
n = 0
try:
    with open(sys.argv[1], errors="replace") as f:
        for line in f:
            # Only timestamped lines: traceback continuations carry old model lists.
            if line[:19] >= cutoff and re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", line) \
                    and re.search(r"model=\S*gemma", line, re.I):
                n += 1
except FileNotFoundError:
    pass
print(n)
PY
)"
gemma_calls="${gemma_calls//[^0-9]/}"
log "check7 gemma_model_log_lines_last_1h=${gemma_calls:-unreadable}"
if [[ "${gemma_calls:-0}" -gt 0 ]]; then
    maybe_alert "gemma-in-use" "Hermes memory watchdog: ${gemma_calls} agent.log line(s) in the last hour show a Gemma model serving calls"
fi

# ---- 8. the prepaid balance that feeds the fleet must stay above its floor ------
# H2-306: at zero balance every agent's *live* Hindsight memory write fails silently,
# not just background consolidation. The key is read inside the cluster and never
# leaves homelab-2nd; only the remaining USD comes back.
#
# GUL-620: this check watched OpenRouter only, and had been reporting
# `openrouter-unreadable` every hour since before 2026-10-29. Two faults, both silent:
#   1. the header was the literal `Authorization: Bearer ***` - a redaction from a
#      tracking note that got committed - so every call would 401 even with a key;
#   2. `OPENROUTER_API_KEY` no longer exists in `litellm-provider-keys` at all:
#      OpenRouter left LiteLLM on 2026-10-24 (GUL-123 / ADR-085), so the jsonpath
#      returned an empty string and the pipeline could never have worked.
# The balance that decides whether the fleet survives moved with ADR-106: every Hermes
# profile and every Paperclip runner now runs on DeepSeek's own API, so DeepSeek's
# prepaid balance is the one to guard. OpenRouter is kept as a second provider that
# auto-skips when no key is present, so re-adding the credential arms it again.
BALANCE_SSH_HOST="${BALANCE_SSH_HOST:-${HINDSIGHT_DB_HOST:-mimir}}"
BALANCE_SECRET_NS="${BALANCE_SECRET_NS:-llm-hub}"
BALANCE_SECRET_NAME="${BALANCE_SECRET_NAME:-litellm-provider-keys}"
DEEPSEEK_FLOOR_USD="${DEEPSEEK_FLOOR_USD:-5}"
OPENROUTER_FLOOR_USD="${OPENROUTER_FLOOR_USD:-5}"

# Prints the remaining USD for one provider, or `nokey` when the cluster secret holds
# no key for it, or nothing at all when the read failed. Never prints the key.
provider_balance() {
    ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=2 \
        "${BALANCE_SSH_HOST}" 'bash -s' "$1" "${BALANCE_SECRET_NS}" "${BALANCE_SECRET_NAME}" 2>/dev/null <<'OR' || true
id="$1"; ns="$2"; secret="$3"
case "${id}" in
    deepseek)   KEYNAME=DEEPSEEK_API_KEY;   URL=https://api.deepseek.com/user/balance ;;
    openrouter) KEYNAME=OPENROUTER_API_KEY; URL=https://openrouter.ai/api/v1/credits ;;
    *)          echo "unknown-provider"; exit 2 ;;
esac
KEY=$(sudo k3s kubectl -n "${ns}" get secret "${secret}" -o jsonpath="{.data.${KEYNAME}}" 2>/dev/null | base64 -d 2>/dev/null)
if [ -z "${KEY}" ]; then
    echo nokey
    exit 0
fi
body=$(curl -sf -m 20 -H "Authorization: Bearer ${KEY}" "${URL}" 2>/dev/null) || body=""
unset KEY
[ -n "${body}" ] || exit 3
printf '%s' "${body}" | /usr/bin/python3 -c '
import json, sys
pid = sys.argv[1]
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(3)
try:
    if pid == "deepseek":
        infos = d.get("balance_infos") or []
        usd = [float(b["total_balance"]) for b in infos if b.get("currency") == "USD"]
        v = usd[0] if usd else (float(infos[0]["total_balance"]) if infos else None)
    else:
        dd = d.get("data") or {}
        v = float(dd["total_credits"]) - float(dd["total_usage"])
except Exception:
    sys.exit(3)
if v is None:
    sys.exit(3)
print("%.2f" % v)
' "${id}"
OR
}

check_provider_balance() {
    local id="$1" floor="$2" remaining
    remaining="$(provider_balance "${id}")"
    if [[ "${remaining}" == "nokey" ]]; then
        # A provider this cluster no longer holds a key for is not a fault, it is a
        # retired route. Say so once an hour and alert on nothing.
        log "check8 ${id}=skipped:no-key-in-${BALANCE_SECRET_NS}/${BALANCE_SECRET_NAME}"
        return 0
    fi
    if [[ ! "${remaining}" =~ ^-?[0-9]+(\.[0-9]+)?$ ]]; then
        maybe_alert "${id}-unreadable" "Hermes memory watchdog: could not read the ${id} balance via ${BALANCE_SSH_HOST}"
        return 0
    fi
    log "check8 ${id}_remaining_usd=${remaining}"
    if awk "BEGIN{exit !(${remaining} < ${floor})}"; then
        maybe_alert "${id}-low" "Hermes memory watchdog: ${id} balance is \$${remaining} (floor \$${floor}). Top up: at zero, every agent's live model calls and Hindsight memory writes fail."
    fi
}

check_provider_balance deepseek "${DEEPSEEK_FLOOR_USD}"
check_provider_balance openrouter "${OPENROUTER_FLOOR_USD}"

# ---- 9. Claude Code auth (GUL-641, signal replaced in GUL-661) -------------
# The signal is the newest FINISHED run of the agent from the Paperclip API:
# a run that failed on auth is the exact condition we care about, and an
# in-flight row is skipped so a mid-check status flip cannot hide it.
# `claude auth status` is NOT the signal: it reads ~/.claude, which a managed
# run never touches (see homelab-lib.sh for the whole story).
if [[ "${CLAUDE_AUTH_CHECK}" -eq 1 ]]; then
    CLAUDE_AUTH_STATE_FILE="${STATE_DIR}/claude-auth.state"
    claude_prev=""
    if [[ -r "${CLAUDE_AUTH_STATE_FILE}" ]]; then
        claude_prev="$(cat "${CLAUDE_AUTH_STATE_FILE}")"
    fi
    claude_verdict="$(claude_auth_state)"
    printf '%s' "${claude_verdict}" > "${CLAUDE_AUTH_STATE_FILE}"
    case "${claude_verdict}" in
        alive)
            log "check9 claude_auth=alive (last finished run succeeded)"
            if [[ -n "${claude_prev}" && "${claude_prev}" != "alive" ]]; then
                log "check9 claude_auth RECOVERED from '${claude_prev}'"
            fi
            ;;
        dead:*)
            # 24 h dedupe lives in maybe_alert, so an unresolved login pages
            # once a day, not 24 times.
            log "check9 claude_auth=dead reason=${claude_verdict#dead:}"
            maybe_alert "claude-auth-dead" "$(claude_auth_alert_message "${claude_verdict}")"
            ;;
        *)
            # Unknown is not green and it is not a page either. Say it in the
            # log so a detector that has gone blind is visible rather than
            # silent.
            log "check9 claude_auth=unreadable reason=${claude_verdict#unknown:} - not alerting"
            ;;
    esac
else
    log "check9 skipped: homelab-lib.sh is not installed next to this script"
fi

# ---- 9b. the Claude credential is still the setup token, and not expiring ---
# GUL-691 / ADR-110. Accepting a "Connect Anthropic" card writes a fresh 8-hour
# access token as a NEW vault version, leaves the SOPS copy alone, and the grant
# reads "latest" — so the next 05:30 round dies and nobody is told until it has.
# This compares the two digests daily, asserts the SOPS value still looks like a
# setup token, and reports the token's age. Digests and dates only, never values.
if [ "${CLAUDE_TOKEN_CHECK:-1}" -eq 1 ] && declare -F claude_token_state >/dev/null 2>&1; then
    token_verdict="$(claude_token_state)"
    case "${token_verdict}" in
        ok:*)
            log "check9b claude_token=${token_verdict}"
            ;;
        mismatch:*|badshape:*|expired:*|expiring:*)
            # 24 h dedupe lives in maybe_alert, same channel as the other checks.
            log "check9b claude_token=${token_verdict}"
            maybe_alert "claude-token-${token_verdict%%:*}" "$(claude_token_alert_message "${token_verdict}")"
            ;;
        *)
            # No SOPS copy yet, or the vault was unreadable: say so in the log
            # and do not page. Unknown is never green.
            log "check9b claude_token=${token_verdict} - not alerting"
            ;;
    esac
else
    log "check9b skipped: homelab-lib.sh has no claude_token_state"
fi

# ---- 11. FLUX fenced off this host (2026-11-30 kernel panic) -----------------
# FLUX is M1-Max-only. A sou-flux venv, a FLUX model in the HF cache or a running
# sou-flux python on this 16 GB Air is how the 15:07 panic started. One alert per
# distinct finding per 24 h. Remove what it names; generation goes via
# `ssh m1max '~/.local/bin/gpu-slot.sh run flux2-klein -- …'`.
if declare -F flux_on_air_findings >/dev/null; then
    flux_found="$(flux_on_air_findings "${HOME}")"
    if [[ -n "${flux_found}" ]]; then
        flux_key="$(printf '%s' "${flux_found}" | sed 's/pid [0-9,]*/pid/' | homelab_sha256 | cut -c1-12)"
        flux_list="$(printf '%s\n' "${flux_found}" | sed "s#${HOME}#~#g" | paste -sd ';' - | sed 's/;/; /g')"
        log "check11 flux_on_air: ${flux_list}"
        maybe_alert "flux-on-air-${flux_key}" "Hermes memory watchdog: FLUX is back on the M1 Air (it must run only on the M1 Max): ${flux_list}. Two FLUX loads kernel-panicked this host on 2026-11-30. Remove it; generation goes via ssh m1max with gpu-slot.sh run."
    else
        log "check11 flux_on_air=none"
    fi
else
    log "check11 skipped: homelab-lib.sh has no flux_on_air_findings"
fi

if [[ "${alert_count}" -eq 0 ]]; then
    log "all checks ok"
fi
