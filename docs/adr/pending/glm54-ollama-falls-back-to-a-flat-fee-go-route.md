# A walled Ollama route may hop onto the flat-fee Go subscription, and the session stamp follows the chain

- **Status**: Pending
- **Date**: 2026-12-10
- **Issue**: GUL-3089 (follow-up to GUL-3064 / GUL-3067, the Claude Code move onto `glm-5.4-ollama`)
- **Related**: ADR-068 (a chain must end on a different billing identity), ADR-128 (the free-lane variant),
  ADR-085 / GUL-123 (paid traffic never silently goes to a free pool), ADR-029 (the session normalizer),
  ADR-052 (fallback responses are labelled with the model that answered)

## Context

`glm-5.4-ollama` — `openai/glm-5.4` on `https://ollama.com/v1`, one `OLLAMA_API_KEY` shared with
every other `*-ollama` route — became the model for Claude Code and the Reviewer agent on 9 December.
It had **no entry in `router_settings.fallbacks` at all**, and neither did any of its callers' keys
need one: the route had never been anything but a spare.

On 10 December ollama.com answered, on request #1 of five separate Paperclip runs:

```
LiteLLM: model group 'glm-5.4-ollama' failed with the error above and no fallback model group
was found for it
you (gulasz101) have reached your session usage limit, upgrade for higher limits
```

24 h of pod log: **236 `litellm.RateLimitError`, 236 of them "session usage limit"**. The Morning PM
review (GUL-3078) lost three runs, GUL-3080 and GUL-3088 (Lodge rounds) stopped and went `blocked`,
GUL-3018 was closed by hand, and Reviewer Sonnet went to status `error` with
`ACP agent reported a terminal li…` — the same truncation the 429 produces. The same model had
already been rejected on 6 Dec with the **weekly** variant of the same message, so this is a
recurring account wall, not a one-off.

The wall is **account-scoped**: `hy4-ollama`, `inkling-2-small-ollama`, `kimi-k3.1-pro-ollama`,
`ergo-ollama` share the key. Two runs died seven seconds apart. So a hop to another `*-ollama`
group is not a fallback; it is the same wall with a different name.

## Measured before choosing (2026-12-10)

- **Shape of the callers.** These are Claude Code / Reviewer agentic sessions: tool schemas,
  `max_tokens: 32000`, 50-100k-token prompts re-sent on every turn. `LiteLLM_SpendLogs` for
  `openai/glm-5.4` on 10 Dec: **640 requests, 50.2 M input tokens, 572 k output**. 9 Dec: 102
  requests, 4.4 M in.
- **Free pool** (`auto-freellmapi`): ~8,000 TPM at its one healthy member. Cannot take a 50k-token
  turn, so it would satisfy the config and fail the caller. In `ADR-128`'s judgement that is
  acceptable for a 5.6k-token Hindsight call; it is not acceptable here.
- **Local** (`qwen4-35b-a3b-local`): up, tools and vision, but a **65,536-token** window against
  callers that routinely exceed it.
- **Paid DeepSeek API** (`deepseek-v4.1-flash-1017-ds`): 1 M window and it works, but the balance
  on 10 Dec was **$3.01** — one walled morning would drain it, and spending money is the owner's
  call, not a silent default.
- **Flat-fee OpenCode Go** (`deepseek-v4.1-flash-go`): 1 M window, tool calls measured 2026-12-10,
  and a **different vendor and billing identity** than ollama.com. The workspace has already carried
  80.7 M input tokens in one day (6 Dec), so the volume fits.
- **`glm-5.4-go` is not available**: `403 permission_error "Model access is disabled"` on 9 Dec,
  recorded in `docs/llm-hub-retired-models.md`. The same model on the Go subscription is not an
  option until the owner enables it in the workspace console.

## Decision

1. **`{"glm-5.4-ollama": ["deepseek-v4.1-flash-go"]}`** in `router_settings.fallbacks`. One hop,
   different billing identity, no per-token bill. `num_retries` 0 on both sides.
2. **The session stamp follows the chain, not the vendor.** The `x-opencode-session` header is
   resolved once per request from the **entry** model (ADR-029) and rides later hops, so an unstamped
   entry that falls back to a Go route can only answer `400 Request is missing x-opencode-session` —
   measured on GUL-2863 and made a guard rule in GUL-2895. The hook therefore gains
   `OPENCODE_GO_HOPPERS = {"glm-5.4-ollama"}`: not served by Go, but its chain hops into it.
3. **Stamping the primary is safe.** Verified 2026-12-10: a direct `glm-5.4` call to ollama.com
   carrying `x-opencode-session` and a custom user-agent answered **200**. ollama.com ignores the
   header, so the fallback edge costs the primary route nothing.
4. **`fallback-edges-check.sh` reads both sets.** `OPENCODE_GO_UNSUFFIXED` means "served by Go,
   named without the suffix"; `OPENCODE_GO_HOPPERS` means "hops into Go". Both make an edge legal; a
   name in neither is still a FAIL, proved in both directions on fixtures. The guard also reads the
   reverse: a name in `OPENCODE_GO_HOPPERS` with no Go target (or with no route at all) is a FAIL,
   and wrapped `fallbacks` entries are parsed rather than skipped (GUL-3102).

## Consequences

- **A walled Ollama account no longer stops an agent run.** The turn answers from
  `deepseek-v4.1-flash-go` and the client keeps its own model string (ADR-052's semantics).
- **The Go weekly cap is now the second wall in the same chain.** If both walls are up, the run
  fails — but that is a two-vendor outage, which ADR-068 accepts as the floor.
- **The stamp is a model-name list, so it drifts.** Two sets in one hook is one more thing to keep
  honest, and the guard now enforces both directions: the PR that adds a Go edge without a stamp
  fails, and so does the PR that deletes the Go edge but leaves the stamp behind.
- **Nothing here decides the money question.** Ollama credits, an upgrade, or moving Claude Code off
  the model stay the owner's calls.

## Alternatives

- **`auto-freellmapi` (ADR-128's shape)** — cheapest and zero risk, but ~8k TPM against 50k-token
  agent turns: a fallback that cannot answer is a config that lies. Kept as the documented pattern
  for *small* walled routes (`glm-5.3-flash-ollama`, `beam-ollama`), not for this one.
- **`deepseek-v4.1-flash-1017-ds` (ADR-068's paid shape)** — works, and the file already accepts a
  metered terminal hop for the executor lane. Rejected because the prepaid balance is $3.01: the
  hop would be dead within one walled morning, and topping it up is the owner's decision.
- **Add `glm-5.4-ollama` to `OPENCODE_GO_UNSUFFIXED`** — one line instead of two, but it turns a set
  named "served by Go without the suffix" into a lie and hides the edge from the guard's own
  vocabulary. A second set costs three lines and says what it means.
- **Do nothing / fail fast** — that was the 10 Dec state: five runs dead on request #1, a blocked
  Lodge round waiting on "provider billing", and a Reviewer agent in `error` for a day.

## When to revisit

- **If the Go workspace walls more than once a month**, the answer is capacity, not another hop: this
  route now carries 50 M input tokens a day and the wall would land on the fleet's executor lanes too.
- **If the owner enables `glm-5.4-go`**, prefer that hop: the same model on the same subscription is
  a smaller quality step than a different family.
- **If the entry names in `OPENCODE_GO_HOPPERS` ever stop pointing at a Go target**, delete the entry
  and the stamp together. `fallback-edges-check.sh` fails the PR that leaves the name behind, so this
  is enforced rather than remembered (GUL-3102).
- **If a local model with a 128k+ window appears on this hardware**, it beats every cloud hop here on
  both cost and wall-freedom.
