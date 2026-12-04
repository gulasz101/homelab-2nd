#!/usr/bin/env python3
"""Intake rules in the factory engine (GUL-2615) — red-stage checks.

AC-1: a work order with a parent and an accepted spec card gets exactly one
      'not picked up' comment naming the parent, and no state file.
AC-2: a work order in a project of no repo gets exactly one 'not picked up'
      comment; no spec or no accepted card gets none; a dry tick posts nothing.
AC-3: a work order in repo A's project whose spec names repo B is refused with
      a project reason; a correct order still starts.
AC-4: lint-spec refuses a factory-guard-blocked path in allowedPaths or
      builderTestPaths and accepts ordinary paths.
AC-5: the ENGINE.md intake section says top-level and names pickup-misplaced.json.

Stdlib only, offline. `engine.pickup` is driven in-process against a plain
fake Paperclip API object (no HTTP server, no real Paperclip, GitHub or
Hindsight call) and throw-away state dirs under TMPDIR. Nothing reads or
compares $HOME, a user name, a host name or a file outside the repo and the
temp dirs, so the M1 Air and GitHub CI agree.

    python3 agents/factory/tests/test_intake_rules.py             (all ACs)
    python3 agents/factory/tests/test_intake_rules.py --ac AC-1   (one AC)

Prints one `AC-<n>: PASS|FAIL <reason>` line per covered AC and exits 0 only
if every covered AC passes (CONTRACT.md point 2).
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE_PY = os.path.abspath(os.path.join(HERE, "..", "engine.py"))
FACTORY_PY = os.path.abspath(os.path.join(HERE, "..", "factory.py"))
ENGINE_MD = os.path.abspath(os.path.join(HERE, "..", "ENGINE.md"))

# GUL-2080: an inherited GIT_DIR would point a fixture at the real checkout.
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
             "GIT_NAMESPACE", "GIT_PREFIX", "GIT_CONFIG", "GIT_CONFIG_GLOBAL"):
    os.environ.pop(_var, None)

COMPANY = "0e2eb054-4cb6-4ea1-a2e7-2b1894285d8c"
REPO_A = "gulasz101/homelab-2nd"
REPO_B = "gulasz101/osiris"
PROJECT_A = "aaaaaaaa-1111-4111-8111-111111111111"
PROJECT_B = "bbbbbbbb-2222-4222-8222-222222222222"
PROJECT_NONE = "cccccccc-3333-4333-8333-333333333333"

# Delegation to a check script is one of the check shapes lint-spec accepts
# (CONTRACT.md point 1); the spec fixtures below are only about paths.
LINT_CHECK = "bash agents/factory/tests/intake-rules-check.sh"

# Any wording of the refusal must say this (AC-1, AC-2: a 'not picked up' comment).
NOT_PICKED_UP = re.compile(r"(?:not|never)\s+(?:be\s+)?pick(?:ed)?\s+up", re.I)


# --------------------------------------------------------------------------
# spec and issue fixtures, built at check time from these helpers
# --------------------------------------------------------------------------

def spec_body(repo=REPO_A, allowed=None, builder=None, check=LINT_CHECK):
    value = {"repo": repo, "base": "main", "kind": "code",
             "allowedPaths": list(allowed or ["agents/factory/**"]),
             "acs": [{"id": "AC-1", "text": "fixture acceptance criterion", "check": check}],
             "maxDiffLines": 100}
    if builder is not None:
        value["builderTestPaths"] = list(builder)
    return "# fixture spec\n\n```json\n" + json.dumps(value) + "\n```\n"


def issue(number, project, status="in_review", parent=None, title="fixture work order"):
    return {"id": "id-%d" % number, "identifier": "GUL-%d" % number, "title": title,
            "companyId": COMPANY, "projectId": project, "status": status,
            "parentId": parent, "priority": "medium"}


def accepted_card(revision="rev-1", key=None):
    return {"id": "card-1", "kind": "request_confirmation",
            "idempotencyKey": key or ("spec-gate:fixture:%s" % revision),
            "payload": {"target": {"type": "issue_document", "key": "spec",
                                   "revisionId": revision}},
            "result": {"outcome": "accepted"},
            "resolvedByUserId": "user-1", "resolvedByAgentId": None}


def docs_for(item, body, revision="rev-1"):
    return {(item["id"], "spec"): {"body": body, "latestRevisionId": revision}}


def cfg_for(repos):
    return {"companyId": COMPANY, "autoPickup": True,
            "repos": {repo: {"projectId": project} for repo, project in repos.items()}}


# --------------------------------------------------------------------------
# the fake API object `pickup` is handed
# --------------------------------------------------------------------------

class FakeApi:
    """Just the methods `pickup`/`start_order` use, plus comments/patches recorded.

    `get` serves the company issue list with and without a projectId filter and
    a single issue by id or identifier, so the engine may discover candidates
    either way; the project list is served too. It never touches the network.
    """

    def __init__(self, issues, documents=None, cards=None, others=None):
        self.issues = [dict(i) for i in issues]
        self.others = [dict(i) for i in (others or [])]
        self.documents = dict(documents or {})
        self.cards = dict(cards or {})
        self.comments = []
        self.patches = []
        self.written = []
        self.requests = []

    def _one(self, key):
        key = str(key or "")
        if not key:
            return None
        for item in self.issues + self.others:
            if key in (item.get("id"), item.get("identifier")):
                return item
        return None

    def get(self, path):
        self.requests.append(path)
        parsed = urllib.parse.urlsplit(path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path.rstrip("/").endswith("/projects"):
            return [{"id": p, "name": "fixture project"}
                    for p in (PROJECT_A, PROJECT_B, PROJECT_NONE)]
        tail = parsed.path.rstrip("/").rsplit("/", 1)[-1]
        if "issues" in parsed.path:
            one = self._one(tail)
            if one is not None:
                return one
        rows = list(self.issues)
        for field in ("projectId", "status", "parentId"):
            wanted = query.get(field)
            if wanted:
                rows = [i for i in rows if i.get(field) in wanted]
        return rows

    def issue(self, issue_id):
        return self._one(issue_id)

    def by_identifier(self, company_id, identifier):
        return self._one(identifier)

    def document(self, issue_id, key):
        return self.documents.get((issue_id, key))

    def interactions(self, issue_id):
        return list(self.cards.get(issue_id) or [])

    def comment(self, issue_id, text):
        self.comments.append((issue_id, text))

    def patch_issue(self, issue_id, body):
        self.patches.append((issue_id, dict(body)))

    def write_document(self, *args, **kwargs):
        self.written.append((args, kwargs))

    def comments_for(self, issue_id):
        return [text for (iid, text) in self.comments if iid == issue_id]


# --------------------------------------------------------------------------
# state dir and engine seams
# --------------------------------------------------------------------------

class StateDir:
    """A throw-away FACTORY_ENGINE_STATE for one AC, restored afterwards."""

    def __enter__(self):
        self.path = tempfile.mkdtemp(prefix="gul2615-state-")
        self.old = os.environ.get("FACTORY_ENGINE_STATE")
        os.environ["FACTORY_ENGINE_STATE"] = self.path
        return self.path

    def __exit__(self, *exc_info):
        if self.old is None:
            os.environ.pop("FACTORY_ENGINE_STATE", None)
        else:
            os.environ["FACTORY_ENGINE_STATE"] = self.old
        shutil.rmtree(self.path, ignore_errors=True)
        return False


def load_engine():
    spec = importlib.util.spec_from_file_location("factory_engine_intake_under_test", ENGINE_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def state_file(state, work_order):
    return os.path.join(state, work_order + ".json")


def posted(state):
    try:
        return sorted(os.listdir(state))
    except OSError:
        return []


def read_state(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


# --------------------------------------------------------------------------
# AC-1: a work order filed with a parent is never picked up, and says so once
# --------------------------------------------------------------------------

def ac1(engine):
    fails = []
    parent = issue(700, PROJECT_A, status="in_progress", title="parent direction")
    child = issue(701, PROJECT_A, parent=parent["id"])
    api = FakeApi([child], documents=docs_for(child, spec_body()),
                  cards={child["id"]: [accepted_card()]}, others=[parent])
    cfg = cfg_for({REPO_A: PROJECT_A})
    with StateDir() as state:
        engine.pickup(cfg, api, True)
        comments = api.comments_for(child["id"])
        if len(comments) != 1:
            fails.append("a work order filed with a parent got %d comments, expected exactly one "
                         "'not picked up' comment" % len(comments))
        elif not NOT_PICKED_UP.search(comments[0]):
            fails.append("the one comment on a work order filed with a parent is not a "
                         "'not picked up' note: %r" % (comments[0][:300],))
        elif "GUL-700" not in comments[0] and parent["id"] not in comments[0]:
            fails.append("the 'not picked up' comment does not name the parent "
                         "(neither GUL-700 nor %s appears): %r" % (parent["id"], comments[0][:300]))
        if os.path.exists(state_file(state, child["identifier"])):
            fails.append("a work order filed with a parent was picked up anyway: state file "
                         "%s.json exists" % child["identifier"])
        elif len(comments) == 1:
            # Remembered: the next tick must not post the same note again.
            engine.pickup(cfg, api, True)
            again = api.comments_for(child["id"])
            if len(again) != 1:
                fails.append("the 'not picked up' comment was posted again on the next tick "
                             "(%d comments total)" % len(again))
    return fails


# --------------------------------------------------------------------------
# AC-2: a work order in a project of no repo is not picked up, and says so once
# --------------------------------------------------------------------------

def ac2(engine):
    fails = []
    misplaced = issue(711, PROJECT_NONE)
    no_spec = issue(712, PROJECT_NONE)
    no_card = issue(713, PROJECT_NONE)
    api = FakeApi([misplaced, no_spec, no_card],
                  documents=dict(list(docs_for(misplaced, spec_body()).items())
                                 + list(docs_for(no_card, spec_body()).items())),
                  cards={misplaced["id"]: [accepted_card()]})
    cfg = cfg_for({REPO_A: PROJECT_A})
    with StateDir() as state:
        engine.pickup(cfg, api, False)
        if api.comments:
            fails.append("a dry tick posted %d comment(s); it must write nothing anywhere"
                         % len(api.comments))
        if posted(state):
            fails.append("a dry tick wrote %r into the state dir" % (posted(state),))

        engine.pickup(cfg, api, True)
        comments = api.comments_for(misplaced["id"])
        if len(comments) != 1:
            fails.append("a work order in a project of no repo got %d comments, expected exactly "
                         "one 'not picked up' comment" % len(comments))
        elif not NOT_PICKED_UP.search(comments[0]):
            fails.append("the one comment on a work order in a project of no repo is not a "
                         "'not picked up' note: %r" % (comments[0][:300],))
        for label, item in (("with no spec document", no_spec),
                            ("with no accepted spec card", no_card)):
            got = api.comments_for(item["id"])
            if got:
                fails.append("a work order in a project of no repo %s got %d comment(s), "
                             "expected none: %r" % (label, len(got), got[:1]))
        for item in (misplaced, no_spec, no_card):
            if os.path.exists(state_file(state, item["identifier"])):
                fails.append("a work order in a project of no repo was started: state file "
                             "%s.json exists" % item["identifier"])
        if len(comments) == 1:
            engine.pickup(cfg, api, True)
            again = api.comments_for(misplaced["id"])
            if len(again) != 1:
                fails.append("the 'not picked up' comment for a project of no repo was posted "
                             "again on the next tick (%d comments total)" % len(again))
    return fails


# --------------------------------------------------------------------------
# AC-3: the spec's repo must be the project's repo
# --------------------------------------------------------------------------

def ac3(engine):
    fails = []
    wrong = issue(721, PROJECT_A)
    right = issue(722, PROJECT_A)
    documents = dict(list(docs_for(wrong, spec_body(repo=REPO_B)).items())
                     + list(docs_for(right, spec_body(repo=REPO_A)).items()))
    api = FakeApi([wrong, right], documents=documents,
                  cards={wrong["id"]: [accepted_card()], right["id"]: [accepted_card()]})
    cfg = cfg_for({REPO_A: PROJECT_A, REPO_B: PROJECT_B})
    with StateDir() as state:
        engine.pickup(cfg, api, True)

        comments = api.comments_for(wrong["id"])
        if len(comments) != 1:
            fails.append("a spec naming repo B from repo A's project got %d comments, expected "
                         "exactly one refusal" % len(comments))
        elif not re.search(r"project", comments[0], re.I):
            fails.append("the refusal of a spec naming repo B from repo A's project gives no "
                         "project reason: %r" % (comments[0][:300],))
        if os.path.exists(state_file(state, wrong["identifier"])):
            fails.append("a spec naming repo B was started from repo A's project: state file "
                         "%s.json exists" % wrong["identifier"])

        if not os.path.exists(state_file(state, right["identifier"])):
            fails.append("a correct work order (spec repo == project repo) did not start: no "
                         "state file for %s" % right["identifier"])
        else:
            data = read_state(state_file(state, right["identifier"]))
            if data.get("repo") != REPO_A:
                fails.append("the correct work order started on repo %r, expected %s"
                             % (data.get("repo"), REPO_A))
        started_notes = [c for c in api.comments_for(right["id"]) if NOT_PICKED_UP.search(c)]
        if started_notes:
            fails.append("a correct work order got a 'not picked up' comment: %r"
                         % (started_notes[0][:300],))
    return fails


# --------------------------------------------------------------------------
# AC-4: lint-spec refuses paths factory-guard blocks, accepts ordinary paths
# --------------------------------------------------------------------------

def lint_spec(path):
    proc = subprocess.run([sys.executable, "-I", FACTORY_PY, "lint-spec", "--spec", path],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          timeout=120)
    data = {}
    for line in reversed((proc.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
    return proc, data


def ac4(engine):
    fails = []
    cases = [
        # A factory-guard protected file (AGENTS.md) in allowedPaths.
        ("allowedPaths names AGENTS.md",
         spec_body(allowed=["apps/foo/**", "AGENTS.md"]), 1, "AGENTS.md"),
        # A factory-guard protected tree (.github/workflows/**) in allowedPaths.
        ("allowedPaths names .github/workflows/**",
         spec_body(allowed=[".github/workflows/**"]), 1, ".github/workflows"),
        # A factory-guard secret path (.env) in allowedPaths.
        ("allowedPaths names a secret apps/api/.env",
         spec_body(allowed=["apps/api/.env"]), 1, ".env"),
        # A factory-guard secret path in builderTestPaths, with an ordinary
        # allowedPaths: the refusal must come from builderTestPaths itself.
        ("builderTestPaths names a secret tests/.env",
         spec_body(allowed=["tests/**"], builder=["tests/.env"]), 1, ".env"),
        # A factory-guard protected tree in builderTestPaths.
        ("builderTestPaths names agents/factory-guard/tests/guard_test.py",
         spec_body(allowed=["agents/factory-guard/tests/**"],
                   builder=["agents/factory-guard/tests/guard_test.py"]), 1, "agents/factory-guard"),
        # Ordinary paths are accepted.
        ("ordinary allowedPaths are accepted",
         spec_body(allowed=["apps/foo/**", "docs/foo.md"]), 0, None),
        ("ordinary builderTestPaths are accepted",
         spec_body(allowed=["agents/factory/tests/**"],
                   builder=["agents/factory/tests/fixture_test.py"]), 0, None),
    ]
    root = tempfile.mkdtemp(prefix="gul2615-lint-")
    try:
        for index, (label, text, want, needle) in enumerate(cases):
            path = os.path.join(root, "spec-%d.md" % index)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            proc, data = lint_spec(path)
            blob = json.dumps(data) if data else ((proc.stdout or "") + (proc.stderr or ""))
            if proc.returncode != want:
                fails.append("%s: lint-spec exited %d, expected %d (%s)"
                             % (label, proc.returncode, want, " ".join(blob.split())[:300]))
            elif want == 1 and needle is not None and needle not in blob:
                fails.append("%s: lint-spec refused but no reason names %r (%s)"
                             % (label, needle, " ".join(blob.split())[:300]))
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return fails


# --------------------------------------------------------------------------
# AC-5: the engine contract documents the intake rules
# --------------------------------------------------------------------------

def ac5(engine):
    fails = []
    try:
        with open(ENGINE_MD, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        return ["cannot read ENGINE.md: %s" % exc]
    heading = re.search(r"^##\s+Intake\b.*$", text, re.M | re.I)
    if not heading:
        return ["ENGINE.md has no '## Intake' section"]
    rest = text[heading.end():]
    nxt = re.search(r"^##\s+", rest, re.M)
    section = rest[:nxt.start()] if nxt else rest
    low = section.lower()
    if "top-level" not in low:
        fails.append("the ENGINE.md intake section does not say 'top-level' (only top-level "
                     "issues are picked up)")
    if "pickup-misplaced.json" not in low:
        fails.append("the ENGINE.md intake section does not name pickup-misplaced.json (the "
                     "state file that remembers a 'not picked up' comment)")
    return fails


ACS = [("AC-1", ac1), ("AC-2", ac2), ("AC-3", ac3), ("AC-4", ac4), ("AC-5", ac5)]


# --------------------------------------------------------------------------

def main(argv):
    wanted = []
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg == "--ac" and args:
            wanted.append(args.pop(0).strip().upper())
        elif arg.startswith("--ac="):
            wanted.append(arg.split("=", 1)[1].strip().upper())
        else:
            sys.stderr.write("usage: test_intake_rules.py [--ac AC-<n> ...]\n")
            return 2
    known = {name for name, _ in ACS}
    for name in wanted:
        if name not in known:
            sys.stderr.write("unknown AC %r (known: %s)\n" % (name, ", ".join(sorted(known))))
            return 2
    selected = [(name, fn) for name, fn in ACS if not wanted or name in wanted]
    try:
        engine = load_engine()
    except Exception as exc:  # noqa: BLE001 - a broken engine.py is a setup error
        sys.stderr.write("SETUP: cannot load engine.py: %s: %s\n" % (type(exc).__name__, exc))
        return 2
    failed = 0
    for name, fn in selected:
        try:
            problems = fn(engine)
        except Exception as exc:  # noqa: BLE001 - report, never hide
            traceback.print_exc()
            problems = ["the check crashed: %s: %s" % (type(exc).__name__, exc)]
        if problems:
            failed += 1
            sys.stdout.write("%s: FAIL %s\n" % (name, "; ".join(problems)))
        else:
            sys.stdout.write("%s: PASS\n" % name)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
