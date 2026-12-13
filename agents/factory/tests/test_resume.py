#!/usr/bin/env python3
"""GUL-2645 (re-filed GUL-2614): a fixed spec resumes the same work order.

Today `pickup()` skips every `in_review` work order that already has a state file,
so a stalled order whose spec a person fixed can never run again: the PM re-files
it under a new number (GUL-2530 -> GUL-2531, GUL-2583 -> GUL-2601). The contract
this file pins down is the "resume" section of agents/factory/ENGINE.md:

    AC-1  a work order stalled at the baseline resumes on a newly accepted spec
          revision with the same GUL number, state file and branch, keeps the old
          frozen spec, and stops after maxResumes
    AC-2  a work order stalled mid-flight without a PR resumes on its branch: old
          stage issues closed as superseded, leftovers stashed, fresh attempts and
          stall ladder, librarian skipped when docs-ready covers the inventory, red
          briefed on the existing red commit, baseline checked on baseSha
    AC-3  no resume for active or finished orders, stale or agent-accepted cards;
          one refusal comment per revision for an open PR, a changed repo or base,
          or a spec that fails lint; orders without a state file start as before
    AC-4  ENGINE.md documents the resume, and a stalled order's stall issue and
          unblock note tell the owner how to resume it
    AC-5  a stalled order carrying an expired `stale_target` card (Paperclip keeps
          `resolvedByAgentId` and repoints the target at the new revision) plus a
          human accept on that revision resumes, with one resume comment (GUL-3022)
    AC-6  an agent-accepted card on the new revision still blocks the resume, even
          when a person accepted the same revision, and nothing is commented
    AC-7  ENGINE.md's resume gate row names the expired card and no longer says a
          stale card is passed over in silence

The names these cases assert are the resume's observable contract, so the engine and
ENGINE.md must use them:

  config     `maxResumes` (the cap on resumes per work order)
  state      `resumes`: a list of `{"fromRevision": ..., "toRevision": ...}` entries
  state      `phase`: `stalled`; the old `specRevisionId` moves to the new revision
  spec file  `<WO>.spec.md` follows the new revision, the old one is kept as
             `<WO>.spec.<oldRevisionId>.md`
  stage rows `result: "superseded"` for attempts of the previous revision; the
             superseded comment names the new revision
  red brief  opens with `## Resumed on a new spec revision` and names the red
             commit already on the branch (first 12 characters of its sha)
  refusals   one comment per refused revision, naming `re-file`, or the changed
             `base`/`repo`, or the reason the spec failed lint
  stall text the `[stall]` issue and the unblock `action` name the `spec-gate` card
             and `in_review`, so the owner can resume without re-filing
  dry tick   a resume is reported per order as `would-resume` and writes nothing

Each class drives agents/factory/engine.py through the offline fake board of
test_engine.py (same fixtures, no network). Everything runs under a temporary
directory: no HOME, host or username is read or compared, so the Air and CI give
the same answer.

    python3 agents/factory/tests/test_resume.py      (stdlib only)
"""

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
import uuid

# GUL-2080: an inherited GIT_DIR made fixture repos write into the real checkout.
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
             "GIT_NAMESPACE", "GIT_PREFIX", "GIT_CONFIG", "GIT_CONFIG_GLOBAL"):
    os.environ.pop(_var, None)

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE_MD = os.path.abspath(os.path.join(HERE, "..", "ENGINE.md"))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import test_engine  # noqa: E402  (the offline board + fixtures of the engine suite)

FAKE = test_engine.FAKE
REPO = test_engine.REPO
COMPANY = test_engine.COMPANY
PROJECT = test_engine.PROJECT
OLD_REV = "rev-spec-1"
NEW_REV = "rev-spec-2"


def spec_text(acs, base="main", repo=REPO, allowed=("src/**", "tests/**")):
    return ('# Spec\n\nPeople read this part.\n\n```json\n'
            '{"repo": "%s", "base": "%s", "kind": "tests",\n'
            ' "allowedPaths": ["src/**", "tests/**"], "maxDiffLines": 100,\n'
            ' "acs": %s}\n```\n' % (repo, base, json.dumps(acs, indent=1)))


def ac(number, check, text="the new behaviour is covered"):
    return {"id": "AC-%d" % number, "text": text, "check": check}


def needs_script(script, number=1):
    """An AC that fails on the base tree (the script is not there yet)."""
    return spec_text([ac(number, "bash %s" % script)])


DOCS = [{"library": "react", "versions": [{"status": "completed", "ref": {"version": "18.0.0"}}]}]


def sh_git_with_identity(*args, cwd=None):
    """test_engine.sh_git, with the identity on the command line.

    The fixture repos are throw-away; nothing here is a commit to the checkout. A run
    whose `git` comes from a wrapper that strips GIT_AUTHOR_* and sets
    `user.useConfigOnly` must still be able to build them, or the check would fail for
    an environment reason instead of a missing resume.
    """
    env = dict(os.environ, **test_engine.GIT_ENV)
    subprocess.run(["git", "-c", "user.name=resume check",
                    "-c", "user.email=test@example.invalid"] + list(args),
                   cwd=cwd, env=env, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)


class ResumeCase(test_engine.EngineCase):
    """Shared fixtures: a work order with a state file, a branch and a spec revision."""

    def setUp(self):
        test_engine.sh_git = sh_git_with_identity
        super().setUp()
        self.write_config(autoPickup=True, companyId=COMPANY, maxResumes=2,
                          stages=self.stage_agents(),
                          repos={REPO: {"clone": self.clone, "worktrees": self.worktrees,
                                        "projectId": PROJECT,
                                        "neverPaths": test_engine.NEVER_PATHS_REL}})
        FAKE.agents[test_engine.INVESTIGATOR] = {"id": test_engine.INVESTIGATOR,
                                                "status": "idle"}

    @staticmethod
    def stage_agents():
        stages = {s: {"agentId": test_engine.AGENTS[s], "lodge": test_engine.LODGE[s]}
                  for s in test_engine.AGENTS}
        stages["investigate"] = {"agentId": test_engine.INVESTIGATOR, "lodge": "investigator"}
        return stages

    # -- fake board helpers -------------------------------------------------
    def card(self, wid, rev, outcome="accepted", user="user-1", agent=None, key="spec-gate:x"):
        """A spec-gate card on the fake board (only a human accept counts)."""
        FAKE.interactions.setdefault(wid, []).append({
            "id": str(uuid.uuid4()), "kind": "request_confirmation", "idempotencyKey": key,
            "status": "resolved", "result": {"version": 1, "outcome": outcome},
            "resolvedByUserId": user, "resolvedByAgentId": agent,
            "payload": {"target": {"type": "issue_document", "key": "spec", "revisionId": rev}}})

    def in_review(self, number, title, body, rev=NEW_REV, card=True):
        """A work order in `in_review` whose spec document is revision `rev`."""
        wid = FAKE.add_work_order(number, title, body)
        FAKE.issues[wid]["status"] = "in_review"
        FAKE.documents[(wid, "spec")] = {"body": body, "latestRevisionId": rev}
        if card:
            self.card(wid, rev)
        return wid

    def new_revision(self, wid, body, rev):
        """A new, human-accepted `spec` revision on an existing work order."""
        FAKE.documents[(wid, "spec")] = {"body": body, "latestRevisionId": rev}
        self.card(wid, rev)

    def wid(self, number):
        return FAKE.by_ident("GUL-%d" % number)["id"]

    def comments_on(self, issue_id):
        return [body for iid, body in FAKE.comments if iid == issue_id]

    def stage_posts(self, wid):
        return [r[2] for r in FAKE.stage_issue_posts() if r[2].get("parentId") == wid]

    def resume_comments(self, wid):
        return [c for c in self.comments_on(wid) if "resumed this work order" in c]

    def doc_writes(self, key):
        return [r for r in FAKE.mutating()
                if r[1].endswith("/documents/" + key)]

    # -- git helpers -------------------------------------------------------
    def make_worktree(self, branch, start="main"):
        path = os.path.join(self.worktrees, branch)
        os.makedirs(self.worktrees, exist_ok=True)
        test_engine.sh_git("worktree", "add", "-q", "-b", branch, path, start,
                           cwd=self.clone)
        return path

    def commit_files(self, worktree, files, message):
        for rel, text in files.items():
            path = os.path.join(worktree, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            if rel.endswith(".sh"):
                os.chmod(path, 0o755)
        test_engine.sh_git("add", "-A", cwd=worktree)
        test_engine.sh_git("commit", "-qm", message, cwd=worktree)
        return test_engine.git_out("-C", worktree, "rev-parse", "HEAD")

    def commit_main(self, files, tag):
        """A commit on `main` (the base tree the engine cuts and checks) in the clone."""
        wt = os.path.join(self.tmp, "base-" + tag)
        test_engine.sh_git("worktree", "add", "-q", "--detach", wt, "main", cwd=self.clone)
        sha = self.commit_files(wt, files, "base fixture " + tag)
        test_engine.sh_git("worktree", "remove", wt, cwd=self.clone)
        return sha

    def main_sha(self):
        return test_engine.git_out("-C", self.clone, "rev-parse", "main")

    def stash_list(self, worktree):
        return [ln for ln in test_engine.git_out("-C", worktree, "stash", "list").splitlines()
                if ln.strip()]

    # -- state file --------------------------------------------------------
    def write_state(self, number, title, body, *, branch, worktree, base_sha,
                    rev=OLD_REV, phase="stalled", **over):
        wo = "GUL-%d" % number
        os.makedirs(self.state, exist_ok=True)
        spec_file = os.path.join(self.state, wo + ".spec.md")
        with open(spec_file, "w", encoding="utf-8") as fh:
            fh.write(body)
        st = {"version": 1, "workOrder": wo, "workOrderId": self.wid(number), "title": title,
              "projectId": PROJECT, "companyId": COMPANY, "priority": "medium",
              "repo": REPO, "base": "main", "baseSha": base_sha, "branch": branch,
              "worktree": worktree, "workspaceId": "ws-" + wo, "specFile": spec_file,
              "specRevisionId": rev, "phase": phase, "round": 1, "docsReady": [],
              "stages": [], "redSha": None, "pr": {"number": 0, "url": "", "head": ""},
              "merge": None, "findings": [], "blockingConfirmed": [],
              "stallReason": "SPEC-WRONG: fixture stall", "retained": True,
              "noticeSent": True, "cleanedUp": True,
              "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z"}
        st.update(over)
        with open(os.path.join(self.state, wo + ".json"), "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)
        return st

    def stall_again(self, st, why="the order stalls again in the fixture"):
        st["phase"] = "stalled"
        st["stallReason"] = why
        st["retained"] = True
        st["noticeSent"] = True
        st.pop("notice", None)
        with open(os.path.join(self.state, st["workOrder"] + ".json"), "w",
                  encoding="utf-8") as fh:
            json.dump(st, fh, indent=1)
        return st

    def state_files(self):
        if not os.path.isdir(self.state):
            return []
        return sorted(n for n in os.listdir(self.state) if re.match(r"^GUL-[0-9]+\.json$", n))


# --------------------------------------------------------------------------
# AC-1: stalled at the baseline
# --------------------------------------------------------------------------

class ResumeBaseline(ResumeCase):
    """AC-1: an order stalled before any stage resumes on a new accepted revision."""

    def baseline_order(self, number=601):
        title = "Resume at the baseline"
        old = needs_script("tests/old-ac.sh", 1)
        wid = self.in_review(number, title, old)
        self.new_revision(wid, needs_script("tests/new-ac.sh", 1), NEW_REV)
        branch = "gul-%d-resume-at-the-baseline" % number
        worktree = self.make_worktree(branch)
        st = self.write_state(number, title, old, branch=branch, worktree=worktree,
                             base_sha=self.main_sha())
        return wid, st, branch

    def test_01_dry_tick_plans_a_resume_and_writes_nothing(self):
        wid, st, branch = self.baseline_order()
        with open(os.path.join(self.state, "GUL-601.json"), "rb") as fh:
            raw = fh.read()
        rc, out = self.tick(apply=False)
        self.assertEqual(rc, 0, (out, self.last_err))
        line = self.order_line(out, "GUL-601")
        self.assertEqual(line.get("outcome"), "would-resume",
                         "a dry tick must report would-resume: %r" % (line,))
        self.assertEqual(FAKE.mutating(), [], "a dry tick writes nothing")
        with open(os.path.join(self.state, "GUL-601.json"), "rb") as fh:
            self.assertEqual(fh.read(), raw, "a dry tick leaves the state file alone")

    def test_02_applied_resume_keeps_identity_and_the_old_spec(self):
        wid, st, branch = self.baseline_order()
        with open(st["specFile"], encoding="utf-8") as fh:
            old_body = fh.read()
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-601")
        self.assertEqual(st["specRevisionId"], NEW_REV, "the state follows the new revision")
        self.assertEqual(st["branch"], branch, "the same branch, not a new one")
        self.assertEqual(st["baseSha"], self.main_sha(), "the base commit does not move")
        self.assertEqual(st["workOrder"], "GUL-601", "the same GUL number")
        self.assertEqual(self.state_files(), ["GUL-601.json"], "no new state file appears")
        resumes = st.get("resumes") or []
        self.assertEqual(len(resumes), 1, "the resume is recorded: %r" % (st.get("resumes"),))
        self.assertEqual(resumes[0].get("fromRevision"), OLD_REV)
        self.assertEqual(resumes[0].get("toRevision"), NEW_REV)
        with open(st["specFile"], encoding="utf-8") as fh:
            self.assertNotEqual(fh.read(), old_body, "the frozen spec follows the new revision")
        frozen = os.path.join(self.state, "GUL-601.spec.%s.md" % OLD_REV)
        self.assertTrue(os.path.exists(frozen),
                        "the old frozen spec is kept as %s" % os.path.basename(frozen))
        with open(frozen, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), old_body)
        self.assertEqual(FAKE.by_ident("GUL-601")["status"], "todo")
        self.assertTrue(self.resume_comments(wid),
                        "the work order gets the resume comment: %r" % (self.comments_on(wid),))

        if not self.stage_posts(wid):
            rc, out = self.tick()
            self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-601")
        self.assertIn(st["phase"], ("red", "librarian"), (st.get("stallReason"), self.last_err))
        posts = self.stage_posts(wid)
        self.assertTrue(posts, "a stage issue exists after the resume")
        self.assertTrue(posts[-1]["title"].startswith("[red"),
                        "the resumed order starts at red: %r" % (posts[-1]["title"],))
        self.assertIn("GUL-601", posts[-1]["title"])

    def test_03_resumes_again_then_stops_after_max_resumes(self):
        wid, st, branch = self.baseline_order()
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-601")
        self.assertEqual(st["specRevisionId"], NEW_REV)
        self.assertEqual(len(st.get("resumes") or []), 1)

        # a second accepted revision after a second stall: one more resume
        self.stall_again(st, "green ran out of attempts")
        self.new_revision(wid, needs_script("tests/third-ac.sh", 1), "rev-spec-3")
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-601")
        self.assertEqual(st["specRevisionId"], "rev-spec-3")
        self.assertEqual(len(st.get("resumes") or []), 2,
                         "maxResumes is 2, so a second resume is allowed: %r"
                         % (st.get("resumes"),))

        # a third one is past maxResumes: refused, one comment, no resume
        self.stall_again(st, "still stuck")
        self.new_revision(wid, needs_script("tests/fourth-ac.sh", 1), "rev-spec-4")
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-601")
        self.assertEqual(st["specRevisionId"], "rev-spec-3",
                         "past maxResumes the order does not resume")
        self.assertEqual(len(st.get("resumes") or []), 2)
        refused = [c for c in self.comments_on(wid) if "re-file" in c]
        self.assertEqual(len(refused), 1,
                         "one refusal comment telling the owner to re-file: %r"
                         % (self.comments_on(wid),))
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        refused = [c for c in self.comments_on(wid) if "re-file" in c]
        self.assertEqual(len(refused), 1,
                         "a refused revision is commented once, not on every tick: %r" % (refused,))


# --------------------------------------------------------------------------
# AC-2: stalled mid-flight on a branch
# --------------------------------------------------------------------------

class ResumeMidFlight(ResumeCase):
    """AC-2: an order stalled in green (red commit, no PR) resumes on its branch."""

    def midflight_order(self, number, base_files, red_files, old_ac, new_ac, title=None):
        title = title or "Resume in flight"
        base_sha = self.commit_main(base_files, "base-%d" % number)
        old = spec_text([old_ac])
        wid = self.in_review(number, title, old)
        self.new_revision(wid, spec_text([new_ac]), NEW_REV)
        branch = "gul-%d-resume-in-flight" % number
        worktree = self.make_worktree(branch, start=base_sha)
        red_sha = self.commit_files(worktree, red_files,
                                    "factory(GUL-%d): red" % number)
        # two stage attempts from the previous revision, still open on the board
        green_iid, red_iid = str(uuid.uuid4()), str(uuid.uuid4())
        for iid, ident, stage, status in ((red_iid, "GUL-9001", "red", "todo"),
                                          (green_iid, "GUL-9002", "green", "in_review")):
            FAKE.issues[iid] = {"id": iid, "identifier": ident,
                                "title": "[%s] GUL-%d %s" % (stage, number, title),
                                "status": status, "parentId": wid, "projectId": PROJECT,
                                "companyId": COMPANY, "priority": "medium",
                                "updatedAt": test_engine.now()}
        rows = [
            {"stage": "red", "round": 1, "ladder": 0, "attempt": 1, "issueId": red_iid,
             "identifier": "GUL-9001", "createdAt": "2026-01-01T00:00:00Z",
             "result": "pending", "reasons": [], "fingerprint": None, "sha": red_sha},
            {"stage": "green", "round": 1, "ladder": 0, "attempt": 1, "issueId": green_iid,
             "identifier": "GUL-9002", "createdAt": "2026-01-01T00:00:00Z",
             "result": "pending", "reasons": [], "fingerprint": None, "sha": None},
        ]
        investigations = [
            {"stage": "green", "round": 1, "ladder": 0, "sentence": "green failed",
             "failedRows": [], "verdict": "CODE-WRONG", "identifier": "GUL-9003",
             "cause": "first cause", "advice": "first advice"},
            {"stage": "green", "round": 1, "ladder": 0, "sentence": "green failed again",
             "failedRows": [], "verdict": "CODE-WRONG", "identifier": "GUL-9004",
             "cause": "second cause", "advice": "second advice"},
        ]
        st = self.write_state(
            number, title, old, branch=branch, worktree=worktree, base_sha=base_sha,
            redSha=red_sha, stages=rows, investigations=investigations, ladder=0,
            docsReady=[{"library": "react", "version": "18.0.0", "indexed": True,
                        "note": "indexed: 18.0.0"}])
        with open(os.path.join(worktree, "leftover.txt"), "w", encoding="utf-8") as fh:
            fh.write("uncommitted work from the failed green attempt\n")
        return {"wid": wid, "st": st, "branch": branch, "worktree": worktree,
                "red_sha": red_sha, "base_sha": base_sha, "red_iid": red_iid,
                "green_iid": green_iid}

    def finish_tick(self, number, wid):
        """The tick that resumed the order may leave it `queued`: the next tick continues it."""
        st = self.load("GUL-%d" % number)
        if not self.stage_posts(wid):
            rc, out = self.tick()
            self.assertEqual(rc, 0, (out, self.last_err))
        return self.load("GUL-%d" % number)

    def new_stage_issue(self, wid, stage, before):
        """The board issue created for a `[<stage>]` POST since the ids in `before`.

        `stage_posts()` returns the POST *request* bodies, and the fake board assigns
        `id` only on creation (test_engine.py, the POST handler), so the id a state
        row records has to be read back from FAKE.issues, never from the body
        (GUL-2691: comparing a row's issueId with a request body matched nothing).
        """
        found = [i for i in FAKE.issues.values()
                 if i["id"] not in before and i.get("parentId") == wid
                 and str(i.get("title") or "").startswith("[%s" % stage)]
        self.assertEqual(len(found), 1,
                         "want one new [%s] issue for %s, got %r"
                         % (stage, wid, [(i.get("identifier"), i.get("title"))
                                         for i in found]))
        return found[0]

    def test_01_resume_supersedes_stashes_and_starts_red_with_the_brief(self):
        FAKE.docs = DOCS
        # The acceptance check PASSes on the red-commit tree and is absent at baseSha: an
        # implementation that checks the baseline on the branch head instead of baseSha
        # would stall the order here.
        fx = self.midflight_order(
            611, {"package.json": '{"dependencies": {"react": "^18.0.0"}}\n'},
            {"tests/ac.sh": '#!/usr/bin/env bash\necho "AC-1: PASS"\nexit 0\n'},
            ac(1, "bash tests/ac.sh"), ac(1, "bash tests/ac.sh"))
        before = set(FAKE.issues)
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.finish_tick(611, fx["wid"])
        self.assertEqual(len(st.get("resumes") or []), 1, (st.get("resumes"),))
        self.assertEqual(st["phase"], "red", (st.get("stallReason"), self.last_err))
        self.assertEqual(st["ladder"], 1, "the resume starts a fresh stall ladder")
        self.assertEqual(st["redSha"], fx["red_sha"], "the red commit is kept")
        self.assertEqual(st["branch"], fx["branch"], "the same branch")
        self.assertEqual(st["baseSha"], fx["base_sha"], "the same base")

        # old attempts closed as superseded
        for iid in (fx["red_iid"], fx["green_iid"]):
            self.assertEqual(FAKE.issues[iid]["status"], "cancelled",
                             "the old attempt %s is closed" % iid)
            superseded = [c for c in self.comments_on(iid) if "superseded" in c]
            self.assertTrue(superseded,
                            "the old attempt gets the superseded comment: %r"
                            % (self.comments_on(iid),))
            self.assertIn(NEW_REV, superseded[-1])
        for row in st["stages"]:
            if row["issueId"] in (fx["red_iid"], fx["green_iid"]):
                self.assertEqual(row["result"], "superseded",
                                 "a pending row is superseded, not failed: %r" % (row,))
        # leftovers kept in a stash, never dropped
        self.assertTrue(self.stash_list(fx["worktree"]),
                        "the uncommitted leftovers are stashed")
        # docs-ready covers the inventory: no librarian, no rewritten docs-ready document
        self.assertFalse([p for p in self.stage_posts(fx["wid"])
                          if p["title"].startswith("[librarian")],
                         "the librarian is skipped when docs-ready covers the inventory")
        self.assertEqual(len(self.stage_posts(fx["wid"])), 1,
                         "only the red stage is opened: %r"
                         % ([p["title"] for p in self.stage_posts(fx["wid"])],))
        red = self.stage_posts(fx["wid"])[0]
        self.assertTrue(red["title"].startswith("[red"), red["title"])
        red_issue = self.new_stage_issue(fx["wid"], "red", before)
        desc = red["description"]
        self.assertIn("## Resumed on a new spec revision", desc,
                      "the red brief says the order resumed")
        self.assertIn(fx["red_sha"][:12], desc,
                      "the red brief names the red commit already on the branch")
        row = [r for r in st["stages"] if r.get("issueId") == red_issue["id"]]
        self.assertEqual(len(row), 1,
                         "the new red row records the created issue %r: %r"
                         % (red_issue["identifier"], st["stages"]))
        self.assertEqual(row[0]["attempt"], 1,
                         "fresh attempts after the resume: %r" % (row[0],))
        self.assertEqual(self.doc_writes("docs-ready"), [],
                         "a covering docs-ready document is not rewritten")

    def test_02_baseline_runs_on_the_base_commit_not_the_branch_head(self):
        # The check PASSes at baseSha and FAILs on the red commit on the branch: only a
        # baseline run on baseSha can see the SPEC-WRONG stall.
        fx = self.midflight_order(
            612, {"tests/ac.sh": '#!/usr/bin/env bash\necho "AC-1: PASS"\nexit 0\n'},
            {"tests/ac.sh": '#!/usr/bin/env bash\necho "AC-1: FAIL red"\nexit 1\n'},
            ac(1, "bash tests/ac.sh"), ac(1, "bash tests/ac.sh"))
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.finish_tick(612, fx["wid"])
        self.assertEqual(len(st.get("resumes") or []), 1,
                         "the order did resume, then the baseline refused it: %r"
                         % (st.get("resumes"),))
        self.assertEqual(st["phase"], "stalled", (st.get("stallReason"), self.last_err))
        self.assertIn("SPEC-WRONG", st.get("stallReason") or "")
        self.assertEqual(self.stage_posts(fx["wid"]), [],
                         "a SPEC-WRONG stall opens no stage issue")

    def test_03_the_stall_ladder_restarts_after_the_resume(self):
        fx = self.midflight_order(
            613, {"package.json": '{"dependencies": {"react": "^18.0.0"}}\n'},
            {"tests/ac.sh": '#!/usr/bin/env bash\necho "AC-1: PASS"\nexit 0\n'},
            ac(1, "bash tests/ac.sh"), ac(1, "bash tests/ac.sh"))
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.finish_tick(613, fx["wid"])
        # three failed red attempts after the resume: two investigations happened before it,
        # so counting them would refuse the escalation as a spent ladder.
        for _ in range(3):
            st = self.load("GUL-613")
            attempts = [r for r in st["stages"] if r["stage"] == "red"
                        and (r.get("ladder") or 0) == st["ladder"]]
            self.assertTrue(attempts, "a red attempt is open: %r" % (st["stages"],))
            FAKE.issues[attempts[-1]["issueId"]]["status"] = "cancelled"
            rc, out = self.tick()
            self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-613")
        self.assertEqual(st["phase"], "investigate",
                         "the ladder is not spent by the investigations before the resume: %r"
                         % (st.get("stallReason"),))
        posts = self.stage_posts(fx["wid"])
        self.assertTrue([p["title"] for p in posts if p["title"].startswith("[investigate")],
                        "an investigation is opened: %r" % ([p["title"] for p in posts],))


# --------------------------------------------------------------------------
# AC-3: when there is no resume
# --------------------------------------------------------------------------

class ResumeRefused(ResumeCase):
    """AC-3: the resume conditions are gates, and every refusal is commented once."""

    def stalled_order(self, number, title="Stalled order", body=None, **over):
        body = body or needs_script("tests/ac.sh")
        wid = self.in_review(number, title, body)
        self.new_revision(wid, needs_script("tests/new-ac.sh"), NEW_REV)
        branch = "gul-%d-stalled" % number
        worktree = self.make_worktree(branch)
        st = self.write_state(number, title, body, branch=branch, worktree=worktree,
                             base_sha=self.main_sha(), **over)
        return wid, st

    def assert_no_resume(self, number, wid):
        st = self.load("GUL-%d" % number)
        self.assertEqual(st["specRevisionId"], OLD_REV,
                         "%s must not resume: %r" % (number, st.get("resumes")))
        self.assertFalse(st.get("resumes"), "no resume is recorded: %r" % (st.get("resumes"),))
        self.assertFalse(self.resume_comments(wid),
                         "no resume comment: %r" % (self.comments_on(wid),))
        return st

    def test_01_active_order_is_not_resumed(self):
        body = needs_script("tests/ac.sh")
        wid = self.in_review(621, "Active order", body)
        self.new_revision(wid, needs_script("tests/new-ac.sh"), NEW_REV)
        branch = "gul-621-active"
        worktree = self.make_worktree(branch)
        self.write_state(621, "Active order", body, branch=branch, worktree=worktree,
                         base_sha=self.main_sha(), phase="red")
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assert_no_resume(621, wid)

    def test_02_finished_order_is_not_resumed(self):
        body = needs_script("tests/ac.sh")
        wid = self.in_review(622, "Finished order", body)
        self.new_revision(wid, needs_script("tests/new-ac.sh"), NEW_REV)
        self.write_state(622, "Finished order", body, branch="gul-622-finished",
                         worktree=os.path.join(self.tmp, "gone-622"),
                         base_sha=self.main_sha(), phase="done")
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assert_no_resume(622, wid)

    def test_03_stale_and_agent_accepted_cards_are_not_resumes(self):
        body = needs_script("tests/ac.sh")
        stale = self.in_review(623, "Stale card", body)
        self.new_revision(stale, needs_script("tests/new-ac.sh"), NEW_REV)
        # the only speculative card is for the old revision the state already ran
        FAKE.interactions[stale] = [i for i in FAKE.interactions[stale]
                                    if (i.get("payload") or {}).get("target", {}).get("revisionId")
                                    != NEW_REV]
        self.card(stale, OLD_REV, key="spec-gate:old")
        by_agent = self.in_review(624, "Agent accepted", body)
        FAKE.documents[(by_agent, "spec")] = {"body": needs_script("tests/new-ac.sh"),
                                              "latestRevisionId": NEW_REV}
        self.card(by_agent, NEW_REV, user=None, agent="a-some-agent")
        for n in (623, 624):
            self.write_state(n, "card test", body, branch="gul-%d-card" % n,
                             worktree=os.path.join(self.tmp, "gone-%d" % n),
                             base_sha=self.main_sha())
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        for n, wid in ((623, stale), (624, by_agent)):
            st = self.load("GUL-%d" % n)
            self.assertEqual(st["specRevisionId"], OLD_REV, n)
            self.assertFalse(st.get("resumes"), n)
            self.assertFalse(self.resume_comments(wid), n)
            self.assertFalse(self.comments_on(wid),
                             "silent, as today: %r" % (self.comments_on(wid),))

    def test_04_open_pr_is_refused_once_per_revision(self):
        wid, st = self.stalled_order(625, pr={"number": 12, "url": "u", "head": "h"})
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.assert_no_resume(625, wid)
        refused = [c for c in self.comments_on(wid) if "re-file" in c]
        self.assertEqual(len(refused), 1,
                         "an open PR is refused with a re-file note, once: %r"
                         % (self.comments_on(wid),))
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assertEqual(len([c for c in self.comments_on(wid) if "re-file" in c]), 1,
                         "the same revision is not commented twice")

    def test_05_changed_base_or_repo_is_refused_once_per_revision(self):
        wid, st = self.stalled_order(626)
        FAKE.documents[(wid, "spec")] = {"body": spec_text([ac(1, "bash tests/ac.sh")],
                                                          base="master"),
                                         "latestRevisionId": NEW_REV}
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assert_no_resume(626, wid)
        refused = [c for c in self.comments_on(wid) if re.search(r"base", c, re.I)]
        self.assertEqual(len(refused), 1,
                         "a changed base is refused, once, naming it: %r"
                         % (self.comments_on(wid),))
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assertEqual(len([c for c in self.comments_on(wid)
                              if re.search(r"base", c, re.I)]), 1)

    def test_06_changed_repo_is_refused(self):
        wid, st = self.stalled_order(627)
        FAKE.documents[(wid, "spec")] = {"body": spec_text([ac(1, "bash tests/ac.sh")],
                                                          repo="other/repo"),
                                         "latestRevisionId": NEW_REV}
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assert_no_resume(627, wid)
        refused = [c for c in self.comments_on(wid) if re.search(r"repo", c, re.I)]
        self.assertEqual(len(refused), 1,
                         "a changed repo is refused, once, naming it: %r"
                         % (self.comments_on(wid),))

    def test_07_a_spec_that_fails_lint_is_refused_once_per_revision(self):
        wid, st = self.stalled_order(628)
        FAKE.documents[(wid, "spec")] = {"body": "no fence here\n",
                                         "latestRevisionId": NEW_REV}
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assert_no_resume(628, wid)
        self.assertEqual(len(self.comments_on(wid)), 1,
                         "a spec that fails lint is refused with one comment: %r"
                         % (self.comments_on(wid),))
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assertEqual(len(self.comments_on(wid)), 1,
                         "the same revision is not commented twice")

    def test_08_an_order_without_a_state_file_starts_as_before(self):
        wid = self.in_review(629, "Fresh order", needs_script("tests/ac.sh"))
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assertTrue(os.path.exists(os.path.join(self.state, "GUL-629.json")),
                        "a work order with no state file is started, not resumed")
        st = self.load("GUL-629")
        self.assertEqual(st["phase"], "red", (st.get("stallReason"), self.last_err))
        self.assertFalse(st.get("resumes"), "a start is not a resume")
        self.assertFalse(self.resume_comments(wid))
        self.assertEqual(FAKE.by_ident("GUL-629")["status"], "todo")


# --------------------------------------------------------------------------
# AC-4: the docs and the stall text
# --------------------------------------------------------------------------

class ResumeDocs(ResumeCase):
    """AC-4: ENGINE.md documents the resume and a stall tells the owner the way back."""

    def assert_resume_hint(self, text, where):
        """The owner is told the way back: a spec-gate card, then `in_review`.

        The wording is the engine's; naming the card and the status is the contract.
        """
        self.assertRegex(text or "", r"spec-gate",
                         "%s tells the owner to open a spec-gate card: %r"
                         % (where, (text or "")[:400]))
        self.assertIn("in_review", text or "",
                      "%s says which status resumes the order" % (where,))

    def test_01_engine_md_documents_the_resume(self):
        with open(ENGINE_MD, encoding="utf-8") as fh:
            text = fh.read()
        # A section, not a passing mention: the resume belongs next to the stall ladder.
        heading = re.search(r"^#{2,3}[^\n]*\bresum\w*[^\n]*$", text, re.I | re.M)
        self.assertTrue(heading,
                        "ENGINE.md needs a resume section: %r" % (text[-600:],))
        body = text[heading.end():]
        self.assertIn("maxResumes", body, "the resume section must name maxResumes")
        self.assertIn("superseded", body,
                      "the resume section must name the superseded row result")
        self.assertIn("stalled", body, "the resume section must say which orders resume")
        self.assertIn("spec revision", body.lower(),
                      "the resume section must say a new spec revision resumes the order")

    def test_02_a_stall_names_the_resume_path(self):
        self.start(631, "Stall to learn the resume path")
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-631")
        self.assertEqual(st["phase"], "red", (st.get("stallReason"), self.last_err))
        shutil.rmtree(st["worktree"])  # a stall that wakes the owner, as today
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-631")
        self.assertEqual(st["phase"], "stalled", (st.get("stallReason"), self.last_err))

        wake = [r[2] for r in FAKE.stage_issue_posts()
                if str(r[2].get("title") or "").startswith("[stall]")]
        self.assertTrue(wake, "a stall wakes the owner with one [stall] issue")
        desc = wake[-1]["description"]
        self.assert_resume_hint(desc, "the stall issue")
        self.assertIn("GUL-631", desc, "the stall issue names the work order")

        wid = self.wid(631)
        patches = [r for r in FAKE.mutating()
                   if r[0] == "PATCH" and r[1] == "/pc/api/issues/%s" % wid
                   and isinstance(r[2], dict) and r[2].get("unblockDescriptor")]
        self.assertTrue(patches, "the stalled order carries an unblock note")
        action = patches[-1][2]["unblockDescriptor"].get("action") or ""
        self.assert_resume_hint(action, "the unblock note")
        self.assertLessEqual(len(action), 500, "the action stays under 500 characters")


# --------------------------------------------------------------------------
# AC-5/AC-6: the card set GUL-2984 carried
# --------------------------------------------------------------------------

def expired_card_set(case, wid):
    """The exact cards GUL-2984 carried on spec revision `NEW_REV`.

    Paperclip expires a pending card when the `spec` document moves: it writes
    `status: expired`, `result.outcome: stale_target`, keeps the agent whose run
    touched it in `resolvedByAgentId`, and rewrites the card's target at the new
    revision. The owner then accepts that revision in a second card.
    """
    case.card(wid, NEW_REV, outcome="stale_target", user=None, agent="a-some-agent",
              key="spec-gate:%s:%s" % (wid, OLD_REV))
    case.card(wid, NEW_REV)


class ResumePastExpiredCard(ResumeCase):
    """AC-5: an expired card must not hide the owner's accept (GUL-2984)."""

    def test_01_the_owners_accept_resumes_past_the_expired_card(self):
        body = needs_script("tests/new-ac.sh")
        wid = self.in_review(641, "Expired card after an accept", body, rev=NEW_REV,
                            card=False)
        expired_card_set(self, wid)
        branch = "gul-641-expired-card"
        worktree = self.make_worktree(branch)
        self.write_state(641, "Expired card after an accept", body, branch=branch,
                         worktree=worktree, base_sha=self.main_sha())
        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load("GUL-641")
        self.assertEqual(st["specRevisionId"], NEW_REV,
                         "the owner's accept resumes the order past the expired card: "
                         "resumes=%r stallReason=%r"
                         % (st.get("resumes"), st.get("stallReason")))
        self.assertNotEqual(st["phase"], "stalled",
                            "the order is back in flight: %r" % (st.get("phase"),))
        self.assertIn(st["phase"], ("queued", "red", "librarian"),
                      "the resume puts the order back in flight: %r" % (st.get("phase"),))
        resumes = st.get("resumes") or []
        self.assertEqual(len(resumes), 1,
                         "the resume is recorded once: %r" % (resumes,))
        self.assertEqual(resumes[0].get("fromRevision"), OLD_REV)
        self.assertEqual(resumes[0].get("toRevision"), NEW_REV)
        self.assertEqual(len(self.resume_comments(wid)), 1,
                         "exactly one resume comment on the work order: %r"
                         % (self.comments_on(wid),))
        self.assertEqual(FAKE.by_ident("GUL-641")["status"], "todo",
                         "the work order goes back to `todo`")


class ResumeAgentAcceptedStillRefuses(ResumeCase):
    """AC-6: an agent's accept still gates the spec, silently.

    The gate this class protects is "nothing resumes". A class that only asserts
    that would pass on the unfixed tree too, where the expired card hides the
    accept as well, so the fixture also carries a control order with the expired
    card alone: it must resume, which is what tells an expired card apart from a
    card an agent accepted.
    """

    def test_01_an_agent_accept_still_blocks_the_resume(self):
        body = needs_script("tests/new-ac.sh")
        # control: the same expired card, no agent accept -> the resume happens
        control = self.in_review(651, "Expired card control", body, rev=NEW_REV, card=False)
        expired_card_set(self, control)
        branch = "gul-651-expired-control"
        self.write_state(651, "Expired card control", body, branch=branch,
                         worktree=self.make_worktree(branch), base_sha=self.main_sha())
        # the gate: an agent accepted the same new revision, next to the human accept
        blocked = self.in_review(652, "Agent accepted next to the owner", body, rev=NEW_REV,
                                card=False)
        expired_card_set(self, blocked)
        self.card(blocked, NEW_REV, user=None, agent="a-some-agent",
                  key="spec-gate:%s:agent" % blocked)
        branch = "gul-652-agent-accepted"
        self.write_state(652, "Agent accepted next to the owner", body, branch=branch,
                         worktree=self.make_worktree(branch), base_sha=self.main_sha())

        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))

        control_st = self.load("GUL-651")
        self.assertEqual(control_st["specRevisionId"], NEW_REV,
                         "an expired card alone does not block the owner's accept: "
                         "resumes=%r stallReason=%r"
                         % (control_st.get("resumes"), control_st.get("stallReason")))

        st = self.load("GUL-652")
        self.assertEqual(st["specRevisionId"], OLD_REV,
                         "a revision an agent accepted does not resume: %r"
                         % (st.get("resumes"),))
        self.assertFalse(st.get("resumes"),
                         "no resume is recorded: %r" % (st.get("resumes"),))
        self.assertFalse(self.resume_comments(blocked),
                         "no resume comment: %r" % (self.comments_on(blocked),))
        self.assertEqual(self.comments_on(blocked), [],
                         "an agent-accepted revision is passed over in silence: %r"
                         % (self.comments_on(blocked),))


# --------------------------------------------------------------------------
# AC-7: the docs name the expired card
# --------------------------------------------------------------------------

class ResumeExpiredDocs(ResumeCase):
    """AC-7: ENGINE.md's resume gate row names the expired card."""

    def resume_section(self):
        with open(ENGINE_MD, encoding="utf-8") as fh:
            text = fh.read()
        heading = re.search(r"^#{2,3}[^\n]*\bresum\w*[^\n]*$", text, re.I | re.M)
        self.assertTrue(heading, "ENGINE.md needs a resume section: %r" % (text[-600:],))
        body = text[heading.end():]
        nxt = re.search(r"^#{1,3}\s", body, re.M)
        return body[:nxt.start()] if nxt else body

    def test_01_the_gate_row_names_the_expired_card(self):
        section = self.resume_section()
        rows = [ln for ln in section.splitlines() if re.match(r"^\|\s*gate\s*\|", ln)]
        self.assertEqual(len(rows), 1,
                         "the resume section needs exactly one `| gate |` row: %r"
                         % (section[:800],))
        row = rows[0]
        self.assertIn("expired", row.lower(),
                      "the gate row names the expired card: %r" % (row,))
        self.assertNotIn("a stale card, or a revision an agent accepted, is passed over "
                         "in silence", section.lower(),
                         "the resume section must not promise silence for a stale card or "
                         "an agent-accepted revision: %r" % (section[:1200],))


if __name__ == "__main__":
    unittest.main(verbosity=2)
