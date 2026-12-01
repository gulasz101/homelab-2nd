#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# GUL-2391: make a lagging virtual-key grant loud.
#
# What happened (measured): on 2026-11-29 the weekly model sync repointed
# Hindsight's refresh lane to `hungerg-free-go`, Hindsight's config rolled at
# 18:44:48Z and the per-key grant followed ~40 s later from the hourly
# `litellm-key-provisioner` CronJob. In that window LiteLLM answered **10**
# refreshes with `403 key_model_access_denied`, then 41 calls succeeded. No
# alert fired: the Hindsight rule is a failure *ratio* over 15 minutes held for
# 15 minutes, which a 40-second hard burst dilutes to under 20%. A
# `hindsight_llm_calls_total` rule cannot isolate the denial either - its labels
# are only `model, provider, scope, success` (no error text, no status code).
# The hub side can: `litellm_proxy_failed_requests_metric` carries
# `exception_class`, and the 403 model-access denial is the class
# `ModelAccessDeniedProxyException`.
#
# What the green stage has to build (these literals are what the checks read):
#   * apps/llm-hub/llm-hub-prometheus-rules.yaml: a new alert
#     `LiteLLMModelAccessDenied` in the existing `llm-hub-resources` file, next
#     to the five alerts already there (`OpenWebUIMemoryAbove80PercentLimit`,
#     `LiteLLMMemoryAbove80PercentLimit`, `LLMHubContainerOOMKilled`,
#     `OpenWebUICPUAboveRequest`, `LiteLLMCPUAboveRequest`), with the file's
#     `metadata.labels.release: prometheus-stack` selector label kept.
#     - `for: 1m`, `labels.severity: warning`, `labels.namespace: llm-hub`
#     - plain-English `summary` + `description` that name the key, the model and
#       the key provisioner, interpolating the key/model labels
#       (`{{ $labels.api_key_alias }}` / `{{ $labels.requested_model }}` or the
#       equivalent hub labels) so a page says *which* key and model were denied
#     - the expression selects the failed-requests metric and pins
#       `exception_class="ModelAccessDeniedProxyException"` (or
#       `error_class="ModelAccessDeniedProxyException"`) on EVERY selector it
#       uses - an unscoped selector would alert on every failed request
#     - it fires on a denial counter that GREW inside the window AND on a
#       brand-new denial series (one sample so far), which `increase()` alone
#       cannot see; and it does NOT fire on an old counter sitting flat, so a
#       past incident does not keep the alert firing forever
#     - a comment on the rule carries the measured baseline (10 denied calls in
#       ~40 s on 2026-11-29, `403 key_model_access_denied`) and the reason there
#       is no Hindsight-side rule (its counter has no error/status label)
#   * scripts/dashboards/manifest.json: a `panels` entry on the `llm-hub` entry
#     titled for model-access denial, whose targets query the same metric/class;
#   * apps/llm-hub/llm-hub-dashboard-configmap.yaml: re-rendered from the
#     manifest (byte for byte, `scripts/render_dashboards.sh`) - the generator
#     is the only writer.
#
# AC-1 also evaluates the rule's PromQL against four synthetic scrape
# scenarios (a growing counter, a brand-new single-sample series, a flat old
# counter, and a different exception class growing), so the check proves the
# behaviour instead of trusting the shape of the string. The accepted PromQL
# subset is small and documented in `mini_promql` below: metric selectors with
# `= != =~ !~`, range selectors `[5m]`, `offset`, `increase()`, `rate()`,
# `sum|max|min|count|avg` with an optional `by (...)`, comparisons against a
# number, `+ - * /`, and `and|or|unless`. Anything else is reported as a FAIL
# naming the unsupported construct, never guessed at.
#
# Hermetic: no network, no cluster, no sops, no git, nothing written inside the
# repo. Paths come from this file's own location, never $HOME. `yq` (v4,
# pinned in .github/workflows/check.yaml) is the only non-stdlib tool.
#
# Usage: bash apps/llm-hub/tests/model-access-alert-check.sh [--ac AC-1,AC-2]
# Exit:  0 = every selected AC passes, 1 = at least one FAILs, 2 = setup error
#        (yq missing, no such AC).
# ---------------------------------------------------------------------------
set -uo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

if [ -z "$(command -v yq)" ]; then
  printf 'model-access-alert-check: yq is not on PATH - the check cannot run\n' >&2
  exit 2
fi

WANTED=""
while [ $# -gt 0 ]; do
  case "$1" in
    --ac) WANTED="$WANTED ${2:-}"; shift 2 ;;
    --ac=*) WANTED="$WANTED ${1#--ac=}"; shift ;;
    all) WANTED="$WANTED AC-1 AC-2 AC-3 AC-4 AC-5"; shift ;;
    AC-[0-9]*|[0-9]*) WANTED="$WANTED $1"; shift ;;
    *) printf 'usage: bash %s [--ac AC-1,AC-2,...]\n' "$0" >&2; exit 2 ;;
  esac
done
WANTED=$(printf '%s' "$WANTED" | tr ',' ' ')

exec python3 - "$here" "$WANTED" <<'PY'
"""GUL-2391 red-stage check: the hub-side model-access-denial alert + panel."""

import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.abspath(sys.argv[1])
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
WANTED = sys.argv[2].split()

RULES = os.path.join(ROOT, "apps/llm-hub/llm-hub-prometheus-rules.yaml")
DASH = os.path.join(ROOT, "apps/llm-hub/llm-hub-dashboard-configmap.yaml")
MANIFEST = os.path.join(ROOT, "scripts/dashboards/manifest.json")
RENDERER = os.path.join(ROOT, "scripts/render_namespace_dashboard.py")

ALERT = "LiteLLMModelAccessDenied"
METRIC = "litellm_proxy_failed_requests_metric"
CLASS_LABELS = ("exception_class", "error_class")
DENIED_CLASS = "ModelAccessDeniedProxyException"
PRE_EXISTING = (
    "OpenWebUIMemoryAbove80PercentLimit",
    "LiteLLMMemoryAbove80PercentLimit",
    "LLMHubContainerOOMKilled",
    "OpenWebUICPUAboveRequest",
    "LiteLLMCPUAboveRequest",
)
ACS = ["AC-1", "AC-2", "AC-3", "AC-4", "AC-5"]
DASH_KEY = "llm-hub-dashboard.json"


def rel(path):
    try:
        return os.path.relpath(path, ROOT).replace(os.sep, "/")
    except ValueError:
        return path


# --------------------------------------------------------------------------
# yq helpers (the only non-stdlib tool; same idiom as the sibling llm-hub checks)
# --------------------------------------------------------------------------
def yq(expr, path, raw=False):
    cmd = ["yq"] + (["-r"] if raw else ["-o=json"]) + [expr, path]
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


def yq_raw(expr, path):
    return yq(expr, path, raw=True).strip()


def get_rule():
    """The LiteLLMModelAccessDenied rule as a dict, or None."""
    return yq_json(
        '.spec.groups[].rules[] | select(.alert == "%s")' % ALERT, RULES
    )


# --------------------------------------------------------------------------
# mini_promql: enough of PromQL to evaluate the rule against scrape scenarios.
#
# Supported: metric selectors `name{label="v",label=~"re"}` (`= != =~ !~`),
# range selectors `[5m]`, `offset 5m`, `increase()`/`rate()`, `sum|max|min|
# count|avg` with an optional `by (labels)`, comparisons (`> >= < <= == !=`)
# against a number, `+ - * /`, `and|or|unless`, parentheses. Series match on
# their whole label set (no `on`/`ignoring`/`group_left`), and `increase()` is
# computed as last-minus-first over the samples inside the window, which is
# 0 for a single-sample series - exactly the blind spot AC-1 pins.
# --------------------------------------------------------------------------
DURATIONS = {
    "ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0,
    "d": 86400.0, "w": 604800.0, "y": 31536000.0,
}
DUR_RE = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m|h|d|w|y)$")
AGG_NAMES = ("sum", "max", "min", "count", "avg")
FUNC_NAMES = ("increase", "rate")


class Unsupported(Exception):
    pass


def parse_duration(text):
    match = DUR_RE.match(text.strip())
    if not match:
        raise Unsupported(
            "duration %r is not a number plus ms|s|m|h|d|w|y" % text.strip()
        )
    return float(match.group(1)) * DURATIONS[match.group(2)]


class Parser:
    def __init__(self, text):
        self.s = text
        self.i = 0

    def fail(self, why):
        raise Unsupported("%s near %r" % (why, self.s[self.i:self.i + 24] or "end"))

    def ws(self):
        while self.i < len(self.s) and self.s[self.i].isspace():
            self.i += 1

    def peek_word(self):
        self.ws()
        match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", self.s[self.i:])
        return match.group(0) if match else None

    def take_word(self):
        word = self.peek_word()
        if word is None:
            self.fail("expected a name")
        self.i += len(word)
        return word

    def expect(self, token):
        self.ws()
        if not self.s.startswith(token, self.i):
            self.fail("expected %r" % token)
        self.i += len(token)

    def parse(self):
        node = self.parse_or()
        self.ws()
        if self.i != len(self.s):
            self.fail("text this check cannot evaluate")
        return node

    def parse_or(self):
        node = self.parse_and()
        while self.peek_word() == "or":
            self.take_word()
            node = ("or", node, self.parse_and())
        return node

    def parse_and(self):
        node = self.parse_cmp()
        while self.peek_word() in ("and", "unless"):
            op = self.take_word()
            node = (op, node, self.parse_cmp())
        return node

    def parse_cmp(self):
        node = self.parse_add()
        self.ws()
        for op in (">=", "<=", "!=", "==", "=~", "!~", ">", "<"):
            if self.s.startswith(op, self.i):
                self.i += len(op)
                return ("cmp", op, node, self.parse_add())
        return node

    def parse_add(self):
        node = self.parse_mul()
        while True:
            self.ws()
            if self.i < len(self.s) and self.s[self.i] in "+-":
                op = self.s[self.i]
                self.i += 1
                node = ("arith", op, node, self.parse_mul())
            else:
                return node

    def parse_mul(self):
        node = self.parse_unary()
        while True:
            self.ws()
            if self.i < len(self.s) and self.s[self.i] in "*/%":
                op = self.s[self.i]
                self.i += 1
                node = ("arith", op, node, self.parse_unary())
            else:
                return node

    def parse_unary(self):
        self.ws()
        if self.i < len(self.s) and self.s[self.i] == "-":
            self.i += 1
            return ("neg", self.parse_unary())
        return self.parse_primary()

    def parse_primary(self):
        self.ws()
        if self.i < len(self.s) and self.s[self.i] == "(":
            self.i += 1
            node = self.parse_or()
            self.expect(")")
            return node
        if self.i < len(self.s) and self.s[self.i].isdigit():
            match = re.match(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", self.s[self.i:])
            self.i += len(match.group(0))
            return ("num", float(match.group(0)))
        word = self.peek_word()
        if word is None:
            self.fail("expected a metric selector, number or aggregation")
        self.take_word()
        if word in FUNC_NAMES:
            self.expect("(")
            arg = self.parse_or()
            self.expect(")")
            return ("call", word, arg)
        if word in AGG_NAMES:
            group = None
            grouped = self.peek_word()
            if grouped in ("by", "without"):
                self.take_word()
                if grouped == "without":
                    raise Unsupported("`without` grouping is not supported")
                self.expect("(")
                group = []
                while True:
                    group.append(self.take_word())
                    self.ws()
                    if self.i < len(self.s) and self.s[self.i] == ",":
                        self.i += 1
                        continue
                    self.expect(")")
                    break
            self.expect("(")
            arg = self.parse_or()
            self.expect(")")
            return ("agg", word, group, arg)
        metric = word
        matchers = ()
        self.ws()
        if self.i < len(self.s) and self.s[self.i] == "{":
            matchers = self.parse_matchers()
        self.ws()
        window = None
        if self.i < len(self.s) and self.s[self.i] == "[":
            end = self.s.find("]", self.i)
            if end < 0:
                self.fail("unbalanced [ in the range selector")
            window = parse_duration(self.s[self.i + 1:end])
            self.i = end + 1
        offset = 0.0
        if self.peek_word() == "offset":
            self.take_word()
            self.ws()
            match = re.match(r"[0-9.]+(?:ms|s|m|h|d|w|y)", self.s[self.i:])
            if not match:
                self.fail("expected a duration after offset")
            offset = parse_duration(match.group(0))
            self.i += len(match.group(0))
        return ("sel", metric, matchers, window, offset)

    def parse_matchers(self):
        self.expect("{")
        start = self.i
        depth, in_string = 1, False
        while self.i < len(self.s):
            ch = self.s[self.i]
            if in_string:
                if ch == "\\":
                    self.i += 1
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            self.i += 1
        if depth != 0:
            self.fail("unbalanced { in the selector")
        body = self.s[start:self.i]
        self.i += 1
        matchers = []
        for part in body.split(","):
            part = part.strip()
            if not part:
                continue
            match = re.match(
                r'^([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)\s*"((?:[^"\\]|\\.)*)"$',
                part,
            )
            if not match:
                raise Unsupported(
                    "selector matcher %r is not label<op>\"value\"" % part
                )
            matchers.append((match.group(1), match.group(2), match.group(3)))
        return tuple(matchers)


def base_metric(name):
    return name[:-len("_total")] if name.endswith("_total") else name


def key_of(labels):
    return tuple(sorted(labels.items()))


def matcher_matches(matchers, labels):
    for label, op, value in matchers:
        have = labels.get(label)
        if op == "=":
            ok = have == value
        elif op == "!=":
            ok = have != value
        elif op == "=~":
            ok = have is not None and re.fullmatch(value, have) is not None
        elif op == "!~":
            ok = have is None or re.fullmatch(value, have) is None
        else:
            ok = False
        if not ok:
            return False
    return True


def compare(op, left, right):
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    raise Unsupported("comparison %r is not supported between numbers" % op)


class Evaluator:
    def __init__(self, scenario, now=600.0):
        self.scn = scenario
        self.now = now

    def eval(self, node):
        kind = node[0]
        if kind == "num":
            return ("scalar", node[1])
        if kind == "sel":
            return self.eval_selector(node)
        if kind == "call":
            return self.eval_call(node[1], node[2])
        if kind == "agg":
            return self.eval_agg(node)
        if kind == "neg":
            return self.map_vector(self.eval(node[1]), lambda value: -value)
        if kind in ("and", "or", "unless"):
            return self.eval_set(kind, self.eval(node[1]), self.eval(node[2]))
        if kind == "cmp":
            return self.eval_cmp(node[1], self.eval(node[2]), self.eval(node[3]))
        if kind == "arith":
            return self.eval_arith(node[1], self.eval(node[2]), self.eval(node[3]))
        raise Unsupported("unknown expression node %r" % (kind,))

    def series_for(self, metric, matchers):
        out = []
        for series in self.scn:
            if base_metric(series["metric"]) != base_metric(metric):
                continue
            if matcher_matches(matchers, series["labels"]):
                out.append(series)
        return out

    def eval_selector(self, node):
        _, metric, matchers, window, offset = node
        if window is not None:
            raise Unsupported(
                "a range selector (%s[%s]) outside increase()/rate()" % (metric, window)
            )
        at = self.now - offset
        vector = {}
        for series in self.series_for(metric, matchers):
            value = None
            for stamp, sample in series["samples"]:
                if stamp <= at:
                    value = sample
                else:
                    break
            if value is not None:
                vector[key_of(series["labels"])] = float(value)
        return ("vector", vector)

    def eval_call(self, name, arg):
        if arg[0] != "sel" or arg[3] is None:
            raise Unsupported("%s() needs a range selector, e.g. %s(metric[5m])" % (name, name))
        _, metric, matchers, window, offset = arg
        end = self.now - offset
        start = end - window
        vector = {}
        for series in self.series_for(metric, matchers):
            inside = [(t, v) for t, v in series["samples"] if start < t <= end]
            if not inside:
                continue
            if len(inside) < 2:
                vector[key_of(series["labels"])] = 0.0
                continue
            first, last = inside[0][1], inside[-1][1]
            delta = last - first if last >= first else last
            vector[key_of(series["labels"])] = (
                float(delta) if name == "increase" else float(delta) / window
            )
        return ("vector", vector)

    def eval_agg(self, node):
        _, name, group, child = node
        value = self.eval(child)
        if value[0] == "scalar":
            return value
        groups = {}
        for labels, sample in value[1].items():
            if group is None:
                bucket = ()
            else:
                mapping = dict(labels)
                bucket = tuple((label, mapping.get(label, "")) for label in group)
            groups.setdefault(bucket, []).append(sample)
        out = {}
        for bucket, samples in groups.items():
            if name == "sum":
                out[bucket] = sum(samples)
            elif name == "max":
                out[bucket] = max(samples)
            elif name == "min":
                out[bucket] = min(samples)
            elif name == "count":
                out[bucket] = float(len(samples))
            else:
                out[bucket] = sum(samples) / len(samples)
        return ("vector", out)

    def map_vector(self, value, fn):
        if value[0] == "scalar":
            return ("scalar", fn(value[1]))
        return ("vector", {k: fn(v) for k, v in value[1].items()})

    def eval_set(self, op, left, right):
        if left[0] != "vector" or right[0] != "vector":
            raise Unsupported("`%s` needs two instant vectors" % op)
        lv, rv = left[1], right[1]
        if op == "or":
            out = dict(rv)
            out.update(lv)
        elif op == "and":
            out = {k: v for k, v in lv.items() if k in rv}
        else:
            out = {k: v for k, v in lv.items() if k not in rv}
        return ("vector", out)

    def eval_cmp(self, op, left, right):
        if op in ("=~", "!~"):
            raise Unsupported("`%s` between vectors is not supported" % op)
        if left[0] == "scalar" and right[0] == "scalar":
            return ("scalar", 1.0 if compare(op, left[1], right[1]) else 0.0)
        if left[0] == "scalar":
            return (
                "vector",
                {k: v for k, v in right[1].items() if compare(op, left[1], v)},
            )
        if right[0] == "scalar":
            return (
                "vector",
                {k: v for k, v in left[1].items() if compare(op, v, right[1])},
            )
        out = {}
        for key, sample in left[1].items():
            if key in right[1] and compare(op, sample, right[1][key]):
                out[key] = sample
        return ("vector", out)

    def eval_arith(self, op, left, right):
        if left[0] == "scalar" and right[0] == "scalar":
            return ("scalar", self.arith(op, left[1], right[1]))
        if left[0] == "scalar":
            return ("vector", {k: self.arith(op, left[1], v) for k, v in right[1].items()})
        if right[0] == "scalar":
            return ("vector", {k: self.arith(op, v, right[1]) for k, v in left[1].items()})
        out = {}
        for key, sample in left[1].items():
            if key in right[1]:
                out[key] = self.arith(op, sample, right[1][key])
        return ("vector", out)

    @staticmethod
    def arith(op, left, right):
        if op == "+":
            return left + right
        if op == "-":
            return left - right
        if op == "*":
            return left * right
        if op == "/":
            return left / right if right else 0.0
        raise Unsupported("arithmetic %r is not supported" % op)


def walk_selectors(node, out):
    if not isinstance(node, tuple) or not node:
        return
    if node[0] == "sel":
        out.append(node)
    for item in node[1:]:
        if isinstance(item, tuple):
            walk_selectors(item, out)
        elif isinstance(item, list):
            for sub in item:
                walk_selectors(sub, out)


def parse_expr(expr):
    return Parser(expr).parse()


def evaluate(tree, scenario):
    result = Evaluator(scenario).eval(tree)
    if result[0] != "vector":
        raise Unsupported("the expression evaluates to a bare number, not a series")
    return result[1]


# ---- scrape scenarios (t is seconds relative to now = 600) ----------------
def make_series(labels, samples, metric=METRIC):
    return {"metric": metric, "labels": labels, "samples": samples}


DENIED_LABELS = {
    "exception_class": DENIED_CLASS,
    "api_key_alias": "hindsight-reflect",
    "requested_model": "hungerg-free-go",
}
GROWING_SAMPLES = [
    (0, 0), (60, 0), (120, 1), (180, 2), (240, 3), (300, 4), (360, 6),
    (420, 8), (450, 8), (465, 8), (480, 9), (495, 9), (510, 10), (525, 10),
    (540, 11), (555, 11), (570, 12), (585, 12), (600, 13),
]
FLAT_SAMPLES = [(t, 42) for t in range(0, 601, 15)]

SCENARIOS = {
    "growing": (
        "the denial counter grows inside the window (2026-11-29: 10 denials in 40 s)",
        [make_series(DENIED_LABELS, GROWING_SAMPLES)],
        True,
    ),
    "brand-new": (
        "a denial series that first appeared with a single sample (the lagging-grant case)",
        [make_series(dict(DENIED_LABELS, api_key_alias="hindsight-mental-models"), [(598, 3)])],
        True,
    ),
    "flat": (
        "an old denial counter sitting flat (a past incident must not keep firing)",
        [make_series(DENIED_LABELS, FLAT_SAMPLES)],
        False,
    ),
    "other-class": (
        "a different exception class growing (a plain auth error is not a model-access denial)",
        [make_series(dict(DENIED_LABELS, exception_class="AuthenticationError"), GROWING_SAMPLES)],
        False,
    ),
}


# --------------------------------------------------------------------------
# AC-1: only the denial class, and both a growing and a brand-new series
# --------------------------------------------------------------------------
def check_ac1():
    if not os.path.isfile(RULES):
        return "%s does not exist" % rel(RULES)
    try:
        rule = get_rule()
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    if rule is None:
        return "no %s alert in %s" % (ALERT, rel(RULES))
    expr = rule.get("expr")
    if not isinstance(expr, str) or not expr.strip():
        return "%s has no expr" % ALERT

    problems = []
    try:
        tree = parse_expr(expr)
    except Unsupported as exc:
        return "%s expr is outside the PromQL subset this check can evaluate: %s" % (ALERT, exc)

    selectors = []
    walk_selectors(tree, selectors)
    failed = [sel for sel in selectors if base_metric(sel[1]) == METRIC]
    if not failed:
        problems.append(
            "the expression never selects %s, so it cannot see a 403 model-access denial "
            "by exception class (selectors found: %s)"
            % (METRIC, ", ".join(sorted({sel[1] for sel in selectors})) or "none")
        )
    for sel in selectors:
        if base_metric(sel[1]) != METRIC:
            continue
        classed = [(label, op, value) for label, op, value in sel[2] if label in CLASS_LABELS]
        if not classed:
            problems.append(
                "selector %s has no exception_class matcher, so it alerts on every failed "
                "proxy request, not only on a model-access denial" % sel[1]
            )
        for label, op, value in classed:
            if op != "=" or value != DENIED_CLASS:
                problems.append(
                    "selector %s matches %s%s%r, so it is not restricted to %s"
                    % (sel[1], label, op, value, DENIED_CLASS)
                )

    for name, (describe, scenario, should_fire) in SCENARIOS.items():
        try:
            hit = evaluate(tree, scenario)
        except Unsupported as exc:
            problems.append(
                "%s expr is outside the PromQL subset this check can evaluate: %s" % (ALERT, exc)
            )
            break
        except Exception as exc:  # noqa: BLE001
            problems.append("%s: %s" % (type(exc).__name__, exc))
            break
        if should_fire and not hit:
            problems.append(
                "the rule stays silent when %s - a lagging key grant would be invisible" % describe
            )
        if not should_fire and hit:
            problems.append(
                "the rule fires when %s (value %s), so it would page on noise or on a past incident"
                % (describe, ", ".join("%.1f" % v for v in list(hit.values())[:3]))
            )
    return "; ".join(problems) or None


# --------------------------------------------------------------------------
# AC-2: for 1m, warning, llm-hub namespace, plain-English annotations
# --------------------------------------------------------------------------
KEY_LABEL_RE = re.compile(
    r"\{\{\s*\$labels\.(api_key_alias|hashed_api_key|key)\s*\}\}"
)
MODEL_LABEL_RE = re.compile(
    r"\{\{\s*\$labels\.(requested_model|model|model_group|model_id)\s*\}\}"
)


def check_ac2():
    if not os.path.isfile(RULES):
        return "%s does not exist" % rel(RULES)
    try:
        rule = get_rule()
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    if rule is None:
        return "no %s alert in %s" % (ALERT, rel(RULES))

    problems = []
    held = rule.get("for")
    if held is None or str(held).strip() != "1m":
        problems.append("`for` is %r, want 1m (a 40 s burst must not wait longer)" % (held,))
    labels = rule.get("labels") or {}
    if not isinstance(labels, dict):
        labels = {}
    if labels.get("severity") != "warning":
        problems.append("labels.severity is %r, want warning" % (labels.get("severity"),))
    if labels.get("namespace") != "llm-hub":
        problems.append("labels.namespace is %r, want llm-hub" % (labels.get("namespace"),))

    annotations = rule.get("annotations") or {}
    if not isinstance(annotations, dict) or not annotations:
        problems.append("no annotations, so the page says nothing")
        return "; ".join(problems)
    for wanted in ("summary", "description"):
        if not str(annotations.get(wanted, "")).strip():
            problems.append("annotations.%s is missing or empty" % wanted)
    text = " ".join(str(value) for value in annotations.values())
    if not re.search(r"(?i)\bkeys?\b", text):
        problems.append("the annotations never say key")
    if not re.search(r"(?i)\bmodels?\b", text):
        problems.append("the annotations never say model")
    if not re.search(r"(?i)provisioner", text):
        problems.append(
            "the annotations never name the key provisioner, so the page does not point at "
            "the lagging grant"
        )
    if not KEY_LABEL_RE.search(text):
        problems.append(
            "the annotations do not interpolate the key label ({{ $labels.api_key_alias }} or "
            "{{ $labels.hashed_api_key }}), so a page cannot say which key was denied"
        )
    if not MODEL_LABEL_RE.search(text):
        problems.append(
            "the annotations do not interpolate the model label ({{ $labels.requested_model }}), "
            "so a page cannot say which model was denied"
        )
    plain = re.sub(r"\{\{.*?\}\}", "", text).strip()
    if len(plain) < 40:
        problems.append("the annotations are %d plain characters - not a plain-English page" % len(plain))
    return "; ".join(problems) or None


# --------------------------------------------------------------------------
# AC-3: the comment carries the measured baseline and why not on Hindsight
# --------------------------------------------------------------------------
def rule_comment(text, alert):
    """The `#` lines that document one rule: the block above it and inside it."""
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if re.match(
            r"^\s*-\s*alert:\s*['\"]?%s['\"]?\s*(#.*)?$" % re.escape(alert), line
        ):
            start = index
            break
    if start is None:
        return None
    indent = len(lines[start]) - len(lines[start].lstrip())
    top = start
    while top - 1 >= 0 and (
        re.match(r"^\s*#", lines[top - 1]) or not lines[top - 1].strip()
    ):
        top -= 1
    bottom = start
    while bottom + 1 < len(lines):
        nxt = lines[bottom + 1]
        if re.match(r"^\s*#", nxt) or not nxt.strip():
            bottom += 1
            continue
        if len(nxt) - len(nxt.lstrip()) == indent and re.match(r"^\s*-\s", nxt):
            break
        bottom += 1
    return "\n".join(
        re.sub(r"^\s*#\s?", "", line)
        for line in lines[top:bottom + 1]
        if re.match(r"^\s*#", line)
    )


BASELINE_COUNT_RE = re.compile(r"(?i)\b(10|ten)\b")
BASELINE_WINDOW_RE = re.compile(r"(?i)\b40[\s-]*(s\b|sec\b|secs\b|seconds?\b)")
HINDSIGHT_REASON_RES = (
    re.compile(r"(?i)\bno\b[^.\n]{0,60}labels?"),
    re.compile(r"(?i)(cannot|can't|can not)\b"),
    re.compile(r"(?i)(does not|doesn't|do not|don't)\s+(carry|carries|expose|exposes|emit|emits|has|have|provide|provides|record|records)"),
    re.compile(r"(?i)carries no\b"),
    re.compile(r"(?i)\bonly\s+(carries?|has|have|exposes?|labels?)\b"),
    re.compile(r"(?i)\bno prometheus\b"),
)


def check_ac3():
    if not os.path.isfile(RULES):
        return "%s does not exist" % rel(RULES)
    with open(RULES, encoding="utf-8") as handle:
        text = handle.read()
    comment = rule_comment(text, ALERT)
    if comment is None:
        return "no %s alert in %s, so there is no rule comment to carry the baseline" % (
            ALERT, rel(RULES),
        )
    problems = []
    if not comment.strip():
        return "the %s rule carries no comment with the measured baseline" % ALERT
    if not BASELINE_COUNT_RE.search(comment):
        problems.append(
            "the rule comment does not carry the measured baseline count (10 denied calls)"
        )
    if not BASELINE_WINDOW_RE.search(comment):
        problems.append(
            "the rule comment does not carry the measured baseline window (~40 s)"
        )
    if "key_model_access_denied" not in comment:
        problems.append(
            "the rule comment never names key_model_access_denied, the 403 it exists for"
        )
    if not re.search(r"\b403\b", comment):
        problems.append("the rule comment never names the 403 status")
    if not re.search(r"(?i)hindsight", comment):
        problems.append(
            "the rule comment does not say why there is no Hindsight-side rule (it never "
            "mentions Hindsight)"
        )
    elif not any(pattern.search(comment) for pattern in HINDSIGHT_REASON_RES):
        problems.append(
            "the rule comment mentions Hindsight but not the reason its counter cannot carry "
            "this rule (no error/status label, cannot isolate the denial)"
        )
    return "; ".join(problems) or None


# --------------------------------------------------------------------------
# AC-4: a model-access-denied panel, rendered into the ConfigMap
# --------------------------------------------------------------------------
def normalise_path(path):
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return os.path.normpath(path).replace(os.sep, "/")


def manifest_entry(entries, output):
    for entry in entries:
        for key in ("output", "path", "file"):
            value = entry.get(key)
            if isinstance(value, str) and value and normalise_path(value) == output:
                return entry
    return None


def entry_panels(entry):
    panels = list(entry.get("panels") or [])
    for nested in entry.get("dashboards") or []:
        if isinstance(nested, dict):
            panels.extend(nested.get("panels") or [])
    return [panel for panel in panels if isinstance(panel, dict)]


def panel_matches_denial(panel):
    if not re.search(r"(?i)den(?:ied|ial)", str(panel.get("title", ""))):
        return False
    for target in panel.get("targets") or []:
        if not isinstance(target, dict):
            continue
        expr = str(target.get("expr", ""))
        if METRIC in expr and DENIED_CLASS in expr:
            return True
    return False


def check_ac4():
    problems = []
    if not os.path.isfile(MANIFEST):
        return "%s does not exist" % rel(MANIFEST)
    if not os.path.isfile(DASH):
        return "%s does not exist" % rel(DASH)
    try:
        with open(MANIFEST, encoding="utf-8") as handle:
            raw = json.load(handle)
    except ValueError as exc:
        return "%s is not valid JSON: %s" % (rel(MANIFEST), exc)
    entries = raw.get("dashboards") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return "%s carries no dashboards list" % rel(MANIFEST)
    entry = manifest_entry(entries, "apps/llm-hub/llm-hub-dashboard-configmap.yaml")
    if entry is None:
        return "%s has no entry for the llm-hub dashboard" % rel(MANIFEST)

    panels = entry_panels(entry)
    if not any(panel_matches_denial(panel) for panel in panels):
        problems.append(
            "the llm-hub manifest entry has no model-access-denied panel (a `panels` entry "
            "titled for denial whose targets query `%s` with class %s)"
            % (METRIC, DENIED_CLASS)
        )

    try:
        with open(DASH, encoding="utf-8") as handle:
            on_disk = handle.read()
        document = json.loads(on_disk)
        embedded = json.loads(document["data"][DASH_KEY])
    except Exception as exc:  # noqa: BLE001
        return "%s does not carry %s as JSON: %s" % (rel(DASH), DASH_KEY, exc)
    embedded_panels = embedded.get("panels") or []
    if not any(panel_matches_denial(panel) for panel in embedded_panels if isinstance(panel, dict)):
        problems.append(
            "the rendered llm-hub dashboard has no model-access-denied panel"
        )

    try:
        spec = importlib.util.spec_from_file_location("render_namespace_dashboard", RENDERER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rendered = json.dumps(module.build_configmap(entry), indent=2, separators=(",", ": ")) + "\n"
    except Exception as exc:  # noqa: BLE001
        problems.append(
            "%s could not be rendered from the manifest: %s: %s"
            % (rel(RENDERER), type(exc).__name__, exc)
        )
        return "; ".join(problems)
    if rendered != on_disk:
        problems.append(
            "the ConfigMap on disk is not what the manifest renders - re-render it with "
            "scripts/render_dashboards.sh (byte-for-byte output is the house rule)"
        )
    return "; ".join(problems) or None


# --------------------------------------------------------------------------
# AC-5: additive only, and the file keeps its Prometheus selector label
# --------------------------------------------------------------------------
def check_ac5():
    if not os.path.isfile(RULES):
        return "%s does not exist" % rel(RULES)
    problems = []
    try:
        names = yq_json(
            "[.spec.groups[].rules[] | select(has(\"alert\")) | .alert]", RULES
        ) or []
        release = yq_raw(".metadata.labels.release", RULES)
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    missing = [name for name in PRE_EXISTING if name not in names]
    if missing:
        problems.append(
            "existing llm-hub alert(s) are gone: %s" % ", ".join(missing)
        )
    if ALERT not in names:
        problems.append("the new %s alert is not in %s" % (ALERT, rel(RULES)))
    if release != "prometheus-stack":
        problems.append(
            "metadata.labels.release is %r, want prometheus-stack - without it Prometheus "
            "never loads the rule" % (release,)
        )
    for name in PRE_EXISTING:
        try:
            expr = yq_raw(
                '.spec.groups[].rules[] | select(.alert == "%s") | .expr' % name, RULES
            )
        except Exception as exc:  # noqa: BLE001
            problems.append(str(exc))
            continue
        if not expr or expr == "null":
            problems.append("existing alert %s has no expr any more" % name)
    return "; ".join(problems) or None


def main():
    checks = {
        "AC-1": check_ac1,
        "AC-2": check_ac2,
        "AC-3": check_ac3,
        "AC-4": check_ac4,
        "AC-5": check_ac5,
    }
    wanted = []
    for token in WANTED:
        token = token.strip()
        if re.fullmatch(r"[0-9]+", token):
            token = "AC-" + token
        if token:
            wanted.append(token)
    selected = [ac for ac in ACS if not wanted or ac in wanted]
    if not selected:
        print("model-access-alert-check: no known AC in %s" % " ".join(WANTED))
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
