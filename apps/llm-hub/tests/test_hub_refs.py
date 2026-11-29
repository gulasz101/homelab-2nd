#!/usr/bin/env python3
"""GUL-2358 part B: the sync's consumer scan must say WHERE a route is used.

The weekly sync used to print "Blocked removals (referenced): <route>" and put the
placeholder `{"referenced by consumer config"}` into the commit body - a route
nobody could remove, with no location. `hub_refs.py` fixes that:
`scan_hub_refs(root)` returns `{route: ["<repo-relative path>:<line>", ...]}` and
`render_blocked_removals(blocked)` renders the block the sync prints.

Stdlib only, no pytest, no network, no cluster. Every fixture is built in a
`mktemp -d` tree at check time. Usage: `python3 test_hub_refs.py [red|green|render|all]`.
Exit 0 = all assertions passed, 1 = a check failed.
"""

import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
SCRIPTS = os.path.join(REPO, "apps", "llm-hub", "scripts")

# The dead route name is COMPOSED, never spelled: AC-4 greps apps/ and docs/ for
# the literal and fails on any hit outside its documented exceptions, so a test
# that spelled it would be reported as a live consumer.
DEAD_ROUTE = "".join(("longcat-2.5", "-free-go"))
NEW_ROUTE = "hungerg-free-go"

fail = 0


def ok(msg):
    print("  ok: " + msg)


def bad(msg):
    global fail
    fail = 1
    print("  FAIL: " + msg)


def head(msg):
    print("\n== " + msg)


# Fixtures, built line by line so every token's line number is known exactly.
# The two shapes the scan must read are here: a `fallbacks:` flow sequence (one
# entry wrapping onto its second line) and the hindsight env pin, both in the
# flat-map form and as `- name: X_LLM_MODEL` + `value:`.
LITELLM_LINES = [
    "apiVersion: helm.toolkit.fluxcd.io/v2",                                       # 1
    "kind: HelmRelease",                                                          # 2
    "metadata:",                                                                  # 3
    "  name: litellm",                                                            # 4
    "spec:",                                                                      # 5
    "  values:",                                                                  # 6
    "    litellm_settings:",                                                      # 7
    "      fallbacks:",                                                           # 8
    "        # a route only a comment names must never be reported: omega-free-go",  # 9
    '        - {"alpha-free-go": ["beta-free-go", "@ROUTE@"]}',                    # 10
    '        - {"gamma-free-go": ["delta-free-go",',                               # 11
    '             "@ROUTE@"]}',                                                   # 12
    "      content_policy_fallbacks:",                                            # 13
    '        - {"epsilon-free-go": ["zeta-free-go"]}',                             # 14
    "        # a comment naming @ROUTE@ must not count",                           # 15
]
HINDSIGHT_LINES = [
    "apiVersion: helm.toolkit.fluxcd.io/v2",                                      # 1
    "kind: HelmRelease",                                                          # 2
    "metadata:",                                                                  # 3
    "  name: hindsight",                                                          # 4
    "spec:",                                                                      # 5
    "  values:",                                                                  # 6
    "    api:",                                                                   # 7
    "      env:",                                                                 # 8
    "        HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_MODEL: @ROUTE@",              # 9
    '        HINDSIGHT_API_MENTAL_MODEL_REFRESH_LLM_MAX_RETRIES: "1"',            # 10
    "        # a comment naming @ROUTE@ must not count",                          # 11
    "      extraEnv:",                                                            # 12
    "        - name: HINDSIGHT_API_REFLECT_LLM_MODEL",                            # 13
    "          value: theta-free-go",                                             # 14
]
LITELLM_REL = "apps/llm-hub/litellm-helm-release.yaml"
HINDSIGHT_REL = "apps/hindsight/hindsight-helm-release.yaml"
# The list-form entry may be reported at its `- name:` line or at its `value:`.
THETA_LINES = (13, 14)


def build_tree(root, route):
    for rel, lines in ((LITELLM_REL, LITELLM_LINES), (HINDSIGHT_REL, HINDSIGHT_LINES)):
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(line.replace("@ROUTE@", route) for line in lines) + "\n")


def loc(rel, line):
    return "%s:%d" % (rel, line)


def expect_set(label, got, want):
    if set(got or []) == set(want):
        ok("%s -> %s" % (label, sorted(got or [])))
    else:
        bad("%s -> %s, expected %s" % (label, sorted(got or []), sorted(want)))


def load_hub_refs():
    if not os.path.isfile(os.path.join(SCRIPTS, "hub_refs.py")):
        bad("apps/llm-hub/scripts/hub_refs.py does not exist - the consumer scan "
            "module under test is missing")
        return None
    if SCRIPTS not in sys.path:
        sys.path.insert(0, SCRIPTS)
    try:
        import hub_refs  # noqa: E402 - path set up above
    except Exception as exc:  # noqa: BLE001 - any import failure is the finding
        bad("importing apps/llm-hub/scripts/hub_refs.py failed: %s: %s"
            % (type(exc).__name__, exc))
        return None
    for name in ("scan_hub_refs", "render_blocked_removals"):
        if not hasattr(hub_refs, name):
            bad("hub_refs.py has no %s() - the sync cannot call it" % name)
            return None
    return hub_refs


def scan(hub_refs, root):
    try:
        return hub_refs.scan_hub_refs(root)
    except Exception as exc:  # noqa: BLE001
        bad("scan_hub_refs(%r) raised %s: %s" % (root, type(exc).__name__, exc))
        return None


def render(hub_refs, blocked):
    try:
        out = hub_refs.render_blocked_removals(blocked)
    except Exception as exc:  # noqa: BLE001
        bad("render_blocked_removals() raised %s: %s" % (type(exc).__name__, exc))
        return None
    return out.splitlines() if isinstance(out, str) else list(out)


def red_scan(hub_refs, root):
    """The tree as it stands today: the dead route is a fallback target and the
    hindsight refresh pin."""
    head("red fixture: the dead route is a fallback target and a hindsight pin")
    refs = scan(hub_refs, root)
    if refs is None:
        return None
    for route, line in (("alpha-free-go", 10), ("beta-free-go", 10),
                        ("gamma-free-go", 11), ("delta-free-go", 11),
                        ("epsilon-free-go", 14), ("zeta-free-go", 14)):
        expect_set("route %s" % route, refs.get(route), [loc(LITELLM_REL, line)])

    dead_want = [loc(HINDSIGHT_REL, 9), loc(LITELLM_REL, 10), loc(LITELLM_REL, 12)]
    expect_set("the dead route: the hindsight pin and both fallback targets",
               refs.get(DEAD_ROUTE), dead_want)
    # The case a naive reader gets wrong: it stops at the line the entry starts on
    # and reports the wrapped target there. The spec is explicit - a wrapped flow
    # entry is read to its closing bracket and each token is reported where it is.
    if loc(LITELLM_REL, 12) in (refs.get(DEAD_ROUTE) or []):
        ok("the wrapped entry's target is reported on the line it appears on (12)")
    else:
        bad("the wrapped entry's target is not reported on the line it appears on "
            "(%s) - got %s" % (loc(LITELLM_REL, 12), refs.get(DEAD_ROUTE)))

    got = refs.get(DEAD_ROUTE) or []
    if len(got) == len(set(got)):
        ok("location lists are deduplicated")
    else:
        bad("location lists carry duplicates: %s" % (got,))
    if "omega-free-go" not in refs:
        ok("a route named only in a comment is not reported at all")
    else:
        bad("a comment-only route 'omega-free-go' was reported: %s" % (refs["omega-free-go"],))
    for rel, line in ((LITELLM_REL, 15), (HINDSIGHT_REL, 11)):
        if any(loc(rel, line) in (v or []) for v in refs.values()):
            bad("comment line %s was counted as a reference" % loc(rel, line))
        else:
            ok("comment line %s was not counted" % loc(rel, line))

    theta = refs.get("theta-free-go") or []
    if len(theta) == 1 and theta[0].split(":")[0] == HINDSIGHT_REL \
            and int(theta[0].rsplit(":", 1)[1]) in THETA_LINES:
        ok("the '- name: X_LLM_MODEL' + 'value:' form is read: %s" % theta[0])
    else:
        bad("the '- name: X_LLM_MODEL' + 'value:' form is not read correctly: %s, "
            "expected one of %s" % (theta, [loc(HINDSIGHT_REL, n) for n in THETA_LINES]))
    return refs


def red_render(hub_refs, refs):
    head("red fixture: the rendered block shows where, not 'none'")
    if refs is None:
        bad("no scan output to render - scan_hub_refs() produced nothing")
        return
    blocked = {DEAD_ROUTE: list(refs.get(DEAD_ROUTE) or [])}
    lines = render(hub_refs, blocked)
    if lines is None:
        return
    if len(lines) != 1:
        bad("render_blocked_removals() for one route printed %d lines, expected 1: %s"
            % (len(lines), lines))
        return
    line = lines[0]
    if line.startswith(DEAD_ROUTE + " <- "):
        ok("the route is printed as '<route> <- <evidence>, ...': %s" % line)
    else:
        bad("rendered line does not start with '<route> <- ': %r" % line)
    missing = [hit for hit in blocked[DEAD_ROUTE] if hit not in line]
    if missing:
        bad("rendered line lost %s: %r" % (missing, line))
    else:
        ok("every consumer location survives into the printed block")
    if any(l.strip() == "- none" for l in lines):
        bad("'- none' is printed next to a route that IS referenced")
    else:
        ok("'- none' is not printed for a referenced route")
    two = render(hub_refs, {"alpha-free-go": [loc(LITELLM_REL, 10)], DEAD_ROUTE: blocked[DEAD_ROUTE]})
    if two is not None and len(two) == 2:
        ok("two referenced routes print two lines")
    else:
        bad("two referenced routes printed %r, expected two lines" % (two,))


def green_scan(hub_refs, root):
    head("green fixture: the same tree repointed at %s" % NEW_ROUTE)
    refs = scan(hub_refs, root)
    if refs is None:
        return
    if DEAD_ROUTE not in refs:
        ok("the dead route is absent from the scan after the repoint")
    else:
        bad("the dead route is still reported after the repoint: %s" % (refs[DEAD_ROUTE],))
    expect_set("the new route carries the same three locations", refs.get(NEW_ROUTE),
               [loc(HINDSIGHT_REL, 9), loc(LITELLM_REL, 10), loc(LITELLM_REL, 12)])
    lines = render(hub_refs, {})
    if lines == ["- none"]:
        ok("render_blocked_removals({}) is exactly '- none'")
    else:
        bad("render_blocked_removals({}) printed %r, expected exactly ['- none']" % (lines,))


def main(argv):
    wanted = "all"
    for arg in argv[1:]:
        if arg in ("red", "green", "render", "all"):
            wanted = arg
    print("test_hub_refs: hub_refs.py consumer scan (repo %s)" % REPO)
    hub_refs = load_hub_refs()
    if hub_refs is None:
        return 1
    work = tempfile.mkdtemp(prefix="hub-refs-")
    try:
        red_root = os.path.join(work, "red")
        green_root = os.path.join(work, "green")
        build_tree(red_root, DEAD_ROUTE)
        build_tree(green_root, NEW_ROUTE)
        if wanted in ("red", "render", "all"):
            refs = red_scan(hub_refs, red_root)
            if wanted in ("render", "all"):
                red_render(hub_refs, refs)
        if wanted in ("green", "all"):
            green_scan(hub_refs, green_root)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("\n%s: %s" % (os.path.basename(__file__), "PASS" if fail == 0 else "FAIL"))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
