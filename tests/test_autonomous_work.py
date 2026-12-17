"""CPU workbench journeys. Model choices are scripted, execution and persistence are real."""

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ascendfirst.actions import ActionConflict
from ascendfirst.providers import ProviderError
from ascendfirst.runtime import Runtime
from ascendfirst.store import new_id
from ascendfirst.workboard import WorkBoard


def tools(*commands):
    return {"content": "", "tool_calls": [
        {"id": new_id(), "name": name, "arguments": params} for name, params in commands]}


def finish(summary="returned", **extra):
    return "finish", {"summary": summary, **extra}


def delegate(brief, role="coder", **params):
    return "assign_work", {"brief": brief, "role": role, **params}


def write(value):
    return "write_file", {"path": "variant", "content": str(value)}


class AutonomousWork(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / "project"
        self.root.mkdir()
        (self.root / "variant").write_text("100")
        (self.root / "verify.py").write_text(
            "import json,sys\nfrom pathlib import Path\n"
            "x=int(Path('variant').read_text())\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified': x>0, 'metrics': {'cost': x}}))\n")
        self.lock = threading.Lock()
        self.calls, self.errors = [], []
        self.open()
        self.project = self.app.save_contract(self.root, {
            "writable": ["variant"], "trusted_execution": ["verify.py"],
            "stages": {"test": {"command": ["{python}", "{source_dir}/verify.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
            "acceptance": {"paired_pairs": 1, "comparison_anchor": "champion"}})["project"]["id"]

    def open(self):
        # Install the script before a reopened service starts claiming existing work.
        with patch("ascendfirst.runtime.ProviderRegistry.complete", side_effect=self.respond):
            self.app = Runtime(self.home / "state")
        self.app.providers.complete = self.respond
        self.addCleanup(self.app.close)

    def respond(self, messages, *, tools, purpose, conversation, **kwargs):
        try:
            with self.lock:
                self.calls.append((purpose, conversation, messages, [t["name"] for t in tools]))
            opening = next(m for m in reversed(messages) if m["role"] == "user")
            data = json.loads(opening["content"].removeprefix("Recorded inputs for this cycle:\n"))
            return self.script(data, messages, purpose, conversation)
        except ProviderError:
            raise
        except Exception as error:
            self.errors.append(error)
            raise

    def submit(self, script, *, continuous=True, note=None, **budget):
        self.script = script
        limits = {"max_model_calls": 20, "max_cycles": 6, "max_evals": 12, **budget}
        options = {"continue_research": continuous, "budget_grant": limits, "distill": False,
                   "criteria": {"cost": {"metric": "cost", "op": "improve_percent", "value": 5}}}
        if note:
            options["research_note"] = note
        self.ticket = self.app.create_ticket(self.project, "降低开销并核对正确性。", options)["id"]
        return self.ticket

    def wait(self, expected="no_new_evidence", timeout=12):
        end = time.monotonic() + timeout
        while True:
            detail = self.app.tickets_service.detail(self.ticket)
            if self.errors:
                raise self.errors[0]
            if expected in {detail["status"], detail["wait_reason"]}:
                return detail
            if time.monotonic() >= end or detail["status"] not in {"running", "queued"}:
                self.fail(f'{detail["status"]} {detail["summary"]} {detail.get("work_items")} {self.calls[-1][0:2] if self.calls else ""}')
            time.sleep(.02)

    def test_waiting_research_reads_full_history_only_for_delivery_review(self):
        def script(facts, messages, role, scope):
            if role == "ticket_coder":
                return tools(write("78"), ("run_eval", {}), finish("Checked candidate."))
            if "returns" in facts:
                return tools(finish("Reviewed.", wait_for="new measurements"))
            return tools(delegate("Create variant."), finish("Delegated."))

        summaries = self.app.store.run_summaries
        full = []
        poller = threading.current_thread()

        def read(ticket_id, **options):
            if (threading.current_thread() is not poller and options.get("limit") is None
                    and options.get("run_ids") is None):
                full.append(ticket_id)
            return summaries(ticket_id, **options)

        with patch.object(self.app.store, "run_summaries", side_effect=read):
            ticket = self.submit(script)
            detail = self.wait()
        self.assertEqual([call[0] for call in self.calls], ["ticket_planner", "ticket_coder", "ticket_planner"])
        self.assertEqual(detail["consumed"]["physical_runs"], 3)
        self.assertEqual(detail["last_delivery"]["run_id"], detail["champion_run_id"])
        self.assertEqual(detail["assessment"]["status"], "met")
        self.assertEqual(full, [ticket])

    def drafts(self, detail):
        return {row["brief"]: (self.home / "state" / "tickets" / self.ticket / "work" /
                               row["id"] / "draft" / "variant").read_text() for row in detail["work_items"]}

    def test_project_method_is_private_and_available_to_each_assignment_without_an_extra_probe(self):
        from ascendfirst.workspace_targets import apply_target, target_binding

        environments = self.app.environments
        method = "METHOD_FIXTURE_7f19"
        with patch("ascendfirst.environments._inspect", return_value={"interpreters": []}) as inspect:
            probe = environments.probe("local", origin="turn")
            saved = environments.methods.propose(self.app, name="Desk", method=method, target_id="local",
                                                 receipt_id=probe["receipt_id"], turn_id="turn")
            args = {"project_id": self.project, "target_id": saved["target_id"]}
            apply_target(self.app, "bind_target", args, target_binding(self.app, "bind_target", args))
            seen = []

            def respond(facts, messages, role, scope):
                if messages[-1]["role"] != "tool":
                    self.assertNotIn(method, json.dumps(messages))
                    self.assertIn("read_environment_method", self.calls[-1][3])
                    return tools(("read_environment_method", {}))
                data = json.loads(messages[-1]["content"])
                self.assertEqual(data["method"], method)
                self.assertEqual(data["target_id"], saved["target_id"])
                seen.append(role)
                if role == "ticket_coder":
                    self.assertTrue(facts["read_only"])
                    return tools(finish("checked"))
                if "returns" in facts:
                    return tools(finish("reviewed", wait_for="additional evidence"))
                return tools(delegate("Review the workspace", read_only=True), finish("sent"))

            self.submit(respond)
            self.wait()
            inspect.assert_called_once()
            self.assertEqual(seen, ["ticket_planner", "ticket_coder", "ticket_planner"])
            self.assertNotIn(method, json.dumps(self.app.store.query("SELECT body,meta FROM messages")))

    def test_parallel_implementers_keep_drafts_separate_and_review_is_independent(self):
        barrier = threading.Barrier(3, timeout=5)
        counts = []
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                barrier.wait()
                end = time.monotonic() + 3
                while time.monotonic() < end:
                    active = self.app.store.query("SELECT role FROM work_items WHERE status='running'")
                    if all(r["role"] == "coder" for r in active):
                        break
                    time.sleep(.01)
                counts.append(sorted(r["role"] for r in active))
                barrier.wait()
                return tools(write(facts["assignment"]), ("run_eval", {}), finish("private-return"))
            if "returns" in facts:
                if messages[-1]["role"] != "tool":
                    first = json.dumps(messages)
                    for past in ("private-return", "old-plan", "chat-opinion"):
                        self.assertNotIn(past, first)
                    return tools(("read_work", {"work_id": facts["returns"][0]}),
                                 ("read_ticket_input", {"field": facts["chat_advice"]["field"]}))
                self.assertIn("private-return", messages[-2]["content"])
                self.assertIn("chat-opinion", messages[-1]["content"])
                return tools(finish("reviewed", wait_for="new observation"))
            return tools(delegate("95"), delegate("80"), delegate("90"), finish("old-plan"))
        self.submit(respond, note="chat-opinion")
        detail = self.wait()
        self.assertEqual(counts, [["coder"] * 3] * 3)
        drafts = self.drafts(detail)
        self.assertEqual([drafts[v] for v in ("95", "80", "90")], ["95", "80", "90"])
        self.assertEqual((self.root / "variant").read_text(), "100")
        runs = self.app.store.runs(self.ticket)
        measurements = [r for r in runs if r["manifest"].get("work_id")]
        self.assertEqual(len(measurements), 3)
        self.assertEqual(len({r["manifest"]["work_id"] for r in measurements}), 3)
        # If the winner superseded an intermediate winner, an independent
        # champion-to-baseline comparison is required by this contract.
        extra = [r for r in runs[1:] if not r["manifest"].get("work_id")]
        self.assertLessEqual(len(extra), 1)
        for run in extra:
            self.assertEqual(run["ref_run_id"], detail["baseline_run_id"])
            self.assertEqual(run["parent_run_id"], detail["champion_run_id"])
        self.assertEqual(detail["consumed"]["evals"], 4 + len(extra))
        self.assertEqual(detail["consumed"]["model_calls"], 6)
        self.assertEqual(detail["work_counts"]["running"], 0)
        best = self.app.store.run(detail["champion_run_id"])
        self.assertEqual(best["evidence"]["metrics"]["cost"], 80)
        self.assertEqual(detail["last_delivery"]["run_id"], best["id"])
        self.assertEqual(len({c[1] for c in self.calls}), 5)
        self.assertEqual({tuple(c[3]) for c in self.calls}, {tuple(self.calls[0][3])})

    def test_two_planners_no_coder_read_only_inheritance_and_idempotent_dispatch(self):
        barrier = threading.Barrier(2, timeout=5)
        parent_done = threading.Event()
        original = WorkBoard.settle
        def observe(board, item, status, result):
            original(board, item, status, result)
            if not item["read_only"]:
                parent_done.set()
        observer = patch.object(WorkBoard, "settle", observe)
        self.enterContext(observer)
        poses = []
        def respond(facts, messages, role, scope):
            self.assertEqual(role, "ticket_planner")
            if "returns" in facts:
                self.assertTrue(facts["can_conclude"])
                return tools(finish("Both reviews returned", wait_for="Independent measurements"))
            if facts["read_only"]:
                if messages[-1]["role"] == "tool":
                    self.assertIn("read_only", messages[-1]["content"])
                    return tools(finish())
                self.assertTrue(parent_done.wait(5))
                barrier.wait()
                rows = self.app.store.query("SELECT role FROM work_items WHERE status='running'")
                poses.append([r["role"] for r in rows])
                barrier.wait()
                return tools(delegate("unapproved", read_only=False))
            if messages[-1]["role"] == "tool":
                a, b = [json.loads(m["content"]) for m in messages[-3:-1]]
                self.assertEqual(a["event_id"], b["event_id"])
                self.assertTrue(b["reused"])
                return tools(finish())
            step = delegate("inspect costs", "planner", read_only=True)
            return tools(step, step, delegate("inspect coverage", "planner", read_only=True))
        self.submit(respond)
        detail = self.wait()
        self.assertEqual(detail["work_counts"]["total"], 4)
        self.assertEqual([item["kind"] for item in detail["work_items"]].count("review"), 1)
        self.assertEqual(poses, [["planner", "planner"]] * 2)
        self.assertEqual(len(poses), 2)
        self.assertTrue(any("run_eval" in call[3] for call in self.calls))
        restricted = [c for c in self.calls if "run_eval" not in c[3]]
        self.assertTrue(restricted)
        for call in restricted:
            self.assertFalse(set(call[3]) & {"run_command", "write_file", "deliver", "terminal"})
        self.assertTrue(all(r["claimed_at"] for r in self.app.store.query(
            "SELECT claimed_at FROM work_events WHERE kind='delegation'")))

    def test_coder_can_correct_rejected_edits_without_uncertain_side_effects(self):
        edit = {"path": "variant", "replacement": "82"}

        def respond(facts, messages, role, scope):
            if messages[-1]["role"] != "tool":
                return tools(("edit_file", {**edit, "start_line": 0, "end_line": 1}),
                             ("edit_file", {**edit, "anchor": "missing"}),
                             ("edit_file", {**edit, "anchor": "100", "start_line": 1}),
                             ("read_file", {"path": "variant"}))
            receipts = [json.loads(row["content"]) for row in messages[-4:]]
            self.assertEqual(receipts.pop()["content"], "100")
            self.assertEqual([r["code"] for r in receipts], ["invalid_range", "anchor_mismatch", "invalid_edit"])
            for receipt in receipts:
                self.assertEqual(receipt["execution_state"], "not_run")
                self.assertEqual(receipt["total_lines"], 1)
                self.assertEqual(receipt["valid_range"], {"start_line": 1, "end_line": 1})
                self.assertNotIn("retry", receipt)
            return tools(("edit_file", {**edit, "start_line": 1}), ("run_eval", {}))

        self.submit(respond, continuous=False)
        detail = self.wait("delivered")
        self.assertEqual(self.app.store.run(detail["champion_run_id"])["evidence"]["metrics"]["cost"], 82)
        self.assertEqual((self.root / "variant").read_text(), "100")

    def test_direct_coder_repairs_code_without_planning_or_repeating_measurement(self):
        def respond(facts, messages, role, scope):
            self.assertEqual(role, "ticket_coder")
            if messages[-1]["role"] != "tool":
                return tools(write("-1"), ("run_eval", {}))
            self.assertFalse(json.loads(messages[-1]["content"])["evidence"]["verified"])
            return tools(write("82"), ("run_eval", {}))
        self.submit(respond, continuous=False, max_model_calls_per_cycle=1)
        detail = self.wait("delivered")
        self.assertEqual([d["attempt_no"] for d in detail["cycles"]], [1, 2])
        self.assertEqual(len({row[1] for row in self.calls}), 1)
        self.assertEqual(self.calls[0][2], self.calls[1][2][:len(self.calls[0][2])])
        self.assertEqual(detail["consumed"]["evals"], 3)

    def test_planner_can_edit_and_evaluate_then_wait(self):
        def respond(facts, messages, role, scope):
            self.assertEqual(role, "ticket_planner")
            return tools(write(70), ("run_eval", {}), finish("Done", wait_for="Additional data"))
        self.submit(respond)
        d = self.wait()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(d["assessment"]["status"], "met")
        self.assertIsNotNone(d["last_delivery"])

    def test_policy_revoked_before_baseline_does_not_execute_or_call_model(self):
        source = self.home / "inline"
        source.mkdir()
        (source / "unit.py").write_text("value = 1")
        self.app.actions.set_policy("project_turbo", [source], expected_version=0)
        offer = self.app.request_approval("create_ticket", {
            "root": str(source), "goal": "Inspect the code", "contract": {
                "python_check": "def check(source_dir, work_dir):\n    return (source_dir / 'unit.py').is_file()\n"}})
        with patch.object(self.app.evaluator, "prepare") as prepare:
            with self.app._condition:
                self.ticket = self.app.confirm_approval(offer["id"], expected_digest=offer["digest"])["result"]["id"]
                self.app.actions.set_policy("project_turbo", [], expected_version=1)
            self.wait("blocked")
            prepare.assert_not_called()
        self.assertFalse(self.app.store.runs(self.ticket))
        self.assertFalse(self.calls)

    def test_truncated_reply_after_real_edit_resumes_without_replaying_work(self):
        def respond(facts, messages, role, scope):
            if len(self.calls) == 1:
                return tools(write(84))
            if len(self.calls) == 2:
                raise ProviderError("truncated", "output_incomplete", "length")
            self.assertEqual(facts["last_interruption"], "output_incomplete")
            return tools(("run_eval", {}), finish(wait_for="Independent measurements"))
        self.submit(respond)
        self.assertEqual(self.wait()["consumed"]["evals"], 2)
        self.assertEqual(self.app.store.runs(self.ticket)[-1]["evidence"]["metrics"]["cost"], 84)
        self.assertEqual(len(self.calls), 3)

    def test_replan_reuses_single_private_draft_but_not_the_old_session(self):
        def respond(facts, messages, role, scope):
            if facts["assignment"] == "review unmeasured work":
                self.assertNotIn("previous opinion", str(messages))
                self.assertIn("related_work", facts)
                return tools(("run_eval", {}), finish("reviewed", wait_for="more data"))
            return tools(write(73), finish("previous opinion", wait_for="more data"))
        self.submit(respond)
        self.wait()
        self.app.replan_ticket(self.ticket, "review unmeasured work")
        self.wait()
        self.assertEqual(len({c[1] for c in self.calls}), 2)
        self.assertEqual(self.app.store.runs(self.ticket)[-1]["evidence"]["metrics"]["cost"], 73)

    def test_replan_can_explicitly_copy_one_of_multiple_drafts_without_resuming_old_sessions(self):
        def respond(facts, messages, role, scope):
            if facts["assignment"] == "pick":
                if messages[-1]["role"] != "user":
                    self.assertIn("previous_files_only", messages[-1]["content"])
                    return tools(delegate("measure", from_work=chosen[0]), finish("handed off"))
                self.assertIn(chosen[0], {r["id"] for r in facts["prior_drafts"]["items"]})
                self.assertNotIn("old decision", str(messages))
                return tools(delegate("measure", from_work=chosen[0], resume=True))
            if facts["assignment"] == "measure":
                return tools(("run_eval", {}), finish("measured"))
            if role == "ticket_coder":
                return tools(write(facts["assignment"]), finish("unmeasured"))
            if "returns" in facts:
                return tools(finish("old decision", wait_for="choose an implementation"))
            return tools(delegate("81"), delegate("95"), finish("done"))
        chosen = []
        self.submit(respond)
        first = self.wait()
        chosen.append(next(r["id"] for r in first["work_items"] if r["brief"] == "81"))
        self.app.replan_ticket(self.ticket, "pick")
        self.wait()
        self.assertEqual(self.app.store.runs(self.ticket)[-1]["evidence"]["metrics"]["cost"], 81)

    def test_ticket_probe_retries_with_the_exact_approved_target(self):
        def respond(facts, messages, role, scope):
            if len(self.calls) == 1:
                return tools(("probe_environment", {"target_id": "other"}),
                             ("probe_environment", {"executables": ["demo"]}),
                             ("probe_environment", {"modules": ["example_module"]}),
                             ("probe_environment", {}))
            if len(self.calls) == 2:
                foreign, missing_executable, missing_module, listed = [json.loads(row["content"]) for row in messages[-4:]]
                self.assertEqual(foreign["code"], "unbound_target")
                for receipt in (missing_executable, missing_module):
                    self.assertEqual(receipt["code"], "probe_target_required")
                    self.assertEqual(receipt["connection"], "not_attempted")
                    self.assertEqual(receipt["execution_state"], "not_run")
                self.assertFalse(listed["discovery"]["remote_contacted"])
                target = listed["targets"][0]["id"]
                return tools(("probe_environment", {"target_id": target, "executables": ["demo"],
                                                     "modules": ["example_module"]}))
            self.assertEqual(json.loads(messages[-1]["content"])["connection"], "verified")
            return tools(finish("inspected", wait_for="New environment"))
        with patch("ascendfirst.environments._inspect", return_value={"machine": "fixture"}) as probe:
            self.submit(respond)
            self.wait()
            self.assertEqual(probe.call_count, 1)
            self.assertEqual(probe.call_args.args[1:3], (("demo",), ("example_module",)))

    def test_a_waiting_coder_without_runs_returns_to_the_planner(self):
        def respond(facts, messages, role, scope):
            self.assertEqual("ticket_" + facts["role"], role)
            if role == "ticket_coder":
                if messages[-1]["role"] != "tool":
                    return tools(("read_work", {}), ("read_work", {"work_id": facts["work_id"]}))
                rows = json.loads(messages[-2]["content"])["work"]
                self.assertEqual([row["id"] for row in rows if row.get("is_self")], [facts["work_id"]])
                self.assertTrue(json.loads(messages[-1]["content"])["is_self"])
                return tools(finish("No measurement yet", wait_for="A design decision"))
            if "returns" not in facts:
                return tools(delegate("Investigate the implementation"), finish(wait_for="Findings"))
            if messages[-1]["role"] != "tool":
                return tools(("read_work", {"work_id": facts["related_work"]}))
            receipt = json.loads(messages[-1]["content"])
            self.assertEqual(receipt["wait_for"], "A design decision")
            self.assertTrue(receipt["returned"])
            self.assertFalse(receipt.get("is_self"))
            return tools(write(75), ("run_eval", {}), finish("Verified the alternative", close_ticket=True))

        self.submit(respond)
        detail = self.wait("completed")
        self.assertEqual(detail["assessment"]["status"], "met")
        self.assertEqual([c[0] for c in self.calls], ["ticket_planner", "ticket_coder", "ticket_coder",
                                                      "ticket_planner", "ticket_planner"])

    def test_repeated_reads_leave_the_coder_free_to_finish_and_request_review(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_planner":
                self.assertIn("returns", facts)
                return tools(finish("Needs fresh measurements", wait_for="New samples"))
            if len(self.calls) == 5:
                return tools(finish("Reviewed the unchanged source"))
            return tools(("read_file", {"path": "variant"}))
        self.submit(respond, continuous=False)
        detail = self.wait()
        self.assertEqual([r["status"] for r in detail["work_items"] if r["role"] == "coder"], ["finished"])
        self.assertEqual(detail["summary"], "New samples")
        self.assertEqual(len(self.calls), 6)

    def test_unchanged_results_across_user_limited_slices_do_not_fail_a_planner(self):
        def respond(facts, messages, role, scope):
            if len(self.calls) == 5:
                return tools(finish("Waiting on new data", wait_for="New samples"))
            return tools(("read_file", {"path": "variant"}))
        self.submit(respond, max_model_calls_per_cycle=1)
        detail = self.wait()
        self.assertEqual(detail["consumed"]["model_calls"], 5)
        self.assertEqual(detail["work_items"][0]["status"], "waiting")
        self.assertEqual(detail["summary"], "New samples")

    def test_free_form_progress_does_not_suspend_continuous_work_or_replace_the_draft(self):
        def respond(facts, messages, role, scope):
            self.assertEqual(role, "ticket_planner")
            if "returns" in facts:
                if messages[-1]["role"] == "user":
                    return tools(("read_file", {"path": "variant"}))
                self.assertIn("76", messages[-1]["content"])
                return tools(("run_eval", {}), finish("assessed", wait_for="more data"))
            if messages[-1]["role"] == "user":
                return tools(write(76))
            return {"content": "The change is ready for a measurement.", "tool_calls": []}

        self.submit(respond)
        detail = self.wait()
        self.assertEqual(detail["summary"], "more data")
        self.assertEqual(detail["consumed"]["model_calls"], 4)
        self.assertEqual(detail["consumed"]["evals"], 2)
        self.assertEqual(len(detail["cycles"]), 1)

    def test_an_unchanged_text_only_assessment_does_not_self_dispatch(self):
        self.submit(lambda *_: {"content": "No further observations.", "tool_calls": []})
        detail = self.wait()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(detail["summary"], "No further observations.")

    def test_same_request_with_new_work_is_not_a_loop(self):
        def respond(facts, messages, role, scope):
            index = len(self.calls)
            if index > 4:
                return tools(finish("ok", close_ticket=True))
            return tools(write(90 + index), ("continue_cycle", {"summary": "continue"}))
        self.submit(respond)
        detail = self.wait("completed")
        self.assertEqual(detail["consumed"]["model_calls"], 5)
        self.assertEqual(list(self.drafts(detail).values()), ["94"])

    def test_recursive_delegation_of_identical_task_returns_existing_owner(self):
        def respond(facts, messages, role, scope):
            if "returns" in facts:
                return tools(finish("ok"))
            if facts["assignment"] == "verify":
                if messages[-1]["role"] == "tool":
                    notice = json.loads(messages[-1]["content"])
                    self.assertEqual(notice["code"], "delegation_loop")
                    self.assertEqual(notice["work_id"], facts["work_id"])
                    self.assertIn("read_work", notice["next_step"])
                    return tools(finish("checked"))
                return tools(delegate("verify"))
            return tools(delegate("verify"), finish("accepted"))
        self.submit(respond)
        self.assertEqual(self.wait()["work_counts"]["total"], 3)

    def test_request_without_a_run_reference_still_allows_other_tools(self):
        seen = []
        def respond(facts, messages, role, scope):
            if role == "ticket_planner":
                seen.append(facts["assignment"])
                return tools(finish("explained"))
            return tools(("request_plan", {"question": "Which hypothesis?"}), write(92), finish("Changed draft"))
        self.submit(respond, continuous=False)
        d = self.wait("completed")
        self.assertEqual(seen, ["Which hypothesis?"])
        self.assertIn("92", self.drafts(d).values())
        self.assertEqual(d["consumed"]["evals"], 1)

    def test_budget_is_shared_between_parallel_work(self):
        def respond(facts, messages, role, scope):
            return (tools(delegate("first"), delegate("second"), delegate("third"), finish())
                    if role == "ticket_planner" else tools(("read_run", {})))
        self.submit(respond, max_model_calls=3)
        d = self.wait("delivered")
        self.assertEqual(d["consumed"]["model_calls"], 3)
        self.assertEqual(len(self.calls), 3)
        self.assertIn("budget", d["stop_reason"])
        self.assertEqual(d["work_counts"]["running"], 0)

    def test_steering_cancels_old_claim_and_preserves_files_without_late_writes(self):
        release, ready = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def respond(facts, messages, role, scope):
            if "new instruction" in str(messages):
                return tools(finish("new decision"))
            ready.set()
            release.wait(5)
            return tools(write(11), ("run_eval", {}), finish("too late"))
        self.submit(respond)
        self.assertTrue(ready.wait(5))
        self.app.steer_ticket(self.ticket, "new instruction")
        release.set()
        d = self.wait()
        self.assertEqual(d["consumed"]["evals"], 1)
        self.assertEqual({w["status"] for w in d["work_items"]}, {"finished", "cancelled"})
        self.assertNotIn("11", self.drafts(d).values())

    def test_automatic_long_command_releases_scheduler_and_returns_one_receipt(self):
        self.app.actions.set_policy("unrestricted_turbo", expected_version=0)
        self.app.work_concurrency = 1
        entered, release, dispatched, allow_command = (threading.Event() for _ in range(4))
        receipts = []
        order = []

        def run(command, cwd, timeout, *, cancel):
            entered.set()
            self.assertTrue(release.wait(10))
            self.assertFalse(cancel())
            return {"stdout": "result 73", "stderr": "", "exit_code": 0}

        def respond(facts, messages, role, scope):
            if not dispatched.is_set():
                dispatched.set()
                self.assertTrue(allow_command.wait(5))
                return tools(("run_command", {"command": "local fixture"}))
            if scope != self.calls[0][1]:
                self.assertTrue(entered.wait(3))
                self.assertFalse(release.is_set())
                order.append("independent")
                return tools(finish("Independent work done", close_ticket=True))
            if "command_receipts" not in facts:
                receipt = json.loads(messages[-1]["content"])
                self.assertEqual(receipt["status"], "running")
                receipts.append(receipt["receipt_id"])
                order.append("waiting")
                return tools(finish("Waiting for the command"))
            if messages[-1]["role"] == "user":
                self.assertEqual(facts["command_receipts"], receipts)
                return tools(("run_command", {"receipt_id": receipts[0]}))
            result = json.loads(messages[-1]["content"])
            self.assertEqual((result["receipt_id"], result["status"], result["stdout"]),
                             (receipts[0], "succeeded", "result 73"))
            order.append("returned")
            return tools(finish("Recorded the command result", close_ticket=True))

        with patch("ascendfirst.work_execution.run_command", side_effect=run) as launch:
            try:
                original = self.submit(respond, continuous=False)
                self.assertTrue(dispatched.wait(5))
                self.submit(respond, continuous=False)
                allow_command.set()
                self.wait("completed", timeout=6)
                self.ticket = original
                waiting = self.wait("work_command", timeout=4)
                self.assertFalse(self.app.actions.list("pending"))
                self.assertEqual(order, ["independent", "waiting"])
                self.assertEqual(waiting["work_counts"]["waiting"], 1)
                self.assertEqual(self.app.wait_for_ticket(original, lambda: False), "waiting")
            finally:
                allow_command.set()
                release.set()
            done = self.wait("completed", timeout=5)
        self.assertEqual(done["consumed"]["cycles"], 1)
        self.assertEqual(order, ["independent", "waiting", "returned"])
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(self.app.actions.get(receipts[0])["status"], "succeeded")

    def test_pending_host_approval_releases_scheduler_and_resumes_same_session_after_denial(self):
        def respond(facts, messages, role, scope):
            if "command_receipts" in facts:
                if messages[-1]["role"] != "tool":
                    return tools(("run_command", {"receipt_id": facts["command_receipts"][0]}))
                self.assertEqual(json.loads(messages[-1]["content"])["status"], "rejected")
                return tools(finish("No host command needed", wait_for="Independent measurements"))
            return tools(("run_command", {"command": "fixture-command", "approval_reason": "Need the exact receipt"}),
                         ("read_run", {}), finish("Reviewed evidence"))
        with patch("ascendfirst.work_execution.run_command") as launch:
            self.submit(respond)
            self.wait("work_approval")
            deadline = time.monotonic() + 2
            self.assertEqual(self.app.wait_for_ticket(self.ticket, lambda: time.monotonic() > deadline), "waiting")
            action = self.app.actions.list("pending")[0]
            self.app.confirm_approval(action["id"], False, expected_digest=action["digest"])
            d = self.wait()
            self.assertEqual(len({c[1] for c in self.calls}), 1)
            self.assertEqual(d["consumed"]["cycles"], 1)
            self.assertEqual(d["consumed"]["model_calls"], 3)
            launch.assert_not_called()

    def test_command_followup_reviews_new_observations(self):
        for approve in (True, False):
            with self.subTest(approve=approve):
                self.calls.clear()

                def respond(facts, messages, role, scope):
                    if "returns" in facts:
                        return tools(finish("New evidence reviewed", wait_for="An independent observation"))
                    if "command_receipts" not in facts:
                        return tools(("run_command", {"command": "fixture-command", "approval_reason": "Need host evidence"}),
                                     finish("Initial assessment returned"))
                    if messages[-1]["role"] == "user":
                        return tools(("run_command", {"receipt_id": facts["command_receipts"][0]}))
                    received = json.loads(messages[-1]["content"])
                    if received.get("status") == "rejected" and received.get("receipt_id"):
                        return tools(write(80), ("run_eval", {}))
                    return {"content": "The observation is recorded."}

                with patch("ascendfirst.work_execution.run_command",
                           return_value={"stdout": "diagnostic", "stderr": "", "exit_code": 0}) as launch:
                    self.submit(respond)
                    self.wait("work_approval")
                    action, = self.app.actions.list("pending")
                    self.app.confirm_approval(action["id"], approve, expected_digest=action["digest"])
                    after = self.wait()
                    self.assertEqual(after["summary"], "An independent observation")
                    self.assertEqual(after["consumed"]["evals"], 1 if approve else 2)
                    self.assertEqual(after["consumed"]["model_calls"], 4 if approve else 5)
                    self.assertEqual(launch.call_count, int(approve))

    def test_baseline_diagnosis_can_read_failure_before_explicit_retry(self):
        counter = self.home / "baseline-observations"
        (self.root / "verify.py").write_text(
            "from pathlib import Path\nimport json,sys\n"
            f"calls = Path({str(counter)!r})\n"
            "ok = calls.exists()\n"
            "with calls.open('a') as f: f.write('x')\n"
            "report = ({'verified':True,'metrics':{'cost':100}} if ok else "
            "{'status':'environment_unavailable','error':'local fixture unavailable','verified':False,'metrics':{}})\n"
            "Path(sys.argv[1]).write_text(json.dumps(report))\n")
        def respond(facts, messages, role, scope):
            self.assertEqual(role, "ticket_planner")
            if len(self.calls) == 1:
                self.assertFalse(facts["baseline"])
                self.assertEqual(facts["baseline_failure"]["status"], "environment_unavailable")
                return tools(("read_run", {"run_id": facts["baseline_failure"]["id"]}),
                             ("read_file", {"path": "variant"}))
            if len(self.calls) == 2:
                self.assertEqual(counter.read_text(), "x")
                self.assertIn("environment_unavailable", messages[-2]["content"])
                self.assertIn("100", messages[-1]["content"])
                return tools(("remeasure_baseline", {}))
            self.assertEqual(counter.read_text(), "xx")
            self.assertEqual(json.loads(messages[-1]["content"])["evidence"]["metrics"]["cost"], 100)
            return tools(finish("recovered", close_ticket=True))
        self.submit(respond, max_model_calls_per_cycle=1, max_repairs_per_cycle=1)
        d = self.wait("completed")
        self.assertEqual(d["consumed"]["evals"], 2)
        self.assertEqual(d["consumed"]["repairs"], 1)
        self.assertEqual(d["assessment"]["status"], "unmet")
        self.assertEqual(d["runs"][-1]["id"], d["baseline_run_id"])

    def test_explicit_recipient_wakes_and_can_resume_the_returned_coder(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                if facts["assignment"] == "write it":
                    return tools(write(82), finish("files ready"))
                self.assertIn("files ready", str(messages))
                return tools(("run_eval", {}), finish("checked"))
            returns = facts.get("returned_work", [])
            if not returns:
                return tools(delegate("write it", reply_to="issuer"), finish("wait for files"))
            if len(returns) == 1:
                return tools(delegate("check it", from_work=returns[0]["work_id"], resume=True, reply_to="issuer"),
                             finish("wait for checks"))
            return tools(finish("done", close_ticket=True))
        self.submit(respond)
        detail = self.wait("completed")
        self.assertEqual(detail["work_counts"]["total"], 3)
        self.assertEqual(len({call[1] for call in self.calls}), 2)
        self.assertEqual(detail["assessment"]["status"], "met")
        self.assertEqual(self.drafts(detail)["check it"], "82")
        self.assertEqual(len(self.calls), 5)

    def test_new_owner_can_use_a_released_draft_without_replaying_its_context(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                if facts["assignment"] == "write it":
                    return tools(write(78), finish("private details", keep_context=False))
                self.assertNotIn("private details", str(messages))
                return tools(("run_eval", {}), finish("checked"))
            returns = facts.get("returned_work", [])
            if not returns:
                return tools(delegate("write it", reply_to="issuer"), finish("return on update"))
            if len(returns) == 1:
                wid = returns[0]["work_id"]
                if messages[-1]["role"] == "user":
                    return tools(delegate("check it", from_work=wid, resume=True, reply_to="issuer"))
                problem = json.loads(messages[-1]["content"])
                self.assertEqual(problem["code"], "released_session")
                return tools(delegate("check it", from_work=wid, reply_to="issuer"), finish("wait for checks"))
            return tools(finish("done", close_ticket=True))
        self.submit(respond)
        d = self.wait("completed")
        self.assertEqual(d["work_counts"]["total"], 3)
        self.assertEqual(len({call[1] for call in self.calls}), 3)
        self.assertEqual(d["assessment"]["status"], "met")

    def test_unrelated_work_advances_through_slices_while_command_waits(self):
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                snapshot = self.app.router.read_ticket(facts["ticket_id"], status_only=True)["ticket"]
                self.assertEqual(snapshot["status"], "running")
                self.assertEqual(snapshot["work_counts"]["implementing"], 1)
                self.assertIsNone(snapshot["wait_reason"])
                self.assertEqual(snapshot["wait_detail"]["scope"], "assignment")
                self.assertEqual(snapshot["wait_detail"]["pending_approvals"], 1)
                return tools(write(86), ("run_eval", {}), finish("independent check"))
            if "command_receipts" in facts:
                if messages[-1]["role"] != "tool":
                    return tools(("run_command", {"receipt_id": facts["command_receipts"][0]}))
                self.assertEqual(json.loads(messages[-1]["content"])["status"], "succeeded")
                return tools(finish("settled", close_ticket=True))
            if "returns" in facts:
                return tools(finish("Independent evidence reviewed while the command waits"))
            return tools(("run_command", {"command": "fake-job", "approval_reason": "Need the job's receipt"}),
                         delegate("check it"), finish("waiting"))
        with patch("ascendfirst.work_execution.run_command",
                   return_value={"stdout": "ok", "stderr": "", "exit_code": 0}) as launch:
            self.submit(respond, max_model_calls_per_cycle=1)
            before = self.wait("work_approval")
            self.assertEqual(before["consumed"]["evals"], 2)
            self.assertGreaterEqual(before["consumed"]["cycles"], 2)
            action, = self.app.actions.list("pending")
            self.app.confirm_approval(action["id"], True, expected_digest=action["digest"])
            after = self.wait("completed")
            self.assertEqual(after["consumed"]["model_calls"], 5)
            self.assertEqual(launch.call_count, 1)

    def test_receipt_cannot_be_claimed_twice_or_given_to_competing_sessions(self):
        pending = threading.Event()
        original = WorkBoard.settle
        def observe(board, item, status, result):
            original(board, item, status, result)
            if status == "waiting" and result.get("pending"):
                pending.set()
        self.enterContext(patch.object(WorkBoard, "settle", observe))
        def respond(facts, messages, role, scope):
            if role == "ticket_coder":
                return tools(("run_command", {"command": "single-submit", "approval_reason": "Need the job's receipt"}),
                             finish("waiting"))
            if "returns" in facts:
                return tools(finish("done"))
            if messages[-1]["role"] == "user":
                return tools(delegate("execute"))
            self.assertTrue(pending.wait(5))
            working = self.app.store.one("SELECT id,status FROM work_items WHERE role='coder'")
            self.assertEqual(working["status"], "waiting")
            return tools(delegate("double", from_work=working["id"], resume=True), finish("requested"))
        self.submit(respond)
        self.wait("work_approval")
        rows = self.app.store.query("""SELECT body FROM messages WHERE role='tool' AND
            json_extract(body,'$.tool_status')='failed'""")
        self.assertTrue(any("pending_assignment" in r["body"] for r in rows))
        self.assertEqual(len(self.app.actions.list("pending")), 1)
        self.assertEqual(self.app.store.one("SELECT count(*) AS n FROM work_items")["n"], 2)

    def test_steer_expires_only_this_tickets_offers_without_a_user_click(self):
        def respond(facts, messages, role, scope):
            if "use a different method" in str(messages):
                return tools(finish("new decision"))
            return tools(("run_command", {"command": "obsolete-offer", "approval_reason": "Need the original job"}),
                         finish("pending"))
        with patch("ascendfirst.work_execution.run_command") as launch:
            first = self.submit(respond)
            self.wait("work_approval")
            old, = self.app.actions.list("pending")
            second = self.submit(respond)
            self.wait("work_approval")
            self.app.steer_ticket(first, "use a different method")
            self.assertEqual(self.app.actions.get(old["id"])["status"], "expired")
            with self.assertRaisesRegex(ActionConflict, "authorization changed"):
                self.app.confirm_approval(old["id"], True, expected_digest=old["digest"])
            current, = self.app.actions.list("pending")
            self.assertEqual(current["bindings"]["work"]["ticket_id"], second)
            self.app.pause_ticket(second)
            self.assertFalse(self.app.actions.list("pending"))
            self.ticket = first
            self.wait()
            launch.assert_not_called()

    def test_policy_change_wakes_waiting_owner_with_not_started_receipt(self):
        def respond(facts, messages, role, scope):
            if "command_receipts" not in facts:
                return tools(("run_command", {"command": "no-longer-approved", "approval_reason": "Need this diagnostic"}),
                             finish("pending"))
            if messages[-1]["role"] == "user":
                return tools(("run_command", {"receipt_id": facts["command_receipts"][0]}))
            receipt = json.loads(messages[-1]["content"])
            self.assertEqual(receipt["status"], "expired")
            self.assertFalse(receipt["started"])
            self.assertIn("policy changed", receipt["error"])
            return tools(finish("verified the policy change", wait_for="New evidence"))
        with patch("ascendfirst.work_execution.run_command") as launch:
            self.submit(respond)
            self.wait("work_approval")
            self.app.actions.set_policy("confirm", expected_version=0)
            self.wait(timeout=6)
            self.assertFalse(self.app.actions.list("pending"))
            launch.assert_not_called()

    def test_old_claim_cannot_write_after_pause_and_reopen_resumes_once(self):
        self.app.actions.set_policy("project_turbo", expected_version=0)
        started = threading.Event()
        leave = threading.Event()
        self.addCleanup(leave.set)
        def respond(facts, messages, role, scope):
            if len(self.calls) == 1:
                return tools(write(82))
            if len(self.calls) == 2:
                started.set()
                leave.wait(5)
                return tools(write(13), finish("superseded"))
            return tools(("run_eval", {}), finish("resumed", wait_for="Independent measurements"))
        self.submit(respond)
        self.assertTrue(started.wait(5))
        self.app.pause_ticket(self.ticket)
        leave.set()
        self.app.close()
        self.open()
        self.assertEqual(self.app.ticket(self.ticket)["status"], "paused")
        self.app.resume_ticket(self.ticket)
        d = self.wait()
        self.assertEqual(d["consumed"]["evals"], 2)
        self.assertEqual(d["consumed"]["model_calls"], 3)
        self.assertEqual(len(set(c[1] for c in self.calls)), 1)
        self.assertEqual(list(self.drafts(d).values()), ["82"])
