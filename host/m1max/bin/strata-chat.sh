#!/bin/bash
# ---------------------------------------------------------------------------
# strata-chat.sh — the M1 Max's local chat LLM: Strata-Metal `strata` on :1234
# (ADR-138, replaces llama.cpp `llama-server` from ADR-136; the llama files and
# the com.gulasz101.llama-chat agent stay on disk as the rollback).
#
# Started by launchd (com.gulasz101.strata-chat) in the FOREGROUND, so launchd
# supervises the engine process itself instead of a `nohup`'d child that
# survival depends on. gpu-slot.sh stops it (launchctl bootout) for a local
# image job and starts it again afterwards; the keeper restarts it if missing.
#
# Everything about the model — pack, 524288 context, 11.5 GB arena, MFlashKV,
# conversation spill — lives in the rendered config, not here:
#     $DATA_DIR/configs/config-<mode>.json
# Re-render it with the preset's setup.sh (--max-context/--quant/--no-kv-ssd);
# never hand-edit the JSON, a re-render silently overwrites it.
#
# Mode t1 = the stock 40-layer model, fastest and most predictable for the
# Claude Code / Paperclip loop. `t3` is the Looped v4 route (72L <think> then
# T=1 answer) — better reasoning, slower; switch with STRATA_MODE=t3.
#
# No API key on purpose: same posture as the llama.cpp server it replaces —
# LAN only, no router port, and the homelab's LiteLLM routes are the only
# clients that matter.
# ---------------------------------------------------------------------------
set -uo pipefail

REPO="${STRATA_REPO:-$HOME/src/Strata-Metal}"
MODE="${STRATA_MODE:-t1}"
DATA="${STRATA_DATA_DIR:-$REPO/models/qwen4-gsq-iq3xxs}"
HOST="${STRATA_HOST:-0.0.0.0}"

# launchd hands over a minimal environment: the preset's run.sh needs the
# Homebrew python3.13 it was set up with, and nothing else from the shell.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

[ -d "$REPO" ] || { echo "strata-chat.sh: no repo at $REPO" >&2; exit 1; }
cd "$REPO" || exit 1

# fg, not start: `start` nohups and returns, which leaves launchd supervising a
# wrapper that already exited.
exec /bin/bash "$REPO/presets/qwen4-gsq-iq3xxs-metal/run.sh" fg \
  --mode "$MODE" --host "$HOST" --data-dir "$DATA"
