# RUNBOOK — the Air (`paperclip`, 192.168.1.191)

Written for the bad evening: something is down, you are on a phone or a laptop, nobody is sitting
at the Mac. Every command here works over SSH with no GUI session. Context: ADR-098, and the
2026-10-29 incident (`homelab/tracking/2026-10-29-windowserver-logout-outage.md`).

## 0. The single command if all else fails

```bash
ssh paperclip@192.168.1.191
sudo /usr/local/libexec/homelab/homelab-recover-appliance.sh
```

Re-runnable, starts anything not listening, prefers launchd, falls back to a detached `nohup` when
a service has no daemon installed. It never starts a second copy of a healthy service.

## 1. Is it the host, the session, or one service?

```bash
stat -f%Su /dev/console          # root = no GUI session (fine now); a username = someone is logged in
who                              # do NOT trust this: it keeps a stale console entry after a logout
sudo launchctl print system/dev.voitech.homelab.paperclip | head -20   # state = running?
curl -s -o /dev/null -w '%{http_code}\n' https://paperclip.voitech.dev  # what the world sees
```

| Symptom | Meaning | Action |
|---|---|---|
| `:3100` refuses, `/dev/console` = root | service down, session gone | `homelab-recover-appliance.sh` |
| `:3100` refuses, `launchctl print` says running | process wedged | `sudo launchctl kickstart -k system/dev.voitech.homelab.paperclip` |
| public 502/503 but `:3100` answers | Cloudflare tunnel (`cloudflared` is a daemon, it should be up) | `sudo launchctl print system/com.cloudflare.cloudflared` |
| no heartbeat in the cluster for >7 min, services answer | heartbeat sender broken, or the LAN path to k3s | `sudo launchctl print system/dev.voitech.homelab.heartbeat` |
| Mattermost says `HostWatchHeartbeatMissing` and the Mac is unreachable | host asleep/off/hung | check power and `pmset -g`; expect Cloudflare 502s |

## 2. Supervision: what must be true

```bash
sudo ./bin/homelab-install-daemons.sh --status
```

Seven system daemons (`hermes-gateway`, `paperclip`, `minio-lan-proxy`, `litellm-lan-proxy`,
`gemini-tunnel`, `syncthing`, `hermes-dashboard`),
**no** matching user agents, and the heartbeat sender as a system daemon too (ADR-126 — it used to be
a user agent, which on a headless host meant it never ran). If a service shows both `loaded` and
`YES` (agent present) you have two owners: run the installer, which fixes it.

Legacy watchdog: if `sudo launchctl print system/dev.voitech.homelab-watchdog` still exists, remove
it — launchd is the supervisor now (ADR-098).

```bash
sudo launchctl bootout system/dev.voitech.homelab-watchdog
sudo rm /Library/LaunchDaemons/dev.voitech.homelab-watchdog.plist
sudo rm /usr/local/sbin/homelab-appliance-watchdog.sh
```

### 2a. Converting a host whose services are *live orphans* (the 2026-10-29 leftover)

The installer derives each service's command from the LaunchAgent it replaces and then boots that
agent out. After the 2026-10-29 recovery the agents were **on disk but unloaded** (no `gui/501`
exists headless) while the processes the interim watchdog had started were alive, `PPID 1`, and
holding the ports. In that state the naive order is actively harmful: the daemon bootstraps, hits
`EADDRINUSE`, and `KeepAlive` turns it into a crash loop *behind* a healthy-looking orphan — two
supervisors and no owner.

The order that works, and the reason for each step:

```bash
# 0. put the commands in place first, so nothing is derived from a JXA wrapper
sudo -u paperclip ~/.config/homelab/gen-services-env.py       # or write services.env by hand

# 1. kill the interim supervisor FIRST, or it resurrects the orphans inside 120 s
sudo launchctl bootout system/dev.voitech.homelab-watchdog
sudo rm /Library/LaunchDaemons/dev.voitech.homelab-watchdog.plist

# 2. retire the agents before the ports change hands (they are unloaded, so this
#    is only file state - a GUI login mid-cutover would otherwise load them)
mv ~/Library/LaunchAgents/{ai.hermes.gateway,io.paperclip.server,io.paperclip.minio-proxy,ai.hermes.gemini-tunnel,sh.brew.syncthing}.plist \
   ~/Library/LaunchAgents.h2-336-backup-*/

# 3. now kill the orphans: they are PPID 1, so nothing else will
for p in 9000 4000 3100 8083 8384 8642; do sudo lsof -nP -iTCP:$p -sTCP:LISTEN -t | xargs -r sudo kill -TERM; done
# syncthing keeps a monitor parent: pkill -f 'syncthing --no-browser' as well

# 4. bootstrap once the ports are free, then prove it
for s in minio-lan-proxy litellm-lan-proxy paperclip gemini-tunnel syncthing hermes-gateway; do
  sudo launchctl enable "system/dev.voitech.homelab.$s"
  sudo launchctl bootstrap system "/Library/LaunchDaemons/dev.voitech.homelab.$s.plist"
done
sudo ./bin/homelab-install-daemons.sh --status      # every row loaded, no agent
ps -Ao ppid,command | grep -E 'gateway run|paperclip/cli|minio_proxy|syncthing' | grep '^ *1 '   # must be empty
```

Killing `hermes-gateway` ends any Hermes agent run in flight, including the one doing the cutover.
Do it from a detached script (`python3 -c 'os.setsid()'`-style double fork) or with a person at the
Mac; a run is not a supervisor and its unposted work dies with it.

### 2b. `hermes-dashboard` (GUL-1111)

Not part of the 2026-10-30 cutover: it was never an agent, so the installer uses its documented
default command (README, section `hermes-dashboard`) when `services.env` has no
`SVC_HERMES_DASHBOARD_CMD`. No secrets in that line.

- Install: `sudo ./bin/homelab-install-daemons.sh` (re-run is safe). Check with `--status`, then
  `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9119/api/health` (expect 200).
- Restart: `sudo launchctl kickstart -k system/dev.voitech.homelab.hermes-dashboard`.
- **Before exposing it:** `dashboard.public_url: https://hermes.voitech.dev` must be set in
  `config.yaml`. On a loopback bind Hermes v0.22.7 enables its auth gate only for a non-loopback
  `public_url` (`hermes_cli/web_server_boundary.py`, `public_hosts_engage_gate`). Without it, tunnel
  traffic arrives from loopback and gets in with no password.
- `HostWatchComponentDown` for `hermes-dashboard` means the heartbeat could not get an answer from
  `/api/health` for 5 minutes. Look at `~/Library/Logs/homelab/hermes-dashboard.err.log` first.

## 3. Boot resilience (attended only)

A MacBook Air has **no IPMI and no PDU**. There is no out-of-band power control: every recovery
path on this host is software, so a dead power supply means a human and a cable.

```bash
sudo pmset -g | grep -E 'autorestart|standby|autopoweroff| sleep'
# required on AC: autorestart 1, sleep 0, standby 0, autopoweroff 0
sudo defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser   # must be paperclip
sudo ls -l /etc/kcpassword                                                    # root:wheel 0600
```

Auto-login only runs at **boot**, never after a logout — and it was pointing at a deleted account
(`wojciechgula`) for nine days, which is why the Mac sat at a login window for two hours.
Proving it needs an attended reboot:

```bash
sudo ./bin/homelab-drill-session-loss.sh --reboot-attended --i-am-at-the-mac
# after the host is back:
stat -f%Su /dev/console      # must print paperclip; if it prints root, auto-login is broken
```

If it prints `root`, re-seed the auto-login password (`/etc/kcpassword`) and re-run. **Never reboot
unattended until this has printed `paperclip` at least once.**

## 4. The drills (a drill that has never run is not a plan)

```bash
sudo ./bin/homelab-drill-session-loss.sh --kill all          # crash RTO per service
sudo ./bin/homelab-drill-session-loss.sh --session-loss --i-am-at-the-mac
sudo ./bin/homelab-drill-session-loss.sh --restore            # checklist, then --record
./bin/homelab-drill-session-loss.sh --report
```

Results land in `~/Library/Logs/homelab/drills.jsonl`, one line per service per drill. Paste the
measured numbers into the table below — the *target* column is a promise, the *measured* column is
the truth.

| Service | Port | RTO target | Measured (kill -9) | Measured (session loss) | RPO |
|---|---|---|---|---|---|
| `hermes-gateway` (6 profiles) | 8642 | 90 s | *not measured* — killing it on purpose ends the run doing the killing (§2a); needs the attended drill | *pending drill* | ≤ 24 h — `~/.hermes` snapshot at 03:30 to OMV MinIO `hermes-state-backups` (ADR-071) |
| `paperclip` | 3100 | 120 s | **14 s** (2026-10-30) | *pending drill* | minutes — CNPG WAL → OMV MinIO (barman plugin), daily base backup 03:00, 30 d retention |
| `minio-lan-proxy` | 9000 | 30 s | **1 s** (2026-10-30) | *pending drill* | none needed (stateless relay) |
| `litellm-lan-proxy` (health: TCP connect) | 4000 | 30 s | *pending drill* | *pending drill* | none needed (stateless relay; Paperclip AI gateway depends on it) |
| `gemini-tunnel` | 8083 | 30 s | **1 s** (2026-10-30) | *pending drill* | none needed (stateless ssh forward) |
| `syncthing` | 8384 | 30 s | **1 s** (2026-10-30) | *pending drill* | ≤ minutes (peer-to-peer; the vault lives on the other side too) |
| `hermes-dashboard` | 9119 | 30 s | *not measured* | *pending drill* | none needed (stateless UI over `~/.hermes`, which has its own backup) |
| whole platform after a logout | — | 300 s | — | *pending drill* | — |

Measurements are the crash drill (`--kill <service>`): the service is SIGKILLed and the clock starts
when its port goes *free*, not when the signal lands. Timing from the signal recorded `0 s` for
`paperclip` on 2026-10-30, because a dying process's listening socket keeps accepting for a moment —
a zero that looks like a perfect result and measures nothing. The `drills.jsonl` line from that first
run is left in place; the number above is from the corrected re-run.

Only the four services with no other dependency were drilled headless. `hermes-gateway` and the
session-loss row need a person at the Mac.

Restore drills have their own two rows: `restore-paperclip` (CNPG + MinIO → scratch namespace →
working UI) and `restore-hermes` (`~/.hermes` from the 03:30 snapshot → gateway starts). Both are
recorded with `--record restore-paperclip <seconds> pass`.

## 5. Alerting

Two independent signals, both *off the Air* (in k3s, `apps/host-watch`), because the Mac cannot
alert about itself when it is the thing that is dead:

1. **HTTP probe**, every 60 s, of `https://paperclip.voitech.dev`, `https://chat.voitech.dev` and
   `https://status.voitech.dev`; Mattermost after 3 consecutive failures.
2. **Heartbeat**, expected every 60 s from `homelab-heartbeat.sh`; `HostWatchHeartbeatMissing` fires
   when the last beat is older than 7 minutes. This is the only check that survives the host being
   logged out, asleep or switched off — which is exactly why the sender is a *system* daemon since
   ADR-126: it has to keep beating while nobody is logged in.

The beat also reports the session, and that is a second alert rather than a hidden detail:
`console_user` (who owns `/dev/console`, `root` = nobody), `gui_session` (does an Aqua session exist
at all) and `gui_expected` (is this host supposed to have one, from `HOMELAB_GUI_EXPECTED` in
`~/.config/homelab/heartbeat.env`, default 0). `HostWatchSessionGone` fires when `gui_expected` is 1
and `gui_session` is 0 — the 2026-10-29 WindowServer logout — while silence means the host is gone.
On the Air `gui_expected` stays 0 on purpose: nobody is supposed to be logged in.

The heartbeat also carries per-component health (`hermes-gateway`, `paperclip`, `minio-lan-proxy`,
`litellm-lan-proxy`, `gemini-tunnel`, `syncthing`, `hermes-dashboard`), which is how the Hermes API gets watched at all: it binds
`127.0.0.1:8642` on the Air and only a process on the Air can see it.

### 5a. Claude Code auth is dead (GUL-641, signal corrected in GUL-661)

- **Symptom:** Claude Code runs finish in about 13 seconds with `errorCode: claude_auth_required` and
  `Failed to authenticate: OAuth session expired and could not be refreshed`, and the ticket sits
  parked. On 2026-10-30 it sat there for nine hours with nobody told.
- **What does NOT mean it is broken:** `claude auth status` printing `"loggedIn": false`. A managed
  run never touches `~/.claude`: Paperclip builds a throwaway home per run
  (`$TMPDIR/paperclip-ai-<company>-<grant>-`), points `CLAUDE_CONFIG_DIR` at its `provider/`
  subdirectory, blanks every inherited auth env var and passes the token from the AI connection in
  the child environment. `~/.claude/.credentials.json` can stay an empty 192-byte stub for days
  while every run authenticates. The agent row is no better: `status` is live-only and
  `errorReason` is sticky, so it keeps naming a failure that has already been fixed.
- **Check (what does mean it):** the newest *finished* run for the agent. The hourly
  `com.gulasz101.hermes-memory-watchdog` reads it and logs `check9 claude_auth=alive` or
  `check9 claude_auth=dead reason=run-claude_auth_required` to
  `~/.hermes/logs/hermes-memory-watchdog.log`. For the verdict alone:
  `/usr/local/libexec/homelab/hermes-memory-watchdog.sh --claude-auth-only`. By hand:

  ```bash
  set -a; . ~/.hermes/.env; set +a
  curl -s -H "Authorization: Bearer $PAPERCLIP_API_KEY" \
    "http://127.0.0.1:3100/api/companies/0e2eb054-4cb6-4ea1-a2e7-2b1894285d8c/heartbeat-runs?agentId=97efeb2d-5b3a-4110-b893-6cbcbb29164c&limit=5" \
    | python3 -c 'import json,sys; [print(r["status"], r["errorCode"], r["finishedAt"]) for r in json.load(sys.stdin)]'
  ```

  `succeeded` on the top finished row is healthy. `failed claude_auth_required` is dead. A row with
  no `finishedAt` is still running and proves nothing either way.
- **Fix:** re-authenticate the Anthropic AI connection (Agents, Claude Code, AI connection, Test, then
  Save changes) **and then rotate the credential to a setup token** — see 5b. Re-authenticating alone
  buys about eight hours: the connection stores one `claudeAiOauth.accessToken`, keeps no refresh
  token, and has no write-back path for Anthropic (`ai-connection-runtime.js` skips the credential-file
  branch for anthropic; ADR-110). `claude auth login` or `/login` only matters when the adapter uses
  the host login instead of a managed connection. Re-authentication is a **human** action: no daemon
  kickstart, no agent restart and no reboot will refresh an expired OAuth session, and `claude login`
  is not a subcommand.
- **The trap that makes it recurrent (GUL-691):** accepting the "Connect Anthropic" card writes a
  fresh 8-hour access token as a **new vault version over the setup token**. The SOPS copy still looks
  right, the grant reads `versionSelector: "latest"`, and the next 05:30 round dies. Since GUL-691 the
  hourly `hermes-memory-watchdog` compares the SOPS digest with the live vault digest (`check9b`) and
  alerts `claude code credential drifted: …` with the fix command, so this is caught the first morning
  after it happens, not by a dead round. Verdict on demand:

  ```bash
  /usr/local/libexec/homelab/hermes-memory-watchdog.sh --claude-token-only
  #   claude-token: ok:v3 355 days left
  #   claude-token: mismatch:v4      -> the Connect overwrite, fix it with 5b
  #   claude-token: expiring:29      -> the token is nearly a year old, renew with 5b
  #   claude-token: unknown:no-sops-copy -> 5b has never been done on this host
  ```

  `unknown:*` is never green and never pages: it means the check cannot read one of its two sources
  (SOPS file or the Paperclip database), and the fix for that is not a login.

### 5b. Give the Claude connection a setup token — one command (GUL-642, GUL-691, ADR-110)

Do this once a year, and immediately after any re-authentication in 5a. The whole owner step is one
line. It stores the token in SOPS, rotates the Paperclip vault secret, records the mint date, and
proves both copies match — printing `MATCH … version N` and nothing token-shaped.

```bash
claude setup-token | ~/Projects/homelab-2nd/host/paperclip-air/bin/homelab-claude-token-store.sh --rotate
#   wrote …/claude-code-oauth.sops.yaml (encrypted, N bytes)
#   minted  ~/.config/homelab/claude-token-mint records 2026-10-31 (metadata only, no token)
#   rotated  vault secret <id> to version 4 via http://127.0.0.1:3100/api
#   MATCH  vault secret <id> version 4 has the same sha256 as the SOPS copy
```

The token goes in on stdin and never on a command line: the SOPS write is `umask 077` + in-place
encryption, the HTTP body is stdin, and the bearer rides in a curl config on a file descriptor. `ps`
cannot see it, and the script greps its own SOPS file for the token prefix before finishing.

**One-time, before the first `--rotate`:** the rotate route needs a **board** credential, not an agent
key (`assertBoard`). Create a board API key for your own user in the Paperclip UI —
<https://paperclip.voitech.dev/company/settings/secrets>, your user → API keys → Create — then:

```bash
printf '%s' '<the pcp_board_… key>' | ~/Projects/homelab-2nd/host/paperclip-air/bin/homelab-claude-token-store.sh --store-board-key
```

That writes `~/paperclip-board-token.sops.yaml` (encrypted, 0600, plaintext removed). Board keys expire
after 30 days by default, so expect to repeat this line monthly; the rotate path says so plainly when
the key is missing or rejected.

**Fallback, if `--rotate` cannot run** (no board key, or you are on a machine without the vault): the
script still writes and encrypts the SOPS copy, then prints the board URL of the secret and the sha256
prefix you should see. Paste the value into <https://paperclip.voitech.dev/company/settings/secrets>
(rotate the "…'s Claude subscription account" secret), then prove it:

```bash
~/Projects/homelab-2nd/host/paperclip-air/bin/homelab-claude-token-store.sh --verify   # expect: MATCH … version N
```

**Then record the mint date.** The hand rotation writes nothing on this host, so without this line the
watchdog's 30-day expiry warning has nothing to age: it will report `ok:vN` with no days-left figure,
and the token goes from "looks fine" to dead without a warning. Metadata only — a date, never a value.
Defaults to today, UTC; pass the date you actually minted if it was not today:

```bash
~/Projects/homelab-2nd/host/paperclip-air/bin/homelab-claude-token-store.sh --record-mint
#   minted  ~/.config/homelab/claude-token-mint records 2026-10-31 (metadata only, no token)
~/Projects/homelab-2nd/host/paperclip-air/bin/homelab-claude-token-store.sh --record-mint 2026-10-28
```

`--rotate` does this for you on the way past; the fallback is a person pasting a value into the UI, so
it is the one path that has to be told when the credential was born.

`MATCH` plus a version number above the pre-rotation one is the whole check; the next managed run
picks the value up because the grant's credential ref is `versionSelector: "latest"`. A setup token
lives about a year — the watchdog warns 30 days out — and the old one is revoked from the Claude
account settings.

**What the shape guard does and does not prove.** It refuses anything that is not `sk-ant-oat01-…`,
and it names an `sk-ant-api03-…` key for what it is (per-token billing, wrong connection method). It
cannot tell a setup token from a Connect access token of the same family; the digest comparison in
`check9b` is what catches that overwrite, which is why the alarm exists.

Do not "fix" a drift by clicking Connect: that is the overwrite. Rotate.


Seeding the heartbeat token (once, after `apps/host-watch` has reconciled):

```bash
# on a box with the age key
sops -e -i apps/host-watch/host-watch-heartbeat-token.sops.yaml   # edit the plaintext value first
sops -d apps/host-watch/host-watch-heartbeat-token.sops.yaml | yq -r '.stringData.token'
# then on the Air:
printf '%s' '<that value>' > ~/.config/homelab/heartbeat-token && chmod 600 ~/.config/homelab/heartbeat-token
```

## 6. Housekeeping that is now ours

- **Logs.** launchd appends forever to `~/Library/Logs/homelab/*.log`. Check size monthly; rotate
  by hand (`: > file` after a `kill -HUP`-free restart) or add a `newsyslog.d` entry.
- **Scheduled jobs are daemons too (ADR-107, ADR-108).** `com.gulasz101.hermes-state-backup`
  (daily 03:30), `com.gulasz101.hermes-memory-watchdog` (hourly) and the factory guard live in
  `/Library/LaunchDaemons` with `UserName=paperclip`. They used to be LaunchAgents and went silent
  the moment the 2026-10-29 WindowServer kill unloaded the GUI session. Nothing scheduled belongs in
  `~/Library/LaunchAgents` — if you find one there, install it with
  `bin/homelab-install-scheduled-jobs.sh` instead. Check the truth with
  `sudo ./bin/homelab-install-scheduled-jobs.sh --status`; a hand-run job is not a substitute for a
  schedule that fires.
- **After a macOS major upgrade,** re-run `--status` and one drill: system-domain launchd semantics
  and `UserName` daemons' access to the user's home are the things that break.

### 6a. The Paperclip server's own hourly database backup (GUL-1331)

`paperclipai` backs the DB up itself, **hourly at :05**, into `~/.paperclip/instances/default/data/backups`.
With engine `auto` it tries `pg_dump` first and, on any error, silently drops to a JavaScript dump
that reads every table with `SELECT * FROM <table>` and writes one `INSERT` per row. There is no
`pg_dump` on this Mac, so every hour spent ~5 minutes escaping 2.4 GB (2.1 GB of it `heartbeat_runs`
JSONB) and held the board's pool connection while it did it.

The fix on this host: a shim that ignores the host in the connection string and runs the `pg_dump`
that ships **inside** the CNPG primary pod (looked up by label; `paperclip-db-2` since 2026-11-12) — same 17.11 build as the server, no Homebrew, nothing new on
the host. Source of truth: `bin/paperclip-pg-dump`, installed to `/usr/local/bin/paperclip-pg-dump`
(root:wheel 0755). It emits **plain SQL on stdout**; the server does the gzip itself.

Two delivery levers, deliberately redundant:

1. `pg_dump` symlinks to the shim, on the paths the daemon actually searches:
   `/usr/local/bin/pg_dump` (live today — the running daemon's `PATH` is
   `/opt/homebrew/Cellar/node@24/24.22.0/bin:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:...`,
   **no `~/.local/bin`**) and `~/.local/bin/pg_dump` (for the on-disk plist `PATH`, which leads with
   it — that one only applies after a restart). `spawn(process.env.PAPERCLIP_PG_DUMP_PATH ||
   "pg_dump")` resolves the bare name through `PATH` **on every run**, not at process start — so
   this lever needs **no restart**. Check with
   `ps -Eww -p $(pgrep -f "paperclipai run --instance default") | tr ' ' '\n' | grep ^PATH=` and
   `launchctl print system/dev.voitech.homelab.paperclip | sed -n '/environment = {/,/}/p'`.
2. `PAPERCLIP_PG_DUMP_PATH=/usr/local/bin/paperclip-pg-dump` on the `SVC_PAPERCLIP_CMD` line in
   `/Users/paperclip/.config/homelab/services.env` (0600, host state, not in git). That file is
   `eval`ed by `/usr/local/libexec/homelab/homelab-service-run.sh`, so it is read at daemon start —
   this is the one that survives a restart or reboot. **Do not** use `~/.paperclip/.env` for this:
   the server's dotenv loader there is wired to the agent JWT only, not to general settings.

Caveat: `runDatabaseBackup` picks the native path only when
`backupEngine === "pg_dump" || (backupEngine === "auto" && !hasBackupTransforms(opts))`. If Instance
Settings ever get `excludeTables` / `nullifyColumns` transforms, the JavaScript engine is chosen on
purpose and this shim is bypassed, whatever the env says.

```sh
# how long the last three took and where they landed (JS engine ~290 s, pg_dump <90 s)
grep -a "Automatic database backup complete" ~/Library/Logs/homelab/paperclip.log | tail -3
# a pg_dump dump is all COPY; a JavaScript dump has zero COPY lines and thousands of INSERTs
/usr/bin/gzip -dc ~/.paperclip/instances/default/data/backups/<newest>.sql.gz \
  | grep -c '^COPY public\.'                                  # expect ~201
/usr/bin/gzip -dc ~/.paperclip/instances/default/data/backups/<newest>.sql.gz \
  | grep -c '^INSERT INTO'                                   # expect 0

# rollback (either lever alone does nothing; remove both and you are back on the slow JS engine)
sudo /bin/rm -f /usr/local/bin/pg_dump /Users/paperclip/.local/bin/pg_dump
#   and strip PAPERCLIP_PG_DUMP_PATH from SVC_PAPERCLIP_CMD in ~/.config/homelab/services.env, then
sudo /bin/launchctl kickstart -k system/dev.voitech.homelab.paperclip
```

Restart only when the board is idle: `launchctl kickstart` kills in-flight runs and `Heartbeat` rows
left in `running` block agents. Removing the symlink alone is enough to fall back at the next hour.

## 7. Moving the whole fleet between models (GUL-769)

Every agent's primary model is pinned in four places, and they have to agree or the fleet ends up
half on a subscription and half on a metered API. `bin/repin-fleet-model.sh` moves all of them:

| surface | where |
|---|---|
| Hermes root (Bill Cipher) | `~/.hermes/config.yaml` → `model.default` |
| Hermes profiles | `~/.hermes/profiles/*/config.yaml` → `model.default` |
| Paperclip runners | `adapterConfig.model`, via `PATCH /agents/:id` on the local API |
| OpenCode CLI | `~/.config/opencode/opencode.json` → `model` **and** `small_model` |

```bash
R=/usr/local/libexec/homelab/repin-fleet-model.sh
$R --to-ollama --dry-run     # what would move, changes nothing
$R --to-ollama               # onto the Ollama Pro subscription; probes first and
                             # refuses if the weekly allowance is still walled
$R --to-ds                   # back onto DeepSeek's metered API; never waits
tail -40 ~/Library/Logs/homelab/repin-fleet-model.log
cat ~/Library/Logs/homelab/repin-fleet-model.status.json
```

Things worth knowing before you run it:

- **`--to-ds` is the escape hatch** and is always safe: the metered API has no allowance to exhaust.
  If the fleet starts throwing 429s mid-week, that one command ends it.
- **Every edit is backed up** next to the original as `*.bak-gul769-<ts>`, and the script restores
  the backup itself if the result is not exactly a one-line change to the key it aimed at.
- **No gateway restart.** The Hermes API server re-reads `config.yaml` per request, so a
  `model.default` change lands on the next run. Restarting `ai.hermes.gateway` hits every profile at
  once and is the owner's call (house rule), never this script's.
- **`-ollama` has a 128k context window, `-ds` has 1M.** Nothing in the fleet prompts anywhere near
  128k today, but a long Pi session is where that would first bite.
- **The script follows `$HERMES_HOME`.** Run it from inside a Hermes profile shell and
  `$HERMES_HOME` is that profile's directory, so "hermes root" becomes *this profile* and the other
  profiles are never looked at — it exits `0` having moved only the runners. Run it as
  `HERMES_HOME=/Users/paperclip/.hermes bin/repin-fleet-model.sh --to-ds` (GUL-972).
- **A model group in `GET /v1/models` is not a served model.** `longcat-2.5-preview-free-go` and
  `space-bunny-free-go` are listed and answer `Model is unavailable`. Probe the route with a real
  chat request before you point anything at it.
- **Forced `tool_choice` is refused by `-ds`** (`Thinking mode does not support this tool_choice`).
  Probe with `tool_choice: "auto"`; a forced-tool test will call a healthy route broken. The
  `-ollama` route also answers as upstream model `deepseek-flash` — that is ADR-121's fallback
  chain, not a misrouted request.
- **Claude Code is deliberately not touched** — it spends the Anthropic subscription, a different
  pocket (ADR-106).
- Exit codes: `0` repinned · `2` route walled, fleet left where it was · `1` **partial — the fleet is
  split, fix it by hand.**

## 8. Public hostnames on this host (`hermes.voitech.dev`, GUL-1118)

Two hostnames reach this Mac through the **same** remotely-managed tunnel
(`2f0a0fe5-aef9-4765-828a-0197bd53aafa`, `cfd_tunnel`, config source `cloudflare`), so the ingress
list is one object: editing it means resending **both** entries plus the `http_status:404`
catch-all, or the other hostname disappears.

| Hostname | Ingress service | DNS | Access app |
|---|---|---|---|
| `paperclip.voitech.dev` | `http://192.168.1.191:3100` | CNAME → `<tunnel>.cfargotunnel.com`, proxied | none (the board has its own login) |
| `hermes.voitech.dev` | `http://127.0.0.1:9119` (Hermes dashboard, ADR-098 daemon) | same, record `468c72d48a6e49314811c549b6cf7a77` | `hermes` (`2ab595f9-d262-4828-8fd8-0e2bf65d554d`), Service Auth, 24 h |

The tunnel runs on this host, so `127.0.0.1:9119` in the ingress is the dashboard's loopback bind —
the daemon never listens on the LAN (`curl` to `192.168.1.191:9119` must fail), and the tunnel is the
only way in. Cloudflare terminates TLS at the edge and WebSockets pass through by default; both
entries deliberately carry **no** `httpHostHeader` rewrite, because the dashboard checks `Host`
against `dashboard.public_url` in `~/.hermes/config.yaml`.

```bash
# what the world sees, no credentials: must be 403 (Service-Auth-only app), never 200
curl -s -o /dev/null -w '%{http_code}\n' https://hermes.voitech.dev/api/health
# with CF-Access-Client-Id/-Secret: 200 for /api/health, and 401 for /api/config until Hermes login
# the route is right but the host is closed? compare the app's aud with the kid in the login redirect
```

Access is deny-by-default: the app is closed unless a policy **matches** you. While
`hermes-control-phone` did not exist the app carried a single `Everyone-Block` deny policy, so the
host was gated the whole time it was reachable. When the service token is added it becomes one
`non_identity` (Service Auth) policy including that token id — the block policy goes, and the closed
state is re-proven by a header-less 403 and a wrong-token 403, not by assumption.

State since 2026-11-08: exactly one policy, `hermes-control-phone` (`non_identity`, service token id
`f9d86690-914e-4cac-9e24-6380b5aac9c3`). The policy must pick the token by its **UUID**, not by the
`<hex>.access` Client ID; our API token cannot list service tokens, so the policy is added by name in
the Zero Trust dashboard. A deny policy left at a lower precedence number wins over the allow policy,
so remove `Everyone-Block`-style policies once the real one exists.

Phone (Hermes Control): use **Sign in** (not the manual Token fields), URL
`https://hermes.voitech.dev`, *Custom headers → Add Cloudflare headers* with the service token, then
`admin` + the dashboard password (only its scrypt hash is on disk; the setup wizard writes
`password: ''`). To reset it, write a new `basic_auth.password_hash` via
`plugins.dashboard_auth.basic.hash_password`, rotate `basic_auth.secret`, and kickstart the daemon.
