"""Recover persisted work after reopening the store at a worker crash boundary."""

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ascendfirst.runtime import Runtime
from ascendfirst.tickets import Tickets
from ascendfirst.work_agent import WorkAgent
from ascendfirst.workboard import WorkBoard

if __package__:
    from .test_work_prefix import signed_group
else:
    from test_work_prefix import signed_group


class WorkRecovery(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.requests = []
        self.answers = []
        self.enterContext(patch("ascendfirst.providers._request", side_effect=self.respond))
        self.runtime = self.open_without_scheduler()
        self.runtime.providers.save({"id": "fixture", "protocol": "anthropic", "model": "fixture",
                                     "base_url": "http://127.0.0.1:9", "context_window": 65536,
                                     "capabilities": {"anthropic_cache": False}})
        root = self.home / "project"
        root.mkdir()
        (root / "variant").write_text("8", encoding="utf-8")
        (root / "check.py").write_text(
            "import json,sys\nfrom pathlib import Path\n"
            "cost=int(Path('variant').read_text())\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified': cost>0, 'metrics': {'cost': cost}}))\n",
            encoding="utf-8")
        self.project = self.runtime.save_contract(root, {"writable": ["variant"], "trusted_execution": ["check.py"],
            "stages": {"check": {"command": ["{python}", "-B", "check.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "direction": "min", "unit": "points"}]})["project"]["id"]

    def open_without_scheduler(self):
        with patch.object(Tickets, "start"):
            runtime = Runtime(self.home / "state", work_protocol=2)
        self.addCleanup(runtime.close)
        return runtime

    def respond(self, profile, key, wire, budget, discovery=False):
        self.requests.append(json.loads(wire))
        if not self.answers:
            raise AssertionError("Recovery dispatched an unexpected model call")
        return self.answers.pop(0)

    def start_work(self, max_calls):
        self.ticket = self.runtime.create_ticket(self.project, "Verify and reduce cost.", {
            "criteria": {"cost": {"metric": "cost", "op": "at_most", "value": 2}},
            "budget_grant": {"max_cycles": 3, "max_evals": 3, "max_model_calls": max_calls,
                             "max_model_calls_per_cycle": max_calls}})["id"]
        service = self.runtime.tickets_service
        claimed, cut = service._claim(self.ticket)
        cancel = threading.Event()
        draft = service._prepare(claimed, cut, cancel)
        service._phase(self.ticket, claimed["attempt_no"], cut, cancel, "work", plan={"status": "not_requested"})
        board = WorkBoard(service, self.runtime.ticket(self.ticket), cut, cancel, draft)
        board.dispatch("coder", "Measure the reduced candidate.", kind="initial")
        return board, board.claim()

    def reopen(self):
        self.runtime.close()
        self.runtime = self.open_without_scheduler()
        self.runtime.tickets_service.start()
        limit = time.monotonic() + 6
        while time.monotonic() < limit:
            detail = self.runtime.tickets_service.detail(self.ticket)
            if detail["status"] not in {"running", "queued"}:
                return detail
            time.sleep(0.02)
        self.fail(self.runtime.tickets_service.detail(self.ticket))

    def test_complete_terminal_group_settles_without_another_call_or_evaluation(self):
        board, item = self.start_work(max_calls=1)
        self.answers.append(signed_group("existing-complete-group",
            ("write_file", "write-once", {"path": "variant", "content": "2"}), ("run_eval", "run-once", {})))
        # The live actor has committed all tool receipts. Termination here leaves its work claim unsettled.
        outcome = WorkAgent(board, item).run()
        self.assertEqual(outcome["outcome"], "deliver")
        self.assertEqual(board.get(item["id"])["status"], "running")
        self.assertIsNone(WorkAgent.recovered_result(board, item), "A running cycle is not a recovery")
        final = self.reopen()
        self.assertEqual(final["status"], "delivered", final.get("summary"))
        self.assertEqual(final["consumed"]["model_calls"], 1)
        self.assertEqual(final["consumed"]["evals"], 2)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(final["champion_run_id"], outcome["run_id"])
        saved = self.runtime.store.one("SELECT result,generation,status FROM work_items WHERE id=?", (item["id"],))
        self.assertEqual(saved["status"], "finished")
        self.assertEqual(saved["generation"], item["generation"])
        self.assertEqual(json.loads(saved["result"]), outcome)

    def test_closed_nonterminal_group_replays_original_signature_after_cold_start(self):
        board, item = self.start_work(max_calls=2)
        checkpoint = signed_group("existing-private-signature",
            ("write_file", "before-interruption-write", {"path": "variant", "content": "2"}),
            ("read_file", "before-interruption-read", {"path": "variant"}))
        self.answers.extend([checkpoint, signed_group("complete-measurement", ("run_eval", "check-after-restart", {}))])
        worker = WorkAgent(board, item)
        reserve = worker.reserve_model_call
        reservations = iter((True, False))

        def interrupt_before_next_request():
            if next(reservations):
                return reserve()
            raise InterruptedError("Simulated worker exit before the next model dispatch")

        worker.reserve_model_call = interrupt_before_next_request
        with self.assertRaises(InterruptedError):
            worker.run()
        self.assertIsNotNone(worker.activity)
        self.assertEqual(len(self.requests), 1)
        final = self.reopen()
        self.assertEqual(final["status"], "delivered", final.get("summary"))
        self.assertEqual(final["consumed"]["model_calls"], 2)
        self.assertEqual(final["consumed"]["evals"], 2)
        first, continued = self.requests
        # Cache annotations can move; logical message blocks and native signature must be unchanged.
        for request in (first, continued):
            for turn in request["messages"]:
                for block in turn["content"]:
                    block.pop("cache_control", None)
        self.assertEqual(first["messages"], continued["messages"][:len(first["messages"])])
        assistant, results = continued["messages"][len(first["messages"]):]
        self.assertEqual(assistant, {"role": "assistant", "content": checkpoint["content"]})
        self.assertEqual([item["tool_use_id"] for item in results["content"]],
                         ["before-interruption-write", "before-interruption-read"])
        self.assertEqual(json.loads(results["content"][1]["content"])["content"], "2")

    def mark_recovered(self):
        self.runtime.store.write("UPDATE cycles SET progress=json_set(progress,'$.recovered',json('true')) WHERE ticket_id=?",
                                 (self.ticket,))

    def test_incomplete_terminal_group_cannot_settle(self):
        board, item = self.start_work(max_calls=1)
        self.answers.append(signed_group("incomplete-group",
            ("write_file", "complete-first-tool", {"path": "variant", "content": "2"}),
            ("finish", "lost-final-receipt", {"summary": "Return the working draft"})))
        add = self.runtime.store.add_message

        def stop_before_final_receipt(scope, role, content, **kwargs):
            if isinstance(content, dict) and content.get("tool_call_id") == "lost-final-receipt":
                raise InterruptedError("Simulated exit before terminal receipt commit")
            return add(scope, role, content, **kwargs)

        with patch.object(self.runtime.store, "add_message", new=stop_before_final_receipt), self.assertRaises(InterruptedError):
            WorkAgent(board, item).run()
        self.mark_recovered()
        self.assertIsNone(WorkAgent.recovered_result(board, item))
        self.assertEqual(board.get(item["id"])["status"], "running")

    def test_finished_receipt_is_ignored_after_settlement_or_new_context(self):
        board, item = self.start_work(max_calls=1)
        self.answers.append(signed_group("return-recovery-candidate", ("finish", "complete", {"summary": "Read only"})))
        expected = WorkAgent(board, item).run()
        self.mark_recovered()
        self.assertEqual(WorkAgent.recovered_result(board, item), expected)
        for changes in ({"generation": item["generation"] + 1}, {"input_cut": item["input_cut"] + 1},
                        {"result": {"pending": ["pending-receipt"]}},
                        {"context": {**item["context"], "reply_to": "issuer"}},
                        {"context": {**item["context"], "resume": True}}):
            with self.subTest(changes=changes):
                self.assertIsNone(WorkAgent.recovered_result(board, {**item, **changes}))
        board.settle(item, "finished", expected)
        self.assertIsNone(WorkAgent.recovered_result(board, item))

    def test_continue_and_failed_sibling_receipts_are_not_recovered_as_completion(self):
        for reply in (
            signed_group("continue", ("continue_cycle", "another-slice", {"summary": "Continue inspection"})),
            signed_group("failed-sibling", ("read_file", "missing-file", {"path": "missing.c"}),
                         ("finish", "attempted-return", {"summary": "No file available"})),
        ):
            with self.subTest(signature=reply["content"][0]["signature"]):
                board, item = self.start_work(max_calls=1)
                self.answers.append(reply)
                WorkAgent(board, item).run()
                self.mark_recovered()
                self.assertIsNone(WorkAgent.recovered_result(board, item))
