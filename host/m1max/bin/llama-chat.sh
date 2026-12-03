#!/bin/bash
# ---------------------------------------------------------------------------
# llama-chat.sh — the M1 Max's local chat LLM: llama.cpp `llama-server` on :1234
# (GUL-2643, replaces LM Studio). Started by launchd
# (com.gulasz101.llama-chat), stopped and started by gpu-slot.sh around local
# image jobs.
#
# Which model: the same resident file gpu-slot.sh keeps
# ($STATE_DIR/resident: "<key> <alias> <context> <parallel>"), else the default
# below. <key> is a file stem in ~/models: ~/models/<key>.gguf is the model and
# ~/models/<key>.mmproj.gguf, when present, the vision projector (Karakeep's
# image tagging needs it on the default qwen).
#
# Thinking: llama-server IGNORES `reasoning_effort` (measured 2026-12-03, build
# 9580), so callers that want it off send
# `chat_template_kwargs: {"enable_thinking": false}`; LiteLLM's -nothink and
# hindsight-consolidation-local routes set it on the route.
#
# --kv-unified: one KV pool shared by the slots, so a single long chat can still
# use the whole context while three short consolidation calls run side by side.
# Written for bash 3.2 (macOS /bin/bash).
# ---------------------------------------------------------------------------
set -uo pipefail

SERVER="${LLAMA_SERVER:-/opt/homebrew/bin/llama-server}"
MODELS="${LLAMA_MODELS_DIR:-$HOME/models}"
STATE_DIR="${GPU_SLOT_STATE_DIR:-$HOME/Library/Application Support/gpu-slot}"
PORT="${LLAMA_PORT:-1234}"

k='' a='' c='' p=''
[ -f "$STATE_DIR/resident" ] && read -r k a c p <"$STATE_DIR/resident"
KEY="${k:-qwen3.6-35b-a3b}"
ALIAS="${a:-$KEY}"
CTX="${c:-131072}"
PAR="${p:-3}"

MODEL="$MODELS/$KEY.gguf"
[ -f "$MODEL" ] || { echo "llama-chat: no model file $MODEL" >&2; exit 78; }
set -- -m "$MODEL" -a "$ALIAS" -c "$CTX" -np "$PAR" --kv-unified \
  -fa on -ngl 99 --jinja --metrics --host 0.0.0.0 --port "$PORT"
[ -f "$MODELS/$KEY.mmproj.gguf" ] && set -- "$@" --mmproj "$MODELS/$KEY.mmproj.gguf"

echo "llama-chat: $(date -u '+%Y-%m-%dT%H:%M:%SZ') $SERVER $*"
exec "$SERVER" "$@"
