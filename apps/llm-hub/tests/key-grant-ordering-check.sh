#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2390: a model-route change and the virtual-key grants that go with it must
# land as ONE unit, so a route is never served-but-forbidden.
#
# What went wrong: PR #325 added the `hungerg-free-go` route and rolled the Helm
# release; the hourly `litellm-key-provisioner` CronJob had last run at 18:00Z,
# so for the length of the gap every call through the `hindsight-reflect` key
# returned 403 `key_model_access_denied` (ten refreshes in 40 s, 2026-11-29).
# The route existed; the key whitelist had not caught up yet.
#
# The fix this check pins: the LiteLLM pod itself reconciles the grants in an
# init container against the OLD proxy that the Service still points at, so the
# new pod only starts serving after the grants are in place. The CronJob stays
# as the hourly drift net.
#
# What the green stage has to build (these literals are what the checks read):
#   * `spec.values.extraInitContainers` in apps/llm-hub/litellm-helm-release.yaml
#     - the litellm-helm 1.106.6 chart's init-container hook (verified with
#       `helm template ... --set extraInitContainers[0].name=...`, which renders
#       it under the pod's `initContainers:`). It must run
#       `/scripts/provision.py`, mount the `litellm-key-provisioner` ConfigMap
#       through `spec.values.volumes` + the container's `volumeMounts`, set
#       `PROVISION_MODE=init` and a `PROVISION_WAIT_SECONDS` integer budget, and
#       carry every env var the CronJob carries (master key + the service keys),
#       or it cannot grant the same keys.
#   * apps/llm-hub/litellm-key-provisioner-configmap.yaml: `provision.py` waits
#     for a `/health...` probe on LITELLM_URL before it touches any key. Mode
#     `init` gives up after PROVISION_WAIT_SECONDS, prints `SKIPPED` and exits
#     0; the default (CronJob) mode stays fail-loud and exits non-zero.
#   * apps/llm-hub/litellm-key-provisioner-cronjob.yaml: still an hourly
#     CronJob running provision.py, and it must NOT set PROVISION_MODE=init.
#   * docs/llm-hub-key-grants.md explains the ordering guarantee, the cold-start
#     fallback and this check.
#
# AC-1: the litellm pod reconciles key grants in an init container before the
#       new proxy starts (extraInitContainers entry running provision.py with
#       PROVISION_MODE=init, PROVISION_WAIT_SECONDS and the ConfigMap mounted,
#       env superset of the CronJob's), the hourly CronJob drift net stays and
#       does not opt into the skip mode, and every routed model_name is covered
#       by DESIRED_MODELS (expanded with the openai/ prefix, as the provisioner
#       does).
# AC-2: driven against a dead proxy, the init mode gives up within the budget:
#       exit 0, `SKIPPED` printed, not before ~PROVISION_WAIT_SECONDS. The
#       default mode on the same dead proxy exits non-zero and never prints
#       SKIPPED - the CronJob stays loud.
# AC-3: driven against a fake proxy that withholds /health twice, the
#       provisioner probes /health before it reads or writes any key, and then
#       writes exactly the same per-key model lists as before:
#       `models == sorted(expand_models(DESIRED_MODELS))` and `key == <token>`,
#       once per key in KEY_ENV_NAMES, in BOTH modes.
# AC-4: docs/llm-hub-key-grants.md explains the ordering guarantee (a paragraph
#       naming the init container, "before", and the proxy/serving), the
#       cold-start fallback (PROVISION_WAIT_SECONDS and SKIPPED), the CronJob
#       drift net, the key_model_access_denied window it closes, and names this
#       check.
#
# Hermetic: no network beyond 127.0.0.1, no cluster, no sops, no git, and
# nothing is written inside the repo (the extracted script and the fake-proxy
# logs live in a temp dir). Paths come from this file's own location, never
# $HOME. yq v4.54.1 (pinned in .github/workflows/check.yaml) is the only
# non-stdlib tool, and it is used on the repo's own manifests only.
#
# Usage: bash apps/llm-hub/tests/key-grant-ordering-check.sh [--ac 1,2,3,4]
# Exit:  0 = every selected AC passes, 1 = at least one fails, 2 = yq missing
#        (setup error, nothing trustworthy to report).
# ---------------------------------------------------------------------------
set -uo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
cd "$ROOT" || exit 2

if [ -z "$(command -v yq)" ]; then
  printf 'key-grant-ordering-check: yq is not on PATH - the check cannot run\n' >&2
  exit 2
fi

WORK=$(mktemp -d "${TMPDIR:-/tmp}/key-grant-ordering-XXXXXX" 2>/dev/null) && [ -d "$WORK" ] || {
  printf 'ENV: TMPDIR %s is not writable (mktemp -d failed)\n' "${TMPDIR:-unset}" >&2
  exit 2
}
trap 'rm -rf "$WORK"' EXIT

WANTED=""
while [ $# -gt 0 ]; do
  case "$1" in
    --ac) WANTED="$WANTED ${2:-}"; shift 2 ;;
    --ac=*) WANTED="$WANTED ${1#--ac=}"; shift ;;
    all|[0-9,]*) WANTED="$WANTED $1"; shift ;;
    *) printf 'usage: bash %s [--ac 1,2,3,4]\n' "$0" >&2; exit 2 ;;
  esac
done
WANTED=$(printf '%s' "$WANTED" | tr ',' ' ')

python3 - "$ROOT" "$WORK" "$WANTED" <<'PY'
import json
import http.server
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(sys.argv[1])
WORK = Path(sys.argv[2])
WANTED = sys.argv[3].split()

RELEASE = ROOT / "apps/llm-hub/litellm-helm-release.yaml"
PROVISIONER = ROOT / "apps/llm-hub/litellm-key-provisioner-configmap.yaml"
CRONJOB = ROOT / "apps/llm-hub/litellm-key-provisioner-cronjob.yaml"
DOC = ROOT / "docs/llm-hub-key-grants.md"
CHECK_NAME = "key-grant-ordering-check.sh"

ACS = ["AC-1", "AC-2", "AC-3", "AC-4"]


def rel(path):
    try:
        return str(Path(path).relative_to(ROOT))
    except ValueError:
        return str(path)


def yq(expr, path, raw=False):
    cmd = ["yq"] + (["-r"] if raw else ["-o=json"]) + [expr, str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            "yq %s failed on %s: %s" % (expr, rel(path), proc.stderr.strip()[:200])
        )
    return proc.stdout


def yq_json(expr, path):
    out = yq(expr, path).strip()
    if not out or out == "null":
        return None
    return json.loads(out)


def yq_lines(expr, path):
    return [line for line in yq(expr, path, raw=True).splitlines() if line.strip()]


def command_text(container):
    """Every word of command/args as one string, for 'does it run X' questions."""
    parts = []
    for key in ("command", "args"):
        value = container.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(str(item) for item in value)
    return " ".join(parts)


def env_entries(container):
    return [e for e in (container.get("env") or []) if isinstance(e, dict)]


def env_value(container, name):
    for entry in env_entries(container):
        if entry.get("name") == name:
            value = entry.get("value")
            return None if value is None else str(value)
    return None


def provision_text():
    """The provision.py source out of the ConfigMap."""
    text = yq('.data["provision.py"]', PROVISIONER, raw=True)
    if not text.strip():
        raise RuntimeError('data["provision.py"] in %s is empty' % rel(PROVISIONER))
    return text


def desired_ids(text=None):
    """The non-commented ids of DESIRED_MODELS, openai/ kept as written."""
    text = provision_text() if text is None else text
    block = re.search(r"DESIRED_MODELS\s*=\s*\[(.*?)\n\s*\]", text, re.DOTALL)
    if not block:
        raise RuntimeError(
            "could not find the DESIRED_MODELS block in provision.py inside %s"
            % rel(PROVISIONER)
        )
    return re.findall(r'^\s*"([^"]+)"', block.group(1), re.MULTILINE)


def key_env_names(text=None):
    text = provision_text() if text is None else text
    block = re.search(r"KEY_ENV_NAMES\s*=\s*\[(.*?)\]", text, re.DOTALL)
    if not block:
        raise RuntimeError("could not find KEY_ENV_NAMES in provision.py")
    return re.findall(r'"([A-Z0-9_]+)"', block.group(1))


def expand_models(models):
    """LiteLLM serves bare and openai/-prefixed names; grant both, as before."""
    expanded = set()
    for model in models:
        expanded.add(model)
        if not model.startswith("openai/"):
            expanded.add("openai/" + model)
    return sorted(expanded)


# --------------------------------------------------------------------------
# AC-1: init container before the proxy, drift net intact, every route granted
# --------------------------------------------------------------------------
def check_ac1():
    problems = []
    try:
        init_containers = yq_json(".spec.values.extraInitContainers", RELEASE) or []
    except Exception as exc:  # noqa: BLE001
        return str(exc)

    if not init_containers:
        problems.append(
            "no spec.values.extraInitContainers in %s - the grants are not reconciled "
            "before the new proxy serves (extraContainers is a sidecar, it starts "
            "beside the proxy, not before it)" % rel(RELEASE)
        )
    else:
        runners = [c for c in init_containers if isinstance(c, dict) and "provision.py" in command_text(c)]
        if not runners:
            names = ", ".join(
                str(c.get("name", "?")) for c in init_containers if isinstance(c, dict)
            ) or "unnamed"
            problems.append(
                "no spec.values.extraInitContainers entry runs provision.py (found: %s)" % names
            )
        else:
            container = runners[0]
            mode = env_value(container, "PROVISION_MODE")
            if mode != "init":
                problems.append(
                    "the init container %s does not set PROVISION_MODE=init (found %r), so "
                    "it cannot fall back on a cold start"
                    % (container.get("name", "?"), mode)
                )
            budget = env_value(container, "PROVISION_WAIT_SECONDS")
            if not budget or not re.fullmatch(r"[0-9]+", budget):
                problems.append(
                    "the init container %s has no integer PROVISION_WAIT_SECONDS (found %r)"
                    % (container.get("name", "?"), budget)
                )

            try:
                volumes = yq_json(".spec.values.volumes", RELEASE) or []
            except Exception as exc:  # noqa: BLE001
                volumes = []
                problems.append(str(exc))
            script_volumes = set()
            for volume in volumes:
                if not isinstance(volume, dict):
                    continue
                config_map = volume.get("configMap") or {}
                if isinstance(config_map, dict) and config_map.get("name") == "litellm-key-provisioner":
                    script_volumes.add(volume.get("name"))
            mounts = [
                m for m in (container.get("volumeMounts") or [])
                if isinstance(m, dict) and m.get("name") in script_volumes
            ]
            if not script_volumes:
                problems.append(
                    "spec.values.volumes has no entry for the litellm-key-provisioner "
                    "ConfigMap, so the init container has no /scripts/provision.py to run"
                )
            elif not mounts:
                problems.append(
                    "the init container %s does not mount the litellm-key-provisioner "
                    "volume (%s)"
                    % (
                        container.get("name", "?"),
                        ", ".join(str(m.get("name")) for m in (container.get("volumeMounts") or []) if isinstance(m, dict))
                        or "no volumeMounts",
                    )
                )

            try:
                cron_env = set(
                    yq_json(
                        "[.spec.jobTemplate.spec.template.spec.initContainers[]?, "
                        ".spec.jobTemplate.spec.template.spec.containers[]?] "
                        "| map(.env[]?.name) | flatten",
                        CRONJOB,
                    )
                    or []
                )
            except Exception as exc:  # noqa: BLE001
                cron_env = set()
                problems.append(str(exc))
            have = {e.get("name") for e in env_entries(container)}
            missing = sorted(n for n in cron_env if n and n not in have)
            if missing:
                problems.append(
                    "the init container %s is missing env %s that the CronJob gets, so it "
                    "would grant fewer keys" % (container.get("name", "?"), ", ".join(missing))
                )

    # The drift net: still an hourly CronJob, still running the same script, and
    # it must not opt into the init-mode skip.
    if not CRONJOB.exists():
        problems.append("%s is gone - the hourly drift net went with it" % rel(CRONJOB))
    else:
        try:
            kind = yq(".kind", CRONJOB, raw=True).strip()
            schedule = yq(".spec.schedule", CRONJOB, raw=True).strip()
            cron_containers = yq_json(
                "[.spec.jobTemplate.spec.template.spec.initContainers[]?, "
                ".spec.jobTemplate.spec.template.spec.containers[]?]",
                CRONJOB,
            ) or []
        except Exception as exc:  # noqa: BLE001
            problems.append(str(exc))
            kind, schedule, cron_containers = "", "", []
        if kind != "CronJob":
            problems.append("%s is kind %r, not CronJob" % (rel(CRONJOB), kind))
        if not re.fullmatch(r"[0-9*/,\- ]+", schedule or ""):
            problems.append("%s has no usable spec.schedule (found %r)" % (rel(CRONJOB), schedule))
        if not any("provision.py" in command_text(c) for c in cron_containers if isinstance(c, dict)):
            problems.append(
                "%s no longer runs provision.py - the drift net does not reconcile anything"
                % rel(CRONJOB)
            )
        for container in cron_containers:
            if not isinstance(container, dict):
                continue
            if env_value(container, "PROVISION_MODE") == "init":
                problems.append(
                    "%s sets PROVISION_MODE=init - the CronJob must stay fail-loud"
                    % rel(CRONJOB)
                )

    # Every routed model must be granted, or the pod can serve a route no key may call.
    try:
        routes = set(yq_lines(".spec.values.proxy_config.model_list[].model_name", RELEASE))
        ids = desired_ids()
    except Exception as exc:  # noqa: BLE001
        problems.append(str(exc))
        routes, ids = set(), []
    if not routes:
        problems.append(
            "parsed 0 model_name routes out of %s; refusing to grade coverage over an empty set"
            % rel(RELEASE)
        )
    if not ids:
        problems.append(
            "parsed 0 DESIRED_MODELS ids out of provision.py; refusing to grade coverage over an empty set"
        )
    if routes and ids:
        granted = set(expand_models(ids))
        ungranted = sorted(routes - granted)
        if ungranted:
            problems.append(
                "%d routed model(s) are not in DESIRED_MODELS, so their keys get 403 "
                "key_model_access_denied: %s" % (len(ungranted), ", ".join(ungranted))
            )

    return "; ".join(problems) or None


# --------------------------------------------------------------------------
# Running the provisioner against a chosen URL
# --------------------------------------------------------------------------
def write_provision():
    path = WORK / "provision-under-test.py"
    path.write_text(provision_text(), encoding="utf-8")
    return path


def provision_env(url, extra):
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LITELLM_URL": url,
        "LITELLM_MASTER_KEY": "test-master-key",
    }
    for index, name in enumerate(key_env_names()):
        env[name] = "sk-test-%s-%d" % (name.lower().replace("_", "-"), index)
    env.update(extra)
    return env


def run_provision(url, extra_env, timeout=40):
    """(returncode-or-None-on-timeout, combined output, elapsed seconds)."""
    script = write_provision()
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True,
            text=True,
            env=provision_env(url, extra_env),
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or ""), time.monotonic() - started
    except subprocess.TimeoutExpired as exc:
        out = ""
        for chunk in (exc.stdout, exc.stderr):
            if isinstance(chunk, bytes):
                out += chunk.decode("utf-8", "replace")
            elif chunk:
                out += chunk
        return None, out, time.monotonic() - started


# --------------------------------------------------------------------------
# AC-2: cold start gives up quietly in init mode, stays loud in cron mode
# --------------------------------------------------------------------------
DEAD_PROXY = "http://127.0.0.1:1"
WAIT_SECONDS = "2"


def check_ac2():
    problems = []
    rc, out, elapsed = run_provision(
        DEAD_PROXY, {"PROVISION_MODE": "init", "PROVISION_WAIT_SECONDS": WAIT_SECONDS}
    )
    if rc is None:
        problems.append(
            "init mode did not give up within %ds against a dead proxy (PROVISION_WAIT_SECONDS=%s)"
            % (40, WAIT_SECONDS)
        )
    elif rc != 0:
        problems.append(
            "init mode exited %d against a dead proxy, want 0 with SKIPPED in the log"
            % rc
        )
    if "SKIPPED" not in out:
        problems.append(
            "init mode never logged SKIPPED on a cold start (output: %s)"
            % (out.strip().splitlines()[-1][:160] if out.strip() else "nothing")
        )
    if elapsed < 1.0:
        problems.append(
            "init mode gave up after %.1fs - it did not wait for the proxy at all "
            "(PROVISION_WAIT_SECONDS=%s)" % (elapsed, WAIT_SECONDS)
        )

    rc, out, elapsed = run_provision(DEAD_PROXY, {"PROVISION_WAIT_SECONDS": WAIT_SECONDS})
    if rc is None:
        problems.append(
            "the default (CronJob) mode hung for %ds against a dead proxy instead of failing loud"
            % 40
        )
    elif rc == 0:
        problems.append(
            "the default (CronJob) mode exited 0 against a dead proxy - the CronJob must fail loud"
        )
    if "SKIPPED" in out:
        problems.append(
            "the default (CronJob) mode logged SKIPPED - only the init container may skip"
        )
    return "; ".join(problems) or None


# --------------------------------------------------------------------------
# AC-3: wait for health, then grant the very same lists
# --------------------------------------------------------------------------
class FakeProxy(http.server.BaseHTTPRequestHandler):
    """Withholds /health twice, then answers; records every request in order."""

    events = []
    health_failures = 0

    def log_message(self, fmt, *args):  # keep the check output to its AC lines
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/health"):
            if FakeProxy.health_failures > 0:
                FakeProxy.health_failures -= 1
                FakeProxy.events.append(("health", self.path, 503, self.headers.get("Authorization")))
                self._json(503, {"status": "not ready"})
                return
            FakeProxy.events.append(("health", self.path, 200, self.headers.get("Authorization")))
            self._json(200, {"status": "healthy"})
            return
        if self.path.startswith("/key/info"):
            FakeProxy.events.append(("key/info", self.path, 200, self.headers.get("Authorization")))
            self._json(200, {"info": {"models": ["stale-model"]}})
            return
        FakeProxy.events.append(("other", self.path, 404, self.headers.get("Authorization")))
        self._json(404, {"detail": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = {"unparsable": raw.decode("utf-8", "replace")}
        FakeProxy.events.append(("key/update", self.path, payload, self.headers.get("Authorization")))
        self._json(200, {"ok": True})


def run_against_fake_proxy(extra_env):
    FakeProxy.events = []
    FakeProxy.health_failures = 2
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeProxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rc, out, elapsed = run_provision(
            "http://127.0.0.1:%d" % server.server_address[1],
            dict(extra_env, PROVISION_WAIT_SECONDS="10"),
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    return rc, out, list(FakeProxy.events)


def audit_grants(events, ids, keys):
    """Return the list of AC-3 problems for one provisioner run."""
    problems = []
    desired = expand_models(ids)
    tokens = {}
    for name in keys:
        tokens[name] = "sk-test-%s-%d" % (name.lower().replace("_", "-"), keys.index(name))

    health = [i for i, e in enumerate(events) if e[0] == "health"]
    key_ops = [i for i, e in enumerate(events) if e[0] in ("key/info", "key/update")]
    if not health:
        problems.append("never probed /health - it wrote grants without waiting for the proxy")
        return problems
    healthy = [i for i in health if events[i][2] == 200]
    if not healthy:
        problems.append("no /health probe ever returned 200 (probes returned %s)"
                        % ", ".join(sorted({str(events[i][2]) for i in health})))
        return problems
    first_healthy = healthy[0]
    early = [i for i in key_ops if i < first_healthy]
    if early:
        problems.append(
            "touched a key before the proxy answered /health (first key call %r before the first "
            "healthy probe)" % (events[early[0]][1],)
        )
    if len(health) < 3:
        problems.append(
            "probed /health only %d time(s) while the proxy refused twice - it did not wait"
            % len(health)
        )

    infos = [e for e in events if e[0] == "key/info"]
    seen_tokens = {e[3] for e in infos}
    unread = [name for name in keys if "Bearer " + tokens[name] not in seen_tokens]
    if unread:
        problems.append("never read /key/info for: %s" % ", ".join(unread))

    updates = [e for e in events if e[0] == "key/update"]
    by_key = {}
    for event in updates:
        payload = event[2] if isinstance(event[2], dict) else {}
        by_key.setdefault(payload.get("key"), []).append(payload)

    unwritten, doubled, wrong = [], [], []
    for name in keys:
        token = tokens[name]
        got = by_key.get(token, [])
        if not got:
            unwritten.append(name)
            continue
        if len(got) > 1:
            doubled.append(name)
        models = got[0].get("models")
        if models != desired:
            try:
                extra = sorted(set(models) - set(desired))
                missing = sorted(set(desired) - set(models))
                detail = []
                if extra:
                    detail.append("extra " + ", ".join(extra[:3]))
                if missing:
                    detail.append("missing " + ", ".join(missing[:3]))
                if not extra and not missing:
                    detail.append("wrong order or shape")
            except TypeError:
                detail = ["models is %r, want a list" % (models,)]
            wrong.append("%s (%s)" % (name, "; ".join(detail) or "differs"))

    if unwritten:
        problems.append("wrote no /key/update for: %s" % ", ".join(unwritten))
    if doubled:
        problems.append("wrote more than one /key/update for: %s" % ", ".join(doubled))
    if wrong:
        problems.append(
            "the grant list differs from the CronJob's for %d key(s): %s"
            % (len(wrong), "; ".join(wrong[:3]))
        )
    stray = sorted(k for k in by_key if k not in tokens.values())
    if stray:
        problems.append("wrote a grant for an unknown key: %s" % ", ".join(map(str, stray[:3])))
    return problems


def check_ac3():
    problems = []
    try:
        ids = desired_ids()
        keys = key_env_names()
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    if not ids:
        return "parsed 0 DESIRED_MODELS ids - cannot check the grant list"
    if not keys:
        return "parsed 0 KEY_ENV_NAMES keys - cannot check which keys get grants"

    runs = {}
    for mode, extra in (("cron", {}), ("init", {"PROVISION_MODE": "init"})):
        rc, out, events = run_against_fake_proxy(extra)
        if rc is None:
            problems.append("%s mode hung while the fake proxy became healthy" % mode)
            continue
        if rc != 0:
            tail = out.strip().splitlines()[-1][:160] if out.strip() else "no output"
            problems.append("%s mode exited %d against a healthy proxy (%s)" % (mode, rc, tail))
            continue
        found = audit_grants(events, ids, keys)
        problems.extend("%s mode: %s" % (mode, item) for item in found)
        runs[mode] = [
            (event[2] or {}).get("models") for event in events if event[0] == "key/update"
        ]

    if len(runs) == 2:
        cron_lists = sorted(map(tuple, [m or [] for m in runs["cron"]]))
        init_lists = sorted(map(tuple, [m or [] for m in runs["init"]]))
        if cron_lists != init_lists:
            problems.append("init mode wrote a different per-key model list than the CronJob mode")
    return "; ".join(problems) or None


# --------------------------------------------------------------------------
# AC-4: the doc explains the guarantee, the fallback and the guard
# --------------------------------------------------------------------------
def _paragraphs(text):
    return [p for p in re.split(r"\n\s*\n", text) if p.strip()]


def check_ac4():
    if not DOC.exists():
        return "%s does not exist" % rel(DOC)
    text = DOC.read_text(encoding="utf-8")
    if len(text) < 600:
        return "%s is %d bytes - too short to explain ordering, fallback and guard" % (
            rel(DOC), len(text),
        )
    problems = []
    if not re.search(r"(?m)^#", text):
        problems.append("no markdown heading")

    ordering = [
        p for p in _paragraphs(text)
        if re.search(r"(?i)init[ -]?container", p)
        and re.search(r"(?i)before|ahead of|prior to|precede", p)
        and re.search(r"(?i)proxy|serv(es|ing)|starts?|pod", p)
    ]
    if not ordering:
        problems.append(
            "no paragraph explains that the init container reconciles the grants before the "
            "new proxy serves"
        )
    if "PROVISION_WAIT_SECONDS" not in text:
        problems.append("never names PROVISION_WAIT_SECONDS, so the cold-start budget is unexplained")
    if "SKIPPED" not in text:
        problems.append("never names the SKIPPED cold-start fallback")
    if not re.search(r"(?i)cronjob", text):
        problems.append("never mentions the hourly CronJob drift net")
    if "key_model_access_denied" not in text:
        problems.append("never names key_model_access_denied, the window this closes")
    if CHECK_NAME not in text:
        problems.append("never names the check that guards it (%s)" % CHECK_NAME)
    return "; ".join(problems) or None


def main():
    checks = {
        "AC-1": check_ac1,
        "AC-2": check_ac2,
        "AC-3": check_ac3,
        "AC-4": check_ac4,
    }
    selected = [ac for ac in ACS if not WANTED or ac.split("-", 1)[1] in WANTED]
    if not selected:
        print("key-grant-ordering-check: no known AC in --ac %s" % " ".join(WANTED))
        return 2

    failed = 0
    for ac in selected:
        try:
            reason = checks[ac]()
        except BaseException as exc:  # noqa: BLE001 - one FAIL line, never a traceback
            reason = "%s: %s" % (type(exc).__name__, exc)
        if reason is None:
            print("%s: PASS" % ac)
        else:
            failed = 1
            print("%s: FAIL %s" % (ac, reason))
    return 1 if failed else 0


sys.exit(main())
PY
exit $?
