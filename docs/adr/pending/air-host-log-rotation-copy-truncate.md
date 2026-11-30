# Host logs are rotated in place by a scheduled daemon, never renamed

- **Status**: Pending
- **Date**: 2026-11-30
- **Issue**: GUL-2497; found on the 2026-11-30 Air outage post-mortem (tracking note `homelab/tracking/2026-11-30-paperclip-tunnel-down-cloudflared-binary-gutted.md`), which could not read the gateway log because `paperclip.log` was 2 GB and `tail` on it took minutes
- **Related**: ADR-107 (scheduled host jobs are system LaunchDaemons), ADR-108 (host scripts live in the repo), ADR-126 (the heartbeat is a daemon, not a user agent)

## Context

`~/Library/Logs/homelab/` on the Air holds the stdout and stderr of every daemon in `host/paperclip-air/`. Nothing rotated them. On 2026-11-30 the directory held 29 files and 1.9 GiB, of which `paperclip.log` alone was 1.9 GiB; the next five (`hermes-gateway.err.log` 12 MiB, `syncthing.log` 7.9 MiB, `heartbeat.err.log`, `sou-claude-code-reporter.log`, `paperclip.err.log`) were 25 MiB between them. The Air has no disk pressure yet, but the cost showed up elsewhere: during an outage the file you need to read is the file that is too big to open cheaply, and a full disk takes the whole appliance down.

The obvious answer is `newsyslog`, which is already on the host and is what `/etc/newsyslog.d/` exists for. It does not work here. Every one of those files is a `StandardOutPath`/`StandardErrorPath`: launchd opens the path once, `O_APPEND`, and holds that descriptor until the process dies. newsyslog rotates by *rename*. After a rename the daemon is still writing to the inode that is now `paperclip.log.0` — so the live path stops growing and the rotated file grows without limit. There is no alert for that; the log just goes quiet, which looks exactly like a healthy service. macOS newsyslog has no `copytruncate` flag (FreeBSD's `C`): the Darwin conf grammar cannot express "copy the bytes, then empty the file".

`logrotate` is the other reflex and is worse here: it is GNU, it is not installed, and the Homebrew build's default `create` mode is the same rename. It would add a dependency to do a job the host should already do.

## Decision

1. **Rotation is a script, `host/paperclip-air/bin/log-rotate.sh`, run by a scheduled system daemon** (`com.gulasz101.log-rotate`, daily 01:20, `UserName=paperclip`, ADR-107/108 shape). No newsyslog conf, no logrotate, no new dependency.
2. **Copy + gzip + truncate in place. Never rename.** Stream the live bytes into `x.log.0.gz`, verify with `gzip -t`, append whatever arrived during the gzip as a second gzip member, shift the generations, then `: > x.log`. Truncating is correct with `O_APPEND`: the next write goes to the end of a file that is now zero bytes, so the same descriptor keeps logging into the live path. A non-append writer at offset N would leave a sparse hole; `O_APPEND` makes the offset irrelevant.
3. **The rule is size or staleness, not the calendar.** Rotate at 100 MiB, or when nothing has written for 20 h and the file is over 1 MiB. Keep 7 compressed generations. A calendar-only rule chops a busy 30 MB log for no reason and leaves a dead 90 MB one alone; a size-only rule leaves a file opened once and never written again sitting there for a year. Empty files are skipped — nine empty logs must not become nine empty `.gz` files.
4. **The behaviour is asserted, not assumed.** `log-rotate.sh --self-test` starts a writer that holds an `O_APPEND` fd across a rotation and asserts the live file grows again and the `.0.gz` does not. It runs in `tests/host-tree-check.sh`, so CI fails if someone "simplifies" the script back to a rename. This is the only test that distinguishes the working implementation from the broken one.
5. **Residual loss is accepted and bounded.** Bytes written between the final delta read and the truncate — milliseconds, at most one partial line — are lost. The delta pass exists to shrink that window from "gzip time" to "nothing", not to eliminate it. These are logs, not a ledger.

## Consequences

- During an outage `~/Library/Logs/homelab/paperclip.log` is a few MB, and the last 7 rotations are on disk compressed. Reading a log is cheap again.
- Disk use is bounded by `7 × 100 MiB` per log in the worst case, and in practice far less, since 20 h of most of these files is kilobytes.
- One more daemon to keep working. If it dies, the only symptom is growth — so `--status` is the check, and the heartbeat does not need a probe for it (a full disk shows up there anyway).
- The rotation runs 01:20, before `vault-backup` (02:40) and `hermes-state-backup` (03:30), so a rotation never races a backup appending to the log it is truncating.
- A log file owned by another user is skipped with a warning rather than failing the run: one root-owned leftover must not stop the other ten files rotating. The run's own stdout is in the rotated directory too, which is safe for the same `O_APPEND` reason.

## Alternatives considered

- **newsyslog (`/etc/newsyslog.d/homelab.conf`).** Rejected: rename-based, no copytruncate on Darwin. The daemon would keep writing into the rotated file and the live log would go silent. That silent-log failure mode is exactly the post-mortem's problem, not a fix for it.
- **Install `logrotate` via Homebrew.** Rejected: a dependency and a GNU-vs-Darwin `copytruncate` support question, to do something the host's own scripts already do. Also breaks the "a replacement Air is provisioned from this repo" property — one more thing to remember to install.
- **Teach every daemon to reopen its log on `SIGHUP`.** Rejected for now: nine daemons, each with its own signal semantics, and launchd's `StandardOutPath` is not reopened on SIGHUP anyway — the descriptor belongs to launchd, not to the child. Correct fix for an app that manages its own log file; useless for launchd-owned ones.
- **Log to the macOS unified log (`os_log`) instead of files.** Rejected as a bigger change than GUL-2497: it changes every plist, moves the logs somewhere `tail -f` no longer works for, and the unified log has its own retention and privacy redaction to reason about. Worth revisiting as its own decision if the log directory becomes hard to manage.
- **Rotate at a fixed hour regardless of size.** Rejected: see decision 3.

## When to revisit

- A daemon starts writing hundreds of MB a day, so 7 generations of 100 MiB is not enough history: raise `LOG_ROTATE_GENERATIONS` or ship the files off the host (the durable store is OMV, and the heartbeat already talks to the cluster).
- Apple ships a `copytruncate` in newsyslog, or the host's logs stop being launchd-owned: drop the script for the platform tool.
- The Air moves to `os_log` for service logging: the whole file-rotation question disappears.
- A second host needs the same thing: promote the script to a shared `host/` tool instead of copying it, and say so here.
