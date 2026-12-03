#!/usr/bin/env python3
"""GUL-2613: an accepted spec-gate card must start the order wherever it sits.

The contract this file pins down (agents/factory/ENGINE.md, "Intake"):

    AC-1  an accepted spec-gate card on the current spec revision starts the order in
          backlog, todo, in_progress, in_review or blocked — never in done or cancelled
    AC-2  a pending spec-gate card with no target, a wrong key or an older revisionId
          is withdrawn once with one "cannot start" comment; a correct pending card is
          untouched; a dry pickup writes nothing
    AC-3  an accepted spec-gate card with an unusable target does not start the order
          and gets exactly one "cannot start" comment across two ticks

What "wrong key" means here: ENGINE.md documents the card's target as
`payload.target = {"type": "issue_document", "key": "spec", "revisionId": <revision>}`,
so "no target", "a wrong key" and "an older revisionId" are the three ways that one
object can be unusable — the key is `payload.target.key`, and only `spec` names the
spec document. A card whose `idempotencyKey` does not start with `spec-gate:` is not a
spec gate at all and is never touched.

Everything runs through the offline fake board in test_engine.py (same throw-away git
repos, no network, no real Paperclip/Hindsight/docs-mcp/Lodge/GitHub call) and only
under paths built from a temp directory: nothing here reads HOME, `~`, a user name, a
host name or a file outside the repository, so the Air and CI agree.

    python3 agents/factory/tests/test_spec_gate_pickup.py [TestClass]   (stdlib only)
"""

import os
import re
import sys
import unittest
import uuid

# GUL-2080, every repo-locating git variable: an inherited GIT_DIR (a hook, a parent
# tool) would point the fixture repos at the real checkout. GIT_CONFIG_COUNT carries
# `git -c` pairs from an outer tool (this harness pins user.useconfigonly=true, which
# makes every fixture commit fail); a test run must not inherit it either.
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
             "GIT_PREFIX", "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_COUNT"):
    os.environ.pop(_var, None)

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import test_engine  # noqa: E402 - after HERE is on sys.path

FAKE = test_engine.FAKE
REPO = test_engine.REPO
COMPANY = test_engine.COMPANY
PROJECT = test_engine.PROJECT
SPEC_BODY = test_engine.SPEC_BODY
# add_work_order() gives every fixture spec document this revision
SPEC_REV = "rev-spec-1"

OPEN_STATUSES = ("backlog", "todo", "in_progress", "in_review", "blocked")
CLOSED_STATUSES = ("done", "cancelled")

_WITHDRAW = re.compile(r"^/pc/api/issues/([^/]+)/interactions/([^/]+)/withdraw$")
_fake_route = test_engine.route


def route(method, raw_path, body):
    """test_engine's fake board, plus the one endpoint this work order needs.

    Paperclip withdraws a *pending* card with
    `POST /issues/<issue id>/interactions/<card id>/withdraw` — the call
    `pc.Paperclip.withdraw_interaction` already makes. The fake in test_engine.py has
    no route for it, and a red stage must not edit that file's board to grow one, so
    the route is added here and `test_engine.route` is pointed at this wrapper.
    Everything else falls through to the original, untouched.
    """
    match = _WITHDRAW.match(raw_path.split("?")[0])
    if match and method == "POST":
        issue_id, card_id = match.groups()
        for card in FAKE.interactions.get(issue_id) or []:
            if card["id"] != card_id:
                continue
            if card.get("status") != "pending":
                return 409, {"error": "interaction %s is not pending" % card_id}
            card["status"] = "withdrawn"
            return 200, card
        return 404, {"error": "no interaction %s on %s" % (card_id, issue_id)}
    return _fake_route(method, raw_path, body)


test_engine.route = route

# Fixture repos carry their identity in git *config*, not in GIT_AUTHOR_*/GIT_COMMITTER_*
# environment variables: a launcher that forces `user.useConfigOnly` (and drops the env
# identity) makes every fixture commit fail with "no email was given and auto-detection
# is disabled", while `-c user.*` still counts as config and satisfies it. A plain git
# binary ignores the extra `-c` pairs, so the Air, CI and a launchd run all agree.
_plain_sh_git = test_engine.sh_git
_IDENT = ("-c", "user.name=factory spec-gate test",
          "-c", "user.email=spec-gate@example.invalid")


def sh_git(*args, cwd=None):
    return _plain_sh_git(*(list(_IDENT) + list(args)), cwd=cwd)


test_engine.sh_git = sh_git


def target(key="spec", revision=SPEC_REV, kind="issue_document"):
    """The card target ENGINE.md documents, with one field deliberately off."""
    return {"type": kind, "key": key, "revisionId": revision}


class SpecGateCase(test_engine.EngineCase):
    """Fixtures: one repo project with `autoPickup` on, plus a spec-gate card builder."""

    def pickup_on(self):
        self.write_config(autoPickup=True, companyId=COMPANY,
                          repos={REPO: {"clone": self.clone, "worktrees": self.worktrees,
                                        "projectId": PROJECT}})

    def order(self, number, status, spec_body=SPEC_BODY):
        wid = FAKE.add_work_order(number, "Approved spec %d" % number, spec_body)
        FAKE.issues[wid]["status"] = status
        return wid

    def card(self, wid, payload=None, accepted=True, key=None):
        """Add one spec-gate card to the order in `wid`.

        `payload=None` is the documented good target; pass a dict for an unusable one
        (`{}` is a card with no target at all). `accepted=False` leaves it pending, as a
        PM's fresh card is until a human answers it."""
        card = {"id": str(uuid.uuid4()), "kind": "request_confirmation",
                "idempotencyKey": key or "spec-gate:%s:%s" % (wid, SPEC_REV),
                "status": "resolved" if accepted else "pending",
                "result": {"version": 1, "outcome": "accepted"} if accepted else None,
                "resolvedByUserId": "user-1" if accepted else None,
                "resolvedByAgentId": None,
                "payload": {"target": target()} if payload is None else payload}
        FAKE.interactions.setdefault(wid, []).append(card)
        return card["id"]

    # ---- what the engine did, read back from the fake board ----

    def comments_on(self, wid):
        return [body for iid, body in FAKE.comments if iid == wid]

    def cannot_start(self, wid):
        return [body for body in self.comments_on(wid) if "cannot start" in body]

    def withdraws(self, wid=None):
        out = []
        for method, path, _body, _headers in FAKE.requests:
            match = _WITHDRAW.match(path.split("?")[0])
            if method == "POST" and match and (wid is None or match.group(1) == wid):
                out.append(match.group(2))
        return out

    def requests_on(self, wid):
        return [r for r in FAKE.mutating() if wid in r[1]]

    def started(self, number):
        return os.path.exists(os.path.join(self.state, "GUL-%d.json" % number))


class AcceptedCardPickup(SpecGateCase):
    """AC-1: an accepted card on the current revision starts an open order, and a done
    or cancelled one is never restarted."""

    def test_01_accepted_card_starts_an_order_in_every_open_status(self):
        self.pickup_on()
        orders = {}
        for number, status in zip(range(401, 401 + len(OPEN_STATUSES)), OPEN_STATUSES):
            wid = self.order(number, status)
            self.card(wid)          # accepted, for the spec's current revision
            orders[number] = wid

        rc, out = self.tick(apply=False)
        self.assertEqual(rc, 0, (out, self.last_err))
        would = sorted(line["workOrder"] for line in out["orders"]
                       if line.get("outcome") == "would-start")
        self.assertEqual(would, ["GUL-%d" % n for n in orders],
                         "a dry tick must report every open status whose spec a human "
                         "approved, not only in_review: %r" % (would,))
        self.assertEqual(FAKE.mutating(), [], "a dry tick writes nothing")

        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        for number, wid in orders.items():
            self.assertTrue(self.started(number),
                            "GUL-%d sits in %r with an accepted card for the current spec "
                            "revision %s and must be queued, not left behind"
                            % (number, FAKE.issues[wid]["status"], SPEC_REV))
            self.assertEqual(self.load("GUL-%d" % number)["specRevisionId"], SPEC_REV)
            self.assertEqual(FAKE.issues[wid]["status"], "todo",
                             "a queued work order is todo (start_order)")

    def test_02_done_and_cancelled_orders_are_never_started(self):
        self.pickup_on()
        live = self.order(411, "in_progress")
        self.card(live)
        finished = []
        for number, status in zip((412, 413), CLOSED_STATUSES):
            wid = self.order(number, status)
            self.card(wid)
            finished.append((number, status, wid))

        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assertTrue(self.started(411), "the open order is still picked up")
        for number, status, wid in finished:
            self.assertFalse(self.started(number),
                             "GUL-%d is %r: a finished order is never restarted"
                             % (number, status))
            self.assertEqual(FAKE.issues[wid]["status"], status,
                             "GUL-%d must stay %r when the engine passes it by"
                             % (number, status))


class PendingCards(SpecGateCase):
    """AC-2: an unusable pending card is withdrawn once, out loud; a correct pending
    card belongs to the human and is left alone; a dry pickup writes nothing."""

    def test_01_unusable_pending_cards_withdrawn_once(self):
        self.pickup_on()
        cases = [
            (421, {}, "no target at all"),
            (422, {"target": target(key="brief")}, "target key 'brief', not 'spec'"),
            (423, {"target": target(revision="rev-spec-0")}, "an older revisionId"),
        ]
        orders = []
        for number, payload, why in cases:
            wid = self.order(number, "in_review")
            self.card(wid, payload, accepted=False)
            orders.append((number, wid, why))

        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        for number, wid, why in orders:
            self.assertEqual(len(self.withdraws(wid)), 1,
                             "GUL-%d (%s) must be withdrawn exactly once, got %r"
                             % (number, why, self.withdraws(wid)))
            self.assertEqual(FAKE.interactions[wid][0]["status"], "withdrawn",
                             "GUL-%d (%s): the unusable pending card is withdrawn"
                             % (number, why))
            self.assertEqual(len(self.cannot_start(wid)), 1,
                             "GUL-%d (%s) needs exactly one 'cannot start' comment, got %r"
                             % (number, why, self.comments_on(wid)))
            self.assertFalse(self.started(number),
                             "GUL-%d (%s): a pending card is not an approval" % (number, why))
        self.assertEqual(len(self.withdraws()), len(cases),
                         "only the unusable pending cards are withdrawn: %r" % (self.withdraws(),))

        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        for number, wid, why in orders:
            self.assertEqual(len(self.withdraws(wid)), 1,
                             "GUL-%d (%s): withdrawn once, not once per tick" % (number, why))
            self.assertEqual(len(self.cannot_start(wid)), 1,
                             "GUL-%d (%s): one 'cannot start' comment, not one per tick"
                             % (number, why))

    def test_02_a_correct_pending_card_is_untouched_and_a_dry_tick_writes_nothing(self):
        self.pickup_on()
        good = self.order(431, "in_review")
        self.card(good, accepted=False)     # pending, documented target, current revision
        bad = self.order(432, "in_review")
        self.card(bad, {"target": target(key="brief")}, accepted=False)

        rc, out = self.tick(apply=False)
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assertEqual(FAKE.mutating(), [],
                         "a dry pickup writes nothing: no withdraw, no comment")
        self.assertEqual(FAKE.interactions[good][0]["status"], "pending")
        self.assertEqual(FAKE.interactions[bad][0]["status"], "pending")

        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        self.assertEqual(FAKE.interactions[good][0]["status"], "pending",
                         "a correct pending card waits for the human; it is never withdrawn")
        self.assertEqual(self.requests_on(good), [],
                         "a correct pending card is untouched — no comment, no patch, "
                         "no withdraw: %r" % (self.requests_on(good),))
        self.assertFalse(self.started(431), "a pending card is not an approval")
        self.assertEqual(len(self.withdraws(bad)), 1,
                         "the unusable card next to it is still withdrawn exactly once")


class AcceptedUnusableTarget(SpecGateCase):
    """AC-3: a human accepted a spec-gate card whose target cannot be used. The order
    must not start, and the owner hears why: one "cannot start" comment, not one tick."""

    def test_01_accepted_unusable_target_is_commented_once(self):
        self.pickup_on()
        cases = [
            (441, {"target": target(key="brief")}, "the card points at the 'brief' document"),
            (442, {"target": target(kind="issue")}, "the card targets an issue, not the spec"),
            (443, {}, "the accepted card carries no target at all"),
        ]
        orders = []
        for number, payload, why in cases:
            wid = self.order(number, "in_review")
            self.card(wid, payload)         # accepted by a human
            orders.append((number, wid, why))

        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        for number, wid, why in orders:
            self.assertFalse(self.started(number),
                             "GUL-%d must not start: %s" % (number, why))
            self.assertEqual(FAKE.issues[wid]["status"], "in_review",
                             "GUL-%d stays where the owner left it: %s" % (number, why))
            self.assertEqual(len(self.cannot_start(wid)), 1,
                             "GUL-%d needs exactly one 'cannot start' comment, got %r (%s)"
                             % (number, self.comments_on(wid), why))

        rc, out = self.tick()
        self.assertEqual(rc, 0, (out, self.last_err))
        for number, wid, why in orders:
            self.assertEqual(len(self.cannot_start(wid)), 1,
                             "GUL-%d: one comment across two ticks, not one per tick (%s)"
                             % (number, why))
            self.assertFalse(self.started(number),
                             "GUL-%d still must not start: %s" % (number, why))


if __name__ == "__main__":
    unittest.main(verbosity=2)
