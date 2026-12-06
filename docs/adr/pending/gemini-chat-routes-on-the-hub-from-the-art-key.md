# Gemini comes back to the hub as chat routes on the AI Studio key the art pipeline already uses

- **Status**: Pending
- **Date**: 2026-12-06
- **Issue**: GUL-2858 (owner comment: "take the API key which is being used for generating
  images for SR star office UI (Gemini key) and add also this routing to llmhub")
- **Related**: ADR-085 (Gemini left LiteLLM with the free tiers), ADR-119 (the
  weekly sync stops at a pull request), owner rule GUL-2009 (a route the upstream
  refuses permanently is archived in the same commit), tracking note
  `homelab/tracking/2026-12-06-gul2858-gemini-routes.md`
- **Amends**: ADR-085 - Gemini returns to LiteLLM, but only as a **paid, named, chat-only**
  provider with its own key, and not in any fallback chain

## Context

ADR-085 removed Google Gemini from LiteLLM in October because the routes there rode
a free AI Studio tier through a side channel, and the owner wanted paid-quality
inference and free tiers kept apart. That was a decision about *which gateway owns
free traffic*, not a rule that Gemini may never be routed.

Since then the homelab has a real Gemini key: Wojtek's own AI Studio / Pro
subscription key, used by the SR star office UI art pipeline
(`star-office-ui-fork/scripts/art/generate.py`, model `gemini-3.1-flash-image`) and
sitting in the repo as `infrastructure/ai/gemini-api-key.sops.yaml` - a file no
kustomization referenced and no workload consumed. `kubectl -n llm-hub get secret
gemini-api-key` answered `NotFound`: it had never been applied.

On 2026-12-06 the owner asked for that key to be routed into the hub and its models
made available in Open WebUI, naming `gemini-4-neon` as one he wants to try with
Hermes. A paid key with 17 working chat models sitting unused while the hub runs on
two subscriptions is the kind of waste this lab exists to avoid.

## Decision

- **The hub gets Gemini chat routes on that key.** `GEMINI_API_KEY` moves out of the
  never-applied `infrastructure/ai/gemini-api-key.sops.yaml` and into
  `apps/llm-hub/litellm-provider-keys.sops.yaml`, the Secret the litellm pod already
  reads through `environmentSecrets`. One key, one file, one consumer. The old file
  is deleted; the key itself is unchanged and was compared by SHA-256 across the move.
- **Surface: the OpenAI-compatible endpoint** (`https://generativelanguage.googleapis.com/v1beta/openai`)
  with the `openai/<id>` + `api_base` pattern every other hub upstream uses, not the
  native `gemini/` prefix. What was probed is what the proxy forwards, and streaming
  plus tool calls were verified on that surface before the routes were written.
- **Chat routes only, name = upstream id** (no `-gemini` suffix; the id already names
  the vendor). 5 routes, the owner's narrowed scope: `gemini-4-carbon`,
  `gemini-4-hydrogen`, `gemini-4-neon`, `gemini-flash-latest`, `gemini-flash-lite-latest`.
  Twelve other chat routes probed clean the same day (Gemini 3 flash/pro family,
  `gemini-pro-latest`, `gemma-4-26b/31b-it`) and were cut from the PR at his request -
  he wants Gemini 4 and the flash aliases, not a catalogue. They are one block each to
  add back.
- **Vendor is not a reason to exclude, his scope is.** There is no routing objection to
  the cut models; the narrow list is a consumer preference, and the ADR says so plainly
  so a future reader does not think the probes failed.
- **Excluded on purpose**, each with a live probe behind it: Interactions-API-only
  models (`antigravity-*`, `deep-research-*`, `gemini-omni-*`), image models
  (`gemini-*-image`, `nano-banana-*`), TTS and Lyria, protocol-locked models
  (`gemini-2.5-computer-use`, `gemini-robotics-er-2`, `gemini-3.5-transcribe`), and
  `gemini-2.5-pro/-flash/-flash-lite` plus `gemini-4-argon`, which answer 404 "no
  longer available to new users" on this key. A chat route that cannot return chat
  text is a trap in Open WebUI's picker (GUL-2009).
- **Grants and pins land with the routes.** The 5 ids go into the key-provisioner
  `DESIRED_MODELS` (so every service key may call them, via the init-container
  grant reconciler described in `docs/llm-hub-key-grants.md`), and all five are pinned
  in Open WebUI's picker. The
  default model does not move: that is the owner's choice.
- **No fallback chain points at a Gemini route.** A Google quota or billing failure
  must not silently re-route another provider's traffic, and vice versa.

## Consequences

- The hub advertises 65 routes; `/v1/models` and Open WebUI both show the Gemini set
  with no extra client config, because Open WebUI reads the same hub catalogue.
- Spend on this key is now shared: hub consumers, Hermes profiles and the art pipeline
  bill to one Google project. The key's quota is the new ceiling, and it is the same
  ceiling the SOU art pipeline draws from - a hub pinned loop can starve a poster run.
- Gemini is a *paid* provider in practice (the key is a Pro subscription), which keeps
  ADR-085's separation intact: no free tier is back in LiteLLM.
- Image generation does **not** go through the hub. `gemini-3.1-flash-image` and the
  nano-banana family stay where they are, called directly by the art script, because
  they answer a chat/completions call with no text and Open WebUI would show a blank
  message.
- The weekly sync now probes these 5 routes like any other. A permanent refusal
  (400/403/404/410) archives them in the same commit; a 429 or a 5xx never removes
  anything. When Google retires a preview id, the next Sunday run records it in
  `retired-models.yaml` instead of leaving a 404 in the picker.

## Alternatives considered

- **Native `gemini/` provider prefix.** LiteLLM handles Gemini's own schema and some
  Gemini-only features there, but it hides which surface a route rides, and the
  OpenAI-compatible surface is what Open WebUI and Hermes actually speak. Rejected for
  consistency and because it was already probe-verified.
- **Keep the secret where it was and reference it from the HelmRelease.** Would have
  meant a second Secret object whose apply order against the HelmRelease is not
  guaranteed within one Flux Kustomization, for no benefit: the provider-keys Secret
  already exists and is already injected.
- **Route all 49 advertised models.** Half of them cannot answer a chat request -
  image, audio, Interactions-only, or 404 for this key. Rejected on GUL-2009.
- **Vertex AI instead of AI Studio.** Would need a GCP project, service-account JSON
  and IAM; the owner already pays for the AI Studio key and asked for that one.

## When to revisit

- If hub traffic starts eating the art pipeline's quota, split the key: a dedicated
  AI Studio key for the hub and the existing one for art.
- If LiteLLM's native Gemini provider grows features the house needs (safety settings,
  context caching), switch the provider prefix for the routes and re-probe.
- If the key's tier changes and the 404 models (`gemini-2.5-*`, `gemini-4-argon`)
  become callable, add them by the usual route + probe, not by un-deleting anything.
