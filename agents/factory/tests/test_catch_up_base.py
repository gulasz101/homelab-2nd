#!/usr/bin/env python3
"""GUL-2361: the catch-up shape check compares against the order's own base branch.

A work order names its `base` in the spec (`master`, `release/v2`, whatever the repo
uses). When the ruleset refuses the App's merge because the PR branch is behind,
`engine.py` asks GitHub to merge the base branch into the PR branch and then proves
the new head is exactly `checked head + a commit of the base`. That proof must use
`st["base"]`: comparing a `master` repo's merged commit against `main` says
"behind" (main does not contain it), the engine gives up, and the order is left to
the owner even though the update was correct.

    AC-1  for a work order with base master, the catch-up shape check compares
          against master, never main, and accepts a correct update

AC-1 drives agents/factory/engine.py through the offline fake board and fake `gh`
of test_engine.py (same fixtures, no network). Everything runs under a temporary
directory: no HOME, host or username is read or compared, so the Air and CI give
the same answer.

    python3 agents/factory/tests/test_catch_up_base.py      (stdlib only)
"""

import json
import os
import subprocess
import sys
import unittest

# GUL-2080: an inherited GIT_DIR made fixture repos write into the real checkout.
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
             "GIT_NAMESPACE", "GIT_PREFIX", "GIT_CONFIG", "GIT_CONFIG_GLOBAL"):
    os.environ.pop(_var, None)

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import test_engine  # noqa: E402  (the offline board + fake gh of the engine suite)

# A work order for a repo whose base branch is `master`, not `main`.
BASE_SPEC = """# Spec

People read this part.

```json
{"repo": "gulasz101/homelab-2nd", "base": "master", "kind": "tests",
 "allowedPaths": ["src/**", "tests/**"],
 "acs": [{"id": "AC-1", "text": "the new behaviour is tested", "check": "bash tests/ac.sh"}],
 "maxDiffLines": 100}
```
"""

# test_engine's fake `gh`, with one deliberate difference: the compare answers as a
# `master` repo would. `m` is a commit of master and main does not contain it, so
# `m...main` is "behind" while `m...master` is "ahead".
GH = r"""#!%(py)s
import json, os, sys
a = sys.argv[1:]
with open(%(log)r, "a") as fh:
    fh.write(json.dumps({"argv": a, "token": os.environ.get("GH_TOKEN", "")}) + "\n")
files = json.loads(os.environ.get("FAKE_GH_FILES", '["README.md"]'))
if a[:2] == ["pr", "checks"]:
    print(json.dumps([{"name": "check", "state": os.environ.get("FAKE_GH_CHECK", "SUCCESS")}])); sys.exit(0)
if a[:1] == ["api"] and a[1:3] == ["-X", "PUT"]:
    rc = int(os.environ.get("FAKE_GH_UPD_RC", "0"))
    if rc:
        sys.stderr.write("HTTP 422: merge conflict\n")
    else:
        print(json.dumps({"message": "Updating pull request branch."}))
    sys.exit(rc)
if a[:1] == ["api"] and "/contents/" in a[1]:
    # GUL-2254: the gate reads the repo's neverPaths at the PR's base commit.
    import base64
    with open(%(never)r, "rb") as fh:
        print(json.dumps({"content": base64.b64encode(fh.read()).decode()})); sys.exit(0)
if a[:1] == ["api"] and "/commits/" in a[1]:
    parents = json.loads(os.environ.get("FAKE_GH_PARENTS", "[]"))
    print(json.dumps({"parents": [{"sha": x} for x in parents]})); sys.exit(0)
if a[:1] == ["api"] and "/compare/" in a[1]:
    branch = a[1].rsplit("...", 1)[-1]
    print(json.dumps({"status": "ahead" if branch == os.environ.get("FAKE_GH_BASE", "master")
                      else "behind"}))
    sys.exit(0)
if a[:2] == ["pr", "view"] and "headRefOid,baseRefOid,additions,deletions,files,mergeable,isDraft" in a:
    print(json.dumps({"headRefOid": "h" * 40, "baseRefOid": "b" * 40, "additions": 3,
                      "deletions": 1, "mergeable": "MERGEABLE", "isDraft": False,
                      "files": [{"path": f, "changeType": "MODIFIED"} for f in files]}))
    sys.exit(0)
if a[:2] == ["pr", "view"]:
    # the PR's own base branch, so a fix may read either the order state or the PR view:
    # both say `master`, and neither says `main`.
    print(json.dumps({"state": "OPEN", "mergedAt": None, "mergeCommit": None,
                      "baseRefName": os.environ.get("FAKE_GH_BASE", "master"),
                      "headRefOid": os.environ.get("FAKE_GH_HEAD", "h" * 40),
                      "mergeStateStatus": os.environ.get("FAKE_GH_MSS", "CLEAN")}))
    sys.exit(0)
if a[:2] == ["pr", "comment"]:
    sys.exit(0)
if a[:2] == ["pr", "merge"]:
    rc = int(os.environ.get("FAKE_GH_MERGE_RC", "0"))
    if rc:
        sys.stderr.write("GraphQL: Repository rule violations found\n")
    sys.exit(rc)
sys.stderr.write("fake gh: no route %%r\n" %% (a,)); sys.exit(1)
"""


class CatchUpBase(test_engine.EngineCase):
    """AC-1, through the offline fake Paperclip board of test_engine.py.

    The helpers live on `TickFlow`, which also carries that suite's tests; inherit
    `EngineCase` (no tests) and borrow the two helpers, so this check runs one case.
    """

    app_env = test_engine.TickFlow.app_env
    gh_calls = test_engine.TickFlow.gh_calls

    def setUp(self):
        super().setUp()
        # The repo's own base branch: `master`, at the same commit as `main` (a fork
        # that never used `main`). The engine must fetch and cut from it.
        test_engine.sh_git("push", "-q", "origin", "main:master", cwd=self.clone)

    def install_gh(self):
        """The fake `gh` above, and a clean call log: only catch-up calls are judged."""
        with open(self.gh, "w") as fh:
            fh.write(GH % {"py": sys.executable, "log": self.gh_log,
                           "never": test_engine.NEVER_PATHS_JSON})
        os.chmod(self.gh, 0o755)
        if os.path.exists(self.gh_log):
            os.remove(self.gh_log)

    def master_gate_order(self, number, **cfg):
        """test_engine.gate_order, for a work order cut from `master`."""
        self.write_config(**cfg)
        self.start(number, "Base master", spec_body=BASE_SPEC)
        self.tick()
        st = self.load("GUL-%d" % number)
        self.assertEqual(st["base"], "master", "the fixture order must run on master")
        st.update({"phase": "gate", "pr": {"number": 12, "url": "https://github.com/x/y/pull/12",
                                          "head": "h" * 40}})
        st["stages"].append({"stage": "review", "identifier": "GUL-990", "result": "pass"})
        with open(os.path.join(self.state, "GUL-%d.json" % number), "w") as fh:
            json.dump(st, fh)
        self.install_gh()
        self.app_key = os.path.join(self.tmp, "app.pem")
        subprocess.run(["openssl", "genrsa", "-out", self.app_key, "2048"], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return "GUL-%d" % number

    def compare_calls(self):
        return [c["argv"][1] for c in self.gh_calls()
                if c["argv"][:1] == ["api"] and "/compare/" in c["argv"][1]]

    def test_catch_up_accepts_an_update_of_the_order_base_branch(self):
        wo = self.master_gate_order(9101, autoMerge=True, githubApp={"appId": 5893473})
        # the App's merge is refused: the branch is behind the base branch
        self.tick(**self.app_env(FAKE_GH_MERGE_RC="1"))
        st = self.load(wo)
        self.assertEqual(st["phase"], "awaiting_merge", self.last_err)
        # next tick: GitHub says BEHIND -> the engine asks for "Update branch"
        self.tick(**self.app_env(FAKE_GH_MSS="BEHIND"))
        st = self.load(wo)
        self.assertEqual((st["catchUp"].get("pending") or {}).get("from"), "h" * 40,
                         "the engine did not ask GitHub to update the branch: %r" % (st["catchUp"],))
        # the new head is the checked head + one commit of master
        new = "n" * 40
        shape = dict(FAKE_GH_HEAD=new, FAKE_GH_MSS="BLOCKED",
                     FAKE_GH_PARENTS=json.dumps(["h" * 40, "m" * 40]))
        self.tick(**self.app_env(**shape))
        st = self.load(wo)
        compares = self.compare_calls()
        self.assertTrue(compares,
                        "the catch-up shape check must compare the merged commit with the base branch")
        wrong = [p for p in compares if not p.endswith("...master")]
        self.assertEqual(wrong, [],
                         "catch-up must compare against the order's own base `master`, not `main`: %s"
                         % ", ".join(compares))
        self.assertNotIn("gaveUp", st["catchUp"],
                         "a correct update of `master` must not be refused: %r" % (st["catchUp"],))
        self.assertEqual(st["catchUp"]["count"], 1,
                         "the update was not accepted: %r" % (st["catchUp"],))
        self.assertTrue(st["gate"]["autoMerge"]["merged"], st["gate"])
        self.assertEqual(st["pr"]["head"], new)


if __name__ == "__main__":
    unittest.main(verbosity=2)
