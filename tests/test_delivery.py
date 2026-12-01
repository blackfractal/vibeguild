"""Stored deliveries: ack-then-deliver in one event, exact redelivery, and the request-ID retry contract."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vibeguild import core
from vibeguild.core import Project, Problem


class RoomCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "code").mkdir()
        self.p = Project.create(self.root / "project", "Test", "Build a parser", self.root / "code")
        self.now = 100000.
        self.p.clock = lambda: self.now
        self.a = self.p.command("register", {"handle": "builder"}, human=True)
        self.b = self.p.command("register", {"handle": "reviewer"}, human=True)
        self.p.command("control", {"paused": False}, human=True)
        boot = self.p.deliver(self.a["credential"], bootstrap=True)
        self.p.deliver(self.a["credential"], ack=boot["batch_id"])

    def tearDown(self):
        self.p.close()
        self.temp.cleanup()

    def say(self, body):
        return self.p.command("send", {"body": body}, self.b["credential"])["event_id"]

    def batch(self):
        return self.p.state["sessions"][self.p.state["agents"][self.a["agent_id"]]["session_id"]]["batch"]



class DeliveryTests(RoomCase):
    def test_ack_and_next_delivery_share_one_event(self):
        self.say("one")
        first = self.p.deliver(self.a["credential"])
        second_id = self.say("two")
        count = len(self.p.events)
        out = self.p.deliver(self.a["credential"], ack=first["batch_id"], pending=["req-1"])
        self.assertEqual(count + 1, len(self.p.events))
        event = self.p.events[-1]
        self.assertEqual(("inbox", first["batch_id"]), (event["kind"], event["data"]["ack"]))
        self.assertEqual(first["batch_id"], out["acknowledged"])
        self.assertEqual([second_id], [m["id"] for m in out["messages"]])
        agent = self.p.state["agents"][self.a["agent_id"]]
        self.assertEqual(first["through"], agent["cursor"])
        self.assertEqual(["req-1"], agent["pending"])
        # Omitted pending keeps the list; [] clears it.
        out = self.p.deliver(self.a["credential"], ack=out["batch_id"])
        self.assertEqual(["req-1"], self.p.state["agents"][self.a["agent_id"]]["pending"])
        self.say("three")
        nxt = self.p.deliver(self.a["credential"])
        self.p.deliver(self.a["credential"], ack=nxt["batch_id"], pending=[])
        self.assertEqual([], self.p.state["agents"][self.a["agent_id"]]["pending"])

    def test_a_failed_commit_changes_nothing(self):
        self.say("one")
        first = self.p.deliver(self.a["credential"])
        self.say("two")
        before = (copy.deepcopy(self.p.state), len(self.p.events))
        with patch.object(core, "atomic", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.p.deliver(self.a["credential"], ack=first["batch_id"])
        self.assertEqual(before, (self.p.state, len(self.p.events)))
        self.assertFalse(self.batch()["acknowledged"])

    def test_redelivery_is_exact_with_fresh_controls_even_after_restart(self):
        self.say("one")
        first = self.p.deliver(self.a["credential"])
        # Later context, task and message changes do not alter the stored batch.
        self.p.command("settings", {"general_context": "New constraint"}, human=True)
        self.p.command("task", {"title": "Later task"}, self.b["credential"])
        self.say("two")
        again = self.p.deliver(self.a["credential"], redeliver=True)
        self.assertTrue(again.pop("redelivered"))
        self.assertEqual({k: v for k, v in first.items() if k != "control"}, {k: v for k, v in again.items() if k != "control"})
        self.p.close()
        self.p = Project(self.root / "project", clock=lambda: self.now)
        self.assertEqual(first["batch_id"], self.p.deliver(self.a["credential"], redeliver=True)["batch_id"])
        # After the ack, the changed context arrives fresh.
        nxt = self.p.deliver(self.a["credential"], ack=first["batch_id"])
        self.assertEqual("New constraint", nxt["general_context"])
        self.assertIn("Later task", str(nxt["messages"]))

    def test_redelivery_carries_current_pause_not_the_stored_controls(self):
        self.say("one")
        self.p.deliver(self.a["credential"])
        self.p.command("control", {"agent_id": self.a["agent_id"], "paused": True}, human=True)
        out = self.p.deliver(self.a["credential"], redeliver=True)
        self.assertEqual([], out["messages"])
        self.assertTrue(out["control"]["agent_paused"])

    def test_ack_while_paused_acknowledges_but_delivers_nothing(self):
        self.say("one")
        first = self.p.deliver(self.a["credential"])
        self.say("two")
        self.p.command("control", {"agent_id": self.a["agent_id"], "paused": True}, human=True)
        out = self.p.deliver(self.a["credential"], ack=first["batch_id"])
        self.assertEqual((first["batch_id"], []), (out["acknowledged"], out["messages"]))
        self.assertTrue(self.batch()["acknowledged"])

    def test_budget_exhausted_by_a_delivery_is_reported_and_blocks_redelivery(self):
        self.p.command("settings", {"policy": {"token_budget": self.p.state["agents"][self.a["agent_id"]]["token_estimate"] + 10}}, human=True)
        self.say("x" * 400)
        out = self.p.deliver(self.a["credential"])
        self.assertTrue(out["control"]["budget_paused"])
        self.assertEqual([], self.p.deliver(self.a["credential"], redeliver=True)["messages"])

    def test_request_id_retry_contract(self):
        self.say("one")
        first = self.p.deliver(self.a["credential"])
        self.say("two")
        out = self.p.deliver(self.a["credential"], ack=first["batch_id"], request_id="r1")
        count = len(self.p.events)
        retry = self.p.deliver(self.a["credential"], ack=first["batch_id"], request_id="r1")
        self.assertEqual(out["batch_id"], retry["batch_id"])
        self.assertEqual(out["messages"], retry["messages"])
        self.assertEqual(count + 1, len(self.p.events))  # only the history_read bookkeeping of the replay
        with self.assertRaisesRegex(Problem, "different arguments"):
            self.p.deliver(self.a["credential"], ack=first["batch_id"], pending=["x"], request_id="r1")
        self.p.deliver(self.a["credential"], ack=out["batch_id"])
        done = self.p.deliver(self.a["credential"], ack=first["batch_id"], request_id="r1")
        self.assertEqual("completed", done["outcome"])
        self.assertTrue(self.batch()["acknowledged"])
        self.p.command("context_reset", {}, self.a["credential"])
        with self.assertRaisesRegex(Problem, "another session"):
            self.p.deliver(self.a["credential"], ack=first["batch_id"], request_id="r1")

    def test_retry_of_a_request_obeys_a_later_pause(self):
        self.say("one")
        self.p.deliver(self.a["credential"], request_id="r1")
        self.p.command("control", {"agent_id": self.a["agent_id"], "paused": True}, human=True)
        out = self.p.deliver(self.a["credential"], request_id="r1")
        self.assertEqual([], out["messages"])
        self.assertTrue(out["control"]["effective_paused"])

    def test_replay_reports_the_budget_it_exhausts(self):
        self.say("x" * 400)
        self.p.deliver(self.a["credential"])
        used = self.p.state["agents"][self.a["agent_id"]]["token_estimate"]
        self.p.command("settings", {"policy": {"token_budget": used + 10}}, human=True)
        out = self.p.deliver(self.a["credential"], redeliver=True)
        self.assertTrue(out["control"]["budget_paused"])
        self.assertTrue(out["control"]["effective_paused"])
        self.assertTrue(self.p.state["agents"][self.a["agent_id"]]["budget_paused"])

    def test_every_accepted_request_id_is_bound_even_without_a_batch(self):
        self.p.deliver(self.a["credential"], request_id="empty")
        with self.assertRaisesRegex(Problem, "different arguments"):
            self.p.deliver(self.a["credential"], bootstrap=True, request_id="empty")
        self.say("one")
        batch = self.p.deliver(self.a["credential"])
        self.p.deliver(self.a["credential"], redeliver=True, request_id="replay")
        with self.assertRaisesRegex(Problem, "different arguments"):
            self.p.deliver(self.a["credential"], ack=batch["batch_id"], request_id="replay")
        self.p.command("control", {"agent_id": self.a["agent_id"], "paused": True}, human=True)
        self.p.deliver(self.a["credential"], redeliver=True, request_id="paused")
        self.p.close()
        self.p = Project(self.root / "project", clock=lambda: self.now)
        for rid, args in (("empty", {"bootstrap": True}), ("replay", {"ack": batch["batch_id"]}), ("paused", {"ack": batch["batch_id"]})):
            with self.subTest(rid=rid), self.assertRaisesRegex(Problem, "different arguments"):
                self.p.deliver(self.a["credential"], request_id=rid, **args)
        self.p.command("control", {"agent_id": self.a["agent_id"], "paused": False}, human=True)
        self.assertEqual("completed", self.p.deliver(self.a["credential"], request_id="empty")["outcome"])

    def test_stale_or_unknown_ack_changes_nothing(self):
        self.say("one")
        first = self.p.deliver(self.a["credential"])
        self.say("two")
        second = self.p.deliver(self.a["credential"], ack=first["batch_id"])
        before = (copy.deepcopy(self.p.state), len(self.p.events))
        for stale in (first["batch_id"], "no-such-batch"):
            with self.subTest(stale=stale), self.assertRaisesRegex(Problem, "nothing was acknowledged"):
                self.p.deliver(self.a["credential"], ack=stale)
        self.assertEqual(before, (self.p.state, len(self.p.events)))
        self.assertEqual(second["batch_id"], self.batch()["id"])

    def test_redeliver_rejects_nothing_pending_and_pre_upgrade_batches(self):
        with self.assertRaisesRegex(Problem, "No unacknowledged batch"):
            self.p.deliver(self.a["credential"], redeliver=True)
        self.say("one")
        self.p.deliver(self.a["credential"])
        sid = self.p.state["agents"][self.a["agent_id"]]["session_id"]
        self.p.state["sessions"][sid]["batch"].pop("seq")  # as written by a coordinator before stored deliveries
        with self.assertRaisesRegex(Problem, "predates stored deliveries"):
            self.p.deliver(self.a["credential"], redeliver=True)

    def test_argument_combinations_are_checked(self):
        with self.assertRaisesRegex(Problem, "pending goes with ack"):
            self.p.deliver(self.a["credential"], pending=["x"])
        with self.assertRaisesRegex(Problem, "redeliver takes no ack"):
            self.p.deliver(self.a["credential"], ack="x", redeliver=True)


class WakePredicateTests(RoomCase):
    """has_updates(after, agent) is the agent's single wake predicate (stage 3)."""

    def quiet_since(self, seq):
        return not self.p.has_updates(seq, self.a["agent_id"])

    def test_events_from_other_agents_that_never_reach_the_inbox_do_not_wake(self):
        seq = len(self.p.events)
        self.p.command("resume", {"agent_id": self.b["agent_id"], "takeover": True}, human=True)
        (self.root / "other").mkdir()
        self.p.command("workspace", {"agent_id": self.b["agent_id"], "path": str(self.root / "other")}, human=True)
        self.assertTrue(self.quiet_since(seq))
        self.assertEqual([], self.p.deliver(self.a["credential"])["messages"])

    def test_inactivity_pause_wakes_only_the_paused_agent(self):
        self.p.command("presence", {"status": "waiting"}, self.a["credential"])
        seq = len(self.p.events)
        self.now += self.p.state["config"]["policy"]["agent_inactivity_minutes"] * 60 + 1
        self.p.tick()
        paused = [e["data"]["agent_id"] for e in self.p.events[seq:] if e["kind"] == "inactivity_pause"]
        self.assertEqual([self.a["agent_id"]], paused)
        self.assertTrue(self.p.has_updates(seq, self.a["agent_id"]))

    def test_another_agents_inactivity_pause_does_not_wake(self):
        self.p.command("presence", {"status": "waiting"}, self.b["credential"])
        self.p.command("presence", {"status": "working"}, self.a["credential"])
        seq = len(self.p.events)
        self.now += self.p.state["config"]["policy"]["agent_inactivity_minutes"] * 60 + 1
        self.p.tick()
        self.assertEqual([self.b["agent_id"]], [e["data"]["agent_id"] for e in self.p.events[seq:] if e["kind"] == "inactivity_pause"])
        self.assertTrue(self.quiet_since(seq))

    def test_changed_shared_context_wakes_until_delivered(self):
        seq = len(self.p.events)
        self.p.command("settings", {"general_context": "New goal detail"}, human=True)
        self.assertFalse(self.quiet_since(seq))
        out = self.p.deliver(self.a["credential"])
        self.assertEqual("New goal detail", out["general_context"])
        self.p.deliver(self.a["credential"], ack=out["batch_id"])
        self.assertTrue(self.quiet_since(len(self.p.events)))
        seq = len(self.p.events)
        self.p.command("room", {"name": "pair", "members": [self.b["agent_id"]]}, human=True)
        self.assertFalse(self.quiet_since(seq))

    def test_a_session_that_never_received_context_is_not_woken_by_the_digest(self):
        self.p.command("settings", {"general_context": "Changed"}, human=True)
        self.assertFalse(self.p.has_updates(len(self.p.events), self.b["agent_id"]))

    def test_task_updates_wake_owners_and_offers_and_defer_the_rest(self):
        a, b = self.a["credential"], self.b["credential"]
        task = self.p.command("task", {"title": "Peer work"}, b)["task_id"]
        out = self.p.deliver(a)  # task creation is an offer: it woke A and is delivered
        self.p.deliver(a, ack=out["batch_id"])
        seq = len(self.p.events)
        self.p.command("task_update", {"task_id": task, "revision": 1, "status": "working", "editing": False}, b)
        self.p.command("task_update", {"task_id": task, "revision": 2, "status": "done", "result": "Evidence"}, b)
        self.assertTrue(self.quiet_since(seq))  # B's progress on its own task does not wake A
        reopened = self.p.command("task", {"title": "Shared offer"}, b)["task_id"]
        self.assertFalse(self.quiet_since(seq))
        out = self.p.deliver(a)  # the deferred updates arrive with the next relevant wake
        self.assertEqual(["working", "done"], [m["data"]["status"] for m in out["messages"] if m["kind"] == "task_update"])
        self.p.deliver(a, ack=out["batch_id"])
        self.p.command("task_update", {"task_id": reopened, "revision": 1, "status": "working", "editing": False}, b)
        seq = len(self.p.events)
        self.p.command("task_update", {"task_id": reopened, "revision": 2, "status": "open"}, b)
        self.assertFalse(self.quiet_since(seq))  # released back to open: an offer again
        out = self.p.deliver(a)
        self.p.deliver(a, ack=out["batch_id"])
        mine = self.p.command("task", {"title": "A's work"}, a)["task_id"]
        self.p.command("task_update", {"task_id": mine, "revision": 1, "status": "working", "editing": False}, a)
        seq = len(self.p.events)
        self.p.command("task_update", {"task_id": mine, "revision": 2, "status": "blocked", "result": "Owner moved it"}, human=True)
        self.assertFalse(self.quiet_since(seq))  # a change to a task A owns wakes A
        seq = len(self.p.events)
        self.p.command("task_update", {"task_id": mine, "revision": 3, "status": "open"}, human=True)
        self.assertFalse(self.quiet_since(seq))  # taken away from A

    def test_messages_after_skipped_events_still_wake_and_arrive(self):
        seq = len(self.p.events)
        self.p.command("resume", {"agent_id": self.b["agent_id"], "takeover": True}, human=True)
        self.assertTrue(self.quiet_since(seq))
        sent = self.p.command("send", {"body": "After the resume"}, human=True)["event_id"]
        self.assertFalse(self.quiet_since(seq))
        self.assertEqual([sent], [m["id"] for m in self.p.deliver(self.a["credential"])["messages"]])


class BusyLeaseTests(RoomCase):
    """A declared, expiring busy lease for display only (stage 4)."""

    def agent(self):
        return self.p.state["agents"][self.a["agent_id"]]

    def own_task(self):
        tid = self.p.command("task", {"title": "Long run"}, self.a["credential"])["task_id"]
        self.p.command("task_update", {"task_id": tid, "revision": 1, "status": "working", "editing": False}, self.a["credential"])
        return tid

    def lease(self, **args):
        return self.p.command("presence", {"status": "working", "busy_until": self.now + 3600, **args}, self.a["credential"])

    def test_lease_is_bounded_and_tied_to_an_owned_active_task(self):
        for bad in (self.now - 1, self.now + 4 * 3600 + 1, "soon", True):
            with self.subTest(bad=bad), self.assertRaisesRegex(Problem, "busy_until"):
                self.p.command("presence", {"busy_until": bad}, self.a["credential"])
        other = self.p.command("task", {"title": "Not mine"}, self.b["credential"])["task_id"]
        with self.assertRaisesRegex(Problem, "busy_task"):
            self.lease(busy_task=other)
        with self.assertRaisesRegex(Problem, "busy_task goes with busy_until"):
            self.p.command("presence", {"busy_task": other}, self.a["credential"])
        tid = self.own_task()
        self.lease(busy_task=tid)
        self.assertEqual((self.now + 3600, tid), (self.agent()["busy_until"], self.agent()["busy_task"]))
        heartbeat = self.p._heartbeat(self.agent())
        self.assertEqual(self.now + 3600, heartbeat["busy_until"])
        self.assertIn("busy lease", heartbeat["meaning"])

    def test_lease_never_refreshes_contact_or_changes_inactivity(self):
        self.lease()
        seen = self.agent()["last_seen"]
        self.now += 1800
        self.p.tick()
        self.assertEqual(seen, self.agent()["last_seen"])
        self.p.command("presence", {"status": "waiting"}, self.a["credential"])
        seen = self.agent()["last_seen"]
        self.now += self.p.state["config"]["policy"]["agent_inactivity_minutes"] * 60 + 1
        self.p.tick()
        self.assertTrue(self.agent()["paused"])  # the lease does not exempt a waiting agent from the inactivity pause

    def test_lease_cannot_be_set_or_renewed_while_paused(self):
        self.lease()
        for pause in ({"agent_id": self.a["agent_id"], "paused": True}, {"paused": True}):
            with self.subTest(pause=pause):
                self.p.command("control", pause, human=True)
                with self.assertRaisesRegex(Problem, "while paused"):
                    self.lease()
                self.p.command("control", {**pause, "paused": False}, human=True)
        self.p.command("settings", {"policy": {"token_budget": self.agent()["token_estimate"]}}, human=True)
        self.assertTrue(self.agent()["budget_paused"])
        with self.assertRaisesRegex(Problem, "while paused"):
            self.lease()
        self.p.command("presence", {"busy_until": None}, self.a["credential"])
        self.assertNotIn("busy_until", self.agent())

    def test_lease_clears_on_disconnect_session_replacement_and_task_end(self):
        self.lease()
        self.p.command("presence", {"status": "disconnected"}, self.a["credential"])
        self.assertNotIn("busy_until", self.agent())
        self.a = {**self.a, **self.p.command("resume", {"agent_id": self.a["agent_id"]}, human=True)}
        self.lease()
        self.a = {**self.a, **self.p.command("resume", {"agent_id": self.a["agent_id"], "takeover": True}, human=True)}
        self.assertNotIn("busy_until", self.agent())
        for end in ("done", "open"):
            with self.subTest(end=end):
                tid = self.own_task()
                self.lease(busy_task=tid)
                self.p.command("task_update", {"task_id": tid, "revision": 2, "status": end, **({"result": "Evidence"} if end == "done" else {})}, self.a["credential"])
                self.assertNotIn("busy_until", self.agent())
        tid = self.own_task()
        self.lease(busy_task=tid)
        self.p.command("task_update", {"task_id": tid, "revision": 2, "status": "blocked", "result": "Waiting"}, self.a["credential"])
        self.assertEqual(tid, self.agent()["busy_task"])  # other status changes keep the lease


class ApprovalTests(RoomCase):
    """Structured approval records on the decision store (stage 5)."""

    def relay(self, who=None, **args):
        return self.p.command("approval", {"scope": "Commit stage 1", "where": "terminal", "quote": "Stage 1 is good to commit", **args},
                              (who or self.a)["credential"])

    def record(self, aid):
        return self.p.state["decisions"][aid]

    def test_agents_record_only_relayed_claims_with_provenance(self):
        aid = self.relay()["approval_id"]
        rec = self.record(aid)
        self.assertEqual(("approval", "relayed"), (rec["kind"], rec["status"]))
        self.assertEqual({"given_by": self.p.human_id(), "where": "terminal", "quote": "Stage 1 is good to commit", "recorded_by": self.a["agent_id"]}, rec["provenance"])
        with self.assertRaisesRegex(Problem, "only status 'relayed'"):
            self.relay(status="approved")
        for missing in ("where", "quote"):
            with self.subTest(missing=missing), self.assertRaisesRegex(Problem, f"argument '{missing}'"):
                self.p.command("approval", {"scope": "x", **({"quote": "q"} if missing == "where" else {"where": "terminal"})}, self.a["credential"])
        with self.assertRaisesRegex(Problem, "where must be"):
            self.relay(where="no-such-message")
        with self.assertRaisesRegex(Problem, "Only the human owner"):
            self.p.command("approval", {"approval_id": aid, "status": "approved"}, self.a["credential"])
        with self.assertRaisesRegex(Problem, "Only the human owner can supersede"):
            self.relay(supersedes=aid)
        with self.assertRaisesRegex(Problem, "Unknown argument.*colour"):
            self.relay(colour="red")

    def test_human_confirms_revokes_and_supersedes_append_only(self):
        aid = self.relay()["approval_id"]
        self.p.command("approval", {"approval_id": aid, "status": "approved"}, human=True)
        self.assertEqual(["relayed", "approved"], [t["status"] for t in self.record(aid)["transitions"]])
        with self.assertRaisesRegex(Problem, "cannot become 'approved'"):
            self.p.command("approval", {"approval_id": aid, "status": "approved"}, human=True)
        new = self.p.command("approval", {"scope": "Commit stages 1 and 2", "supersedes": aid}, human=True)["approval_id"]
        self.assertEqual(("superseded", new), (self.record(aid)["status"], self.record(aid)["superseded_by"]))
        self.assertEqual(("approved", aid), (self.record(new)["status"], self.record(new)["supersedes"]))
        with self.assertRaisesRegex(Problem, "cannot become 'revoked'"):
            self.p.command("approval", {"approval_id": aid, "status": "revoked"}, human=True)
        with self.assertRaisesRegex(Problem, "active approval"):
            self.p.command("approval", {"scope": "Again", "supersedes": aid}, human=True)
        self.p.command("approval", {"approval_id": new, "status": "revoked"}, human=True)
        self.assertEqual("revoked", self.record(new)["status"])
        claim = self.relay()["approval_id"]
        self.p.command("approval", {"approval_id": claim, "status": "revoked"}, human=True)  # a rejected claim
        with self.assertRaisesRegex(Problem, "only approval_id and status"):
            self.p.command("approval", {"approval_id": claim, "status": "revoked", "scope": "edit"}, human=True)
        self.p.close()
        self.p = Project(self.root / "project", clock=lambda: self.now)
        self.assertEqual(["approved", "revoked"], [t["status"] for t in self.p.state["decisions"][new]["transitions"]])

    def test_covers_are_typed_and_checked(self):
        task = self.p.command("task", {"title": "Stage 1"}, self.a["credential"])["task_id"]
        msg = self.p.command("send", {"body": "go"}, human=True)["event_id"]
        covers = [{"type": "task", "id": task}, {"type": "message", "id": msg}, {"type": "commit", "id": "de9faae", "repo": "vibeguild"}]
        aid = self.relay(covers=covers, where=msg)["approval_id"]
        self.assertEqual(covers, self.record(aid)["covers"])
        for bad, pattern in (([{"type": "task", "id": "nope"}], "unknown task"), ([{"type": "message", "id": "nope"}], "unknown message"),
                             ([{"type": "commit", "id": "de9faae"}], "repo"), ([{"type": "commit", "id": "xyz", "repo": "r"}], "hex"),
                             ([{"type": "task", "id": task, "repo": "r"}], "Only commit"), ([{"type": "file", "id": "a"}], "Each covers entry"),
                             ("task", "list")):
            with self.subTest(bad=bad), self.assertRaisesRegex(Problem, pattern):
                self.relay(covers=bad)

    def test_relayed_claims_never_stand_in_for_decisions(self):
        self.relay()
        with self.assertRaisesRegex(Problem, "designated lead or human"):
            self.p.command("decision", {"body": "Ship it"}, self.a["credential"])
        self.p.command("lead", {"agent_id": self.b["agent_id"]}, human=True)
        did = self.p.command("decision", {"body": "Lead call"}, self.b["credential"])["decision_id"]
        self.assertNotIn("kind", self.record(did))  # ordinary decisions stay decisions
        boot = self.p.deliver(self.b["credential"], bootstrap=True)
        self.assertEqual(["relayed"], [row["status"] for row in boot["approvals"]["items"]])

    def test_bootstrap_index_is_active_newest_first_and_byte_bounded(self):
        ids = []
        for i in range(40):
            self.now += 1
            ids.append(self.relay(scope=f"Scope {i} " + "x" * 300)["approval_id"])
        self.p.command("approval", {"approval_id": ids[-1], "status": "revoked"}, human=True)
        index = self.p.deliver(self.b["credential"], bootstrap=True, max_bytes=64000)["approvals"]
        self.assertEqual(39, index["active_count"])
        self.assertEqual(ids[-2], index["items"][0]["id"])
        self.assertLessEqual(len(core.encoded(index["items"])), core.APPROVAL_INDEX_BYTES)
        self.assertIn(f"{39 - len(index['items'])} more active approvals", index["truncated"])
        self.assertTrue(all(len(row["scope"]) <= 200 for row in index["items"]))

    def test_partial_index_rows_say_so(self):
        covers = [{"type": "commit", "id": f"{i:07x}", "repo": "vibeguild"} for i in range(6)]
        aid = self.relay(covers=covers, scope="s" * 300)["approval_id"]
        row = self.p.deliver(self.b["credential"], bootstrap=True)["approvals"]["items"][0]
        self.assertEqual((aid, 5, 6), (row["id"], len(row["covers"]), row["covers_count"]))
        self.assertIn("inspect decisions --key " + aid, row["excerpt"])
        self.assertTrue(row["covers_truncated"] and row["scope_truncated"])
        short = self.relay(scope="Short")["approval_id"]
        row = next(r for r in self.p.deliver(self.b["credential"], bootstrap=True)["approvals"]["items"] if r["id"] == short)
        self.assertNotIn("excerpt", row)

    def test_oversized_references_are_rejected_and_the_largest_record_stays_deliverable(self):
        before = (len(self.p.events), copy.deepcopy(self.p.state["decisions"]))
        for bad in ([{"type": "commit", "id": "abcdef1", "repo": "r" * 70000}], [{"type": "task", "id": "t" * 201}]):
            with self.subTest(size=len(str(bad))), self.assertRaises(Problem):
                self.relay(covers=bad)
        self.assertEqual(before, (len(self.p.events), self.p.state["decisions"]))
        widest = [{"type": "commit", "id": "f" * 40, "repo": "é" * 150} for _ in range(20)]
        aid = self.relay(scope="s" * 1000, quote="q" * 2000, covers=widest)["approval_id"]
        out = self.p.deliver(self.b["credential"], max_bytes=64000)
        self.assertIn(aid, [m["data"]["id"] for m in out["messages"] if m["kind"] == "approval"])
        self.assertEqual(widest, self.p.inspect(self.b["credential"], "decisions", key=aid, limit=1)["items"][0]["covers"])

    def test_approvals_reach_and_wake_other_agents(self):
        seq = len(self.p.events)
        aid = self.relay(who=self.b)["approval_id"]
        self.assertTrue(self.p.has_updates(seq, self.a["agent_id"]))
        out = self.p.deliver(self.a["credential"])
        self.assertEqual([aid], [m["data"]["id"] for m in out["messages"] if m["kind"] == "approval"])


if __name__ == "__main__":
    unittest.main()
