#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2882: the route audit must ask for an ANSWER, not just an acceptance.
#
# Why this exists: the weekly sync probed every route with 16 tokens. That answer
# ("the name is served") is not the answer a caller needs, because:
#
#   * a plan can accept a name and refuse the realistic shape (the 400 that
#     started this issue);
#   * a thinking model can burn the whole output budget on reasoning, come back
#     200 and hand the caller an empty string;
#
# both of which read as `ok` at 16 tokens. The caller-shape stage classifies what
# actually came back, and only a *refusal* is strong enough to retire a route -
# an empty answer at one budget is a report for the owner, not a deletion.
#
# Hermetic: imports the sync script, feeds it fixtures, asserts the classifier.
# No network, no cluster, no sops, no git writes. bash 3.2 compatible.
# ---------------------------------------------------------------------------
set -uo pipefail

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)
SYNC="${REPO_ROOT}/apps/llm-hub/scripts/weekly-model-sync.py"

fail=0
pass() { printf 'PASS: %s\n' "$1"; }
bad() { printf 'FAIL: %s\n' "$1"; fail=1; }

[ -f "$SYNC" ] || { bad "missing file: $SYNC"; exit 1; }

# --- the stage exists, is wired in, and asks a real question ----------------
grep -q 'def audit_real_shape(' "$SYNC" || bad "audit_real_shape() is gone"
grep -q 'real_shape_checks = audit_real_shape(' "$SYNC" \
  || bad "audit_real_shape() is not called from main()"
grep -q 'real_shape_checks' "$SYNC" || bad "main() does not keep the caller-shape results"
# exit 3 has to include a silent route, or the report is a wall nobody reads.
grep -q 'refused_handwritten or silent' "$SYNC" \
  || bad "a silent route no longer forces exit 3"
# A caller-shape budget of 16 tokens would reproduce the blindness this fixes.
python3 - "$SYNC" <<'PY' || bad "REAL_SHAPE_MAX_TOKENS is not above the 16-token probe"
import importlib.util, pathlib, sys, types

sync = pathlib.Path(sys.argv[1])
try:  # hermetic: the classifier needs no YAML, so a stub keeps this runnable anywhere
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
assert mod.REAL_SHAPE_MAX_TOKENS > 16, mod.REAL_SHAPE_MAX_TOKENS
assert 0 < mod.HOLLOW_REASONING_SHARE <= 1, mod.HOLLOW_REASONING_SHARE

# GUL-2882 root cause: a probe that sends `litellm_params.model` verbatim asks the
# provider for "openai/<id>", gets a 400 and calls a working route dead.
wire = mod.wire_model_name
cases = {
    "openai/minimax-m3.1-flash": "minimax-m3.1-flash",
    "openai/longcat-2.5": "longcat-2.5",
    "minimax-m3.1-flash": "minimax-m3.1-flash",
    "ollama/qwen3-coder:30b": "qwen3-coder:30b",
    "deepseek-chat": "deepseek-chat",
}
for given, expected in cases.items():
    assert wire(given) == expected, (given, wire(given), expected)
print("  wire name      prefixed ids are probed without their provider prefix")
PY

# --- the classifier, on the shapes that matter ------------------------------
python3 - "$SYNC" <<'PY' || bad "classify_real_shape() mishandles a fixture"
import importlib.util, pathlib, sys, types

sync = pathlib.Path(sys.argv[1])
try:  # hermetic: the classifier needs no YAML, so a stub keeps this runnable anywhere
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
cls = mod.classify_real_shape

def show(status, note, code):
    print(f"  {status:<14} code={code}  {note[:70]}")

# 1. the issue itself: accepted at 16 tokens, refused at real shape.
status, note, code = cls({"ok": False, "error": 'HTTP 400: {"error": "Model '
                          'openai/minimax-m3.1-flash isn\'t included in OpenCode Go"}'})
show(status, note, code)
assert status == "permanent", status
assert code == 400, code

# 2. quota is not a verdict: a 429 must not retire a route.
status, note, code = cls({"ok": False, "error": "HTTP 429: rate limited"})
show(status, note, code)
assert status == "transient", status

# 3. the normal case: an answer comes back.
status, note, code = cls({"ok": True, "content": "kubectl describe pod", "reasoning": "",
                          "finish_reason": "stop", "latency_ms": 812,
                          "usage": {"completion_tokens": 9}})
show(status, note, code)
assert status == "served", status

# 4. thinking ate the budget: 200, empty content, finish=length.
status, note, code = cls({"ok": True, "content": "", "reasoning": "thinking...",
                          "finish_reason": "length", "latency_ms": 6100,
                          "usage": {"completion_tokens": 600,
                                    "completion_tokens_details": {"reasoning_tokens": 598}}})
show(status, note, code)
assert status == "hollow", status

# 5. reasoning that stopped by itself is not the same failure: report it, but
#    do not pretend it is a dead route.
status, note, code = cls({"ok": True, "content": "", "reasoning": "thought briefly",
                          "finish_reason": "stop", "latency_ms": 900,
                          "usage": {"completion_tokens": 40,
                                    "completion_tokens_details": {"reasoning_tokens": 12}}})
show(status, note, code)
assert status == "reasoning_only", status

# 6. 200, nothing at all.
status, note, code = cls({"ok": True, "content": "", "reasoning": "",
                          "finish_reason": "stop", "latency_ms": 700,
                          "usage": {"completion_tokens": 0}})
show(status, note, code)
assert status == "empty", status
PY

if [ "$fail" -ne 0 ]; then
  printf '\nFAILED: caller-shape audit check\n'
  exit 1
fi
printf '\nOK: caller-shape audit asks for an answer and only retires a refusal\n'
