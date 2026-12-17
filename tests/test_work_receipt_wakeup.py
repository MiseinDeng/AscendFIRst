"""Return detached commands to their issuing session during active work."""

import json
import threading
import time
import unittest
from unittest.mock import patch

if __package__:
    from . import test_autonomous_work as jobs
else:
    import test_autonomous_work as jobs


class WorkReceiptWakeup(unittest.TestCase):
    open = jobs.AutonomousWork.open
    submit = jobs.AutonomousWork.submit
    wait = jobs.AutonomousWork.wait
    respond = jobs.AutonomousWork.respond

    def setUp(self):
        jobs.AutonomousWork.setUp(self)
        self.app.work_concurrency = 2

    def waiting_owner(self, generation):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.errors:
                raise self.errors[0]
            row = self.app.store.one("""SELECT * FROM work_items WHERE ticket_id=?
                AND brief='Record command results' AND status='waiting' AND generation=?""",
                                     (self.ticket, generation))
            if row:
                return row
            time.sleep(.02)
        self.fail(f"Command owner did not wait in generation {generation}")

    def test_failed_assignment_reaches_review_before_slow_sibling_finishes(self):
        from ascendfirst.work_agent import WorkAgent
        original_run = WorkAgent.run
        started, release, reviewed = threading.Event(), threading.Event(), threading.Event()
        repaired = threading.Event()
        callbacks = []

        def execute(actor):
            if actor.item["brief"] == "Check correctness":
                self.assertTrue(started.wait(6))
                raise ValueError("No valid verification result")
            outcome = original_run(actor)
            if actor.item["brief"] == "Repair and verify":
                repaired.set()
            return outcome

        def model(facts, messages, role, scope):
            if role == "ticket_coder":
                if facts["assignment"] == "Repair and verify":
                    self.assertFalse(release.is_set())
                    return jobs.tools(jobs.write("80"), ("run_eval", {}), jobs.finish("Verified candidate"))
                started.set()
                self.assertTrue(release.wait(18))
                return jobs.tools(jobs.finish("Baseline complete"))
            if "returns" not in facts:
                return jobs.tools(jobs.delegate("Check correctness"), jobs.delegate("Measure baseline"),
                                  jobs.finish("Delegated", wait_for="implementation evidence"))
            callbacks.append(facts["returns"])
            if not release.is_set():
                self.assertIn("No valid verification result", facts["failed_returns"][0]["summary"])
                self.assertEqual([item["brief"] for item in facts["in_flight"]], ["Measure baseline"])
                reviewed.set()
                return jobs.tools(jobs.delegate("Repair and verify"),
                                  jobs.finish("Requested repair", wait_for="remaining evidence"))
            return jobs.tools(jobs.finish("Reviewed both results", close_ticket=True))

        with patch.object(WorkAgent, "run", execute):
            try:
                self.submit(model)
                self.assertTrue(started.wait(5))
                self.assertTrue(reviewed.wait(3), "Failed assignment waited for an unrelated sibling")
                failed = self.app.store.one("SELECT id FROM work_items WHERE ticket_id=? AND status='failed'",
                                            (self.ticket,))
                self.assertIn(failed["id"], callbacks[0])
                self.assertTrue(repaired.wait(8), "Repair waited for the slow sibling")
                ticket = self.app.store.ticket(self.ticket)
                self.assertEqual(self.app.store.run(ticket["champion_run_id"])["evidence"]["metrics"]["cost"], 80)
                self.assertEqual((self.root / "variant").read_text(), "100")
                time.sleep(.25)
                self.assertEqual(len(callbacks), 1)
            finally:
                release.set()
            self.wait("completed")
        self.assertEqual(len(callbacks), 2)

    def test_each_receipt_returns_to_its_owner_while_a_sibling_is_running(self):
        self.app.actions.set_policy("unrestricted_turbo", expected_version=0)
        commands = ("first fixture", "second fixture")
        started = {command: threading.Event() for command in commands}
        release = {command: threading.Event() for command in commands}
        received = {command: threading.Event() for command in commands}
        sibling_started, release_sibling = threading.Event(), threading.Event()
        receipts = []

        def run(command, cwd, timeout, *, cancel):
            started[command].set()
            self.assertTrue(release[command].wait(20))
            self.assertFalse(cancel())
            return {"stdout": command, "stderr": "", "exit_code": 0}

        def model(facts, messages, role, scope):
            if role == "ticket_planner":
                if "returns" in facts:
                    return jobs.tools(jobs.finish("Reviewed the work", close_ticket=True))
                return jobs.tools(jobs.delegate("Record command results"), jobs.delegate("Slow sibling"),
                                  jobs.finish("Delegated work"))
            if facts["assignment"] == "Slow sibling":
                sibling_started.set()
                self.assertTrue(release_sibling.wait(20))
                return jobs.tools(jobs.finish("Independent work finished"))
            if not facts.get("resumed"):
                return jobs.tools(*(("run_command", {"command": command}) for command in commands),
                                  jobs.finish("Wait for command results"))
            self.assertFalse(release_sibling.is_set())
            index = len(receipts)
            command = commands[index]
            receipt_id, = facts["command_receipts"]
            if messages[-1]["role"] == "user":
                return jobs.tools(("run_command", {"receipt_id": receipt_id}))
            result = json.loads(messages[-1]["content"])
            self.assertEqual((result["receipt_id"], result["status"], result["stdout"]),
                             (receipt_id, "succeeded", command))
            receipts.append((scope, receipt_id, facts.get("pending_command_receipts", [])))
            received[command].set()
            return jobs.tools(jobs.finish("Recorded command result"))

        with patch("ascendfirst.work_execution.run_command", side_effect=run) as launch:
            try:
                self.submit(model)
                self.assertTrue(sibling_started.wait(5))
                for command in commands:
                    self.assertTrue(started[command].wait(5))
                original = self.waiting_owner(1)
                first_id, second_id = json.loads(original["result"])["pending"]

                release[commands[0]].set()
                self.assertTrue(received[commands[0]].wait(4), "First receipt waited for active sibling work")
                resumed = self.waiting_owner(2)
                self.assertEqual((resumed["id"], resumed["session_id"], resumed["role"]),
                                 (original["id"], original["session_id"], original["role"]))
                self.assertEqual(json.loads(resumed["result"])["pending"], [second_id])
                self.assertEqual(self.app.actions.get(second_id)["status"], "running")

                release[commands[1]].set()
                self.assertTrue(received[commands[1]].wait(4), "Second receipt waited for active sibling work")
            finally:
                for event in release.values():
                    event.set()
                release_sibling.set()
            self.wait("completed")

        scope = f"work:{self.ticket}:{original['session_id']}"
        self.assertEqual(receipts, [(scope, first_id, [second_id]), (scope, second_id, [])])
        self.assertEqual(launch.call_count, 2)
