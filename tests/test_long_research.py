"""User journeys through the real controller, isolated CPU processes and a virtual ticket clock."""

from collections import deque
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from ascendfirst import continuation, delivery
from ascendfirst.providers import ProviderError
from ascendfirst.runtime import Runtime


class ResearchClock:
    """Accelerate only the ticket timer. Child processes and HTTP keep their real clocks."""

    def __init__(self):
        self.offset = 0

    def time(self):
        return time.time() + self.offset

    def now(self):
        return datetime.fromtimestamp(self.time(), timezone.utc).isoformat()


class PersistentResearch(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = ResearchClock()
        self.enterContext(patch("ascendfirst.tickets.time", self.clock))
        self.enterContext(patch("ascendfirst.tickets.now", self.clock.now))
        self.script = deque()
        self.planner = deque()
        self.planner_facts = []
        self.calls = []
        self.open()
        self.root = self.home / "example"
        self.root.mkdir()
        (self.root / "variant").write_text("100")
        (self.root / "test.py").write_text(
            "from pathlib import Path\nimport json,sys\n"
            "x=int(Path('variant').read_text())\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified':x>0,'metrics':{'cost':x}}))\n")
        self.project = self.app.save_contract(self.root, {
            "writable": ["variant"], "stages": {"test": {
                "command": ["{python}", "{source_dir}/test.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
            "acceptance": {"paired_pairs": 1, "comparison_anchor": "champion"}})["project"]["id"]

    def open(self):
        self.app = Runtime(self.home / "state", work_protocol=1)
        self.addCleanup(self.app.close)
        self.app.providers.complete = self.complete

    def advance(self, seconds):
        with self.app._condition:
            self.clock.offset += seconds
            self.app._condition.notify_all()

    def complete(self, messages, *, purpose, **kwargs):
        self.calls.append(purpose)
        if purpose == "ticket_planner":
            self.planner_facts.append(json.loads(messages[-1]["content"]))
            action = self.planner.popleft() if self.planner else {"approach": "Compare a new implementation."}
            if isinstance(action, Exception):
                raise action
            return {"content": json.dumps(action)}
        self.assertEqual(purpose, "ticket_coder")
        step = self.script.popleft()
        if isinstance(step, Exception):
            raise step
        if isinstance(step, tuple):
            seconds, step = step
            self.advance(seconds)
        if type(step) is int:
            calls = [("write_file", {"path": "variant", "content": str(step)}), ("run_eval", {})]
        elif step == "edit":
            calls = [("write_file", {"path": "variant", "content": "75"})]
        elif step == "measure":
            calls = [("run_eval", {})]
        else:
            calls = [(step, {"summary": "Measured the current variant."})]
        return {"content": "", "tool_calls": [{"id": f"test-{len(self.calls)}-{n}", "name": key,
                                               "arguments": args} for n, (key, args) in enumerate(calls)]}

    def submit(self, *, replan=None, **limits):
        with self.app._condition:
            ticket = self.app.create_ticket(self.project, "持续优化这个算子，保留可以复验的成果。", {
                "continue_research": True, "budget_grant": limits, "distill": False,
                "criteria": {"cost": {"metric": "cost", "op": "improve_percent", "value": 5}}})["id"]
            if replan is not None:
                self.app.replan_ticket(ticket, reason=replan)
        return ticket

    def wait(self, ticket, until, timeout=15):
        with self.app._condition:
            def ready():
                d = self.app.tickets_service.detail(ticket)
                if until(d):
                    return d
                if d["status"] not in {"queued", "running"}:
                    self.fail(f'{ticket} ended unexpectedly: {d["status"]}, {d["summary"]}, {d["consumed"]}')
            done = self.app._condition.wait_for(ready, timeout=timeout)
            if not done:
                d = self.app.tickets_service.detail(ticket)
                self.fail(f'Timed out: {d["status"]} {d["summary"]} {d["consumed"]}, {d["wait_reason"]}')
        return done

    def source(self, receipt):
        with zipfile.ZipFile(io.BytesIO(delivery.read_archive(self.app.store, receipt))) as archive:
            return int(archive.read("source/variant"))

    def baseline_steps(self, *outcomes):
        observations = self.home / "baseline-steps.json"
        observations.write_text(json.dumps(outcomes), encoding="utf-8")
        (self.root / "test.py").write_text(
            "from pathlib import Path\nimport json,sys\n"
            f"steps = Path({str(observations)!r})\n"
            "remaining=json.loads(steps.read_text(encoding='utf-8'))\n"
            "item=remaining.pop(0)\nsteps.write_text(json.dumps(remaining),encoding='utf-8')\n"
            "report={'verified': True, 'metrics': {'cost': item}} if isinstance(item, int) else "
            "{'status':'environment_unavailable','error':item,'verified':False,'metrics':{}}\n"
            "Path(sys.argv[1]).write_text(json.dumps(report),encoding='utf-8')\n", encoding="utf-8")

    def test_thirty_six_hours_no_implicit_short_job_limits_or_repeated_stages(self):
        self.check_research_span(1)

    def test_a_single_allowed_cycle_can_still_publish_several_stages(self):
        self.check_research_span(1, max_cycles=1)

    def test_thirty_six_hours_over_nine_short_model_slices_produce_the_same_work(self):
        self.check_research_span(9, max_model_calls_per_cycle=2, max_cycles=9)

    def check_research_span(self, cycles, **limits):
        for cost in (90, 101, 102, 103, 104, 85, 84, 83, 82):
            self.script.extend([cost, (4 * 3600, "deliver")])
        self.script.append("unexpected")
        ticket = self.submit(max_seconds=36 * 3600, **limits)
        done = self.wait(ticket, lambda d: d["status"] == "delivered", timeout=35)
        self.assertEqual(done["consumed"], {"cycles": cycles, "evals": 13, "physical_runs": 25,
                                            "repairs": 0, "model_calls": 18})
        # The objective uses the initial implementation. A new champion compared
        # with its immediate predecessor alone cannot prove that objective.
        checks = [r for r in done["runs"] if r.get("paired", {}).get("reference") == "baseline"]
        self.assertEqual([r["metrics"]["cost"] for r in checks], [85, 84, 83])
        self.assertTrue(all(r["ref_run_id"] == done["baseline_run_id"] for r in checks))
        self.assertEqual(done["assessment"]["status"], "insufficient")
        self.assertEqual(done["deliveries"][1]["manifest"]["assessment"]["status"], "met")
        self.assertEqual(done["timing"]["remaining_seconds"], 0)
        self.assertIn("time budget", done["cycles"][-1]["progress"]["stop_reason"])
        self.assertEqual([self.source(d) for d in done["deliveries"]], [82, 83, 84, 85, 90])
        self.assertEqual([d["attempt_no"] for d in done["deliveries"]], [1] * 5 if cycles == 1 else [9, 8, 7, 6, 1])
        self.assertEqual(self.calls, ["ticket_coder"] * 18)
        self.assertEqual(list(self.script), ["unexpected"])
        self.assertEqual((self.root / "variant").read_text(), "100")

    def test_no_time_limit_review_gets_an_alternative_then_sleeps_for_evidence(self):
        self.planner.extend([{"approach": "different algorithm"}, {"wait_for": "Need a distinct input range to test."}])
        self.script.extend([91, "finish", 74, "finish"])
        ticket = self.submit()
        waiting = self.wait(ticket, lambda d: d["wait_reason"] == "no_new_evidence")
        self.assertIsNone(waiting["timing"]["deadline_at"])
        self.assertEqual(self.source(waiting["last_delivery"]), 74)
        self.assertEqual(len(waiting["deliveries"]), 2)
        self.assertEqual(self.calls, ["ticket_coder", "ticket_coder", "ticket_planner",
                                      "ticket_coder", "ticket_coder", "ticket_planner"])
        self.assertEqual([facts["phase"] for facts in self.planner_facts], ["research_review", "research_review"])
        self.assertEqual(self.app.wait_for_ticket(ticket, None), "waiting")
        calls = self.calls[:]
        for delta in (1801, 7201, 28801, 115201):
            before = waiting["retry_at"]
            self.advance(delta)
            waiting = self.wait(ticket, lambda d: d["retry_at"] and d["retry_at"] > before)
            self.assertEqual(self.calls, calls)
        self.app.close()
        self.open()
        self.assertEqual(self.app.tickets_service.detail(ticket)["retry_at"], waiting["retry_at"])
        self.script.extend([68, "finish"])
        self.planner.extend([{"approach": "try adjusted workload"}, {"wait_for": "New data."}])
        self.app.steer_ticket(ticket, "有了另一组输入，可以试另一种布局。")
        later = self.wait(ticket, lambda d: d["wait_reason"] == "no_new_evidence" and len(d["deliveries"]) == 3)
        self.assertEqual(self.source(later["last_delivery"]), 68)
        self.assertEqual(self.source(waiting["last_delivery"]), 74)
        self.assertEqual(self.planner_facts[-2]["reason"], "Approved steering")
        self.assertEqual(self.planner_facts[-1]["phase"], "research_review")
        self.app.stop_ticket(ticket)
        self.assertEqual(self.app.ticket(ticket)["status"], "stopped")

    def test_model_interruption_releases_worker_and_recovers_original_draft_across_restart(self):
        self.script.extend(["edit", ProviderError("Endpoint busy", "transient", retry_at=self.clock.time()+600)])
        ticket = self.submit(max_seconds=7200, max_cycles=1, max_model_calls=4)
        waiting = self.wait(ticket, lambda d: d["wait_reason"] == "model_unavailable")
        self.assertEqual(waiting["consumed"]["model_calls"], 2)
        self.assertEqual(self.calls, ["ticket_coder", "ticket_coder"])
        other = self.app.create_ticket(self.project, "Verify original.", {
            "criteria": {"checked": {"op": "verified"}}, "distill": False})["id"]
        self.wait(other, lambda d: d["status"] == "delivered")
        self.app.close()
        self.open()
        self.script.extend(["measure", "deliver"])
        self.advance(610)
        done = self.wait(ticket, lambda d: d["status"] == "delivered")
        self.assertEqual(done["timing"]["deadline_at"], waiting["timing"]["deadline_at"])
        self.assertEqual(done["consumed"]["model_calls"], 4)
        self.assertEqual(done["attempt_no"], 1)
        self.assertEqual(done["consumed"]["evals"], 2)
        self.assertEqual(self.source(done["last_delivery"]), 75)

    def test_explicit_replan_interruption_does_not_duplicate_baseline(self):
        self.planner.append(ProviderError("network", "transient", retry_at=self.clock.time()+30))
        self.script.extend([87, "deliver"])
        reason = "Reconsider the comparison strategy against the measured baseline."
        ticket = self.submit(max_evals=2, replan=reason)
        first = self.wait(ticket, lambda d: d["wait_reason"] == "model_unavailable")
        self.assertEqual(first["consumed"]["evals"], 1)
        self.assertEqual([facts["reason"] for facts in self.planner_facts], [reason])
        self.advance(35)
        done = self.wait(ticket, lambda d: d["status"] == "delivered")
        self.assertEqual(done["baseline_run_id"], first["baseline_run_id"])
        self.assertEqual(done["consumed"]["evals"], 2)
        self.assertEqual(done["consumed"]["model_calls"], 4)
        self.assertEqual(done["attempt_no"], 1)
        self.assertEqual([facts["reason"] for facts in self.planner_facts], [reason, reason])
        self.assertEqual(self.calls, ["ticket_planner", "ticket_planner", "ticket_coder", "ticket_coder"])
        self.assertEqual(self.source(done["last_delivery"]), 87)

    def test_stop_while_waiting_never_reissues_or_evaluates_unmeasured_work(self):
        self.script.extend(["edit", ProviderError("offline", "transient", retry_at=self.clock.time()+70)])
        ticket = self.submit()
        self.wait(ticket, lambda d: d["wait_reason"] == "model_unavailable")
        calls = self.calls[:]
        stopped = self.app.stop_ticket(ticket)
        self.app.close()
        self.open()
        self.advance(500000)
        self.assertEqual(self.app.ticket(ticket)["status"], "stopped")
        self.assertEqual(self.calls, calls)
        self.assertEqual(len(self.app.store.runs(ticket)), 1)
        stage = self.app.tickets_service.freeze_result(ticket, stopped["version"])
        self.assertEqual(self.source(stage), 100)

    def test_low_storage_waits_before_spending_anything_and_resumes_on_space(self):
        self.script.extend([80, "deliver"])
        with patch.object(continuation, "storage_available", return_value=False):
            ticket = self.submit(max_evals=2)
            first = self.wait(ticket, lambda d: d["wait_reason"] == "waiting_storage")
            self.assertEqual(self.calls, [])
            self.assertEqual(first["consumed"]["cycles"], 0)
        self.advance(65)
        done = self.wait(ticket, lambda d: d["status"] == "delivered")
        self.assertEqual(self.source(done["last_delivery"]), 80)

    def test_time_exhausted_during_wait_does_not_restart(self):
        self.script.append(ProviderError("rate limit", "transient", retry_at=self.clock.time()+60))
        ticket = self.submit(max_seconds=120)
        waiting = self.wait(ticket, lambda d: d["wait_reason"] == "model_unavailable")
        self.advance(200)
        done = self.wait(ticket, lambda d: d["status"] == "blocked")
        self.assertEqual(done["consumed"], waiting["consumed"])
        self.assertIn("time budget", done["blocked_reason"])
        self.assertEqual(done["timing"]["remaining_seconds"], 0)

    def test_manual_pause_and_reopen_keep_the_original_model_retry_time_and_draft(self):
        self.script.extend(["edit", ProviderError("rate limit", "transient", retry_at=self.clock.time()+600)])
        ticket = self.submit(max_seconds=7200, max_cycles=1, max_model_calls=4)
        waiting = self.wait(ticket, lambda d: d["wait_reason"] == "model_unavailable")
        calls = self.calls[:]
        self.app.pause_ticket(ticket)
        self.app.close()
        self.open()
        self.advance(100)
        self.assertEqual(self.app.ticket(ticket)["status"], "paused")
        self.assertEqual(self.calls, calls)
        self.app.resume_ticket(ticket)
        queued = self.wait(ticket, lambda d: d["wait_reason"] == "model_unavailable")
        self.assertEqual(queued["retry_at"], waiting["retry_at"])
        self.assertEqual(queued["consumed"], waiting["consumed"])
        self.script.extend(["measure", "deliver"])
        self.advance(510)
        done = self.wait(ticket, lambda d: d["status"] == "delivered")
        self.assertEqual(done["attempt_no"], 1)
        self.assertEqual(done["model_usage"]["total"]["logical_calls"], 4)
        self.assertEqual(self.calls, ["ticket_coder"] * 4)
        self.assertEqual(self.source(done["last_delivery"]), 75)

    def test_explicit_baseline_retry_waits_and_reuses_the_decision_after_reopen(self):
        self.baseline_steps("Temporary resource unavailable", 100)
        self.planner.append({"action": "retry_baseline", "reason": "Same resource should recover."})
        self.script.append("finish")
        ticket = self.submit(max_evals=2)
        waiting = self.wait(ticket, lambda d: d["wait_reason"] == "environment_unavailable")
        self.assertEqual((waiting["consumed"]["evals"], waiting["consumed"]["repairs"]), (1, 0))
        self.assertEqual(self.calls, ["ticket_planner"])
        self.app.close()
        self.open()
        self.advance(6)
        done = self.wait(ticket, lambda d: d["status"] == "delivered")
        self.assertEqual(done["attempt_no"], 1)
        self.assertEqual((done["consumed"]["evals"], done["consumed"]["repairs"]), (2, 1))
        self.assertEqual(self.calls, ["ticket_planner", "ticket_coder"])
        self.assertEqual(self.planner_facts[0]["phase"], "baseline_recovery")
        self.assertEqual(done["cycles"][0]["progress"]["baseline_recovery"]["failed_run_id"], waiting["runs"][0]["id"])

    def test_unavailable_planner_resumes_consultation_without_a_second_baseline_run(self):
        self.baseline_steps("Temporary resource unavailable", 100)
        self.planner.extend([ProviderError("Planner offline", "transient", retry_at=self.clock.time()+60),
                             {"action": "retry_baseline", "reason": "Same resource should recover."}])
        self.script.append("finish")
        ticket = self.submit(max_evals=2)
        offline = self.wait(ticket, lambda d: d["wait_reason"] == "model_unavailable")
        self.assertEqual(offline["consumed"]["evals"], 1)
        self.advance(64)
        waiting = self.wait(ticket, lambda d: d["wait_reason"] == "environment_unavailable")
        self.assertEqual(waiting["consumed"]["evals"], 1)
        self.assertEqual(waiting["consumed"]["repairs"], 0)
        self.assertEqual(waiting["consumed"]["model_calls"], 2)
        self.advance(6)
        done = self.wait(ticket, lambda d: d["status"] == "delivered")
        self.assertEqual((done["consumed"]["evals"], done["consumed"]["repairs"]), (2, 1))
        self.assertEqual(done["model_usage"]["total"]["logical_calls"], 3)
        self.assertEqual(self.calls, ["ticket_planner", "ticket_planner", "ticket_coder"])
        self.assertEqual(done["attempt_no"], 1)

    def test_repeated_baseline_failure_after_wait_keeps_evidence_and_stops(self):
        self.baseline_steps("Temporary resource unavailable", "Temporary resource unavailable", 100)
        self.planner.append({"action": "retry_baseline", "reason": "Same resource should recover."})
        ticket = self.submit(max_evals=4, max_repairs_per_cycle=4)
        self.wait(ticket, lambda d: d["wait_reason"] == "environment_unavailable")
        self.advance(6)
        done = self.wait(ticket, lambda d: d["status"] == "blocked")
        self.assertEqual(self.calls, ["ticket_planner"])
        self.assertEqual((done["consumed"]["evals"], done["consumed"]["repairs"]), (2, 1))
        self.assertEqual(done["deliveries"], [])

    def test_model_budget_exhaustion_keeps_the_existing_verified_stage(self):
        self.script.extend([90, "deliver", "edit", ProviderError("offline", "transient", retry_at=self.clock.time()+70)])
        ticket = self.submit(max_model_calls=4)
        done = self.wait(ticket, lambda d: d["status"] == "blocked")
        self.assertIn("total model calls", done["stop_reason"])
        self.assertEqual(done["consumed"]["model_calls"], 4)
        self.assertEqual(self.calls, ["ticket_coder"] * 4)
        self.assertEqual(len(done["deliveries"]), 1)
        self.assertEqual(self.source(done["last_delivery"]), 90)

    def test_deadline_too_short_for_baseline_retry_does_not_reserve_repair(self):
        self.baseline_steps("Temporary resource unavailable", 100)
        self.planner.append({"action": "retry_baseline", "reason": "Same resource should recover."})
        ticket = self.submit(max_seconds=4, max_evals=2)
        done = self.wait(ticket, lambda d: d["status"] == "blocked")
        self.assertEqual((done["consumed"]["evals"], done["consumed"]["repairs"]), (1, 0))
        self.assertIn("time budget", done["stop_reason"])
        self.assertEqual(done["deliveries"], [])

    def test_stopping_while_a_new_stage_is_prepared_keeps_only_the_published_stage(self):
        reached, release = threading.Event(), threading.Event()
        actual_prepare = delivery.prepare

        def prepare(store, ticket, *args, **kwargs):
            prepared = actual_prepare(store, ticket, *args, **kwargs)
            if ticket["last_delivery"]:
                reached.set()
                self.assertTrue(release.wait(8))
            return prepared

        self.script.extend([90, "deliver", 85, "deliver"])
        with patch.object(delivery, "prepare", prepare):
            ticket = self.submit()
            try:
                self.assertTrue(reached.wait(12))
                self.app.stop_ticket(ticket)
            finally:
                release.set()
            with self.app._condition:
                self.assertTrue(self.app._condition.wait_for(lambda: self.app._active is None, timeout=8))
        self.app.close()
        self.open()
        done = self.app.ticket_details(ticket)
        self.assertEqual(done["status"], "stopped")
        self.assertEqual(len(done["deliveries"]), 1)
        self.assertEqual(self.source(done["last_delivery"]), 90)
        self.assertNotEqual(done["champion_run_id"], done["last_delivery"]["run_id"])
