# Gemini routes on the LiteLLM hub

Added 2026-12-06 (GUL-2858 follow-up, owner request; decision written up in
`docs/adr/pending/gemini-chat-routes-on-the-hub-from-the-art-key.md`).

## The key

`GEMINI_API_KEY` in the `litellm-provider-keys` Secret
(`apps/llm-hub/litellm-provider-keys.sops.yaml`), injected into the litellm pod by
`environmentSecrets` and referenced as `os.environ/GEMINI_API_KEY`.

It is the same key Wojtek's own image pipeline uses - the SR star office UI art script
(`star-office-ui-fork/scripts/art/generate.py`). It used to sit in
`infrastructure/ai/gemini-api-key.sops.yaml`, which no kustomization referenced and
which had never been applied to the cluster; that file is gone and this is the one copy.
After changing the key: bump `litellm.provider-keys-revision` in
`litellm-helm-release.yaml`, or the running pod keeps the old env.

## Surface

The OpenAI-compatible endpoint of the Gemini API:

```
api_base: https://generativelanguage.googleapis.com/v1beta/openai
model:    openai/<upstream id>
```

Not the native `gemini/` prefix. What the probes below exercised is exactly what the
proxy forwards, including streaming (`stream: true` -> SSE chunks + `[DONE]`) and tool
calls (`finish_reason: tool_calls`), both verified before the routes were written.

## Routed (17)

Route name = upstream id. All answered one real `POST /chat/completions` with
`Reply with exactly: ROUTE-OK` on 2026-12-06:

| route | latency |
|---|---|
| `gemini-3-flash-preview` | 1.15 s |
| `gemini-3.1-flash-lite` | 0.73 s |
| `gemini-3.1-flash-lite-preview` | 0.71 s |
| `gemini-3.1-pro-preview` | 6.59 s |
| `gemini-3.5-flash` | 1.58 s |
| `gemini-3.5-flash-lite` | 0.51 s |
| `gemini-3.6-flash` | 1.42 s |
| `gemini-3.7-flash` | 2.15 s |
| `gemini-3.8-flash` | 1.94 s |
| `gemini-4-carbon` | 3.58 s |
| `gemini-4-hydrogen` | 1.28 s |
| `gemini-4-neon` | 3.04 s |
| `gemini-flash-latest` | 1.77 s |
| `gemini-flash-lite-latest` | 0.55 s |
| `gemini-pro-latest` | 3.31 s |
| `gemma-4-26b-a4b-it` | 2.37 s |
| `gemma-4-31b-it` | 2.16 s |

`*-latest` are moving aliases (current flash / flash-lite / pro). Pin them if you want a
name that survives a model upgrade; pin the dated ids if you want a model that never
changes under you.

The `gemma-4-*-it` routes are the same weights as the `-ollama` twins, served by Google
rather than Ollama Cloud. Both emit an inline `<thought>` block; that is upstream
behaviour, not a hub fault.

## Not routed, and why

The key advertises 49 models with `generateContent`. The other 32 are out:

- **Interactions-API only** - `antigravity-preview-{05-2026,09-2026,latest}`,
  `deep-research-{max-,}preview-04-2026`, `gemini-omni-{flash-preview,1.1-flash,1.2-flash}`:
  `400 This model only supports Interactions API.`
- **Image** - `gemini-2.5-flash-image`, `gemini-3-pro-image[-preview]`,
  `gemini-3.1-flash-image[-preview]`, `gemini-3.1-flash-lite-image`,
  `nano-banana-pro-preview`, `gemini-nano-banana-2.1`: HTTP 200 with an image and no
  text. Open WebUI would show an empty message. The art pipeline calls these directly.
- **Audio** - `gemini-2.5-{flash,pro}-preview-tts`, `gemini-3.1-flash-tts-preview`,
  `gemini-3.8-flash[-lite]-tts`, `lyria-3-clip-preview`, `lyria-3-pro-preview`,
  `lyria-3.5`: `400` on response modalities / unhandled `audio/wav`.
- **Protocol-locked** - `gemini-2.5-computer-use-preview-10-2025` (requires the Computer
  Use tool), `gemini-robotics-er-2-preview`, `gemini-3.5-transcribe`.
- **Gone for this key** - `gemini-2.5-pro`, `gemini-2.5-flash`, `gemini-2.5-flash-lite`,
  `gemini-4-argon`: `404 This model ... is no longer available to new users`. They are
  advertised by `/v1beta/models` and refused by every request, which is exactly the
  shape GUL-2009 exists to keep out of `/v1/models`.

## Adding one later

1. Probe it against the surface above (one `chat/completions`, `max_tokens` high enough
   that a thinking model still emits text; 16 is not enough for the pro tiers).
2. Add the `model_name` + `litellm_params` pair to `apps/llm-hub/litellm-helm-release.yaml`
   and the id to `DESIRED_MODELS` in `litellm-key-provisioner-configmap.yaml`. Both, or
   the route exists and every key is forbidden to call it.
3. Optionally pin it in `DEFAULT_PINNED_MODELS` (`openwebui-helm-release.yaml`).
4. `bash scripts/check.sh` (or at least the `apps/llm-hub/tests/*.sh` and
   `scripts/tests/weekly-model-sync-*.sh` scripts), then the usual PR. The weekly sync
   probes it from then on: a permanent upstream refusal archives it in the same commit,
   a 429 or 5xx never removes anything.

## Using it

Open WebUI (`https://ai-chat.voitech.dev`) lists every hub route; four Gemini models are
pinned in the picker. For anything that speaks OpenAI:

```bash
curl -sS https://llm.voitech.dev/v1/chat/completions \
  -H "Authorization: Bearer $LITELLM_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"gemini-4-neon","messages":[{"role":"user","content":"hello"}],"max_tokens":512}'
```

`max_tokens` covers thinking tokens on the pro and `gemini-4-*` tiers; a small budget
returns an empty message with `finish_reason: length`, which looks like a broken route.
