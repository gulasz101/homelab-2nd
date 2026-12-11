# m1max — the MacBook Pro that behaves like a server

`MacBookPro18,4` (M1 Max, 32 GB), lid **shut**, on AC, with a dummy HDMI plug in the
side. Server alias `m1max` (`ssh m1max`). It runs as the owner's account
`wojciechgula`, so everything on it lives in the `gui/<uid>` launchd domain:

- the Hermes gateway (`ai.hermes.gateway`)
- Syncthing, the vault sync peer
- the Gemini proxy (`127.0.0.1:8083`, inside OrbStack)
- llama-chat (`llama-server` on :1234, the local qwen, see "GPU slot" below; LM Studio until GUL-2643), llama-embed, whisper, Kokoro, camofox, Star Office UI, ideogram4 worker

That list is the reason the M1 Max must survive two things a laptop normally does not.

## The two ways this host dies quietly

**1. The display.** Clamshell mode is what keeps it awake with the lid shut, and clamshell mode
needs an external display. The dummy HDMI plug *is* the display, so pulling it out sleeps the
machine — which is exactly what the owner asked about. `pmset disablesleep 1` removes the whole
dependency: lid shut, no display, no idle sleep, still running.

**2. The reboot.** After a reboot or a logout there is no `gui/<uid>` domain, so every service
above stays dead until a human logs in graphically. Auto-login is the only thing that brings them
back — and macOS refuses to auto-login while **FileVault** is on. So on this host FileVault is off.
That trade is written down in `docs/adr/pending/headless-mac-runs-filevault-off.md`; it is a
decision, not an accident.

## Make it so

```bash
sudo ./bin/homelab-make-headless.sh --check    # read-only: what is set, what is not
sudo ./bin/homelab-make-headless.sh --apply    # pmset + FileVault + auto-login
```

`--apply` asks for the account password at a `sysadminctl` prompt (hidden, never on a command
line, never in a file) and asks `yes` before touching FileVault. A backup of the old
`/etc/kcpassword` is left in `/etc/` with a timestamp. Re-running it is safe.

Requirements: the account must exist (`dscl . -list /Users`), have a Secure Token
(`sysadminctl -secureTokenStatus <user>`), and the machine must be on AC.

## What is proven, and what is not

- **Proven by readback:** `pmset` values, `autoLoginUser`, `/etc/kcpassword` (root:wheel 0600),
  `sysadminctl -autologin status`.
- **Only proven by a reboot:** that auto-login actually logs in. Do it with the owner present:

  ```bash
  sudo shutdown -r now
  # once it answers on the network again:
  stat -f%Su /dev/console     # must print the account, NOT root
  ```

  `root` means auto-login failed and the host is parked at the login window. Fix
  `/etc/kcpassword` (`--apply` again) before trusting the next reboot.
- **Not available on this hardware:** `pmset autorestart`. macOS accepts the key and never stores
  it (measured on the Air, macOS 26), so a power cut still needs a human at the power button. The
  script reports this instead of pretending.

## Two things `sysadminctl` does that will bite you

Measured on this host, 2026-11-09:

- **It needs a GUI session.** `sysadminctl -autologin set` does not write `/etc/kcpassword` itself
  — it hands the password to the loginwindow SessionAgent. From a plain SSH session there is no
  endpoint, and it fails with `LFSMCopySessionAgentEndpoint: exit: result = 2` then
  `SACSetAutoLoginPassword error:22`, *even with the correct password*. The script now re-execs
  the call inside the console user's GUI domain (`launchctl asuser <uid>`), which fixes it.
- **It never verifies the password.** A deliberately wrong one exits 0 and is written straight
  into `/etc/kcpassword`, so a typo is only discovered at the next reboot — at the login window.
  A failed call therefore always clears the half-written state (or restores the backup) instead of
  leaving `autoLoginUser` set with no usable keyfile.

## Rollback

```bash
sudo sysadminctl -autologin off
sudo pmset -c disablesleep 0
```

FileVault goes back on through System Settings → Privacy & Security → FileVault. Do not re-enable
it while expecting the host to recover unattended: the two are mutually exclusive.

## Why there is a dummy HDMI at all

Only because clamshell mode used to require a display. Once `disablesleep=1` is set, the plug is
convenience, not a dependency — and it is worth pulling out once to prove it.

## GPU slot: one model at a time (GUL-1431, llama.cpp since GUL-2643, Qwen4 since GUL-2877)

`llama-server` serves one model on `:1234`, by default `qwen4-35b-a3b` (Qwen4-35B-A3B MoE,
GGUF `UD-IQ4_XS` weights 20.5 GB + `mmproj-F16` vision projector + `MTP` draft head 2.0 GB,
64k unified KV quantised to q8_0, 2 slots). It runs under launchd as
`com.gulasz101.llama-chat` (`host/m1max/bin/llama-chat.sh`). Until 2026-12-03 this was LM
Studio, which ran the same llama.cpp engine underneath (GUL-2643, tracking note
`2026-12-03-hindsight-local-llamacpp-qwen`). It carries Hindsight consolidation
(`hindsight-consolidation-local`) and chat; Karakeep's tagging (`-nothink`) is temporarily on
Go models (GUL-1864) and returns here when the Flint experiment ends.

Qwen4 needs a llama.cpp from 2026-12-03 or later: the `qwen4exp` architecture landed in PR
ggml-org/llama.cpp#33626, first released in tag `v1.1.1`. The Homebrew build on this Mac was
`b9580` (June) and refused the file outright; there is also no Metal compiler on the box
(command-line tools only), so `brew upgrade` + local build was not an option. The engine is
the official prebuilt `llama-b13032-bin-macos-arm64.tar.gz` (Metal, built by upstream CI)
unpacked to `/Users/wojciechgula/bin/llama-b13032/`, and `LLAMA_SERVER` in the launchd plist
points at it. Keep the Homebrew one around as the fallback for the Qwen3.6 files.

The 20B per-layer n-gram table ("engram") is 11.5 GB in `UD-IQ4_NL`. It is passed with `--ple`
and read row-by-row off SSD (`--load-mode mmap --lazy-mode on`); it is **not** wired into the
GPU budget. That is what makes a 20.5 GB quant fit at all on 32 GB, and it is why the model is
a directory in `~/models`, not a single file:

```text
~/models/qwen4-35b-a3b/
  Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf   weights (the -00002 shard holds only the
                                                quant's own copy of the table; --ple replaces
                                                it, so it is not downloaded)
  engram.gguf_file                              --ple ... --lazy-mode on
  mtp.gguf                                      -md ... --spec-type draft-mtp
  mmproj.gguf                                   --mmproj (vision, Karakeep)
```

`llama-chat.sh` turns each optional file into its flags, so dropping a feature means deleting
the file. A flat `~/models/<key>.gguf` still works — that is the Qwen3.6 layout.

Measured 2026-12-06, first start with live Hindsight traffic on it (2 slots, 64k, q8_0 KV):

| | Qwen3.6 (before) | Qwen4 (after) |
|---|---|---|
| `llama-server` RSS | 14.3 GiB | **23.1 GiB** (weights + MTP + mmproj + KV; the 11.5 GB engram is *not* in it) |
| swap in use | 3.9-4.8 GB of 5.1 GB | 1.7 GB right after start, **5.9 GB of 7.2 GB** after an hour of real traffic |
| wired down | 22.4 GiB | 25.3 GiB |
| prefill | ~410-500 tok/s | **420-560 tok/s** (9k-token prompt); ~31 tok/s when queueing behind a busy slot |
| decode | ~53 tok/s solo | **24 tok/s** while a second slot was generating (not measured solo) |
| memory free | 9-11 % | 7-9 % |

Read the swap row as the real verdict: the bigger model fits, but this box was already at its
ceiling and it still is. If a future change needs headroom, step down to `UD-Q3_K_XL` (19.4 GB)
or drop to one slot — do not raise `iogpu.wired_limit_mb`.

The engram being absent from RSS is the proof that `--lazy-mode on` does what the model card
claims: 34.9 GB of files on disk, 23.1 GiB resident. `llama-server` prints nothing about `--ple`
or the load mode, so this ratio — not a log line — is the check.

A local image job (ideogram4, flux2-klein) needs about 17 GB, so both at once do not fit. The
image worker calls `~/.local/bin/gpu-slot.sh begin <engine>` before a local job (llama-server is
stopped with `launchctl bootout`) and `end` after it (`launchctl bootstrap` starts it again).
LiteLLM sends LLM calls to the cloud in between: a stopped server refuses the connection at
once. Record: `docs/adr/pending/saluki-local-lane-and-gpu-slot.md`.

```bash
~/.local/bin/gpu-slot.sh status                 # model=idle resident=<model> marker=none is normal
curl -s localhost:1234/slots | jq '.[].is_processing'
tail ~/Library/Logs/homelab/gpu-slot.log ~/Library/Logs/homelab/llama-chat.log
```

Models live in `~/models` as `<key>.gguf` (plus `<key>.mmproj.gguf` for vision), or as a
`<key>/` directory when the model is more than one file (Qwen4). The Qwen3.6 GGUFs are hard
links to the files LM Studio downloaded, so deleting LM Studio's copies frees no space until
both names are gone.

### Thinking on and off

llama-server **ignores `reasoning_effort`** (measured with build 9580: `"none"` still thought
for 109 tokens; LM Studio honoured it). To switch thinking off, send
`chat_template_kwargs: {"enable_thinking": false}`. The LiteLLM `-nothink` and
`hindsight-consolidation-local` routes set it on the route.

### Switching the resident model (`use` / `release`)

The slot does not care *which* model it holds, so a different one can take it for a session.
`use` stops the server, records the new model in
`~/Library/Application Support/gpu-slot/resident` (llama-chat.sh and the keeper read it, so it
survives a reboot) and starts it again; `release` drops the switch and starts the default. Both
refuse while an image job holds the slot (exit 75). The key is the file stem in `~/models`.

```bash
~/.local/bin/gpu-slot.sh use flint 65536 1        # key, context, parallel, [alias]
~/.local/bin/gpu-slot.sh status                   # model=idle resident=flint
~/.local/bin/gpu-slot.sh release                  # back to the default
```

Flint is Recursive's 39.8B MoE (2.5B active), `flint-UD-Q3_K_XL.gguf`, 18.5 GB, linked as
`~/models/flint.gguf`. LM Studio's runtime 2.71.0 knew the `flint` arch; that the Homebrew
build does too is **not yet verified**. It is **text only**, so while it is resident the
`qwen3.6-35b-a3b-local-nothink` route that Karakeep uses for image tagging gets a model with no
vision, and Hindsight consolidation gets flint: swap back with `release` when the session ends.
65536 context is the honest size here. Sampling: temperature 1.0, top-p 0.95, top-k 20.

Install or update (from the Air):

```bash
scp host/m1max/bin/gpu-slot.sh host/m1max/bin/llama-chat.sh host/m1max/bin/strata-chat.sh m1max:.local/bin/
scp host/m1max/launchd/agents/com.gulasz101.gpu-slot-keeper.plist \
    host/m1max/launchd/agents/com.gulasz101.llama-chat.plist \
    host/m1max/launchd/agents/com.gulasz101.strata-chat.plist m1max:Library/LaunchAgents/
ssh m1max 'for l in strata-chat gpu-slot-keeper; do launchctl bootout gui/$(id -u)/com.gulasz101.$l 2>/dev/null; launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.gulasz101.$l.plist; done'
```

Only one chat LLM runs at a time. Since ADR-138 that is `com.gulasz101.strata-chat`
(Strata-Metal, 524288 context); `com.gulasz101.llama-chat` (llama.cpp, 65536) is the rollback
and must stay **booted out** while Strata holds `:1234` — both listen on the same port:

```bash
# rollback to llama.cpp
launchctl bootout gui/$(id -u)/com.gulasz101.strata-chat
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.gulasz101.llama-chat.plist
# and back again
launchctl bootout gui/$(id -u)/com.gulasz101.llama-chat
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.gulasz101.strata-chat.plist
```

LM Studio is decommissioned, not deleted: its server autostart is off and the app is closed. It
must stay off, because on `:1234` it and llama-server cannot both listen.


