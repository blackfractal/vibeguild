"""Stored deliveries: ack-then-deliver in one event, exact redelivery, and the request-ID retry contract."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vibeguild import core
from vibeguild.core import Project, Problem


class DeliveryTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
