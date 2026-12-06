# ADR-136: The local chat model is Qwen4-35B-A3B on a pinned upstream llama.cpp build, with the n-gram table on SSD

- **Status**: Accepted
- **Date**: 2026-12-06
- **Issue**: GUL-2877 (owner prompt in Paperclip: "I want qwen4 also as a routing in llmhub and open web ui")
- **Related**: ADR-093 (code goes to the factory, host work stays with Ops), GUL-1431 (one GPU slot), GUL-2643 (LM Studio → llama.cpp)

## Context

The M1 Max (32 GB, `192.168.1.119`) serves the homelab's only local LLM on `:1234` for LiteLLM,
Open WebUI, Hindsight consolidation and Karakeep. From 2026-11-13 that was `qwen3.6-35b-a3b`
(UD-IQ4_XS, 17.7 GB, vision projector, 128k KV, 3 slots). The owner asked for
**Qwen4-35B-A3B** and for it to be routed in llm-hub and Open WebUI.

Qwen4 is not a drop-in file:

1. **It is bigger than the name suggests.** `UD-IQ4_XS` is 20.5 GB of weights *plus* a 20B
   per-layer n-gram table ("engram", 11.5 GB at `IQ4_NL`) and a 2.0 GB MTP draft head. Summing
   shard bytes, not guessing from "35B", is the only way to size this (ADR territory the last
   migration learned the hard way).
2. **libllama must know the architecture.** Support for `qwen4exp` landed 2026-12-03
   (ggml-org/llama.cpp#33626) and first shipped in tag `v1.1.1`. The Homebrew binary on the box
   was `b9580` from June and stopped at `error loading model: unknown model architecture`.
3. **No local Metal compiler.** Only command-line tools are installed, so building from source
   on the box is not a five-minute job. Upstream publishes a Metal-enabled
   `llama-b*-bin-macos-arm64.tar.gz` per release; that is the supported way in without Xcode.
4. **32 GB is the binding constraint, not disk.** The GPU wired budget at
   `iogpu.wired_limit_mb=0` is about 24 GB, and with a 14.2 GB resident model the host already
   sat at 11% free memory with 3.9 GB of swap in use.

## Decision

1. **Model:** `unsloth/Qwen4-35B-A3B-GGUF`, quant `UD-IQ4_XS` — **shard 1 only** (20.5 GB). The
   `-00002` shard holds only the quant's own copy of the table and is not downloaded, because
   the table comes from `engram/...-engram-IQ4_NL.gguf_file` (11.5 GB) instead.
   `mmproj-F16` (vision, 0.9 GB) and `MTP/...-Q8_0.gguf` (2.0 GB) are kept.
2. **Engine:** the official prebuilt `llama-b13032-bin-macos-arm64` unpacked to
   `~/bin/llama-b13032/`, selected with `LLAMA_SERVER` in the launchd plist. Homebrew's build
   stays installed as the fallback for the Qwen3.6 files, and is **not** upgraded — a future
   formula bump is a separate, tested change.
3. **The table stays on SSD.** `--ple <table> --load-mode mmap --lazy-mode on` reads the rows
   on demand instead of wiring 11.5 GB into RAM. `--lazy-mode auto` would already do this above
   4 GiB; `on` is explicit because this table is the whole reason the quant fits.
4. **One model layout:** the model is a directory `~/models/<key>/` holding weights, `engram`,
   `mtp`, `mmproj`; `llama-chat.sh` turns each present file into its flags. A flat
   `~/models/<key>.gguf` keeps working (the Qwen3.6 layout), so the slot can still hold an old
   model for a session.
5. **Context and slots:** 64k unified KV, `-ctk/-ctv q8_0`, 2 slots. Half the old context is the
   price of the bigger weights; Hindsight consolidation runs at parallelism 2, which matches the
   slots exactly.
6. **Routes are renamed, not aliased:** `qwen4-35b-a3b-local`, `qwen4-35b-a3b-local-nothink` in
   LiteLLM, Open WebUI pinned, key provisioner allowlist, Karakeep rules. The functional routes
   `hindsight-consolidation-local` and `hindsight-refresh-local` keep their names — only the
   model behind them moved.
7. **Vision stays.** The owner's rule is "skip mmproj unless vision is used"; Karakeep's tagging
   uses it, so it is downloaded and the two `supports_vision` routes stay honest.

## Consequences

- Swapping the local model needs a llama.cpp that understands it. Anything older refuses the
  file at load; the error is one line and easy to misread as a corrupt download.
- The engram on SSD costs first-token latency on cold rows and fast SSD read traffic, and it
  buys back the RAM that made 4-bit impossible before.
- 64k is the ceiling for the local routes: llm-hub advertises `max_input_tokens: 65536`, and a
  consumer that needs 128k must go to the cloud lanes.
- The upgrade path is "download a newer `llama-b*` tarball, point `LLAMA_SERVER` at it", not
  `brew upgrade` — the machine has no Metal toolchain.

## Alternatives

- **`UD-Q3_K_XL` (19.4 GB).** Cheaper by 1.2 GB with 3-bit quality; rejected because the owner
  asked for near-Q4 quality and the measured peak fits under the GPU budget.
- **Wait for Homebrew `v1.1.1`.** Would avoid a tarball in `~/bin`, but leaves the box on an
  engine that cannot load the model for an unknown number of days.
- **Build from source.** Needs full Xcode (~10 GB) on a laptop that must stay lean for the model.
- **MLX 4-bit in LM Studio.** Already rejected once on this box: Metal OOM on a 60k prompt.

## When to revisit

- A Homebrew `llama.cpp` >= `v1.1.1` lands and can be tested: drop `~/bin/llama-b13032`.
- Qwen4 drops out of `qwen4exp` (experimental) into a stable architecture and the GGUF layout
  loses the separate engram file.
- Swap or memory pressure under normal use goes above the pre-migration baseline: step down to
  `UD-Q3_K_XL` rather than raising `iogpu.wired_limit_mb`.
