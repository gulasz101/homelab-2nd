# Hindsight builds memory on the M1 Max's llama.cpp qwen and on Go, and LM Studio leaves the Max

- **Status**: Pending
- **Date**: 2026-12-03
- **Issue**: GUL-2643
- **Related**: ADR-124 (consolidation runs with grammar-enforced JSON), `docs/adr/pending/saluki-local-lane-and-gpu-slot.md` (the GPU slot; its LM Studio mechanics are superseded here), GUL-2037 (retain and consolidation on `beam-ollama`)

## Context

Hindsight's two memory-building operations both ran on `beam-ollama` (beam on the Ollama Cloud
subscription) and made up about 40% of the owner's Ollama Cloud traffic. Measured from
Hindsight's own `llm_requests` table, 24 h before the change:

| operation | calls | avg duration | avg out tokens | failed |
|---|---|---|---|---|
| retain | 1,891 | 146 s | 4.9k | 575 (30%) |
| consolidation | 866 | 45 s | 6.0k | 0 |

566 of the retain failures were beam answering with a tool call and no content. Agents wait on
retain; nobody waits on consolidation.

The M1 Max (32 GB) already served Qwen3.6-35B-A3B through LM Studio, which turned out to be
llama.cpp's `llama-server` underneath, behind a GUI, with no metrics and with
`reasoning_effort` as the only way to switch thinking off.

## Decision

1. **Retain runs on `deepseek-v4.1-flash-go`** (OpenCode Go). Its existing fallback
   `deepseek-v4.1-flash-ollama` is the last hop: no paid DeepSeek API for memory (owner ruling).
2. **Consolidation runs on the Max**: LiteLLM route `hindsight-consolidation-local` = the local
   qwen with thinking off, strict `json_schema` enforced by llama-server as a grammar, 200 s
   route timeout under Hindsight's 210 s, fallback `beam-ollama` → `auto-freellmapi`.
   Hindsight's consolidation parallelism drops from 6 to 2, so one of the server's 3 slots stays
   free for chat.
3. **LM Studio is replaced by Homebrew `llama-server`** under launchd
   (`com.gulasz101.llama-chat`, `host/m1max/bin/llama-chat.sh`): same GGUF and mmproj, 3 slots,
   one unified 128k KV pool, `--metrics` scraped by Prometheus. `gpu-slot.sh` keeps its commands
   and stops/starts the agent with launchctl around local image jobs. LM Studio stays installed
   with its server autostart off; its models are hard-linked into `~/models`.
4. **Thinking off is `chat_template_kwargs: {enable_thinking: false}`**, set on the LiteLLM
   routes. llama-server ignores `reasoning_effort`.

Evidence, from replays of real logged requests through Hindsight's own client inside the
hindsight-api pod (nothing written back to memory):

| | result |
|---|---|
| retain on Go, 15 prompts | 15/15 valid (incl. 4 beam had failed), mostly 13-33 s, ~1.8k out |
| consolidation local, 18 batches | 18/18 valid, 0 wrong source ids, ~490 out vs beam's ~4.3k |
| consolidation local, speed | 22 s alone, 41 s at 3 parallel, ~6,000 batches/day vs ~866 needed |
| same with thinking on | no better answers, ~270 s each (over the 210 s budget) |
| end to end via LiteLLM | 6/6 valid with Hindsight's key; work visible in llama-server metrics |

## Consequences

- Positive: memory building leaves the Ollama Cloud allowance; retain stops failing a third of
  the time; consolidation answers in ~10% of beam's tokens; the local lane gets metrics, a
  plain launchd service, and grammar-enforced JSON.
- Positive: a stopped server refuses connections at once, so image jobs move consolidation to
  the cloud lane with no timeouts.
- Negative: qwen creates a new observation where beam would update an existing one somewhat
  more often (9 updates vs 19 on the same 18 batches). More near-duplicates for Hindsight's
  dedup pass. Watch observation growth.
- Negative: retain now spends the Go subscription; a Go wall moves it to Ollama Cloud.
- Negative: consolidation depends on a laptop on a shelf. Its fallback covers outages, but a
  slow or swapping Max that still answers would show up as latency, not errors.
- Gotcha found on the way: `launchctl bootstrap` fails with `5: Input/output error` for a moment
  after `bootout`; gpu-slot.sh retries, or a server would stay down until the keeper's next pass.

## Alternatives considered

- **gpt-oss:20b locally** (the owner's first idea): 32 GB fits one model, the resident qwen
  (MoE, ~3B active) is the stronger structured extractor, and LM Studio would have served qwen
  to a `gpt-oss` route anyway (JIT off answers any name with what is loaded). Kept as plan B.
- **Ollama on the Max**: loads models on demand (an image job would get the LLM pulled back
  into memory), no metrics endpoint, less control over quant and context.
- **Keep LM Studio**: same engine, but no metrics, GUI-shaped control, and `lms` in the slot.
- **Retain local too**: agents wait on retain; a laptop queue is the wrong place for it.
- **Thinking on for consolidation**: measured, no better, 10× slower.

## When to revisit

- Observation count or `consolidation_dedup` work grows clearly faster than before the switch.
- Fallback share for `hindsight-consolidation-local` stays high (the Max is busy with images or
  down a lot).
- The Go plan walls retain regularly, or a better local model fits in 32 GB.
- The Max is replaced or gets more memory.
