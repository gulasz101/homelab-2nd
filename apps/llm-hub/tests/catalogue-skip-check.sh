#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2889: a route the sync retires on purpose must stay retired.
#
# Why this exists: `desired_model_names()` regenerates every Go route from the
# upstream catalogue, so deleting a route from litellm-helm-release.yaml is not
# a retirement - the next weekly run finds the id in the catalogue and adds the
# route back, and the audit then flags it again. Retiring a catalogue id needs
# an entry in GO_SKIP_UPSTREAM, and this check is what keeps that entry (and the
# removals it justifies) honest:
#
#   * the skipped id is not in desired_model_names() any more;
#   * the skip is not a blanket - a neighbour id still maps to its `-go` route,
#     and the Ollama lane is untouched;
#   * the route is actually gone from the release and from the provisioner
#     allowlist, so the change and the constant cannot drift apart.
#
# Hermetic: imports the sync script, no network, no cluster, no sops, no git
# writes. bash 3.2 compatible.
# ---------------------------------------------------------------------------
set -uo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
SYNC="${REPO_ROOT}/apps/llm-hub/scripts/weekly-model-sync.py"
RELEASE="${REPO_ROOT}/apps/llm-hub/litellm-helm-release.yaml"
PROVISIONER="${REPO_ROOT}/apps/llm-hub/litellm-key-provisioner-configmap.yaml"

fail=0
pass() { printf 'PASS: %s\n' "$1"; }
bad()  { printf 'FAIL: %s\n' "$1"; fail=1; }

[ -f "$SYNC" ] || { bad "missing file: $SYNC"; exit 1; }

grep -q 'GO_SKIP_UPSTREAM' "$SYNC" || bad "GO_SKIP_UPSTREAM is gone"

# --- the skip is applied, and only where it is meant to be -----------------
python3 - "$SYNC" <<'PY' || bad "GO_SKIP_UPSTREAM is not honoured by desired_model_names()"
import importlib.util, pathlib, sys, types

sync = pathlib.Path(sys.argv[1])
try:  # hermetic: the mapping needs no YAML, so a stub keeps this runnable anywhere
    import ruamel.yaml  # noqa: F401
except ModuleNotFoundError:
    pkg, sub = types.ModuleType("ruamel"), types.ModuleType("ruamel.yaml")

    class YAML:
        def __init__(self, *a, **k):
            pass

    sub.YAML = YAML
    pkg.yaml = sub
    sys.modules["ruamel"] = pkg
    sys.modules["ruamel.yaml"] = sub
sys.path.insert(0, str(sync.parent))
spec = importlib.util.spec_from_file_location("wms", sync)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

skip = mod.GO_SKIP_UPSTREAM
assert skip, "GO_SKIP_UPSTREAM is empty - the retirement has no effect"
for sid in skip:
    desired = mod.desired_model_names(set(), {sid})
    assert f"{sid}-go" not in desired, (sid, sorted(desired))
print(f"  skipped        {', '.join(sorted(skip))} is not regenerated as a route")

# Control: the skip must not swallow the rest of the catalogue.
neighbour = "hy4-flash"
if neighbour not in skip:
    desired = mod.desired_model_names(set(), {neighbour})
    assert f"{neighbour}-go" in desired, sorted(desired)
    print(f"  neighbour      {neighbour} still maps to {neighbour}-go")

# Control: the Ollama lane has its own namespace and is not affected.
desired = mod.desired_model_names({"hy4-preview:latest"}, set())
assert "hy4-preview-latest-ollama" in desired, sorted(desired)
print("  ollama lane    unaffected by a Go skip")
PY

# --- the constant and the manifests agree ----------------------------------
if grep -q 'model_name: hy4-preview-go' "$RELEASE"; then
  bad "litellm-helm-release.yaml still routes hy4-preview-go (skipped id)"
else
  pass "no hy4-preview-go route in litellm-helm-release.yaml"
fi
if grep -q '"hy4-preview-go"' "$PROVISIONER"; then
  bad "the key provisioner still validates a key for hy4-preview-go"
else
  pass "no hy4-preview-go in the key-provisioner allowlist"
fi

[ "$fail" -eq 0 ] && printf '\nOK: catalogue skips are declared, applied and consistent with the manifests\n'
exit "$fail"
