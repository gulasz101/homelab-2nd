#!/bin/bash
# ---------------------------------------------------------------------------
# llama-chat.sh — the M1 Max's local chat LLM: llama.cpp `llama-server` on :1234
# (GUL-2643, replaces LM Studio). Started by launchd
# (com.gulasz101.llama-chat), stopped and started by gpu-slot.sh around local
# image jobs.
#
# Which model: the same resident file gpu-slot.sh keeps
# ($STATE_DIR/resident: "<key> <alias> <context> <parallel>"), else the default
# below.
#
# Two layouts are supported for a model key:
#   flat   ~/models/<key>.gguf (+ ~/models/<key>.mmproj.gguf) — the Qwen3.6
#          model of GUL-1431/GUL-2643.
#   dir    ~/models/<key>/ — for a model that is more than one file (Qwen4,
#          GUL-2877). Inside it:
#            *-00001-of-00002.gguf  the weights (first shard; llama.cpp finds
#                                   the rest by name)
#            engram.gguf_file       the 20B per-layer n-gram table (--ple)
#            mtp.gguf               the multi-token-prediction draft head (-md)
#            mmproj.gguf            vision projector (optional)
#          Each optional file turns its flags on; delete the file to drop the
#          feature. Nothing else to edit.
#
# Qwen4 flags (all measured against llama.cpp b13032, 2026-12-06):
#   --ple <table>    use this table instead of the quant's own second shard; the
#                    quant's -00002 file may then be absent.
#   --load-mode mmap map the weights, do not read them all into RAM.
#   --lazy-mode on   read rows of huge tensors (the 11.5 GB engram) from SSD on
#                    demand instead of wiring them into RAM. `auto` already does
#                    it above 4 GiB; `on` is explicit because that table is the
#                    whole point.
#   -md <mtp> --spec-type draft-mtp --spec-draft-n-max 2
#                    speculative decoding on the model's own MTP head.
#   -ctk/-ctv q8_0   quantised KV cache: the same context in half the memory.
#
# Thinking: llama-server IGNORES `reasoning_effort` (measured 2026-12-03, build
# 9580) for Qwen3.6, and Qwen4's reasoning_effort is a chat-template variable, not
# a sampler knob, so callers that want it off send
# `chat_template_kwargs: {"enable_thinking": false}`; LiteLLM's -nothink and
# hindsight-consolidation-local routes set it on the route.
#
# --kv-unified: one KV pool shared by the slots, so a single long chat can still
# use the whole context while two short consolidation calls run side by side.
# Written for bash 3.2 (macOS /bin/bash).
# ---------------------------------------------------------------------------
set -uo pipefail

SERVER="${LLAMA_SERVER:-/opt/homebrew/bin/llama-server}"
MODELS="${LLAMA_MODELS_DIR:-$HOME/models}"
STATE_DIR="${GPU_SLOT_STATE_DIR:-$HOME/Library/Application Support/gpu-slot}"
PORT="${LLAMA_PORT:-1234}"

k='' a='' c='' p=''
[ -f "$STATE_DIR/resident" ] && read -r k a c p <"$STATE_DIR/resident"
KEY="${k:-qwen4-35b-a3b}"
ALIAS="${a:-$KEY}"
CTX="${c:-65536}"
PAR="${p:-2}"

DIR="$MODELS/$KEY"
MODEL=''
if [ -d "$DIR" ]; then
  for f in "$DIR"/*-00001-of-00002.gguf; do [ -f "$f" ] && MODEL="$f" && break; done
  [ -n "$MODEL" ] || MODEL="$DIR/model.gguf"
else
  MODEL="$MODELS/$KEY.gguf"
fi
[ -f "$MODEL" ] || { echo "llama-chat: no model file for '$KEY' under $MODELS" >&2; exit 78; }

set -- -m "$MODEL" -a "$ALIAS" -c "$CTX" -np "$PAR" --kv-unified \
  -fa on -ngl 99 -ctk q8_0 -ctv q8_0 -b 2048 -ub 512 \
  --jinja --metrics --host 0.0.0.0 --port "$PORT"

# Qwen4 and friends: the big n-gram table read from disk, not wired into RAM,
# plus the MTP draft head.
if [ -f "$DIR/engram.gguf_file" ]; then
  set -- "$@" --ple "$DIR/engram.gguf_file" --load-mode mmap --lazy-mode on
fi
if [ -f "$DIR/mtp.gguf" ]; then
  set -- "$@" -md "$DIR/mtp.gguf" --spec-type draft-mtp --spec-draft-n-max 2
fi

MMPROJ=''
if [ -d "$DIR" ]; then
  [ -f "$DIR/mmproj.gguf" ] && MMPROJ="$DIR/mmproj.gguf"
else
  [ -f "$MODELS/$KEY.mmproj.gguf" ] && MMPROJ="$MODELS/$KEY.mmproj.gguf"
fi
[ -n "$MMPROJ" ] && set -- "$@" --mmproj "$MMPROJ"

echo "llama-chat: $(date -u '+%Y-%m-%dT%H:%M:%SZ') $SERVER $*"
exec "$SERVER" "$@"
