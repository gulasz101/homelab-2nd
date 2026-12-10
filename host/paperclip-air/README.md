# `host/paperclip-air` — the Air's host-level configuration, in Git

Everything on this page lives on the **M1 MacBook Air** (`paperclip`, `192.168.1.191`), not in
Kubernetes. It is here because a host you cannot review or rebuild is a host you cannot recover:
on 2026-10-29 the platform was down for two hours and the recovery steps existed only in a shell
history.

- **Decision record:** [ADR-098](../../docs/adr/adr-098-one-supervisor-per-host-service-on-the-air.md)
  — root LaunchDaemons for the headless services, LaunchAgents only where a GUI session is required.
- **Incident that forced this:** `homelab/tracking/2026-10-29-windowserver-logout-outage.md` in the
  vault (WindowServer hang → direct logout → launchd unloaded every user agent → Cloudflare 502s
  for two hours, no alert).
- **Nothing here is applied by Flux.** Flux owns the cluster; these files are installed on the M1 Air
  by a human running one script, on purpose (guardrail: host config stays out of the reconciler,
  but it must be reviewable and restorable).

## What is in the tree

```
host/paperclip-air/
├── bin/
│   ├── homelab-lib.sh                     # what the Air runs: services, ports, RTOs, probes
│   ├── homelab-find-agent.sh              # locate the LaunchAgent a service used to run under
│   ├── homelab-install-daemons.sh         # THE installer: agents -> daemons, one owner, + rollback
│   ├── homelab-install-scheduled-jobs.sh  # ADR-107: the scheduled jobs -> system daemons
│   ├── homelab-install-gh-shim.sh         # gh auth inside Paperclip native-runner runs (GUL-3091)
│   ├── hermes-state-backup.sh             # nightly state.db -> MinIO (installed, never run from here)
│   ├── hermes-memory-watchdog.sh          # hourly: memory config + backup-job health
│   ├── homelab-service-run.sh             # exec wrapper every daemon calls (installed to /usr/local/libexec/homelab)
│   ├── homelab-recover-appliance.sh       # break-glass: bring back anything not serving, headless
│   ├── homelab-drill-session-loss.sh      # the drills, and the numbers they write down
│   ├── homelab-heartbeat.sh               # 60 s heartbeat: components, leaks, session -> k3s
│   ├── log-rotate.sh                      # copy+gzip+truncate the launchd logs in place (GUL-2497)
│   ├── kubectl-forward-probe.sh           # ad-hoc cluster access whose tunnel dies with the script
│   └── homelab-appliance-watchdog.sh      # LEGACY (2026-10-29 interim); refuses to run under model A
├── launchd/
│   ├── daemons/                           # system domain, UserName=paperclip, KeepAlive
│   │   ├── dev.voitech.homelab.hermes-gateway.plist
│   │   ├── dev.voitech.homelab.paperclip.plist
│   │   ├── dev.voitech.homelab.minio-lan-proxy.plist
│   │   ├── dev.voitech.homelab.litellm-lan-proxy.plist  # loopback 4000 -> k3s LiteLLM 192.168.1.179:30400 (socat)
│   │   ├── dev.voitech.homelab.gemini-tunnel.plist
│   │   ├── dev.voitech.homelab.syncthing.plist
│   │   ├── dev.voitech.homelab.hermes-dashboard.plist   # loopback only; phone reaches it via Cloudflare (GUL-1111)
│   │   ├── dev.voitech.homelab.voicebox-server.plist    # TTS backend for the billcipher profile, loopback 17493 (GUL-1723)
│   │   ├── com.gulasz101.hermes-state-backup.plist      # scheduled 03:30 (ADR-107/108)
│   │   ├── com.gulasz101.hermes-memory-watchdog.plist   # scheduled hourly (ADR-107/108)
│   │   ├── com.gulasz101.log-rotate.plist               # scheduled daily 01:20 (GUL-2497)
│   │   └── dev.voitech.homelab.heartbeat.plist          # every 60 s, headless (ADR-126)
│   └── agents/                            # empty: nothing on this host may need a login any more
├── tests/host-tree-check.sh               # CI gate: plist shape, one owner, no secrets, plan renders
├── tests/kubectl-forward-probe-check.sh   # CI gate: port-forwards cannot outlive the script
├── RUNBOOK.md                             # what a human does when something is down
└── README.md                              # this file
```

## The one rule

**One supervisor per service.** A service is either a root LaunchDaemon (survives logout, restarts
on crash, needs no console) or a user LaunchAgent (dies with the session). Never both. The installer
deletes the agent it replaces (backing it up first) and `tests/host-tree-check.sh` fails if this
tree ever ships both for the same name.

**Scheduled jobs are daemons too (ADR-107).** A job launchd *schedules* — not a service it
supervises — gets the same treatment: `launchd/daemons/`, `UserName=paperclip`, an explicit `HOME`,
installed by `bin/homelab-install-scheduled-jobs.sh`. A calendar job in `gui/501` does not fire
while nobody is logged in, and the Air spends most of its life with nobody logged in.

| Job | Label | Schedule | Script (installed to `/usr/local/libexec/homelab`) |
|---|---|---|---|
| Hermes state backup | `com.gulasz101.hermes-state-backup` | daily 03:30 | `hermes-state-backup.sh` |
| Memory watchdog | `com.gulasz101.hermes-memory-watchdog` | hourly | `hermes-memory-watchdog.sh` |
| Log rotation | `com.gulasz101.log-rotate` | daily 01:20 | `log-rotate.sh` |

The scripts live here (ADR-108) because a script that exists only in `~/.hermes/scripts/` on one
host cannot be reviewed, restored onto a replacement Air, or fixed through GitOps. `HERMES_HOME` is
passed in the plist — the installed script is no longer inside the Hermes tree and cannot infer it
from `$0`.

## `gh` inside Paperclip agent runs (GUL-3091)

Paperclip's native runner (`paperclip_runner` + ACPX, e.g. the Lodge town round on the
`Claude Code` agent) gives every run a **private throwaway `HOME`** under
`/private/tmp/paperclip-acpx-*`. `gh` therefore cannot see `~/.config/gh`, and the round failed with
`To get started with GitHub CLI, please run: gh auth login` even though the host was logged in.

`PATH` is the only host environment the ACPX sandbox forwards, so the host installs a `gh` wrapper
at `~/.local/bin/gh` with a link at `/usr/local/bin/gh` (login shells rebuild `PATH` from
`/etc/paths`, which has `/usr/local/bin` but not `~/.local/bin`). The wrapper sets
`GH_CONFIG_DIR=/Users/paperclip/.config/gh` for the `paperclip` user, copies no token, and steps
aside when a run already has `GH_CONFIG_DIR`, `GH_TOKEN` or `GITHUB_TOKEN`.

```
host/paperclip-air/bin/homelab-install-gh-shim.sh     # idempotent; re-run after a rebuild
```

`git` needs nothing: `ssh` takes its keys from the passwd entry, not `$HOME`, so factory checkouts
keep working in the sandbox. Root cause is a Paperclip gap (the Codex driver projects host GitHub
auth for sandboxed shells, the ACPX driver does not) — if a later Paperclip release fixes it, delete
the shim.

## Logs: rotate in place, because launchd never reopens the file

Every file under `~/Library/Logs/homelab/` is the `StandardOutPath` or `StandardErrorPath` of a
daemon in this tree. launchd opens it **once**, `O_APPEND`, and keeps that descriptor for the life
of the process. So the obvious rotation — rename `x.log` to `x.log.1`, let the daemon make a new
file — does not work here: the daemon keeps writing into the inode that is now `x.log.1`. The live
path stays empty and stops growing, the rotated file grows without limit, and `ls -lh` on the live
file lies about it. macOS `newsyslog` has no `copytruncate` flag (FreeBSD's `C`); Darwin's conf has
no way to say "and then empty it".

`bin/log-rotate.sh` does it by hand: stream the live bytes into `x.log.0.gz`, verify the gzip reads
back, top up with whatever was appended while gzipping (a second gzip member), shift the
generations, then **truncate in place** with `: > x.log`. Truncating is safe with `O_APPEND`: the
next write goes to the end of the file, which is now 0, so the same descriptor keeps logging into
the live path. Nothing is renamed.

Rotation rule: 100 MiB, or nothing written for 20 h and over 1 MiB. Seven generations (`.0.gz` …
`.6.gz`), and empty logs are left alone rather than becoming seven empty gzip files.

```bash
./bin/log-rotate.sh --status          # size, age, generations, due?
./bin/log-rotate.sh --dry-run         # what a run would rotate
./bin/log-rotate.sh --self-test       # proves the semantics with an O_APPEND writer, 6 s
sudo launchctl kickstart -k system/com.gulasz101.log-rotate   # run the real job now
```

The self-test is the check that matters: it starts a writer holding the fd across a rotation, then
asserts the live file keeps growing and the `.0.gz` does not. A newsyslog config cannot pass that
test on this host, which is why there is a script. It runs in CI as part of
`tests/host-tree-check.sh`.

## Ad-hoc cluster access: a forward must die with the script that opened it

The Air is not in the cluster, so a one-off check against a Service — Prometheus rules, Alertmanager
routing, a CNPG status — means a `kubectl port-forward` from here. Never open one with a detached
subshell:

```bash
# WRONG. This exact shape left two forwards running for 20 hours (GUL-728,
# and the same family in GUL-680).
cd /tmp && (kubectl -n observability port-forward svc/some-svc 19091:9090 >/dev/null 2>&1 &) ; sleep 4
curl -s http://127.0.0.1:19091/api/v1/rules
```

The subshell exits the moment the next command runs, and `kubectl port-forward` never exits on its
own. The child is reparented to launchd (`ppid 1`), keeps its local port for ever, and no supervisor
knows it exists: not the Hermes process registry (nothing registered it), not a shell, not this repo.
The next job that wants that port gets `address already in use` and no idea who owns it.

Use the wrapper. It runs the forward as a foreground child of the script, polls the socket until it
listens, runs the command you asked for, and kills the tunnel from a `trap ... EXIT` — on success, on
a failing command, and on `SIGTERM`/`Ctrl-C`. A busy local port is reported as a busy local port,
with the command that names the owner, instead of as a delayed kubectl error:

```bash
./bin/kubectl-forward-probe.sh observability prometheus-stack-kube-prom-prometheus \
    19091:9090 -- sh -c 'curl -sf http://127.0.0.1:19091/api/v1/rules > /tmp/rules.json'
```

No install step: run it straight out of the repo clone on the Air. `tests/kubectl-forward-probe-check.sh`
runs in CI and proves the socket is gone after success, after `exit 7`, and after `SIGTERM`, so the
next script copies this pattern instead of the subshell.

That is the fix. The net is `bin/homelab-heartbeat.sh`, which counts `kubectl ... port-forward`
processes older than 15 minutes into `leaks.kubectl_port_forward`; `HostWatchOrphanKubectlForward`
alerts when the count is above zero. The net only works if the installed sender is the one in this
repo — check with `diff -q bin/homelab-heartbeat.sh /usr/local/libexec/homelab/homelab-heartbeat.sh`.
It didn't, once (GUL-728): the sender here gained the leak counter and the Air kept the old copy for a
day. Since ADR-126 the installed copy is deployed by `homelab-install-scheduled-jobs.sh`, so a repo
change plus that one command is the whole upgrade.

## First install on a fresh Air

Assumes: macOS with Homebrew, the appliance user `paperclip` exists, and the services already run
once by hand (or by the old LaunchAgents). Run as `paperclip`, with `sudo` where shown.

```bash
# 0. get the repo onto the Air
git clone https://github.com/gulasz101/homelab-2nd ~/agent-skills/homelab-2nd
cd ~/agent-skills/homelab-2nd/host/paperclip-air

# 1. see what the installer would do (no root, no changes)
./bin/homelab-install-daemons.sh --dry-run

# 2. what owns what right now
sudo ./bin/homelab-install-daemons.sh --status

# 3. convert: reads each LaunchAgent's ProgramArguments, stores them in
#    ~/.config/homelab/services.env, retires the agent, bootstraps the daemon
sudo ./bin/homelab-install-daemons.sh

# 4. heartbeat sender — a SYSTEM daemon since GUL-732 (ADR-126): it must beat
#    with nobody logged in. Installed by step 6 below, not with launchctl by hand.
#    Seed its token first, as the appliance user:
mkdir -p ~/.config/homelab && chmod 700 ~/.config/homelab
printf '%s' "<the token from the host-watch SOPS secret>" > ~/.config/homelab/heartbeat-token
chmod 600 ~/.config/homelab/heartbeat-token
#    On a host that is supposed to have somebody logged in, also put in
#    ~/.config/homelab/heartbeat.env:  HOMELAB_GUI_EXPECTED=1
#    Headless (the Air): leave it unset, the default is 0 and no session alert fires.

# 5. break-glass command, installed where sudo can find it
sudo install -m 0755 bin/homelab-recover-appliance.sh /usr/local/libexec/homelab/
sudo install -m 0755 bin/homelab-lib.sh /usr/local/libexec/homelab/

# 6. the scheduled jobs (state backup, memory watchdog, heartbeat) — ADR-107/108/113
sudo ./bin/homelab-install-scheduled-jobs.sh --dry-run     # the plan
sudo ./bin/homelab-install-scheduled-jobs.sh --status      # who is scheduled where
sudo ./bin/homelab-install-scheduled-jobs.sh               # install + prove both once
tail -3 ~/.hermes/logs/hermes-state-backup.log             # a dated SUCCESS line
tail -3 ~/.hermes/logs/hermes-memory-watchdog.log          # a dated check line

# 7. prove it (a human must be at the M1 Air for the first two)
sudo ./bin/homelab-drill-session-loss.sh --kill all
sudo ./bin/homelab-drill-session-loss.sh --session-loss --i-am-at-the-mac
sudo ./bin/homelab-drill-session-loss.sh --reboot-attended --i-am-at-the-mac
./bin/homelab-drill-session-loss.sh --report
```

Log out and back in afterwards, then run `--status` again: no service may show both a daemon and
an agent.

## `services.env` — the command lives on the host, not in Git

The daemons all exec the same wrapper, which reads one line per service:

```bash
# /Users/paperclip/.config/homelab/services.env   (0600, paperclip:staff, NOT in git)
SVC_HERMES_GATEWAY_CMD='/Users/paperclip/.hermes/bin/hermes gateway run'
SVC_PAPERCLIP_CMD='cd /Users/paperclip/.paperclip/cli/current && exec node server/index.js'
...
```

Why: the repo is public and the command line carries installed paths, ports and occasionally
environment (nothing secret, but host-specific). The installer **derives it from the LaunchAgent it
replaces**, so the conversion preserves whatever actually worked instead of guessing. Edit a value
and `sudo launchctl kickstart -k system/dev.voitech.homelab.<service>`.

`hermes-dashboard` is the one service that was never a LaunchAgent, so there is nothing to derive.
For it the installer falls back to a documented default (`svc_default_cmd` in
`bin/homelab-lib.sh`) when `services.env` has no entry. It contains no secrets:

```bash
SVC_HERMES_DASHBOARD_CMD='/usr/bin/env HERMES_HOME=/Users/paperclip/.hermes PATH=/Users/paperclip/.hermes/node/bin:/Users/paperclip/.hermes/hermes-agent/.hermes/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin /Users/paperclip/.hermes/hermes-agent/.hermes/bin/hermes dashboard --host 127.0.0.1 --port 9119 --no-open --skip-build'
```

To change it, edit that line in `services.env` (an existing entry always wins; `--force` replaces it
with the default) and kickstart the daemon.

## `hermes-dashboard` (GUL-1111)

Port 9119, `127.0.0.1` only, label `dev.voitech.homelab.hermes-dashboard`, logs
`~/Library/Logs/homelab/hermes-dashboard{,.err}.log`. The phone reaches it through the Cloudflare
tunnel at `https://hermes.voitech.dev`; nothing listens on the LAN.

**Security: `config.yaml` must contain `dashboard.public_url: https://hermes.voitech.dev`.** On a
loopback bind, Hermes v0.22.7 turns its auth gate on only when `public_url` is a non-loopback host
(`hermes_cli/web_server_boundary.py`, `public_hosts_engage_gate`). The tunnel's traffic arrives from
loopback, so without that key it gets in with **no password**. Check it before you open the tunnel
route, and again after a Hermes update.

**Web UI build: by hand, after every Hermes update.** The daemon runs with `--skip-build`, so it
serves whatever is in `~/.hermes/hermes-agent/hermes_cli/web_dist`. Without the flag, every start
runs `npm ci` in the live checkout plus an Electron download. On 2026-11-08 a GitHub 503 for
Electron turned that into a crash loop that rewrote `node_modules` under the running gateway.
After `hermes update` (or a tag checkout), rebuild and restart:

```bash
T=~/.hermes/tools; PATH=$(ls -d $T/node-*/bin | tail -1):$(ls -d $T/npm-*/bin | tail -1):$PATH \
  bash -c 'cd ~/.hermes/hermes-agent && npm run build -w web'
sudo launchctl kickstart -k system/dev.voitech.homelab.hermes-dashboard
```

Use the npm under `~/.hermes/tools`: the one in `~/.hermes/node` has been broken since 2026-09-02
(`make-fetch-happen/lib/cache/` is missing).

Health probe: `/api/health`. It is on the dashboard's own no-auth allowlist, so the probe works with
the gate on. The heartbeat reports it as component `hermes-dashboard`, and the existing
`HostWatchComponentDown` alert (5 minutes down, critical) covers it. That is intended: a dead
dashboard is a real outage for the phone. Install the daemon before you deploy the updated
`homelab-lib.sh` that the heartbeat uses, or the alert fires on a service that does not exist yet.

If a service has no derivable command the installer refuses to install its daemon (a `KeepAlive`
daemon with an unknown command is a crash loop) and tells you which variable to fill in.

## `voicebox-server` (GUL-1723)

The Voicebox TTS backend behind the `billcipher` Hermes profile. Port 17493, `127.0.0.1` only,
label `dev.voitech.homelab.voicebox-server`, logs `~/Library/Logs/homelab/voicebox-server{,.err}.log`.
Not published: it is a local synthesis service for an agent, not a web app.

```bash
SVC_VOICEBOX_SERVER_CMD='/Applications/Voicebox.app/Contents/MacOS/voicebox-server --host 127.0.0.1 --port 17493 --data-dir /Users/paperclip/.hermes/profiles/billcipher/voicebox'
```

**`--data-dir` is not decoration.** The server defaults to `./data` next to its working directory.
Started from the profile it landed in `cache/scratch/data`, and Hermes reaps a scratch subtree that
sits idle for a day — the database (profiles, generations) would vanish under a *running* server,
which keeps the deleted inode and looks healthy until the next restart finds nothing. The durable
home is `~/.hermes/profiles/billcipher/voicebox`, and a `backups/` tarball of the old location sits
beside it from the cutover.

**Startup is slow on purpose:** torch + MLX import before uvicorn binds, measured 48-55 s to a 200
on `/health`. `svc_rto voicebox-server` is 60 s for that reason; the heartbeat does not treat the
first minute after a restart as a fault.

Health probe: `/health`, no key, does not load a model. It reports `model_loaded: false` on an idle
server — that is correct, models load on first synthesis, not at boot.

Break-glass start, for when the daemon is not loaded at all: `~/.hermes/profiles/billcipher/scripts/start-voicebox.sh`
(no-ops if the port already answers).

## Rollback

```bash
sudo ./bin/homelab-install-daemons.sh --rollback
```

Boots the daemons out, removes their plists, restores the backed-up LaunchAgents from
`~/Library/LaunchAgents.h2-336-backup-<timestamp>/`. They load at the next login; until then use
`homelab-recover-appliance.sh`.

## Host state Git does not own

Two user-scope config files carry behaviour the fleet feels but this tree cannot install, because
they hold credentials. Both are `600` on the Air and both fail *silently* when they are wrong.

| file | what it decides | one-line check |
| --- | --- | --- |
| `~/.hindsight/coding-agent.json` | Hindsight coding-agents plugin: API URL, fleet token, `autoInject` mode for claude-code / pi / opencode | `grep autoInject ~/.hindsight/coding-agent.json` must print `"pages"` (ADR on prompt-time injection) |
| `~/.hindsight/claude-code-hindsight-settings.json` | the hook block Claude Code merges from user scope | `grep -c dist/claude-hook.js ~/.hindsight/claude-code-hindsight-settings.json` |

A missing `autoInject` key is not an error to the plugin: it means `reflect`, which costs ~20 s per
prompt and times out (GUL-850). A reinstall of the plugin can drop it. Restore from the
`coding-agent.json.bak-*` beside it, or add the key back by hand.

## What this tree deliberately does not do

- **No reboot automation.** The MacBook Air has no IPMI and no PDU. Power-cut recovery rests on
  `pmset autorestart 1` + a working auto-login, and auto-login is only *proven* by an attended
  reboot (RUNBOOK.md, step 3).
- **No secrets.** Not one token, key or password. The heartbeat token file is referenced by path.
- **No GUI tooling.** Screenshots, `computer_use` and GUI browser automation keep living in the
  user session — see ADR-098 for which agents that affects.
