"""Deterministic scheduler tests with real workspace facts and bounded fake execution."""

import hashlib
import tempfile
import threading
import unittest
from pathlib import Path

from ascendfirst.actions import ActionService
from ascendfirst.eval import VERIFIED, source_identity
from ascendfirst.runtime import EventHub
from ascendfirst.store import Store, encode, new_id, now
from ascendfirst.tickets import Tickets, ticket_role_model


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class EvaluatorFixture:
    def __init__(self, store):
        self.store = store
        self.prepared = []

    def run(self, ticket, run_id, status, parent=None):
        obj = self.store.put_object(run_id.encode())
        source = {"example.txt": {"hash": obj["hash"], "mode": 0}}
        self.store.write("""INSERT INTO runs(id,ticket_id,attempt_no,parent_run_id,source_hash,eval_key,status,units,
                                             manifest,result,created_at)
                            VALUES (?,?,?,?,?,?,?,1,?,?,?)""",
                         (run_id, ticket["id"], ticket["attempt_no"], parent, source_identity(source), digest("eval-" + run_id),
                          status, encode({"source": source, "artifacts": [], "contract_digest": digest("contract")}),
                          encode({"verified": status == VERIFIED, "metrics": {"latency": 20}}), now()))

    def prepare(self, ticket_id, cancel):
        ticket = self.store.ticket(ticket_id)
        self.prepared.append((ticket_id, ticket["attempt_no"]))
        if ticket["baseline_run_id"] is None:
            baseline = f"{ticket_id}-baseline"
            self.run(ticket, baseline, VERIFIED)
            self.store.write("UPDATE tickets SET baseline_run_id=?,champion_run_id=?,version=version+1 WHERE id=?",
                             (baseline, baseline, ticket_id))
        checkout = self.store.state_dir / "tickets" / ticket_id / "attempts" / str(ticket["attempt_no"]) / "draft"
        checkout.mkdir(parents=True, exist_ok=True)
        return checkout


class RuntimeFixture:
    def __init__(self, store):
        self.store = store
        self.evaluator = EvaluatorFixture(store)
        self.events = EventHub()
        self.actions = ActionService(store)
        self._condition = threading.Condition()
        self._closed = False
        self._active = None
        self.planner_calls = []

    def role_model(self, role, initial=None):
        return ticket_role_model(initial or {}, role)

    def complete(self, messages, tools, model_id, purpose, **_):
        assert purpose == "ticket_planner"
        assert {item["name"] for item in tools} <= {
            "list_files", "read_file", "search_files", "read_run", "history_read", "read_ticket_input",
            "analyze_profile", "compare_outputs", "list_official_docs", "read_official_doc"}
        self.planner_calls.append(messages)
        return {"content": '{"steps":["Read the frozen contract and run facts."]}'}

    def _redact(self, text):
        return text

    def _auto_distill(self, ticket):
        pass


class TicketControllerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        self.project = self.store.save_project({"root": str(root)})
        self.runtime = RuntimeFixture(self.store)

    def ticket(self, **budget):
        return self.store.create_ticket(self.project["id"], "Use the original goal",
                                        {"execution_grant": {"contract_digest": digest("contract"), "budget_grant": budget}})

    def controller(self, coder):
        self.service = Tickets(self.runtime, coder_factory=coder)
        self.addCleanup(self.service.close)
        return self.service

    def wait_status(self, ticket, status):
        def done():
            return self.store.ticket(ticket["id"])["status"] == status
        with self.runtime._condition:
            self.assertTrue(self.runtime._condition.wait_for(done, timeout=3), self.store.ticket(ticket["id"]))
        return self.service.detail(ticket["id"])

    def control(self, ticket_id, kind):
        action = new_id()
        self.store.write("INSERT INTO actions VALUES (?,?,?,?,?,?,?,?,?,'running',NULL,?,?)",
                         (action, action, digest(action), "control_plane", kind, ticket_id, "{}", "{}", 0, now(), now()))
        return self.service.control({"ticket_id": ticket_id}, {"id": action, "kind": kind, "bindings": {}})

    def test_first_baseline_question_gets_advice_once_and_continuation_keeps_it(self):
        ticket = self.ticket(max_cycles=4)
        store, self_outer = self.store, self

        class Coder:
            def __init__(self, runtime, ticket_id, cancel, *, attempt_no, input_cut, plan, draft,
                         reserve_model_call, reserve_repair, max_model_calls, save_stage):
                self.attempt_no = attempt_no
                self.reserve = reserve_model_call
                self.ticket = store.ticket(ticket_id)
                self_outer.assertIsNotNone(self.ticket["baseline_run_id"])
                expected = {} if attempt_no == 1 else {"steps": ["Read the frozen contract and run facts."]}
                self_outer.assertEqual(plan, expected)

            def run(self):
                self.reserve()
                if self.attempt_no == 2:
                    return {"outcome": "continue", "summary": "One explicitly requested cycle"}
                if self.attempt_no == 4:
                    return {"outcome": "complete", "summary": "The earlier advice was available and reviewed."}
                return {"outcome": "request_plan", "reason": "Same old evidence",
                        "evidence_refs": [self.ticket["baseline_run_id"]], "unresolved": "Still the same baseline"}

        self.controller(Coder).start()
        outcome = self.wait_status(ticket, "completed")
        self.assertEqual(len(self.runtime.planner_calls), 1)
        self.assertEqual([cycle["progress"]["model_calls"] for cycle in outcome["cycles"]], [1, 2, 1, 1])
        self.assertFalse(self.store.messages(f'ticket:{ticket["id"]}'))

    def test_new_explicit_coder_evidence_can_replan_and_delivery_sleeps(self):
        ticket = self.ticket()
        runtime = self.runtime

        class Coder:
            def __init__(self, runtime, ticket_id, cancel, *, attempt_no, reserve_model_call, **_):
                self.ticket = runtime.store.ticket(ticket_id)
                self.attempt_no = attempt_no
                self.reserve = reserve_model_call

            def run(self):
                self.reserve()
                if self.attempt_no == 1:
                    runtime.evaluator.run(self.ticket, "fresh-failure", "failed", self.ticket["baseline_run_id"])
                    return {"outcome": "request_plan", "reason": "Need a viable alternative",
                            "evidence_refs": ["fresh-failure"], "unresolved": "Which candidate fits?"}
                return {"outcome": "deliver", "summary": "Freeze the actual verified champion",
                        "run_id": self.ticket["champion_run_id"]}

        self.controller(Coder).start()
        delivered = self.wait_status(ticket, "delivered")
        consultation, = runtime.planner_calls
        self.assertIn("fresh-failure", consultation[-1]["content"])
        self.assertTrue(delivered["last_delivery"]["digest"])
        self.assertEqual(len(runtime.store.query("SELECT id FROM deliveries")), 1)
        self.assertEqual(delivered["cycles"][-1]["status"], "delivered")
        self.assertIsNone(self.service._queue_head())

    def test_pause_and_resume_refuse_stale_delivery_and_freeze_new_input_cut(self):
        ticket = self.ticket()
        entered = threading.Event()
        release = threading.Event()
        cuts = []

        class Coder:
            def __init__(self, runtime, ticket_id, cancel, *, attempt_no, input_cut, reserve_model_call, **_):
                cuts.append(input_cut)
                self.first = attempt_no == 1
                self.reserve = reserve_model_call

            def run(self):
                self.reserve()
                if self.first:
                    entered.set()
                    release.wait(3)
                    return {"outcome": "deliver", "summary": "Stale delivery attempt"}
                return {"outcome": "complete", "summary": "Fresh cycle finished"}

        self.controller(Coder).start()
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(3))
        self.control(ticket["id"], "pause_ticket")
        self.control(ticket["id"], "resume_ticket")
        release.set()
        completed = self.wait_status(ticket, "completed")
        self.assertFalse(self.runtime.store.query("SELECT id FROM deliveries"))
        self.assertEqual(self.runtime.planner_calls, [])
        self.assertEqual(cuts, [0, 2])
        self.assertEqual(completed["attempt_no"], 2)
        self.assertEqual(completed["cycles"][0]["status"], "paused")

    def test_restart_recovers_running_ticket_and_reserved_run_without_dispatch(self):
        ticket = self.ticket()
        self.store.update_ticket(ticket["id"], status="running")
        self.store.write("UPDATE cycles SET status='running',plan=? WHERE ticket_id=?",
                         (encode({"status": "running", "key": digest("claimed-plan")}), ticket["id"]))
        self.runtime.evaluator.run(ticket, "unfinished", "running")
        self.controller(lambda *args, **kw: self.fail("recovery must not wake existing Planner or Coder")).start()
        paused = self.wait_status(ticket, "paused")
        self.assertEqual(paused["cycles"][0]["plan"]["status"], "interrupted")
        self.assertEqual(self.store.run("unfinished")["status"], "stale")
        self.assertFalse(self.runtime.planner_calls)

    def test_repeating_exact_trusted_replan_reuses_the_plan(self):
        ticket = self.ticket(max_cycles=3)

        class Coder:
            def __init__(self, runtime, ticket_id, cancel, *, reserve_model_call, **_):
                self.reserve = reserve_model_call

            def run(self):
                self.reserve()
                return {"outcome": "complete", "summary": "Bounded cycle complete"}

        self.controller(Coder).start()
        self.wait_status(ticket, "completed")
        self.service.replan(ticket["id"], "User requested an explicit review")
        self.wait_status(ticket, "completed")
        self.service.replan(ticket["id"], "User requested an explicit review")
        detail = self.wait_status(ticket, "completed")
        self.assertEqual(len(self.runtime.planner_calls), 1)
        self.assertEqual([cycle["progress"]["model_calls"] for cycle in detail["cycles"]], [1, 2, 1])
        self.assertEqual(detail["cycles"][-1]["plan"]["key"], detail["cycles"][-2]["plan"]["key"])
        self.assertEqual([row["kind"] for row in detail["inputs"]], ["replan", "replan"])

    def test_user_can_retry_failed_plan_with_the_same_reason_and_reuse_success(self):
        ticket = self.ticket(max_cycles=4)
        complete = self.runtime.complete

        def fail_first(messages, **kwargs):
            reply = complete(messages, **kwargs)
            return {"content": ""} if len(self.runtime.planner_calls) == 1 else reply

        class Coder:
            def __init__(self, *args, **kwargs):
                pass

            def run(self):
                return {"outcome": "complete", "summary": "Done"}

        self.runtime.complete = fail_first
        self.controller(Coder).start()
        self.wait_status(ticket, "completed")
        reason = "Review the explicit plan"
        self.service.replan(ticket["id"], reason)
        self.wait_status(ticket, "blocked")
        self.service.replan(ticket["id"], reason)
        self.wait_status(ticket, "completed")
        self.assertEqual(len(self.runtime.planner_calls), 2)
        self.service.replan(ticket["id"], reason)
        self.wait_status(ticket, "completed")
        self.assertEqual(len(self.runtime.planner_calls), 2)

    def test_physical_ceiling_and_authorized_cap_are_distinct(self):
        ticket = self.store.create_ticket(self.project["id"], "Compare paired samples", {
            "contract": {"acceptance": {"paired_pairs": 3}},
            "execution_grant": {"budget_grant": {"max_evals": 5, "max_physical_runs": 7}},
        })
        self.controller(lambda *_: None)
        detail = self.service.detail(ticket["id"])
        self.assertEqual(detail["physical_eval_ceiling"], 25)
        self.assertEqual(detail["budget"]["max_physical_runs"], 7)


if __name__ == "__main__":
    unittest.main()
