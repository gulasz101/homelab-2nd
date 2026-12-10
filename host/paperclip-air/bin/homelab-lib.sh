#!/bin/bash
# ---------------------------------------------------------------------------
# homelab-lib.sh — the single place that knows what the Air runs (H2-336).
#
# Sourced by the other scripts in this tree, never executed directly. Written
# for bash 3.2 (the Air's /bin/bash) and for Linux, because CI reads these
# files too: no associative arrays, no mapfile, no ${var,,}.
#
# ADR-098 is the contract this file encodes: the six headless services live in
# the system launchd domain under dev.voitech.homelab.<service>, and the
# heartbeat sender is the only user agent we own on purpose.
# ---------------------------------------------------------------------------

HOMELAB_DOMAIN="dev.voitech.homelab"
HOMELAB_USER="paperclip"
HOMELAB_HOME="/Users/paperclip"
HOMELAB_STATE_DIR="$HOMELAB_HOME/.config/homelab"
HOMELAB_SERVICES_ENV="$HOMELAB_STATE_DIR/services.env"
HOMELAB_HEARTBEAT_ENV="$HOMELAB_STATE_DIR/heartbeat.env"
HOMELAB_HEARTBEAT_TOKEN_FILE="$HOMELAB_STATE_DIR/heartbeat-token"
HOMELAB_LOG_DIR="$HOMELAB_HOME/Library/Logs/homelab"
HOMELAB_DRILL_LOG="$HOMELAB_LOG_DIR/drills.jsonl"
HOMELAB_LIBEXEC="/usr/local/libexec/homelab"
HOMELAB_DAEMON_DIR="/Library/LaunchDaemons"
HOMELAB_AGENT_DIR="$HOMELAB_HOME/Library/LaunchAgents"
# Port the k3s host-watch receiver publishes for heartbeat ingest. LAN/Netbird
# only (NodePort), never through Cloudflare: the ingest path carries a token but
# it has no business being on the public internet.
HOMELAB_HEARTBEAT_URL_DEFAULT="http://192.168.1.179:30270/heartbeat"

# The eight headless services, in start order. Keep this list and the plists in
# launchd/daemons/ in step: tests/host-tree-check.sh fails otherwise.
HOMELAB_SERVICES="hermes-gateway paperclip minio-lan-proxy litellm-lan-proxy gemini-tunnel syncthing hermes-dashboard voicebox-server"

svc_label() { printf '%s.%s' "$HOMELAB_DOMAIN" "$1"; }

# The variable that carries the service's command line inside services.env.
svc_var() { printf 'SVC_%s_CMD' "$(printf '%s' "$1" | tr '-' '_' | tr '[:lower:]' '[:upper:]')"; }

svc_port() {
  case "$1" in
    hermes-gateway)  echo 8642 ;;
    paperclip)       echo 3100 ;;
    minio-lan-proxy) echo 9000 ;;
    litellm-lan-proxy) echo 4000 ;;
    gemini-tunnel)   echo 8083 ;;
    syncthing)       echo 8384 ;;
    hermes-dashboard) echo 9119 ;;
    voicebox-server) echo 17493 ;;
    *) return 1 ;;
  esac
}

# Path probed for a liveness answer. gemini-tunnel is an ssh port-forward and
# litellm-lan-proxy is a socat relay, so a TCP connect is the only honest check
# (http there would reach the far end / there is no HTTP endpoint to ask).
# The gateway's model route needs an API key: probing that every 60 s only wrote
# `API server rejected invalid API key` into the gateway log. /health on 8642
# answers 200 with no key.
svc_health_path() {
  case "$1" in
    hermes-gateway)  echo "/health" ;;
    paperclip)       echo "/" ;;
    minio-lan-proxy) echo "/minio/health/live" ;;
    litellm-lan-proxy) echo "" ;;
    gemini-tunnel)   echo "" ;;
    syncthing)       echo "/rest/noauth/health" ;;
    # The dashboard runs with its auth gate on (dashboard.public_url is non-loopback),
    # so almost every route answers 401. /api/health is on the dashboard's own
    # public allowlist (hermes_cli/dashboard_auth/public_paths.py) and needs no cookie.
    hermes-dashboard) echo "/api/health" ;;
    # Voicebox answers /health without a key and without touching a model, so it
    # is a true liveness probe rather than a "did the process load 5 GB" probe.
    voicebox-server)  echo "/health" ;;
  esac
}

# launchd restarts a crashed job no faster than this. The gateway and Paperclip
# both run migrations / drain on start, so they get a longer leash.
svc_throttle() {
  case "$1" in
    hermes-gateway|paperclip) echo 30 ;;
    *) echo 10 ;;
  esac
}

# Recovery-time objective per service, seconds. These are *targets*: the
# measured numbers live in RUNBOOK.md and are only filled in by a drill.
svc_rto() {
  case "$1" in
    hermes-gateway)  echo 90 ;;
    paperclip)       echo 120 ;;
    minio-lan-proxy) echo 30 ;;
    litellm-lan-proxy) echo 30 ;;
    gemini-tunnel)   echo 30 ;;
    syncthing)       echo 30 ;;
    hermes-dashboard) echo 30 ;;
    # Measured 2026-11-17: 48-55 s from launchd start to a 200 on /health
    # (torch + MLX import before uvicorn binds). Not a slow network, a slow runtime.
    voicebox-server) echo 60 ;;
  esac
}

# A command the installer may use when a service has no old LaunchAgent to derive
# it from and services.env has none either. Only for services that were never an
# agent. No secrets, ever: HERMES_HOME points at the profile, which holds the .env.
# PATH is deliberately the short, version-free list: the pinned tool dirs under
# ~/.hermes/tools change on every Hermes update, and a dashboard needs none of them.
# --skip-build is not optional. Without it every start re-runs `npm ci` in the
# live Hermes checkout (all workspaces, plus an Electron download), and a crash
# loop rewrites node_modules under the running gateway. Seen on 2026-11-08: a
# GitHub 503 for Electron turned each start into a failed npm ci (GUL-1111).
# The web UI is built once by hand after a Hermes update (README).
svc_default_cmd() {
  case "$1" in
    hermes-dashboard)
      printf '%s' "/usr/bin/env HERMES_HOME=$HOMELAB_HOME/.hermes PATH=$HOMELAB_HOME/.hermes/node/bin:$HOMELAB_HOME/.hermes/hermes-agent/.hermes/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin $HOMELAB_HOME/.hermes/hermes-agent/.hermes/bin/hermes dashboard --host 127.0.0.1 --port 9119 --no-open --skip-build"
      ;;
    *) return 1 ;;
  esac
}

now_s() { date +%s; }
now_h() { date '+%Y-%m-%d %H:%M:%S'; }

# TCP connect test that works on macOS (nc) and Linux (bash /dev/tcp).
port_open() {
  local port="$1"
  if command -v nc >/dev/null 2>&1; then
    nc -z 127.0.0.1 "$port" >/dev/null 2>&1
    return $?
  fi
  (exec 3<>"/dev/tcp/127.0.0.1/$port") >/dev/null 2>&1
}

# "Is the service serving?" — port open, and for HTTP services any answer below
# 500 counts. A 401/403 means the process is alive and guarding, which is up,
# not down; treating auth as failure is how probes lie.
svc_up() {
  local svc="$1" port path code
  port=$(svc_port "$svc") || return 1
  port_open "$port" || return 1
  path=$(svc_health_path "$svc")
  [ -z "$path" ] && return 0
  code=$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:$port$path" 2>/dev/null || echo 000)
  case "$code" in
    000|5??) return 1 ;;
    *) return 0 ;;
  esac
}

# Seconds until the service is up again, or "" on timeout. Polls every second:
# a 1 s granularity is honest for RTO numbers measured by hand.
wait_up() {
  local svc="$1" timeout="${2:-180}" start elapsed
  start=$(now_s)
  while :; do
    elapsed=$(( $(now_s) - start ))
    svc_up "$svc" && { echo "$elapsed"; return 0; }
    [ "$elapsed" -ge "$timeout" ] && { echo ""; return 1; }
    sleep 1
  done
}

# Wait until the port is genuinely free, or the timeout expires.
#
# Needed by every "kill it, time the restart" measurement: a process that has
# just been SIGKILLed keeps its listening socket accepting for a moment while the
# kernel finishes with it, so a timer started at the kill can record 0 s - a
# number that looks like a perfect result and measures nothing. Time from the
# closed port, not from the signal.
wait_closed() { # $1 = port, $2 = timeout (default 15)
  local port="$1" timeout="${2:-15}" i=0
  while [ "$i" -lt "$timeout" ]; do
    port_open "$port" || return 0
    sleep 1; i=$((i + 1))
  done
  return 1
}

require_darwin() {
  if [ "$(uname -s)" != "Darwin" ]; then
    printf 'this action only runs on the Mac (%s here); use --dry-run to see the plan\n' "$(uname -s)" >&2
    return 1
  fi
}

require_root() {
  if [ "$(id -u)" -ne 0 ]; then
    printf 'this action needs root (it writes %s and drives the system launchd domain)\n' "$HOMELAB_DAEMON_DIR" >&2
    return 1
  fi
}

# True (0) when this very process is running inside the service it is about to
# act on. Killing that service then kills the caller, and whatever the caller
# was doing is lost. On 2026-10-30 an agent run measured `--kill paperclip`
# from inside a Paperclip heartbeat: it killed the server hosting it and took
# two other agents' runs down with it. A drill that dies before it writes its
# own result has measured nothing.
caller_hosted_by() { # $1 = service name
  local svc="${1:-}" pid cmd pattern=""
  [ -n "$svc" ] || return 1
  case "$svc" in
    paperclip)
      # A Paperclip heartbeat always carries at least one of these.
      if [ -n "${PAPERCLIP_RUN_ID:-}${PAPERCLIP_TASK_ID:-}${PAPERCLIP_AGENT_ID:-}" ]; then
        return 0
      fi
      pattern='paperclipai'
      ;;
    hermes-gateway) pattern='gateway run' ;;
    *) return 1 ;;
  esac
  pid=$$
  while :; do
    case "${pid:-}" in ''|*[!0-9]*) return 1 ;; esac
    [ "$pid" -gt 1 ] || return 1
    cmd=$(ps -o command= -p "$pid" 2>/dev/null) || return 1
    case "$cmd" in *"$pattern"*) return 0 ;; esac
    pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')
  done
}

appliance_uid() { id -u "$HOMELAB_USER" 2>/dev/null; }

# ---------------------------------------------------------------------------
# Claude Code auth (GUL-641, corrected by GUL-661). On 2026-10-30 the Claude
# Code PM agent lost its login at 05:30 and nobody was told for nine hours: the
# agent sat in `error` while its ticket stayed parked. The silence was the
# defect; the login was the symptom.
#
# GUL-641 watched `claude auth status` for it, and that was wrong. A managed run
# never touches ~/.claude: the server builds a throwaway home per run
# ($TMPDIR/paperclip-ai-<company>-<grant>-), points CLAUDE_CONFIG_DIR at its
# `provider/` subdirectory, blanks every inherited auth env var, and hands
# Claude the token from the Paperclip AI connection in the child environment
# (CLAUDE_CODE_OAUTH_TOKEN, or ANTHROPIC_API_KEY for an API-key connection).
# The stub in ~/.claude answered `loggedIn: false` for a day while every run
# authenticated fine. That is not a weak signal, it is a signal about a
# different login.
#
# The agent row is no better. `status` is live-only, so it flips to idle
# mid-check, and `errorReason` is sticky: at 18:2xZ it still carried the 16:13Z
# auth failure while the 18:18Z run was healthy. Reading either one, or both,
# pages forever.
#
# What is faithful is the run row. The process that actually failed records
# status, errorCode, error and finishedAt, so the check reads the newest
# FINISHED run for the agent and nothing else. An in-flight row is skipped, so a
# live status flip has no vote at all.
#
# Returns one line, never a secret:
#   alive                 the last finished run succeeded
#   dead:<reason>         the last finished run failed on authentication
#   unknown:<reason>      cannot tell: no key, API unreachable, no finished run
#                         in the window, or the last run failed for another
#                         reason
#
# Only a positive auth failure is `dead` and only `succeeded` is `alive`.
# Everything else is `unknown`: logged, never paged. A watchdog that cries wolf
# gets ignored inside a week, and then the real outage looks like the noise.
CLAUDE_AGENT_ID="${CLAUDE_AGENT_ID:-97efeb2d-5b3a-4110-b893-6cbcbb29164c}"
CLAUDE_COMPANY_ID="${CLAUDE_COMPANY_ID:-0e2eb054-4cb6-4ea1-a2e7-2b1894285d8c}"
# 26 h: the daily PM round fires at 05:30, so a finished run older than that
# means nobody has tried the credential since, and that is not evidence either
# way. A window beats "the newest row whatever its age" because a fixed login
# with no runs after it would otherwise page for days.
CLAUDE_RUN_WINDOW_HOURS="${CLAUDE_RUN_WINDOW_HOURS:-26}"
CLAUDE_RUN_LIMIT="${CLAUDE_RUN_LIMIT:-20}"

# The key the daemon can see. The LaunchDaemon sets HERMES_HOME, not the key
# itself, so the profile .env is the source. Read, never printed.
claude_paperclip_key() {
  local key="${PAPERCLIP_API_KEY:-}" env_file
  if [ -z "$key" ]; then
    env_file="${HERMES_HOME:-$HOMELAB_HOME/.hermes}/.env"
    if [ -r "$env_file" ]; then
      key=$(. "$env_file" >/dev/null 2>&1; printf '%s' "${PAPERCLIP_API_KEY:-}")
    fi
  fi
  printf '%s' "$key"
}

# Raw run rows for the agent, newest first. CLAUDE_AUTH_RUNS_JSON_FILE replays a
# recorded body instead of the network, which is how the test suite proves every
# branch with no server and no key.
claude_auth_runs_json() {
  local key url body
  if [ -n "${CLAUDE_AUTH_RUNS_JSON_FILE:-}" ]; then
    cat "$CLAUDE_AUTH_RUNS_JSON_FILE"
    return 0
  fi
  key=$(claude_paperclip_key)
  [ -n "$key" ] || { echo "unknown:no-paperclip-key"; return 0; }
  url="${PAPERCLIP_API_URL:-http://127.0.0.1:3100}"
  case "$url" in */api) : ;; *) url="$url/api" ;; esac
  body=$(curl -s -m 10 -H "Authorization: Bearer $key" \
    "$url/companies/$CLAUDE_COMPANY_ID/heartbeat-runs?agentId=$CLAUDE_AGENT_ID&limit=${CLAUDE_RUN_LIMIT}" 2>/dev/null) || true
  [ -n "$body" ] || { echo "unknown:paperclip-api-unreachable"; return 0; }
  printf '%s' "$body"
}

# The verdict for a run list, separated from the fetch so a recorded body can be
# replayed. Reads the JSON array on stdin.
claude_runs_verdict() {
  local py src
  py=$(command -v python3 2>/dev/null) || { cat >/dev/null; echo "unknown:no-python3"; return 0; }
  # The program goes in -c, so stdin stays free for the JSON body.
  src=$(cat <<'PY'
import json, sys
from datetime import datetime, timezone

# The Claude adapter emits claude_auth_required on the CLI lane and translates
# the shared acpx code into it on the ACP lane; adapter_auth_missing comes from
# the sandbox login probe. All three mean "sign in again".
AUTH_CODES = {"claude_auth_required", "acpx_auth_required", "adapter_auth_missing"}
AUTH_PHRASES = ("failed to authenticate", "oauth session expired", "sign-in failed")


def stamp(row):
    ts = row.get("finishedAt")
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


try:
    window_h = float(sys.argv[1]) if len(sys.argv) > 1 else 26.0
except ValueError:
    window_h = 26.0

try:
    runs = json.load(sys.stdin)
except Exception:
    print("unknown:runs-unreadable")
    raise SystemExit(0)

if not isinstance(runs, list) or not runs:
    print("unknown:no-runs")
    raise SystemExit(0)

finished = [r for r in runs if isinstance(r, dict) and stamp(r)]
if not finished:
    # Only in-flight or queued rows: nothing has finished, so nothing is proven.
    print("unknown:no-finished-run")
    raise SystemExit(0)


def classify(row):
    """One finished row -> verdict, or None when it says nothing about the login."""
    status = str(row.get("status") or "")
    code = str(row.get("errorCode") or "").strip()
    message = str(row.get("error") or "").strip().lower()
    if status == "succeeded":
        return "alive"
    if status != "failed":
        # cancelled / timed_out / killed: the row speaks about the issue or the
        # host, not about whether the credential works.
        return None
    if code.lower() in AUTH_CODES or any(p in message for p in AUTH_PHRASES):
        return "dead:run-%s" % (code or "auth-message")
    if code.lower() == "provider_quota" or "quota" in message or "usage limit" in message:
        # A quota refusal is an answer from the provider: the credential
        # authenticated and only the allowance ran out. Not a login alarm.
        return "alive"
    return None


# Newest finished row that actually says something. A cancelled run above an
# auth failure must not silence the alarm, and an in-flight row never votes.
verdict = None
for row in sorted(finished, key=stamp, reverse=True):
    verdict = classify(row)
    if verdict is not None:
        break
if verdict is None:
    print("unknown:no-informative-run")
    raise SystemExit(0)

age_h = (datetime.now(timezone.utc) - stamp(row)).total_seconds() / 3600.0
if age_h > window_h:
    print("unknown:last-finished-run-too-old")
    raise SystemExit(0)

print(verdict)
PY
)
  "$py" -c "$src" "${CLAUDE_RUN_WINDOW_HOURS}"
}

# The verdict the callers act on.
claude_auth_state() {
  local raw
  raw=$(claude_auth_runs_json)
  case "$raw" in
    unknown:*) printf '%s\n' "$raw" ;;
    *) printf '%s' "$raw" | claude_runs_verdict ;;
  esac
}

# One place for the words, so the hourly daemon and a hand-run of the legacy
# watchdog cannot drift apart. The first sentence is fixed by GUL-641 AC2; the
# rest exists because "restart it" is the wrong instinct here and the wrong
# subcommand (`claude login`) is the other one.
claude_auth_alert_message() { # $1 = verdict, e.g. dead:run-claude_auth_required
  printf 'claude code auth dead: run claude auth login (%s). HUMAN action, not a restart - no daemon kickstart, no agent restart and no reboot will refresh an expired OAuth session. Use `claude auth login`, or /login in an interactive session; `claude login` is not a subcommand.' "${1#dead:}"
}

# One-line summary of who owns the console. Trust this, never `who` — a logged
# out Mac keeps a stale console entry in utmp, which cost us an hour on
# 2026-10-29.
console_owner() { stat -f%Su /dev/console 2>/dev/null || echo unknown; }

# ---------------------------------------------------------------------------
# Claude Code credential drift and expiry (GUL-691, ADR-110)
#
# Two copies of one credential exist: the SOPS file (survives a Paperclip
# rebuild) and the user-scoped `ai.credential` secret in Paperclip's vault
# (what a managed run is actually handed). They are equal only until someone
# accepts a "Connect Anthropic" card: Connect writes a fresh ~8 h access token
# as a NEW vault version and never touches the SOPS copy. The grant reads
# `versionSelector: "latest"`, so the next 05:30 round authenticates with the
# wrong credential and dies, and nothing has ever noticed until it does.
#
# So: compare the two digests, assert the SOPS value still has setup-token
# shape, and report the token's age. Never print, log or compare values — the
# digests are sha256(utf8 value), which is what Paperclip stores.
# ---------------------------------------------------------------------------

CLAUDE_TOKEN_SOPS_FILE=${CLAUDE_TOKEN_SOPS_FILE:-$HOMELAB_HOME/claude-code-oauth.sops.yaml}
# Mint date only: "minted=YYYY-MM-DD". Metadata, never the token.
CLAUDE_TOKEN_MINT_FILE=${CLAUDE_TOKEN_MINT_FILE:-$HOMELAB_STATE_DIR/claude-token-mint}
CLAUDE_TOKEN_COMPANY_ID=${CLAUDE_TOKEN_COMPANY_ID:-0e2eb054-4cb6-4ea1-a2e7-2b1894285d8c}
CLAUDE_TOKEN_KUBE_NS=${CLAUDE_TOKEN_KUBE_NS:-paperclip}
# Empty = look up the CNPG primary by label at use time (the instance name moved
# from paperclip-db-1 to -2 in the 2026-11-12 node move; never hard-code it).
CLAUDE_TOKEN_KUBE_DB_POD=${CLAUDE_TOKEN_KUBE_DB_POD:-}
claude_token_db_pod() { # $1 = kubectl
  if [ -n "$CLAUDE_TOKEN_KUBE_DB_POD" ]; then printf '%s' "$CLAUDE_TOKEN_KUBE_DB_POD"; return; fi
  "$1" get pod -n "$CLAUDE_TOKEN_KUBE_NS" -l cnpg.io/cluster=paperclip-db,cnpg.io/instanceRole=primary \
    -o jsonpath='{.items[0].metadata.name}'
}
CLAUDE_TOKEN_SECRET_ID=${CLAUDE_TOKEN_SECRET_ID:-}
# A setup token lives about a year; alert 30 days out.
CLAUDE_TOKEN_LIFETIME_DAYS=${CLAUDE_TOKEN_LIFETIME_DAYS:-365}
CLAUDE_TOKEN_WARN_DAYS=${CLAUDE_TOKEN_WARN_DAYS:-30}

# Which family a value belongs to, as a word. Never prints the value: a caller
# decides what to say, and the answer is one of these three tokens.
claude_token_shape() { # $1 = the credential value
  case "$1" in
    sk-ant-oat01-*) printf 'setup' ;;
    sk-ant-api03-*) printf 'api-key' ;;
    '') printf 'empty' ;;
    *) printf 'other' ;;
  esac
}

# kubectl, wherever it lives. A system LaunchDaemon's PATH does not include
# ~/.local/bin, which is where the Air keeps the binary.
claude_token_kubectl() {
  if [ -n "${KUBECTL_BIN:-}" ] && [ -x "$KUBECTL_BIN" ]; then printf '%s' "$KUBECTL_BIN"; return 0; fi
  local c
  c=$(command -v kubectl 2>/dev/null) && { printf '%s' "$c"; return 0; }
  for c in "$HOMELAB_HOME/.local/bin/kubectl" /opt/homebrew/bin/kubectl /usr/local/bin/kubectl; do
    [ -x "$c" ] && { printf '%s' "$c"; return 0; }
  done
  return 1
}

# "<version>|<sha256>" of the live vault value, or empty. Read-only, and the
# only reader of the Paperclip database in this file.
claude_token_vault_digest() {
  local kc
  kc=$(claude_token_kubectl) || return 0
  "$kc" exec -n "$CLAUDE_TOKEN_KUBE_NS" "$(claude_token_db_pod "$kc")" -c postgres -- \
    psql -U postgres -d paperclip -At -F'|' -c \
    "select v.version, v.value_sha256 from company_secret_versions v
       join company_secrets s on s.id = v.secret_id
      where v.revoked_at is null
        and s.company_id = '$CLAUDE_TOKEN_COMPANY_ID'
        and s.scope = 'user'
        and s.name ilike '%claude%'
      order by v.version desc limit 1;" 2>/dev/null | head -1
}

# "<sha256> <shape>" of the SOPS copy, or empty when it cannot be read. The
# value never leaves this function.
claude_token_sops_fields() {
  [ -f "$CLAUDE_TOKEN_SOPS_FILE" ] || return 0
  command -v sops >/dev/null 2>&1 || return 0
  local plain val
  plain=$(sops --decrypt "$CLAUDE_TOKEN_SOPS_FILE" 2>/dev/null) || return 0
  val=$(printf '%s\n' "$plain" | awk -F': *' '/CLAUDE_CODE_OAUTH_TOKEN:/ {print $2; exit}' \
          | tr -d '"'"'"'\r\n')
  [ -n "$val" ] || return 0
  printf '%s %s\n' "$(printf '%s' "$val" | shasum -a 256 | awk '{print $1}')" "$(claude_token_shape "$val")"
  unset val plain
}

# Mint date as YYYY-MM-DD, or empty. Metadata file, not a credential.
claude_token_mint_date() {
  [ -f "$CLAUDE_TOKEN_MINT_FILE" ] || return 0
  awk -F= '/^minted=/ {print $2; exit}' "$CLAUDE_TOKEN_MINT_FILE" 2>/dev/null | tr -d ' \r'
}

# Days left on a ~1-year token. Prints "bad-date" rather than guessing.
claude_token_days_left() { # $1 = minted YYYY-MM-DD, $2 = today YYYY-MM-DD
  local py
  py=$(command -v python3 2>/dev/null) || { printf 'bad-date'; return 0; }
  "$py" - "$1" "${2:-$(date -u +%Y-%m-%d)}" "${CLAUDE_TOKEN_LIFETIME_DAYS}" <<'PY'
import sys
from datetime import date
try:
    mint = date.fromisoformat(sys.argv[1])
    today = date.fromisoformat(sys.argv[2])
    life = int(sys.argv[3])
except ValueError:
    print("bad-date")
    raise SystemExit(0)
print(life - (today - mint).days)
PY
}

# The verdict, from four non-secret inputs so a fixture can drive every branch.
#   $1 = SOPS sha256 (empty when unreadable)
#   $2 = shape word (setup|api-key|other|empty)
#   $3 = vault "<version>|<sha256>" (empty when unreadable)
#   $4 = minted YYYY-MM-DD (may be empty: then no expiry claim is made)
#   $5 = today YYYY-MM-DD (defaults to UTC today)
claude_token_verdict() {
  local sops_sha="$1" shape="$2" vault="$3" mint="$4" today="${5:-$(date -u +%Y-%m-%d)}"
  local version vault_sha days
  case "$shape" in
    setup) ;;
    *) printf 'badshape:%s\n' "${shape:-empty}"; return 0 ;;
  esac
  if [ -z "$sops_sha" ]; then printf 'unknown:no-sops-digest\n'; return 0; fi
  case "$vault" in
    *'|'*) ;;
    *) printf 'unknown:vault-unreadable\n'; return 0 ;;
  esac
  version=${vault%%|*}
  vault_sha=${vault##*|}
  if [ "$vault_sha" != "$sops_sha" ]; then
    printf 'mismatch:v%s\n' "$version"
    return 0
  fi
  if [ -z "$mint" ]; then
    printf 'ok:v%s\n' "$version"
    return 0
  fi
  days=$(claude_token_days_left "$mint" "$today")
  case "$days" in
    bad-date) printf 'unknown:bad-mint-date\n' ;;
    *)
      if [ "$days" -le 0 ]; then
        printf 'expired:%s\n' "$days"
      elif [ "$days" -le "$CLAUDE_TOKEN_WARN_DAYS" ]; then
        printf 'expiring:%s\n' "$days"
      else
        printf 'ok:v%s %s days left\n' "$version" "$days"
      fi
      ;;
  esac
}

# Gather the inputs and return the verdict. Unknown is never green and never a
# page: a check that cannot read its two sources must say so in the log, not
# pretend the credential is fine.
claude_token_state() {
  local fields sops_sha shape vault mint
  fields=$(claude_token_sops_fields)
  if [ -z "$fields" ]; then
    if [ ! -f "$CLAUDE_TOKEN_SOPS_FILE" ]; then
      printf 'unknown:no-sops-copy\n'
    else
      printf 'unknown:sops-unreadable\n'
    fi
    return 0
  fi
  sops_sha=${fields%% *}
  shape=${fields##* }
  vault=$(claude_token_vault_digest)
  mint=$(claude_token_mint_date)
  claude_token_verdict "$sops_sha" "$shape" "$vault" "$mint"
}

# The words the daemon sends. One place, so the alert and the RUNBOOK cannot
# drift. Every message that needs a human names the exact command.
claude_token_alert_message() { # $1 = verdict
  local store="$HOMELAB_HOME/Projects/homelab-2nd/host/paperclip-air/bin/homelab-claude-token-store.sh"
  case "$1" in
    mismatch:*)
      printf '%s' "claude code credential drifted: Paperclip's vault secret (${1#mismatch:}) is no longer the setup token in the SOPS copy. That is what accepting a 'Connect Anthropic' card does - it writes a fresh 8-hour access token over the setup token, and the next 05:30 round dies with claude_auth_required. HUMAN action: run 'claude setup-token | $store --rotate' on the Air (mint, store, rotate and prove in one command). Do NOT just click Connect: that is the overwrite. Not a restart, not a reboot."
      ;;
    badshape:*)
      printf '%s' "claude code credential has the wrong shape (${1#badshape:}): the SOPS copy is not an 'sk-ant-oat01-' setup token, so replacing the vault value with it would break the PM round. An 'sk-ant-api03-' key moves the agent onto per-token billing; anything else is not a Claude Code setup token. HUMAN action: run 'claude setup-token | $store --rotate' on the Air."
      ;;
    expired:*)
      printf '%s' "claude code setup token has EXPIRED (${1#expired:} days left): renew it before the 05:30 round fails. HUMAN action: run 'claude setup-token | $store --rotate' on the Air."
      ;;
    expiring:*)
      printf '%s' "claude code setup token expires in ${1#expiring:} days. Not urgent, but do it while the Mac is awake: 'claude setup-token | $store --rotate'. HUMAN action, not a restart."
      ;;
    *)
      printf '%s' "claude code credential check: ${1} (no action)"
      ;;
  esac
}

# ---- Hermes profiles the nightly state.db backup must cover (GUL-1573) ----
# The backup and the watchdog used to share a hard-coded list
# (default andrzej florian szarik zdzislaw). billcipher and matejko were added
# later and silently never got backed up. One definition, read from disk:
#   * "default" is the Hermes root ($HOME itself) when it has a config.yaml;
#   * a named profile is any profiles/<name>/ that has a config.yaml.
# An empty profiles/<name>/ dir (careerpa) is not a profile. A real profile
# whose state.db is missing still counts: the backup reports it as a failure.
# Bash 3.2 (macOS): no mapfile, no nullglob reliance.
hermes_profiles() {
  local home="$1" d
  [ -f "$home/config.yaml" ] && printf 'default\n'
  for d in "$home"/profiles/*/; do
    [ -f "${d}config.yaml" ] && basename "$d"
  done | LC_ALL=C sort
  return 0
}

# hermes_state_db HOME PROFILE -> path of that profile's state.db
hermes_state_db() {
  if [ "$2" = "default" ]; then
    printf '%s/state.db\n' "$1"
  else
    printf '%s/profiles/%s/state.db\n' "$1" "$2"
  fi
}

# hermes_backup_missing LOG HOME -> one line per expected profile that is NOT
# in the last "SUCCESS profiles=[...]" line of the backup log; the single line
# "<no SUCCESS line>" when there is none. Empty output = every profile is backed up.
hermes_backup_missing() {
  local log="$1" home="$2" last p
  last=$(grep 'SUCCESS profiles=' "$log" 2>/dev/null | tail -1)
  if [ -z "$last" ]; then
    printf '%s\n' '<no SUCCESS line>'
    return 0
  fi
  last=${last#*profiles=[}
  last=${last%%]*}
  for p in $(hermes_profiles "$home"); do
    case " $last " in
      *" $p "*) ;;
      *) printf '%s\n' "$p" ;;
    esac
  done
  return 0
}

# ---- vault restic backup freshness (GUL-1577) -------------------------------
# vault-backup.sh writes ~/.config/vault-backup/last-run ("<ISO-8601Z> ok <snaps>")
# ONLY after a successful run, so its age is the whole signal: a failed run, a
# job that never ran, and a cache it cannot read all leave it stale. It failed
# three nights in a row (2026-11-13..15) with nothing watching it.
# vault_backup_state STATUS_FILE NOW_EPOCH [MAX_AGE_H=26]
#   -> "ok <age_h>" | "stale <age_h> <ts>" | "missing" | "unreadable <first line>"
homelab_status_state() {
  local f="$1" now="$2" max_h="${3:-26}" line ts state epoch age_h
  [ -f "$f" ] || { printf 'missing\n'; return 0; }
  line=$(head -1 "$f" 2>/dev/null)
  ts=${line%% *}
  state=$(printf '%s' "$line" | awk '{print $2}')
  epoch=$(python3 -c 'import sys,datetime; print(int(datetime.datetime.strptime(sys.argv[1],"%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()))' "$ts" 2>/dev/null)
  if [ -z "$epoch" ] || [ "$state" != "ok" ]; then
    printf 'unreadable %s\n' "$line"
    return 0
  fi
  age_h=$(( (now - epoch) / 3600 ))
  if [ "$age_h" -ge "$max_h" ]; then
    printf 'stale %s %s\n' "$age_h" "$ts"
  else
    printf 'ok %s\n' "$age_h"
  fi
  return 0
}

# vault_backup_state STATUS_FILE NOW_EPOCH [MAX_AGE_H=26]
vault_backup_state() { homelab_status_state "$1" "$2" "${3:-26}"; }

# ---- Paperclip DB dumps: offsite copy + local retention (GUL-2498) -----------
# Paperclip writes paperclip-<YYYYMMDD-HHMMSS>.sql.gz into
# ~/.paperclip/instances/default/data/backups every morning (~09:33, through the
# paperclip-pg-dump shim). Until GUL-2498 nothing shipped them off the Air: the
# whole board — issues, comments, runs — lived on one SSD. vault-backup.sh ships
# the newest dump nightly with the restic tag paperclip-db and writes
# ~/.config/vault-backup/last-db-run; the watchdog checks that file at 36 h.
# Selection and retention live here so the offline test can prove both.
#   paperclip_db_newest DIR      -> newest paperclip-*.sql.gz (empty if none)
paperclip_db_newest() {
  local dir="$1"
  [ -d "$dir" ] || return 0
  ls -1 "$dir"/paperclip-*.sql.gz 2>/dev/null | LC_ALL=C sort -r | head -1
  return 0
}

# paperclip_db_prune_local DIR KEEP [DRY=0]
#   -> "deleted <path>" / "would-delete <path>" per file beyond the newest KEEP
# Never called when the offsite copy failed: local dumps are the last resort.
paperclip_db_prune_local() {
  local dir="$1" keep="${2:-7}" dry="${3:-0}" n=0 f
  [ -d "$dir" ] || return 0
  [ "$keep" -ge 1 ] 2>/dev/null || keep=1
  ls -1 "$dir"/paperclip-*.sql.gz 2>/dev/null | LC_ALL=C sort -r | while IFS= read -r f; do
    n=$((n + 1))
    [ "$n" -le "$keep" ] && continue
    if [ "$dry" = "1" ]; then
      printf 'would-delete %s\n' "$f"
    elif rm -f "$f"; then
      printf 'deleted %s\n' "$f"
    else
      printf 'could-not-delete %s\n' "$f"
    fi
  done
  return 0
}

# paperclip_db_backup_state STATUS_FILE NOW_EPOCH [MAX_AGE_H=36]
# last-db-run is written by the nightly 02:40 run, so a healthy file is 24 h old
# when the next run starts; 36 h leaves 12 h of slack for one missed kick (the
# dump itself is ~17 h old at backup time — Paperclip writes it at ~09:33 and
# only one new dump per day exists, so that lag is inherent, not a fault).
paperclip_db_backup_state() { homelab_status_state "$1" "$2" "${3:-36}"; }

# ---- agent rule files (GUL-1572, pending ADR "agent rule files ... owned by Wojtek") ----
# Every file that steers an agent on the Air: the Hermes personas, the Paperclip
# external bundles, and the Paperclip-managed bundles. Shared by the nightly
# restic "agent-rules" snapshot (vault-backup.sh) and watchdog check 10. The
# Hermes instruction gate exempts all of ~/.hermes, so a SOUL.md edit can only
# be detected, not prevented.
agent_rules_files() {
  local home="$1" f
  for f in "$home/.hermes/SOUL.md" "$home"/.hermes/profiles/*/SOUL.md \
           "$home"/paperclip-agents/*/AGENTS.md \
           "$home"/.paperclip/instances/default/companies/*/agents/*/instructions/AGENTS.md; do
    [ -f "$f" ] && printf '%s\n' "$f"
  done
  return 0
}

# sha256 of each file, "<sha>  <path>" (shasum on macOS, sha256sum on Linux CI)
homelab_sha256() {
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 "$@"; else sha256sum "$@"; fi
}

# agent_rules_hashes HOME -> "<sha>  <path>" per rule file, sorted by path
agent_rules_hashes() {
  local f
  agent_rules_files "$1" | while IFS= read -r f; do homelab_sha256 "$f"; done | LC_ALL=C sort -k2
  return 0
}

# agent_rules_changed OLD NEW (two agent_rules_hashes outputs, as files)
#   -> "added|changed|removed <path>" lines, sorted; empty when nothing moved
agent_rules_changed() {
  awk 'NR==FNR { old[$2] = $1; next }
       { seen[$2] = 1
         if (!($2 in old)) print "added " $2
         else if (old[$2] != $1) print "changed " $2 }
       END { for (p in old) if (!(p in seen)) print "removed " p }' "$1" "$2" | LC_ALL=C sort
  return 0
}

# ---------------------------------------------------------------------------
# FLUX fence (2026-11-30 post-mortem). FLUX runs ONLY on the M1 Max, through
# `ssh m1max '~/.local/bin/gpu-slot.sh run flux2-klein -- …'`. On this 16 GB Air
# two FLUX loads (16.5 + 14 GB) starved watchdogd and kernel-panicked the host
# at 15:07; Szarik had built ~/.venvs/sou-flux here itself, as its skill told it
# to. The venv was renamed to sou-flux.DISABLED-use-m1max and the model deleted.
# Prints one line per thing that brings FLUX back to this host; nothing = fenced.
#   $1 = home directory to inspect. FLUX_FENCE_PGREP overrides pgrep (tests).
flux_on_air_findings() {
  local home="$1" d pg="${FLUX_FENCE_PGREP:-pgrep}" pids
  [ -d "$home/.venvs/sou-flux" ] && echo "venv $home/.venvs/sou-flux"
  for d in "$home"/.cache/huggingface/hub/models--black-forest-labs--FLUX*; do
    [ -d "$d" ] && echo "model $d"
  done
  pids=$("$pg" -f '/sou-flux/bin/python' 2>/dev/null | paste -sd, - || true)
  [ -n "$pids" ] && echo "process pid $pids (sou-flux python running on this host)"
  return 0
}
