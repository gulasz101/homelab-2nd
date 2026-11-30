# Virtual-key grants and the model-route rollout

Every service that talks to LiteLLM does so with its own virtual key
(`litellm-user-keys`). A key carries an explicit model whitelist, so a model
that is routed in `apps/llm-hub/litellm-helm-release.yaml` but missing from that
whitelist is *served and forbidden at the same time*: the route answers, the key
does not, and the caller sees `403 key_model_access_denied` instead of the model.

Until GUL-2390 the whitelist was reconciled only by the hourly
`litellm-key-provisioner` CronJob. A release that added a route therefore
opened a window - up to an hour - in which that route was live but no key could
call it. On 2026-11-29 it cost ten Hindsight refreshes in forty seconds: PR #325
added `hungerg-free-go`, the release rolled, and the provisioner had last run at
18:00Z.

## The ordering guarantee

The grants now land as part of the same release as the route. The litellm pod
runs a `key-grant-reconciler` init container
(`spec.values.extraInitContainers` in `litellm-helm-release.yaml`) that executes
`/scripts/provision.py` from the `litellm-key-provisioner` ConfigMap with
`PROVISION_MODE=init`. An init container completes **before** any container
that serves traffic starts, and the pod is only added to the Service endpoints
once its proxy passes the readiness probe - so the reconciler runs while the
Service still points at the previous pod, rewrites every listed key against that
still-serving proxy, and the new proxy only starts serving after the grants
already match the new `model_list`. The pod never becomes reachable with a route
that its keys may not call, which is what closes the `key_model_access_denied`
window rather than narrowing it.

The reconciler waits for the proxy it is about to talk to: it probes
`/health/liveliness` on `LITELLM_URL` and touches no key - no `/key/info`, no
`/key/update` - until the probe answers 2xx. Rolling a release while the old pod
is still starting up therefore delays the grant rewrite instead of failing it.

## Cold start: give up quietly, never wedge the release

On a cold start there is no previous pod behind the Service: the probe cannot
answer because nothing is serving yet, and the new proxy cannot start until the
init container exits. That is a deadlock if the container insists. So in
`PROVISION_MODE=init` the reconciler waits at most `PROVISION_WAIT_SECONDS`
(120s in the release) and then prints `SKIPPED`, logs which URL it could not
reach, and **exits 0**. The release proceeds, the proxy comes up, and the
hourly CronJob reconciles the grants on its next pass. A cold start is a
known-bounded gap; a stuck roll-out would be an outage.

The default (CronJob) mode has no such escape hatch. The same unreachable proxy
makes it exit non-zero **without** printing `SKIPPED`, so the Job is marked
failed and shows up in `kubectl -n llm-hub get jobs`. Skipping is a permission
only the init container has, because only the init container is holding a
release hostage.

## The hourly drift net

`apps/llm-hub/litellm-key-provisioner-cronjob.yaml` is unchanged in intent: an
hourly `CronJob` that runs the same `provision.py` in the default mode and
rewrites any key whose whitelist drifted - a key edited by hand in the Admin UI,
a secret rotated, a grant that the init container skipped on a cold start. It
does not set `PROVISION_MODE=init`, and it must never be given that mode: a
drift net that skips is not a drift net.

Both callers write exactly the same lists. `DESIRED_MODELS` in
`apps/llm-hub/litellm-key-provisioner-configmap.yaml` is the single source, and
`expand_models()` grants each id both bare and `openai/`-prefixed, so the mode
never changes what a key ends up with - only *when* it gets it. That list is
route-backed: `apps/llm-hub/scripts/weekly-model-sync.py` drops ids that no
`model_name:` route serves (GUL-1096), and the check below fails if a routed
model is missing from it.

## The check that guards this

`apps/llm-hub/tests/key-grant-ordering-check.sh` (part of `scripts/check.sh`
and therefore CI) pins the whole contract:

- **AC-1** - the init container exists, runs `provision.py`, carries
  `PROVISION_MODE=init` and an integer `PROVISION_WAIT_SECONDS`, mounts the
  provisioner ConfigMap, and gets every env var the CronJob gets; the CronJob is
  still hourly, still runs `provision.py`, and does not opt into the skip; every
  routed `model_name` is covered by `DESIRED_MODELS`.
- **AC-2** - driven against a dead proxy, init mode exits 0 with `SKIPPED` in the
  log and only after its budget, while the default mode exits non-zero and never
  prints `SKIPPED`.
- **AC-3** - driven against a fake proxy that withholds `/health` twice, the
  reconciler probes health before touching any key and then writes exactly the
  same per-key model lists as before, in both modes.
- **AC-4** - this document explains the ordering, the fallback and the guard.

Run it by hand after touching either manifest:

```bash
bash apps/llm-hub/tests/key-grant-ordering-check.sh          # all four ACs
bash apps/llm-hub/tests/key-grant-ordering-check.sh --ac 1   # just the wiring
```

## When a key still gets `403 key_model_access_denied`

1. `kubectl -n llm-hub get pods` and check the litellm pod's init container logs
   (`kubectl -n llm-hub logs <pod> -c key-grant-reconciler`). `SKIPPED` there
   means a cold start or an unreachable proxy, not a failed grant.
2. `kubectl -n llm-hub get jobs` - the hourly CronJob's last run tells you
   whether the drift net is seeing the proxy.
3. Confirm the model is routed (`model_name:` in `litellm-helm-release.yaml`)
   *and* listed in `DESIRED_MODELS`. A route without a grant is the one bug this
   page exists to prevent, and `key-grant-ordering-check.sh --ac 1` finds it
   before the cluster does.
