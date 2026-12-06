#!/usr/bin/env python3
"""GUL-2864: a PR that conflicts with its base gets one conflict round, not a stall.

GitHub never builds a merge ref for a CONFLICTING PR, so the check run named
`check` never starts. `check-gate` then fails with "no check run named 'check'"
plus "PR is CONFLICTING with its base", the engine used to stall the order and a
person had to merge the base by hand. The factory now spends one conflict round:
it merges the order's own base into the worktree locally (markers and all), opens
a [conflict] Builder issue on that worktree, and when the Builder resolves it the
engine judges the resolution, pushes exactly one merge commit and goes back to
review. A second conflict, a frozen-test conflict, a spent limit, a different
gate reason or a failed round still stalls, with a plain reason and nothing
half-merged left behind.

What this file pins, so the fix and the test agree on names:

  * engine.json `maxConflictRounds` (default 1 in the shipped config);
  * order state `st["conflict"]["count"]` and phase `"conflict"` while a round
    is open (the round is a stage: it has a row in `st["stages"]`);
  * the round's issue title starts `[conflict] ` (a stage_title of the stage
    named `conflict`) and its assignee is the configured green/Builder agent;
  * at round start the engine merges the order's own base into the work order's
    worktree (a real `git merge`, markers left for the Builder) and pushes
    nothing; a refused round leaves the worktree back on the checked head.

Driven through agents/factory/engine.py against the offline fake board, fake `gh`
and throw-away repos of agents/factory/tests/test_engine.py. Everything lives
under a temporary directory: no HOME, host or username is read or compared, so
the Air and CI give the same answer.

    python3 agents/factory/tests/test_conflict_round.py      (stdlib only)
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
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import test_engine  # noqa: E402  (the offline board, fake server and repo fixtures)

FAKE = test_engine.FAKE

# The fake `gh` of a CONFLICTING PR. `gh pr checks` reports nothing at all: a
# CONFLICTING PR gets no merge ref, so GitHub never starts the `check` workflow.
# FAKE_GH_CHECK=FAILURE turns it into an ordinary CI failure (another gate reason).
CONFLICT_GH = r"""#!%(py)s
import json, os, sys
a = sys.argv[1:]
with open(%(log)r, "a") as fh:
    fh.write(json.dumps({"argv": a, "token": os.environ.get("GH_TOKEN", "")}) + "\n")
files = json.loads(os.environ.get("FAKE_GH_FILES", '["docs/thing.md"]'))
mergeable = os.environ.get("FAKE_GH_MERGEABLE", "CONFLICTING")
if a[:2] == ["pr", "checks"]:
    state = os.environ.get("FAKE_GH_CHECK", "none")
    if state == "none":
        sys.stderr.write("no checks reported on the 'x' branch\n")
        sys.exit(1)
    print(json.dumps([{"name": "check", "state": state}]))
    sys.exit(0)
if a[:1] == ["api"] and "/contents/" in a[1]:
    import base64
    with open(%(never)r, "rb") as fh:
        print(json.dumps({"content": base64.b64encode(fh.read()).decode()}))
    sys.exit(0)
if a[:2] == ["pr", "view"]:
    fields = a[a.index("--json") + 1] if "--json" in a else ""
    head = os.environ.get("FAKE_GH_HEAD", "h" * 40)
    if "additions" in fields:
        print(json.dumps({"headRefOid": head, "baseRefOid": "b" * 40, "additions": 3,
                          "deletions": 1, "mergeable": mergeable, "isDraft": False,
                          "files": [{"path": f, "changeType": "MODIFIED"} for f in files]}))
        sys.exit(0)
    print(json.dumps({"state": "OPEN", "mergedAt": None, "mergeCommit": None,
                      "mergeable": mergeable, "baseRefName": "main",
                      "headRefOid": head,
                      "mergeStateStatus": "DIRTY" if mergeable == "CONFLICTING" else "CLEAN"}))
    sys.exit(0)
if a[:2] == ["pr", "comment"]:
    sys.exit(0)
if a[:2] == ["pr", "merge"]:
    rc = int(os.environ.get("FAKE_GH_MERGE_RC", "0"))
    if rc:
        sys.stderr.write("GraphQL: Repository rule violations found\n")
    sys.exit(rc)
sys.stderr.write("fake gh: no route for these args\n")
sys.exit(1)
"""

CONFLICT = "docs/thing.md"


class ConflictCase(test_engine.EngineCase):
    """The fixtures of test_engine.py plus a real conflicting branch and base."""

    app_env = test_engine.TickFlow.app_env
    gh_calls = test_engine.TickFlow.gh_calls

    def install_gh(self):
        with open(self.gh, "w") as fh:
            fh.write(CONFLICT_GH % {"py": sys.executable, "log": self.gh_log,
                                    "never": test_engine.NEVER_PATHS_JSON})
        os.chmod(self.gh, 0o755)
        if os.path.exists(self.gh_log):
            os.remove(self.gh_log)

    def git(self, cwd, *args):
        return subprocess.run(["git"] + list(test_engine.GIT_IDENT) + list(args), cwd=cwd,
                              env=dict(os.environ, **test_engine.GIT_ENV),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def rev(self, cwd, ref="HEAD"):
        return self.git(cwd, "rev-parse", ref).stdout.strip()

    def remote_rev(self, branch):
        return self.git(self.origin, "rev-parse", "refs/heads/" + branch).stdout.strip()

    def write_file(self, cwd, path, text):
        full = os.path.join(cwd, path)
        os.makedirs(os.path.dirname(full) or cwd, exist_ok=True)
        with open(full, "w") as fh:
            fh.write(text)

    def commit_file(self, cwd, path, text, message, extra=()):
        self.write_file(cwd, path, text)
        for other, other_text in extra:
            self.write_file(cwd, other, other_text)
        proc = self.git(cwd, "add", "-A")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.git(cwd, "commit", "-qm", message)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return self.rev(cwd)

    def save_state(self, wo, st):
        with open(os.path.join(self.state, wo + ".json"), "w") as fh:
            json.dump(st, fh)

    def conflict_order(self, number, path=CONFLICT, branch_text="branch side\n",
                       base_text="base side\n", extra=(), **cfg):
        """An order at the gate on a PR that conflicts with a base that moved past it.

        The branch carries one commit (the change the stages passed); `origin/main`
        then moves with a different change to the same file. Returns
        (work order, worktree, branch, branch head, new base head).
        """
        self.install_gh()
        cfg.setdefault("gateCiWaitMinutes", 0)
        self.write_config(autoMerge=True, githubApp={"appId": 5893473}, **cfg)
        self.start(number, "Conflict round")
        self.tick()
        wo = "GUL-%d" % number
        st = self.load(wo)
        wt, branch = st["worktree"], st["branch"]
        head = self.commit_file(wt, path, branch_text, "branch: the change", extra=extra)
        pushed = self.git(wt, "push", "-q", "origin", branch)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        # the base moves after the stages checked the branch
        side = os.path.join(self.tmp, "base-%d" % number)
        self.git(self.tmp, "clone", "-q", self.origin, side)
        base = self.commit_file(side, path, base_text, "main: the other change")
        moved = self.git(side, "push", "-q", "origin", "main")
        self.assertEqual(moved.returncode, 0, moved.stderr)
        st.update({"phase": "gate",
                   "pr": {"number": 12, "url": "https://github.com/x/y/pull/12", "head": head}})
        st["stages"] = [{"stage": "review", "round": st["round"], "attempt": 1,
                         "identifier": "GUL-990", "result": "pass"}]
        self.save_state(wo, st)
        self.app_key = os.path.join(self.tmp, "app.pem")
        subprocess.run(["openssl", "genrsa", "-out", self.app_key, "2048"], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return wo, wt, branch, head, base

    def conflict_issues(self):
        return [i for i in FAKE.issues.values()
                if (i.get("title") or "").startswith("[conflict]")]

    def stage_issues(self, tag):
        return [i for i in FAKE.issues.values() if (i.get("title") or "").startswith("[%s]" % tag)]

    def open_conflict_round(self, number, **kw):
        """Start an order, run one tick, return (wo, wt, branch, head, base) with the
        round open. Asserts the round started so a later case tests the judge, not the
        round itself."""
        wo, wt, branch, head, base = self.conflict_order(number, **kw)
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "conflict",
                         "the CONFLICTING gate did not start a conflict round: %r"
                         % (st.get("stallReason") or st["phase"],))
        return wo, wt, branch, head, base

    def finish_merge(self, wt, text, extra=()):
        """The Builder's resolution: write the file, stage it, commit the merge."""
        self.write_file(wt, CONFLICT, text)
        for other, other_text in extra:
            self.write_file(wt, other, other_text)
        self.assertEqual(self.git(wt, "add", "-A").returncode, 0)
        proc = self.git(wt, "commit", "-qm", "resolve the conflict")
        self.assertEqual(proc.returncode, 0, "the fixture could not commit the merge: %s"
                         % proc.stderr)
        return self.rev(wt)

    def close_issue(self, issue_id):
        FAKE.issues[issue_id]["status"] = "in_review"
        FAKE.issues[issue_id]["updatedAt"] = test_engine.now()

    def assert_clean_branch(self, wt, branch, head):
        """Nothing half-merged: the branch is back on the head the stages checked, no
        merge in progress, no conflict markers, nothing pushed."""
        self.assertEqual(self.remote_rev(branch), head,
                         "a refused conflict round must not push anything")
        self.assertEqual(self.rev(wt), head, "the worktree must be back on the checked head")
        self.assertEqual(self.git(wt, "status", "--porcelain").stdout.strip(), "",
                         "the worktree must not be left half-merged")
        merge_head = self.git(wt, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")
        self.assertNotEqual(merge_head.returncode, 0, "a merge is still in progress")
        for dirpath, _dirs, names in os.walk(wt):
            if ".git" in dirpath.split(os.sep):
                continue
            for name in names:
                with open(os.path.join(dirpath, name), errors="replace") as fh:
                    text = fh.read()
                self.assertNotIn("<<<<<<<", text,
                                 "conflict markers left in %s" % os.path.join(dirpath, name))


class ConflictRound(ConflictCase):
    """AC-1: the gate fails only because the PR is CONFLICTING -> one conflict round."""

    def test_conflict_round_starts_on_the_orders_own_base(self):
        wo, wt, branch, head, base = self.conflict_order(3101)
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertNotEqual(st["phase"], "stalled",
                            "a CONFLICTING PR must not stall the order: %r"
                            % (st.get("stallReason"),))
        self.assertEqual(st["phase"], "conflict", "no conflict round was opened: %r" % (st,))
        self.assertEqual((st.get("conflict") or {}).get("count"), 1,
                         "the round was not recorded: %r" % (st.get("conflict"),))
        # a [conflict] Builder issue, on the worktree, for the builder agent
        issues = self.conflict_issues()
        self.assertEqual(len(issues), 1, "want exactly one [conflict] issue, got %r"
                         % ([i.get("title") for i in FAKE.issues.values()],))
        issue = issues[0]
        self.assertEqual(issue.get("parentId"), FAKE.by_ident(wo)["id"])
        self.assertEqual(issue.get("assigneeAgentId"), test_engine.AGENTS["green"],
                         "the conflict round is Builder work")
        description = issue.get("description") or ""
        self.assertIn(CONFLICT, description, "the brief must name the conflicted path")
        self.assertIn("main", description, "the brief must name the base that was merged")
        # the engine merged the base locally: markers in the worktree, MERGE_HEAD at the
        # new base tip, and nothing pushed
        self.assertEqual(self.remote_rev(branch), head,
                         "a half-merged branch must never be pushed")
        self.assertEqual(self.rev(wt, "MERGE_HEAD"), base,
                         "the worktree does not hold the engine's merge of the base")
        with open(os.path.join(wt, CONFLICT)) as fh:
            text = fh.read()
        self.assertIn("<<<<<<<", text, "the conflicted file must carry git's markers")
        self.assertIn(">>>>>>>", text)
        self.assert_no_blocked_stage_issue()


class ConflictJudge(ConflictCase):
    """AC-2: the judge refuses markers and edited frozen tests; a clean resolution is
    pushed as one merge commit and the order goes back to review."""

    def test_clean_resolution_pushes_one_merge_commit_and_returns_to_review(self):
        wo, wt, branch, head, base = self.open_conflict_round(3201)
        issue = self.conflict_issues()[0]
        merge = self.finish_merge(wt, "resolved\n")
        self.close_issue(issue["id"])
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertNotEqual(st["phase"], "stalled", "a clean resolution must not stall: %r"
                            % (st.get("stallReason"),))
        self.assertEqual(st["phase"], "review", "the order must go back to review: %r" % (st,))
        pushed = self.remote_rev(branch)
        self.assertEqual(pushed, merge, "the resolved merge was not pushed")
        parents = self.git(self.origin, "rev-list", "--parents", "-n", "1", pushed).stdout.split()[1:]
        self.assertEqual(parents, [head, base],
                         "the push must be one merge commit of the checked head and the base")
        # head..pushed holds exactly the base tip and the merge itself: a merge line
        # makes the count 2, and the round may not pile a fixup commit on top of it.
        self.assertEqual(self.git(self.origin, "rev-list", "--count",
                                  "%s..%s" % (head, pushed)).stdout.strip(), "2",
                         "the round must add nothing beyond the engine's merge of the base")
        self.assertEqual(st["pr"]["head"], pushed, "the PR head must move to the merge commit")
        self.assertEqual(st.get("conflict", {}).get("count"), 1)
        self.assertTrue(self.stage_issues("review"), "no review stage was opened again")
        self.assertEqual(self.git(wt, "status", "--porcelain").stdout.strip(), "")
        self.assert_no_blocked_stage_issue()

    def test_leftover_markers_are_refused(self):
        wo, wt, branch, head, base = self.open_conflict_round(3202)
        issue = self.conflict_issues()[0]
        self.write_file(wt, CONFLICT, "resolved\n<<<<<<< HEAD\nbranch side\n=======\nbase side\n>>>>>>> main\n")
        self.assertEqual(self.git(wt, "add", "-A").returncode, 0)
        self.assertEqual(self.git(wt, "commit", "-qm", "resolve, markers left").returncode, 0)
        self.close_issue(issue["id"])
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "stalled", "leftover markers must stall the order")
        reason = st.get("stallReason") or ""
        self.assertIn("marker", reason.lower(), "the stall reason must name the markers: %r" % reason)
        self.assert_clean_branch(wt, branch, head)

    def test_an_edited_frozen_test_is_refused(self):
        wo, wt, branch, head, base = self.conflict_order(
            3203, extra=[("tests/frozen.sh", "frozen\n")])
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assertEqual(self.load(wo)["phase"], "conflict")
        issue = self.conflict_issues()[0]
        # the Builder resolves the merge, and quietly edits a frozen test path too
        merge = self.finish_merge(wt, "resolved\n", extra=[("tests/frozen.sh", "loosened\n")])
        self.assertNotEqual(merge, head)
        self.close_issue(issue["id"])
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "stalled", "an edited frozen test must stall the order")
        reason = st.get("stallReason") or ""
        self.assertIn("tests/frozen.sh", reason,
                      "the stall reason must name the edited frozen test: %r" % reason)
        self.assert_clean_branch(wt, branch, head)


class ConflictStalls(ConflictCase):
    """AC-3: every other path stalls with a plain reason and leaves nothing half-merged."""

    def test_a_frozen_test_conflict_stalls(self):
        wo, wt, branch, head, base = self.conflict_order(
            3301, path="tests/frozen.sh", branch_text="branch side\n", base_text="base side\n")
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "stalled", "a conflict in a frozen test must stall")
        reason = st.get("stallReason") or ""
        self.assertIn("tests/frozen.sh", reason,
                      "the stall reason must name the frozen test: %r" % reason)
        self.assertEqual(self.conflict_issues(), [],
                         "no round may be opened for a frozen-test conflict")
        self.assert_clean_branch(wt, branch, head)

    def test_a_spent_round_limit_stalls(self):
        wo, wt, branch, head, base = self.conflict_order(3302)
        st = self.load(wo)
        st["conflict"] = {"count": 1, "rounds": [{"base": base, "at": test_engine.now()}]}
        self.save_state(wo, st)
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "stalled", "a second conflict must out-spend the limit")
        reason = st.get("stallReason") or ""
        self.assertIn("conflict", reason.lower(),
                      "the stall reason must say the conflict round is spent: %r" % reason)
        self.assertEqual(self.conflict_issues(), [], "no second round may be opened")
        self.assert_clean_branch(wt, branch, head)

    def test_max_conflict_rounds_zero_stalls(self):
        wo, wt, branch, head, base = self.conflict_order(3303, maxConflictRounds=0)
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "stalled", "maxConflictRounds 0 must never open a round")
        self.assertEqual(self.conflict_issues(), [])
        self.assert_clean_branch(wt, branch, head)

    def test_another_gate_reason_stalls_without_a_round(self):
        wo, wt, branch, head, base = self.conflict_order(3304)
        rc, out = self.tick(**self.app_env(FAKE_GH_CHECK="FAILURE"))
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "stalled",
                         "a failing check is not a conflict and must stall")
        reason = st.get("stallReason") or ""
        self.assertIn("check run is not SUCCESS", reason,
                      "the stall must carry the gate's own reason: %r" % reason)
        self.assertEqual(self.conflict_issues(), [])
        self.assert_clean_branch(wt, branch, head)

    def test_a_failed_round_stalls_and_leaves_nothing_half_merged(self):
        wo, wt, branch, head, base = self.open_conflict_round(3305)
        issue = self.conflict_issues()[0]
        # the resolution keeps the markers: the round fails
        self.write_file(wt, CONFLICT, "<<<<<<< HEAD\nbranch side\n=======\nbase side\n>>>>>>> main\n")
        self.assertEqual(self.git(wt, "add", "-A").returncode, 0)
        self.assertEqual(self.git(wt, "commit", "-qm", "not resolved").returncode, 0)
        self.close_issue(issue["id"])
        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "stalled")
        self.assertTrue(st.get("stallReason"))
        self.assert_clean_branch(wt, branch, head)


class ConflictDocs(unittest.TestCase):
    """AC-4: ENGINE.md and engine.json document the conflict round rule."""

    def test_the_docs_and_the_config_document_the_conflict_round(self):
        with open(os.path.join(ROOT, "agents/factory/ENGINE.md")) as fh:
            doc = fh.read()
        low = doc.lower()
        self.assertIn("conflict round", low, "ENGINE.md must name the conflict round")
        self.assertIn("maxconflictrounds", low, "ENGINE.md must document maxConflictRounds")
        self.assertIn("[conflict]", low, "ENGINE.md must document the [conflict] issue")
        self.assertIn("conflicting", low, "ENGINE.md must say the PR is CONFLICTING")
        self.assertIn("marker", low, "ENGINE.md must say leftover markers are refused")
        self.assertIn("frozen", low, "ENGINE.md must say frozen tests are refused")
        self.assertIn("stall", low, "ENGINE.md must say what still stalls")
        with open(os.path.join(ROOT, "agents/factory/engine.json")) as fh:
            cfg = json.load(fh)
        self.assertIsInstance(cfg.get("maxConflictRounds"), int,
                              "engine.json must carry maxConflictRounds")
        self.assertEqual(cfg["maxConflictRounds"], 1,
                         "the rule is ONE conflict round by default")


if __name__ == "__main__":
    unittest.main(verbosity=2)
