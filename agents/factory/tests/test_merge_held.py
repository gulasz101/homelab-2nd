#!/usr/bin/env python3
"""GUL-3042: the merge must re-read the spec revision and refuse while a spec-gate card
is pending.

The gate (and the catch-up merge after it) ran with the spec the order was frozen on.
If a person saves a new spec revision after that — or opens a `spec-gate:` card — the
merge no longer matches what was checked, so the engine must hold it and say so.

    AC-1  the catch-up merge refuses when the issue's spec document is at a different
          revision than the order's frozen specRevisionId, with one work-order comment
          naming both revisions and no instruction to merge
    AC-2  the catch-up merge refuses when a `spec-gate:` card on the issue is pending,
          with one comment naming it and no merge
    AC-3  the normal gate path refuses on both a moved spec revision and a pending
          `spec-gate:` card
    AC-4  the GUL-2984 shape — a gate passed on revision A and revision B saved with a
          pending card while the branch is behind — ends with no merge, one comment
          naming both revisions, and no second comment on the next tick
    AC-5  ENGINE.md's Auto-merge paragraph names the frozen revision id and the pending
          spec-gate card

Everything runs through the offline fake board and fake `gh` of test_engine.py: no
network, no real Paperclip/Hindsight/docs-mcp/Lodge/GitHub call, and every path is
built from a temp directory or this file's own location. Nothing reads HOME, `~`, a
user name, a host name or a file outside the repository, so the Air and CI agree.

    python3 agents/factory/tests/test_merge_held.py [TestClass]   (stdlib only)
"""

import os
import sys
import unittest
import uuid

# GUL-2080: an inherited GIT_DIR (a hook, a parent tool) would point the fixture repos
# at the real checkout. GIT_CONFIG_COUNT carries `git -c` pairs from an outer tool.
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
             "GIT_PREFIX", "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_COUNT"):
    os.environ.pop(_var, None)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import test_engine  # noqa: E402 - after HERE is on sys.path

FAKE = test_engine.FAKE

# The fixture board gives every work order's `spec` document this revision; the engine
# freezes it on the order's state as `specRevisionId` at start.
REV_A = "rev-spec-1"
REV_B = "rev-spec-2"

# Both hold comments posted today ("merge it on GitHub" from the gate, "Merge it on
# GitHub." from catch-up) share this tail. A held merge must not carry it.
MERGE_HINT = "erge it on GitHub"


def spec_target(revision):
    """The card target ENGINE.md documents for a spec gate."""
    return {"type": "issue_document", "key": "spec", "revisionId": revision}


class MergeHeldCase(test_engine.EngineCase):
    """Borrow the gate fixture and the fake-gh helpers of test_engine.TickFlow."""

    app_env = test_engine.TickFlow.app_env
    gh_calls = test_engine.TickFlow.gh_calls
    gate_order = test_engine.TickFlow.gate_order
    FAKE_GH = test_engine.TickFlow.FAKE_GH

    APP = {"autoMerge": True, "githubApp": {"appId": 5893473}}

    def issue_id(self, wo):
        return FAKE.by_ident(wo)["id"]

    def comments_on(self, wid):
        return [body for iid, body in FAKE.comments if iid == wid]

    def merge_calls(self):
        return [c for c in self.gh_calls() if c["argv"][:2] == ["pr", "merge"]]

    def move_spec(self, wid, revision=REV_B):
        """A person saved a new `spec` revision on the work-order issue."""
        FAKE.documents[(wid, "spec")]["latestRevisionId"] = revision

    def pending_card(self, wid, revision=REV_A):
        """A `spec-gate:` card that is still waiting for a human."""
        card = {"id": str(uuid.uuid4()), "kind": "request_confirmation",
                "idempotencyKey": "spec-gate:%s:%s" % (wid, revision),
                "status": "pending", "result": None,
                "resolvedByUserId": None, "resolvedByAgentId": None,
                "payload": {"target": spec_target(revision)}}
        FAKE.interactions.setdefault(wid, []).append(card)
        return card

    def gate_on_a(self, number):
        """A work order whose gate passed on revision A while the branch was behind:
        the App's merge was refused, so the next BEHIND tick runs the catch-up."""
        wo = self.gate_order(number, **self.APP)
        rc, out = self.tick(**self.app_env(FAKE_GH_MERGE_RC="1"))
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        self.assertEqual(st["phase"], "awaiting_merge",
                         "fixture: the gate must leave the order awaiting a merge: %r" % (st,))
        self.assertEqual(st["specRevisionId"], REV_A,
                         "fixture: the order must be frozen on revision %s" % REV_A)
        self.assertFalse(st["gate"]["autoMerge"]["merged"],
                         "fixture: the App merge must be refused so the catch-up runs: %r"
                         % (st["gate"],))
        # The fixture's own refused merge is logged too; only calls after this point
        # are the catch-up's.
        if os.path.exists(self.gh_log):
            os.remove(self.gh_log)
        return wo

    def assert_no_merge(self, why):
        calls = self.merge_calls()
        self.assertEqual(calls, [], "%s, but the factory ran `gh pr merge`: %r" % (why, calls))

    def assert_no_merge_instruction(self, comments):
        bad = [c for c in comments if MERGE_HINT in c]
        self.assertEqual(bad, [],
                         "a held merge must not tell the owner to merge on GitHub: %r" % (bad,))


class CatchUpMovedSpec(MergeHeldCase):
    """AC-1: the catch-up merge refuses when the spec document moved off the frozen
    revision, with one comment naming both revisions and no merge."""

    def test_01_catch_up_refuses_a_moved_spec_revision(self):
        wo = self.gate_on_a(9101)
        wid = self.issue_id(wo)
        self.move_spec(wid, REV_B)
        before = len(self.comments_on(wid))

        rc, out = self.tick(**self.app_env(FAKE_GH_MSS="BEHIND"))
        self.assertEqual(rc, 0, (out, self.last_err))
        new = self.comments_on(wid)[before:]

        self.assert_no_merge("the issue's spec document is at %s, not the frozen %s"
                             % (REV_B, REV_A))
        naming = [c for c in new if REV_A in c and REV_B in c]
        self.assertEqual(len(naming), 1,
                         "want exactly one comment naming the frozen revision %s and the "
                         "current revision %s, got %r" % (REV_A, REV_B, new))
        self.assert_no_merge_instruction(new)


class CatchUpPendingCard(MergeHeldCase):
    """AC-2: the catch-up merge refuses while a `spec-gate:` card is pending, with one
    comment naming it and no merge."""

    def test_01_catch_up_refuses_a_pending_spec_gate_card(self):
        wo = self.gate_on_a(9201)
        wid = self.issue_id(wo)
        card = self.pending_card(wid, REV_A)
        before = len(self.comments_on(wid))

        rc, out = self.tick(**self.app_env(FAKE_GH_MSS="BEHIND"))
        self.assertEqual(rc, 0, (out, self.last_err))
        new = self.comments_on(wid)[before:]

        self.assert_no_merge("the spec-gate card %s is still pending" % card["id"])
        naming = [c for c in new if card["id"] in c or card["idempotencyKey"] in c]
        self.assertEqual(len(naming), 1,
                         "want exactly one comment naming the pending spec-gate card %s "
                         "(%s), got %r" % (card["id"], card["idempotencyKey"], new))
        self.assert_no_merge_instruction(new)


class GateRefuses(MergeHeldCase):
    """AC-3: the normal gate path refuses both on a moved spec revision and on a
    pending `spec-gate:` card."""

    def test_01_gate_refuses_a_moved_spec_revision(self):
        wo = self.gate_order(9301, **self.APP)
        wid = self.issue_id(wo)
        self.move_spec(wid, REV_B)
        before = len(self.comments_on(wid))

        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        new = self.comments_on(wid)[before:]

        self.assert_no_merge("the normal gate passed but the spec document moved to %s "
                             "from the frozen %s" % (REV_B, REV_A))
        naming = [c for c in new if REV_A in c and REV_B in c]
        self.assertEqual(len(naming), 1,
                         "want exactly one comment naming the frozen revision %s and the "
                         "current revision %s, got %r" % (REV_A, REV_B, new))
        self.assert_no_merge_instruction(new)
        self.assertNotEqual(st["phase"], "done",
                            "a held gate must not finish the order: %r" % (st.get("phase"),))

    def test_02_gate_refuses_a_pending_spec_gate_card(self):
        wo = self.gate_order(9302, **self.APP)
        wid = self.issue_id(wo)
        card = self.pending_card(wid, REV_A)
        before = len(self.comments_on(wid))

        rc, out = self.tick(**self.app_env())
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        new = self.comments_on(wid)[before:]

        self.assert_no_merge("the normal gate passed but the spec-gate card %s is pending"
                             % card["id"])
        naming = [c for c in new if card["id"] in c or card["idempotencyKey"] in c]
        self.assertEqual(len(naming), 1,
                         "want exactly one comment naming the pending spec-gate card %s "
                         "(%s), got %r" % (card["id"], card["idempotencyKey"], new))
        self.assert_no_merge_instruction(new)
        self.assertNotEqual(st["phase"], "done",
                            "a held gate must not finish the order: %r" % (st.get("phase"),))


class Gul2984Shape(MergeHeldCase):
    """AC-4: the GUL-2984 chain — gate passed on A, then B saved with a pending card
    while the branch is behind — leaves no merge, one comment naming both revisions,
    and no second comment on the next tick."""

    def test_01_no_merge_and_one_comment_across_two_ticks(self):
        wo = self.gate_on_a(9401)
        wid = self.issue_id(wo)
        self.move_spec(wid, REV_B)
        self.pending_card(wid, REV_B)
        before = len(self.comments_on(wid))

        rc, out = self.tick(**self.app_env(FAKE_GH_MSS="BEHIND"))
        self.assertEqual(rc, 0, (out, self.last_err))
        st = self.load(wo)
        new = self.comments_on(wid)[before:]

        self.assert_no_merge("the gate passed on %s and the branch is behind, but revision "
                             "%s is current with a pending spec-gate card" % (REV_A, REV_B))
        naming = [c for c in new if REV_A in c and REV_B in c]
        self.assertEqual(len(naming), 1,
                         "the GUL-2984 shape must leave exactly one comment naming revision "
                         "%s and revision %s, got %r" % (REV_A, REV_B, new))
        self.assert_no_merge_instruction(new)
        self.assertNotEqual(st["phase"], "done",
                            "a held catch-up must not finish the order: %r" % (st.get("phase"),))

        after_first = len(self.comments_on(wid))
        rc, out = self.tick(**self.app_env(FAKE_GH_MSS="BEHIND"))
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assert_no_merge("the held merge must stay held on the next tick")
        self.assertEqual(len(self.comments_on(wid)), after_first,
                         "a held merge comments once, not once per tick; the second tick "
                         "added %r" % (self.comments_on(wid)[after_first:],))


class EngineDocNamesTheHold(unittest.TestCase):
    """AC-5: ENGINE.md's Auto-merge paragraph names the frozen revision id and the
    pending spec-gate card."""

    def test_01_auto_merge_paragraph_names_the_frozen_revision_and_pending_card(self):
        path = os.path.join(ROOT, "agents", "factory", "ENGINE.md")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        start = text.find("**Auto-merge**")
        self.assertGreaterEqual(start, 0, "ENGINE.md has no **Auto-merge** paragraph")
        paragraph = text[start:].split("\n\n", 1)[0]
        self.assertIn("specRevisionId", paragraph,
                      "the Auto-merge paragraph must name the frozen revision id "
                      "(`specRevisionId`): %r" % (paragraph,))
        self.assertIn("spec-gate", paragraph,
                      "the Auto-merge paragraph must name the `spec-gate:` card: %r"
                      % (paragraph,))
        self.assertIn("pending", paragraph,
                      "the Auto-merge paragraph must say the merge is held while a "
                      "spec-gate card is pending: %r" % (paragraph,))


if __name__ == "__main__":
    unittest.main(verbosity=2)
