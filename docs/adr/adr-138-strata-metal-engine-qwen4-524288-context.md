# ADR-138: The Max serves Qwen4 through Strata-Metal, at a 524288-token context window

- **Status**: Proposed (owner merges — ADR-093 point 6)
- **Date**: 2026-12-11
- **Issue**: GUL-3117 (the Claude Code agent on the local model), GUL-3116 (hub-side setup)
- **Supersedes**: ADR-136 (engine and context ceiling only — the model choice stands)
- **Related**: ADR-093 (Ops owns host work), GUL-1431 (one GPU slot), GUL-2643 (LM Studio → llama.cpp)

## Context

ADR-136 pinned llama.cpp `b13032` serving `Qwen4-35B-A3B` at **65536 tokens** and wrote the ceiling
into the hub (`max_input_tokens: 65536`). The owner's actual goal was never speed: it was a
**bigger context window** for the local lanes, so a Paperclip agent run does not have to compact
half its evidence away.

llama.cpp could not give it. The measured levers were all priced on 2026-12-11 and every one of
them was a RAM trade, not a context win: `-cram 1024` (frees ~7 GB of default prompt cache),
dropping `--mmproj` (0.9 GB), dropping MTP (2.0 GB), `-ctk/-ctv q5_1` (saves under half, because
the recurrent layers stay f16), `-np 1` (buys nothing under `--kv-unified`). The box sat at
26.6 GB wired of 32 GB with **8.07 GB of swap in use**. A 131k `-c` on that engine was a swap
death sentence, not a feature.

`qoder3/Strata` (`Strata-Metal`) is a Metal 4 fork of `Niko1221/Strata` v0.2.28, built for exactly
this model family, and it changes the memory equation rather than promising more of the same:
weights in a GSQ-RCO pack, the 20B n-gram table on SSD, a 11.5 GB resident expert arena with the
rest streamed, and **MFlashKV** — KV cells on NVMe with a hot pool in RAM.

## Decision

1. **Engine:** Strata-Metal built from source at commit `ac32b3426` (cmake + Metal 4, no Xcode
   GUI), into `~/src/Strata-Metal/build-q4-metal/strata`. Built, not downloaded: the release
   binary is `metal-v0.1.0` and the tree is six days old, so main is the only version worth
   debugging.
2. **Model pack:** `alesha-pro/Qwen4-35B-A3B-GSQ-RCO-Uncensored-GGUF`, quant **`IQ3_S`**
   (16.6 GB) + `Qwen4-35B-A3B-PLE-Q4.gguf` (11.5 GB) + DFlash2 drafter (212 MB) + `mmproj-F16`
   (858 MB), with `trunk40.gguf` (16.1 GB) and `trunk40.gguf.experts` (13.1 GB) generated locally
   by the preset. Total ~59 GB on disk; 445 GB free afterwards.
3. **Context: 524288**, `--max-context 524288`, MFlashKV on (auto above 262144), conversation
   cache 1 GB with a 12 GB SSD spill, arena `STRATA_METAL_ARENA_GB=11.5`, experts via
   `--mmap-experts`. Deliberately **not** fully resident: on 32 GB the resident-everything
   configuration is the swap problem ADR-136 already paid for.
4. **Mode `t1`** (stock 40-layer behaviour) on `:1234`, `--host 0.0.0.0`, no API key — the same
   posture as the llama.cpp server it replaces (LAN only, no router port). `t3` (Looped v4:
   72 layers of `<think>` then a T=1 answer) stays available as `STRATA_MODE=t3` for a later
   reasoning comparison.
5. **Supervision:** launchd agent `com.gulasz101.strata-chat` runs
   `host/m1max/bin/strata-chat.sh`, which `exec`s `run.sh fg` — launchd supervises the engine
   process, not a `nohup`'d child. `ProcessType Interactive`, `ThrottleInterval 120`.
6. **One GPU slot still holds:** `gpu-slot.sh`'s default label moves to
   `com.gulasz101.strata-chat`, so a local image job stops the Strata engine instead of the
   (already unloaded) llama.cpp one. `LLAMA_LABEL` overrides it for the rollback path.
7. **Hub:** `max_input_tokens: 65536 → 524288` on `qwen4-35b-a3b-local`. No route rename: Strata
   answers **any** model name on `/v1/chat/completions` exactly as llama-server did (verified with
   a junk name: HTTP 200).
8. **Rollback is unload-only.** The llama.cpp binary, its GGUF directory, `llama-chat.sh` and the
   `com.gulasz101.llama-chat` plist all stay on disk, unloaded.

## Consequences

- **Measured on 2026-12-11** (M1 Max, 32 GB, 400 GB/s), needle-in-haystack, temperature 0:
  - 62 991 tokens: needle found, 137.9 s wall.
  - 130 813 tokens: needle found, **437.7 tok/s prefill** (298.9 s), 34.3 tok/s decode, 6 prefill
    checkpoints.
  - 441 419 tokens: needle found and cited by record number, 368.9 tok/s prefill (1196 s, i.e. ~20
    minutes of cold prefill), 35.2 tok/s decode. **6.7x the old 65536 ceiling.**
  Prefill is *faster* than the llama.cpp baseline (~295 tok/s), so the bigger window did not cost
  throughput, which was the whole fear.
- **Swap went from 8.07 GB to ~1.7 GB** with the engine loaded, because weights are no longer
  wired and the n-gram table is read, not mapped into the GPU budget.
- **The first token on a cold long prompt is minutes, not seconds.** 130k costs ~5 minutes of
  prefill; the engine reuses prefixes (1 GB conversation cache + SSD spill), which is what makes
  an agent loop tolerable. A 400k *cold* prompt is a coffee break.
- **MFlashKV is not free:** KV cells live on NVMe, so a long session trades SSD reads for RAM. On
  a box that also hosts Syncthing destinations and image jobs, that is a real claim on the disk.
- **The image-slot guard changed shape.** It now stops Strata, which has no `/slots` endpoint, so
  `gpu-slot.sh` reports `unknown` instead of `idle`/`generating` and the drain step cannot
  distinguish a generating engine from an idle one. Acceptable (images win either way), flagged
  for a follow-up.
- **This is a six-day-old, three-star third-party engine** doing the homelab's local inference.
  It is pinned by commit, built locally, and unloadable — but it is not battle-tested, and the
  README's benchmarks are on an M4 Pro.
- `-nothink` and `hindsight-consolidation-local` keep `max_input_tokens: 65536` for now: no
  consumer needs more, and a bigger number there would invite 400k-token consolidation prompts.
- **Host-side consumers reach this engine through LiteLLM on the LAN NodePort, never the cluster
  Service name and never the public hostname.** Paperclip's server runs on this Mac, not in k3s (only
  its CNPG database is), so `litellm.llm-hub.svc.cluster.local` is NXDOMAIN there and every agent run
  died at DNS in ~40 s with `ACP agent reported a terminal service failure` — five times, at zero
  input and zero output tokens, before anyone checked where the process runs. With
  `baseUrl: http://192.168.1.179:30400/v1` (`litellm-lan`) the same work ran 50.7 minutes over
  **92 calls / 8 010 512 prompt tokens, peak prompt 230 848**, all of it booked in LiteLLM, no `524`.
  The public hostname is not an option for agent work either: Cloudflare's 100 s origin timeout
  returns `524` for any cold prefill past ~40–45k tokens, streaming or not (measured: the 76k prompt
  that died at 125.3 s over the edge completed in 160.7 s over the LAN).

## Alternatives

- **llama.cpp with a bigger `-c`.** The box, not the flag, is the constraint (see Context). Would
  have produced a swap-bound server at 32 GB.
- **`IQ3_XXS` (14.5 GB) instead of `IQ3_S`.** 2 GB cheaper and a worse model; `IQ3_S` fits.
- **Looped `t3` as the default.** Better reasoning on paper, ~2× slower per token and unmeasured
  here; the Claude Code loop values known throughput first.
- **MLX / LM Studio again.** Already rejected on this box in GUL-2643: Metal OOM on a 60k prompt.
- **Cloud lanes for long context.** Works today and costs money per call; the point of the Max is
  that it does not.

## When to revisit

- Strata publishes a tagged release newer than the pinned commit with the prefill streaming bug
  (`#8838` in `metal-v0.1.0`) fixed: rebuild from that tag.
- Sustained 400k+ sessions show SSD latency hurting turn time, or MFlashKV spill grows past the
  free space on the box: step the context down to 262144 (fully resident KV) and keep the rest.
- The `metal-v0.1.0` batching bug resurfaces under a non-t1 mode.
- A Homebrew `llama.cpp` lands with real KV-tiering or a much larger practical window: the two
  engines can be compared on the same needle test rather than on vibes.
- Paperclip's runner moves into the cluster: the Service DNS name becomes correct again and the
  NodePort rule above can be dropped.
