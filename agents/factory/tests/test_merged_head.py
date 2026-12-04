#!/usr/bin/env python3
"""The merged-head rule (GUL-2700) — red-stage checks.

A PR can take `main` in *after* the gate passed: the branch then holds a merge
commit that resolves a conflict between the round and main, and GitHub's squash
on main has the tree of that later head, not of the head the gate checked. Today
`merge_contains` compares the gated head with the squash and answers "not
landed", so a landed round stalls the work order.

AC-1: `merge_contains` accepts a squash of a later head that descends from the
      gated head and has the squash's tree.
AC-2: it still refuses a non-descendant live head, a squash that dropped part of
      the round, and a live head equal to the gated head.
AC-3: the engine settles such a merge as `done` with `mergedHead` and a note,
      and still stalls a merge that really did not land.
AC-4: ENGINE.md documents the merged-head rule.

The call shape this check pins (factory.py):

    merge_contains(repo, head, merge, live=None)
        head  the gated head the stages passed on (the state's `pr.head`)
        merge the merge commit GitHub reports for the PR
        live  the PR's head at merge time (gh `pr view` -> `headRefOid`)
              optional, so every existing three-argument caller keeps working

Stdlib only, offline: throw-away git repos under `tempfile.mkdtemp()` and
engine.py driven in-process with `gh`/state seams stubbed. Nothing reads
`$HOME`, `~` or a file outside the repo and its temp dirs, so the M1 Air and a
fresh CI checkout at another path agree.

    python3 agents/factory/tests/test_merged_head.py              (all ACs)
    python3 agents/factory/tests/test_merged_head.py --ac AC-1    (one AC)

Prints one `AC-<n>: PASS|FAIL <reason>` line per covered AC; exit 0 only if
every covered AC passes, 1 if any fails (CONTRACT.md point 2).
"""

import importlib.util
import inspect
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
FACTORY_PY = os.path.abspath(os.path.join(HERE, "..", "factory.py"))
ENGINE_PY = os.path.abspath(os.path.join(HERE, "..", "engine.py"))
DOC_REL = "agents/factory/ENGINE.md"
REPO = "gulasz101/homelab-2nd"
STALL_OWNER = "a0000000-0000-4000-8000-0000000000pm"

# GUL-2080: an inherited GIT_DIR makes fixture repos write into the real checkout.
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
             "GIT_NAMESPACE", "GIT_PREFIX", "GIT_CONFIG", "GIT_CONFIG_GLOBAL"):
    os.environ.pop(_var, None)

IDENTITY = ["-c", "user.email=factory@example.invalid", "-c", "user.name=factory"]
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


# --------------------------------------------------------------------------
# git helpers and the fixture
# --------------------------------------------------------------------------

def git(cwd, *args, **kwargs):
    env = dict(os.environ)
    env.update(GIT_ENV)
    env.update(kwargs.pop("env", {}) or {})
    proc = subprocess.run(["git", "-C", cwd] + list(args), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, env=env, timeout=120,
                          **kwargs)
    return proc


def git_out(cwd, *args, **kwargs):
    proc = git(cwd, *args, **kwargs)
    if proc.returncode != 0:
        raise RuntimeError("git %s failed (exit %d): %s"
                           % (" ".join(args), proc.returncode,
                              (proc.stderr or "").strip()[:300]))
    return proc.stdout.strip()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class Fixture:
    """One repo holding every shape the rule has to tell apart.

    base -------- MAIN1 --------- SQUASH (round's tree) ---- OUTSIDER (same tree)
      \\            /     \\
       GATED -----+       DROPPED (same parent, feature.txt missing)

    GATED    the head the gate passed on (round changed app.txt, added feature.txt)
    MAIN1    main moved on, same file the round changed (so the squash conflicts)
    MERGED   the branch took MAIN1 in after the gate and resolved app.txt
    SQUASH   what GitHub commits on main: MERGED's tree, one parent (MAIN1)
    DROPPED  a squash of the same round that lost feature.txt
    OUTSIDER the squash's tree on a commit that does not descend from GATED
    """

    def __init__(self, root, module, engine_module):
        self.root = root
        self.repo = os.path.join(root, "repo")
        self.module = module
        self.engine_module = engine_module
        self.build()

    def build(self):
        repo = self.repo
        os.makedirs(repo, exist_ok=True)
        git_out(repo, "init", "-q")
        git_out(repo, "symbolic-ref", "HEAD", "refs/heads/main")
        write(os.path.join(repo, "app.txt"), "base\n")
        write(os.path.join(repo, "other.txt"), "base\n")
        git_out(repo, "add", "-A")
        git_out(repo, *IDENTITY, "commit", "-q", "-m", "base")
        self.base = git_out(repo, "rev-parse", "HEAD")

        git_out(repo, "checkout", "-q", "-b", "round")
        write(os.path.join(repo, "app.txt"), "round\n")
        write(os.path.join(repo, "feature.txt"), "feature\n")
        git_out(repo, "add", "-A")
        git_out(repo, *IDENTITY, "commit", "-q", "-m", "the gated round")
        self.gated = git_out(repo, "rev-parse", "HEAD")

        git_out(repo, "checkout", "-q", "main")
        write(os.path.join(repo, "app.txt"), "main-side\n")
        git_out(repo, "add", "-A")
        git_out(repo, *IDENTITY, "commit", "-q", "-m", "main moves on")
        self.main1 = git_out(repo, "rev-parse", "HEAD")

        # the PR takes main in after the gate and resolves the conflict
        git_out(repo, "checkout", "-q", "round")
        merge = git(repo, *IDENTITY, "merge", "-q", "--no-ff", "-m", "take main in", "main")
        if merge.returncode not in (0, 1):
            raise RuntimeError("git merge main failed: %s" % (merge.stderr or "").strip()[:300])
        write(os.path.join(repo, "app.txt"), "round-over-main\n")
        git_out(repo, "add", "-A")
        git_out(repo, *IDENTITY, "commit", "-q", "--no-edit")
        self.merged_head = git_out(repo, "rev-parse", "HEAD")

        # what a squash merge of that later head commits on main
        tree = git_out(repo, "rev-parse", self.merged_head + "^{tree}")
        self.squash = git_out(repo, *IDENTITY, "commit-tree", tree, "-p", self.main1,
                              "-m", "squash the round")
        # the same squash, with feature.txt from the round dropped
        index = os.path.join(self.root, "index.dropped")
        env = {"GIT_INDEX_FILE": index}
        git_out(repo, "read-tree", tree, env=env)
        git_out(repo, *IDENTITY, "rm", "--cached", "-q", "feature.txt", env=env)
        bad_tree = git_out(repo, "write-tree", env=env)
        self.dropped = git_out(repo, *IDENTITY, "commit-tree", bad_tree, "-p", self.main1,
                               "-m", "squash that drops feature.txt")
        # the squash's tree on a commit that does not descend from the gated head
        self.outsider = git_out(repo, *IDENTITY, "commit-tree", tree, "-p", self.squash,
                                "-m", "same tree, not from the round")
        git_out(repo, "checkout", "-q", "main")

    def tree(self, sha):
        return git_out(self.repo, "rev-parse", sha + "^{tree}")

    def is_ancestor(self, ancestor, descendant):
        proc = git(self.repo, "merge-base", "--is-ancestor", ancestor, descendant)
        return proc.returncode == 0


# --------------------------------------------------------------------------
# module loading and the pinned call
# --------------------------------------------------------------------------

def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call_contains(module, clone, gated, merge, live):
    """Call merge_contains(repo, head, merge, live). ``(value, problem)``."""
    fn = getattr(module, "merge_contains", None)
    if not callable(fn):
        return None, "factory.merge_contains is missing"
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return None, "factory.merge_contains has no inspectable signature"
    params = list(sig.parameters.values())
    positional = [p for p in params
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    var_positional = any(p.kind == p.VAR_POSITIONAL for p in params)
    try:
        if var_positional or len(positional) >= 4:
            return fn(clone, gated, merge, live), ""
        for name in ("live", "live_head", "liveHead", "live_sha", "merged_head",
                     "mergedHead", "head_at_merge", "pr_head", "prHead"):
            for param in params:
                if param.name == name:
                    return fn(clone, gated, merge, **{param.name: live}), ""
    except TypeError as exc:
        return None, ("merge_contains does not accept the PR's live head: %s (%s)"
                      % (exc, sig))
    return None, ("merge_contains does not take the PR's live head; want "
                  "merge_contains(repo, head, merge, live) (signature: %s)" % sig)


# --------------------------------------------------------------------------
# AC-1
# --------------------------------------------------------------------------

def ac1(fix):
    """A squash of a later head that descends from the gated head lands."""
    reasons = []
    if fix.tree(fix.merged_head) != fix.tree(fix.squash):
        reasons.append("fixture: the squash %s and the later head %s have different trees"
                       % (fix.squash[:8], fix.merged_head[:8]))
    if fix.tree(fix.gated) == fix.tree(fix.squash):
        reasons.append("fixture: the gated head %s and the squash %s share a tree, so the "
                       "later head is not what the answer has to come from"
                       % (fix.gated[:8], fix.squash[:8]))
    if not fix.is_ancestor(fix.gated, fix.merged_head):
        reasons.append("fixture: the later head %s does not descend from the gated head %s"
                       % (fix.merged_head[:8], fix.gated[:8]))
    value, problem = call_contains(fix.module, fix.repo, fix.gated, fix.squash,
                                   fix.merged_head)
    if problem:
        reasons.append(problem)
    elif value is not True:
        reasons.append("a squash of the later head %s (descendant of the gated head %s, "
                       "same tree) was not accepted: merge_contains answered %r"
                       % (fix.merged_head[:8], fix.gated[:8], value))
    return reasons


# --------------------------------------------------------------------------
# AC-2
# --------------------------------------------------------------------------

def ac2(fix):
    """The rule refuses what did not land, and never widens on its own."""
    reasons = []
    if fix.tree(fix.outsider) != fix.tree(fix.squash):
        reasons.append("fixture: the outsider %s does not carry the squash's tree"
                       % fix.outsider[:8])
    if fix.is_ancestor(fix.gated, fix.outsider):
        reasons.append("fixture: the outsider %s descends from the gated head"
                       % fix.outsider[:8])
    if not fix.is_ancestor(fix.gated, fix.merged_head):
        reasons.append("fixture: the later head %s does not descend from the gated head %s"
                       % (fix.merged_head[:8], fix.gated[:8]))
    if fix.tree(fix.dropped) == fix.tree(fix.merged_head):
        reasons.append("fixture: the dropped squash %s carries the later head's tree"
                       % fix.dropped[:8])

    cases = (
        ("a live head that does not descend from the gated head (same tree as the squash)",
         fix.gated, fix.squash, fix.outsider),
        ("a squash that dropped part of the round",
         fix.gated, fix.dropped, fix.merged_head),
        ("a live head equal to the gated head",
         fix.gated, fix.dropped, fix.gated),
    )
    for label, gated, merge, live in cases:
        value, problem = call_contains(fix.module, fix.repo, gated, merge, live)
        if problem:
            reasons.append(problem)
            break
        if value is not False:
            reasons.append("%s was not refused: merge_contains(gated=%s, merge=%s, live=%s) "
                           "answered %r" % (label, gated[:8], merge[:8], live[:8], value))
    return reasons


# --------------------------------------------------------------------------
# AC-3
# --------------------------------------------------------------------------

class FakeApi:
    def __init__(self):
        self.patches = []
        self.comments = []

    def patch_issue(self, issue_id, body):
        self.patches.append((issue_id, dict(body)))

    def comment(self, issue_id, text):
        self.comments.append((issue_id, text))

    def write_document(self, *args, **kwargs):
        return None


def settle(fix, merge_sha, live_head):
    """Run step_merge against a PR GitHub reports MERGED at `merge_sha`."""
    module = fix.engine_module
    st = {"workOrder": "GUL-2700", "workOrderId": "wo-2700", "repo": REPO, "round": 1,
          "phase": "awaiting_merge", "stages": [], "findings": [], "investigations": [],
          "baseSha": fix.base, "specFile": os.path.join(fix.root, "spec.md"),
          "pr": {"number": 12, "url": "https://example.invalid/pull/12",
                 "head": fix.gated, "base": fix.base}}
    cfg = {"repos": {REPO: {"clone": fix.repo,
                            "worktrees": os.path.join(fix.root, "worktrees"),
                            "projectId": "11111111-2222-3333-4444-555555555555",
                            "postMergeCheck": False}},
           "stallOwnerAgentId": STALL_OWNER, "autoMerge": True, "postMergeCheck": False}
    eng = module.Engine(cfg, FakeApi(), True)
    eng.save = lambda s: None
    eng.finish = lambda s: None
    eng.retain = lambda s: None
    eng.cleanup = lambda s: None
    eng.wake_owner = lambda s, sentence: None
    view = {"state": "MERGED", "mergedAt": "2026-12-01T00:00:00Z",
            "mergeCommit": {"oid": merge_sha}, "headRefOid": live_head,
            "mergeStateStatus": "CLEAN"}
    original = module.factory.gh_json
    module.factory.gh_json = lambda args: view
    try:
        eng.step_merge(st)
    finally:
        module.factory.gh_json = original
    return st


def merged_head_of(st):
    for holder in (st.get("merge") or {}, st):
        for key in ("mergedHead", "merged_head", "liveHead", "live"):
            value = holder.get(key)
            if value:
                return value
    return ""


def ac3(fix):
    """The engine settles the landed squash, records mergedHead, and notes it."""
    reasons = []
    st = settle(fix, fix.squash, fix.merged_head)
    if st.get("phase") != "done":
        reasons.append("a merge of the squash %s of the later head %s was not settled as "
                       "done: phase=%r, stallReason=%r"
                       % (fix.squash[:8], fix.merged_head[:8], st.get("phase"),
                          st.get("stallReason")))
    merge = st.get("merge") or {}
    if merge.get("state") != "MERGED":
        reasons.append("the merge record does not say MERGED: %r" % (merge,))
    recorded = merged_head_of(st)
    if not recorded:
        reasons.append("the settled merge records no mergedHead (the later head %s the "
                       "round landed as); merge=%r" % (fix.merged_head[:12], merge))
    elif recorded != fix.merged_head:
        reasons.append("the settled merge records mergedHead %s, not the live head %s"
                       % (str(recorded)[:12], fix.merged_head[:12]))
    note = str(merge.get("note") or "")
    comment = str((st.get("notice") or {}).get("comment") or "")
    blob = " ".join([note, comment])
    names_it = (fix.merged_head[:12] in blob or fix.merged_head in blob
                or re.search(r"squash|took\s+`?main|\btree\b|descend", blob, re.I))
    if not names_it:
        reasons.append("the settled merge leaves no note about the later head %s (note=%r, "
                       "comment=%r)" % (fix.merged_head[:12], note, comment))

    # a merge that really did not land still stalls
    unlanded = settle(fix, fix.dropped, fix.merged_head)
    if unlanded.get("phase") != "stalled":
        reasons.append("a squash that dropped part of the round was not stalled: phase=%r"
                       % (unlanded.get("phase"),))
    else:
        sentence = str(unlanded.get("stallReason") or "")
        if not sentence:
            reasons.append("the stalled merge carries no stallReason")
        elif not any(tok in sentence for tok in (fix.dropped[:8], fix.gated[:8],
                                                 "not in that merge", "unlanded", "land")):
            reasons.append("the stalled merge's reason does not name the unlanded round: %r"
                           % sentence[:200])
    return reasons


# --------------------------------------------------------------------------
# AC-4
# --------------------------------------------------------------------------

def read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def ac4(root):
    """ENGINE.md documents the merged-head rule."""
    reasons = []
    doc = read_text(os.path.join(root, DOC_REL))
    if doc is None:
        return ["%s is missing" % DOC_REL]
    if "merge_contains" not in doc:
        reasons.append("ENGINE.md no longer mentions merge_contains")
    rule = None
    for block in re.split(r"\n[ \t]*\n", doc):
        flat = re.sub(r"\s+", " ", block).strip()
        if "merge_contains" not in flat:
            continue
        names_live = re.search(r"headRefOid|live head|merged head|mergedHead|head at merge",
                               flat, re.I)
        moved = re.search(r"squash|later head|took\s+(?:`?main`?|\S+)\s+in|descend", flat, re.I)
        same_tree = re.search(r"same tree|equal tree|identical tree|\btree\b", flat, re.I)
        if names_live and moved and same_tree:
            rule = flat
            break
    if rule is None:
        reasons.append("ENGINE.md does not document the merged-head rule: no passage puts "
                       "merge_contains together with the PR's live head, a head that took main "
                       "in, and the squash's tree")
    if not re.search(r"unlanded|not landed|did not land", doc, re.I):
        reasons.append("ENGINE.md no longer says a merge that did not land stalls the order")
    return reasons


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

CHECKS = (("AC-1", ac1), ("AC-2", ac2), ("AC-3", ac3), ("AC-4", ac4))


def run(wanted, root):
    todo = [c for c in CHECKS if not wanted or c[0] == wanted]
    if not todo:
        print("test_merged_head: unknown AC %r" % wanted, file=sys.stderr)
        return 2
    needs_fixture = any(c[0] in ("AC-1", "AC-2", "AC-3") for c in todo)
    temp = tempfile.mkdtemp(prefix="gul2700-merged-head-") if needs_fixture else None
    fix = None
    try:
        if needs_fixture:
            try:
                fix = Fixture(temp, load_module(FACTORY_PY, "factory_merged_head"),
                              load_module(ENGINE_PY, "engine_merged_head"))
            except Exception as exc:  # noqa: BLE001 - a broken fixture is a FAIL here
                message = "fixture could not be built: %s: %s" % (type(exc).__name__, exc)
                for ac, _ in todo:
                    print("%s: FAIL %s" % (ac, message))
                return 1
        failed = False
        for ac, fn in todo:
            try:
                reasons = list(dict.fromkeys(fn(fix) if fn is not ac4 else fn(root)))
            except Exception as exc:  # noqa: BLE001 - a crash is a failing check, not a pass
                reasons = ["%s: %s" % (type(exc).__name__, exc)]
            if len(reasons) > 4:
                reasons = reasons[:4] + ["and %d more" % (len(reasons) - 4)]
            if reasons:
                print("%s: FAIL %s" % (ac, "; ".join(reasons)))
                failed = True
            else:
                print("%s: PASS" % ac)
        return 1 if failed else 0
    finally:
        if temp:
            shutil.rmtree(temp, ignore_errors=True)


def main(argv):
    wanted = ""
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg == "--ac" and args:
            wanted = args.pop(0)
        elif arg.startswith("--ac="):
            wanted = arg[len("--ac="):]
        else:
            print("usage: %s [--ac AC-1|AC-2|AC-3|AC-4]" % os.path.basename(__file__),
                  file=sys.stderr)
            return 2
    root = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
    return run(wanted, root)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
