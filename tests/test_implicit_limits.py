import threading
import time
from unittest.mock import patch

from ascendfirst.providers import ProviderError
from ascendfirst.server import CLIENT_HEADER
from ascendfirst.tickets import Tickets

if __package__:
    from .test_prefix_journeys import HTTPPrefixCase
    from .test_server import WorkspaceCase
    from .test_work_prefix import finish, signed_group
else:
    from test_prefix_journeys import HTTPPrefixCase
    from test_server import WorkspaceCase
    from test_work_prefix import finish, signed_group


def tool_group(*calls):
    return {"content": "", "tool_calls": [{"id": identifier, "name": name, "arguments": args}
                                           for identifier, name, args in calls]}


TARGET_COST = {"cost": {"metric": "cost", "op": "at_most", "value": 1}}


class TicketLimitJourney:
    def setup_project(self):
        (self.project_dir / "variant").write_text("100", encoding="utf-8")
        (self.project_dir / "verify.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "cost = int(Path('variant').read_text())\n"
            "Path(sys.argv[1]).write_text(json.dumps({'verified': cost > 0, 'metrics': {'cost': cost}}))\n",
            encoding="utf-8",
        )
        return self.runtime.save_contract(self.project_dir, {
            "writable": ["variant"], "stages": {"verify": {
                "command": ["{python}", "{source_dir}/verify.py", "{result_path}"], "verify": True,
            }}, "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
        })["project"]["id"]

    def submit_ticket(self, project, criteria, *, role_models=None, **budget):
        receipt = self.request("POST", "/api/tickets", {"project_id": project, "goal": "Improve the isolated sample",
            "options": {"distill": False, "criteria": criteria, "budget_grant": budget,
                        **({"role_models": role_models} if role_models else {})}})
        return f'/api/tickets/{receipt["id"]}'

    def test_ordinary_ticket_can_retry_a_rate_limit_in_its_original_cycle(self):
        project = self.setup_project()
        calls = []
        finish = {"summary": "Checked the observed conditions."}
        if self.work_protocol == 2:
            finish["close_ticket"] = True

        def model(*args, purpose, **kwargs):
            self.assertEqual(purpose, "ticket_coder")
            calls.append(purpose)
            if len(calls) == 1:
                raise ProviderError("Model endpoint returned HTTP 429", "transient", "rate_limit", retry_at=time.time() + 0.1)
            self.assertEqual(len(calls), 2)
            return tool_group(("done", "finish", finish))

        self.runtime.providers.complete = model
        route = self.submit_ticket(project, TARGET_COST)
        waiting = self.wait_until(lambda: self.request("GET", route), lambda row: row["wait_reason"] == "model_unavailable")
        self.assertEqual(waiting["budget"], {})
        settled = self.wait_until(lambda: self.request("GET", route), lambda row: row["status"] not in {"running", "queued"}, timeout=9)
        self.assertEqual(settled["status"], "completed", settled["summary"])
        self.assertEqual(settled["attempt_no"], waiting["attempt_no"])
        self.assertEqual(settled["consumed"]["model_calls"], 2)
        self.assertEqual(settled["consumed"]["physical_runs"], 1)

    def test_repeated_transport_failure_is_reported_after_bounded_recovery(self):
        project = self.setup_project()
        calls = []

        def model(*args, purpose, **kwargs):
            calls.append(purpose)
            raise ProviderError("Model transport failed during response", "transient", "response_TimeoutError",
                                retry_at=time.time() + 0.1)

        self.runtime.providers.complete = model
        route = self.submit_ticket(project, TARGET_COST)
        waiting = self.wait_until(lambda: self.request("GET", route), lambda row: row["wait_reason"] == "model_unavailable")
        failed = self.wait_until(lambda: self.request("GET", route), lambda row: row["status"] == "failed", timeout=9)
        self.assertEqual(calls, ["ticket_coder", "ticket_coder"])
        self.assertEqual(failed["attempt_no"], waiting["attempt_no"])
        self.assertIn("transport", failed["summary"])
        self.assertIsNone(failed["retry_at"])


class LegacyImplicitLimits(TicketLimitJourney, WorkspaceCase):
    work_protocol = 1


class WorkbenchImplicitLimits(TicketLimitJourney, WorkspaceCase):
    def test_parallel_transport_errors_do_not_keep_the_same_work_recovering(self):
        project = self.setup_project()
        pair = threading.Barrier(2)
        guard = threading.Lock()
        calls = []

        def model(*args, purpose, **kwargs):
            with guard:
                calls.append(purpose)
                index = len(calls)
            if index == 1:
                return tool_group(("consult", "request_plan", {"question": "Check a separate part of the draft."}))
            if index > 5:
                raise RuntimeError("Repeated recovery without new progress")
            pair.wait(3)
            raise ProviderError("Model transport failed during response", "transient", "response_TimeoutError",
                                retry_at=time.time() + 0.1)

        self.runtime.providers.complete = model
        with patch("ascendfirst.continuation.next_check", side_effect=lambda *args, earliest=None: earliest):
            route = self.submit_ticket(project, TARGET_COST)
            failed = self.wait_until(lambda: self.request("GET", route), lambda row: row["status"] == "failed", timeout=7)
        self.assertEqual(calls[0], "ticket_coder")
        self.assertCountEqual(calls[1:], ["ticket_coder", "ticket_planner"] * 2)
        self.assertEqual(failed["consumed"]["cycles"], 1)
        self.assertIn("transport", failed["summary"])
        self.assertIsNone(failed["retry_at"])

    def add_provider(self, *models, endpoint="https://provider.invalid/v1", key="fixture-provider-key"):
        self.request("POST", "/api/model-providers", {"name": "Isolated provider", "base_url": endpoint,
            "protocol": "openai_compatible", "api_key": key,
            "models": [{"id": model, "model": model} for model in models]})

    def test_a_hard_quota_does_not_resubmit_through_another_model_on_the_same_account(self):
        project = self.setup_project()
        self.add_provider("eng", "review")
        calls = []

        def model(*args, purpose, **kwargs):
            calls.append(purpose)
            raise ProviderError("Model account quota is exhausted", "transient", "insufficient_quota")

        self.runtime.providers.complete = model
        route = self.submit_ticket(project, TARGET_COST, role_models={"coder": "eng", "planner": "review"})
        result = self.wait_until(lambda: self.request("GET", route), lambda row: row["status"] == "blocked")
        self.assertIn("quota", result["summary"])
        self.assertIsNone(result["retry_at"])
        self.assertEqual(calls, ["ticket_coder"])

    def test_planner_with_a_distinct_account_can_review_an_account_failure(self):
        project = self.setup_project()
        self.add_provider("eng")
        for index, endpoint in enumerate(("https://provider.invalid/v1", "https://review.invalid/v1")):
            with self.subTest(endpoint=endpoint):
                planner = f"review-{index}"
                self.add_provider(planner, endpoint=endpoint, key=f"review-fixture-key-{index}")
                calls = []

                def model(*args, purpose, **kwargs):
                    calls.append(purpose)
                    if purpose == "ticket_coder":
                        raise ProviderError("Model account quota is exhausted", "transient", "insufficient_quota")
                    return tool_group(("done", "finish", {"summary": "Reviewed the interruption.", "close_ticket": True}))

                self.runtime.providers.complete = model
                route = self.submit_ticket(project, TARGET_COST, role_models={"coder": "eng", "planner": planner})
                result = self.wait_until(lambda: self.request("GET", route), lambda row: row["status"] == "completed")
                self.assertEqual(calls, ["ticket_coder", "ticket_planner"])
                self.assertEqual(result["consumed"]["model_calls"], 2)

    def test_relative_objective_derives_the_real_three_pair_capacity(self):
        project = self.setup_project()
        replies = iter([
            tool_group(("edit-variant", "write_file", {"path": "variant", "content": "50"}),
                       ("paired-run", "run_eval", {"paired_with": "baseline"})),
            tool_group(("done", "finish", {"summary": "Completed the requested comparison.", "close_ticket": True})),
        ])
        self.runtime.providers.complete = lambda *args, **kwargs: next(replies)
        route = self.submit_ticket(project, {"cost": {"metric": "cost", "op": "improve_percent", "value": 20}},
                                   max_evals=2)
        done = self.wait_until(lambda: self.request("GET", route), lambda row: row["status"] == "delivered")
        self.assertEqual(done["budget"], {"max_evals": 2, "max_physical_runs": 7})
        self.assertEqual(done["physical_eval_ceiling"], 7)
        self.assertEqual(done["consumed"]["physical_runs"], 7)
        self.assertEqual(done["consumed"]["evals"], 2)

    def test_only_physical_capacity_derived_at_admission_expands_with_logical_count(self):
        project = self.setup_project()
        criteria = {"cost": {"metric": "cost", "op": "improve_percent", "value": 20}}
        with patch.object(Tickets, "_queue_head", return_value=None):
            for explicit in (False, True):
                with self.subTest(explicit=explicit):
                    route = self.submit_ticket(project, criteria, max_evals=2,
                                               **({"max_physical_runs": 7} if explicit else {}))
                    ticket = self.request("GET", route)
                    self.runtime.pause_ticket(ticket["id"])
                    paused = self.request("GET", route)
                    extended = self.request("PUT", route + "/budget", {"expected_version": paused["version"],
                                                                      "budget": {"max_evals": 3}})
                    self.assertEqual(extended["budget"]["max_physical_runs"], 7 if explicit else 13)

    def test_side_turn_survives_without_heartbeats_until_it_finishes(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        clock = [1000]
        self.runtime._clock = lambda: clock[0]
        calls = []

        def model(messages, *, cancel, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            self.assertFalse(cancel())
            return {"content": "The side turn finished."}

        self.runtime.providers.complete = model
        owner = "isolated-side"
        side = self.request("POST", "/api/side-chats", {"owner_client": owner}, status=201)["id"]
        route = f"/api/side-chats/{side}/messages"

        def send():
            try:
                calls.append(self.request("POST", route, {"message": "Check a sample"}, headers={CLIENT_HEADER: owner}))
            except Exception as error:
                calls.append(error)

        worker = threading.Thread(target=send)
        worker.start()
        try:
            self.assertTrue(entered.wait(4))
            clock[0] += 91
            self.assertEqual(self.runtime.reap_side_chats(), [])
        finally:
            release.set()
            worker.join(5)
        reply, = calls
        self.assertIsInstance(reply, dict, reply)
        self.assertEqual(reply["content"], "The side turn finished.")
        clock[0] += 89
        self.assertEqual(self.runtime.reap_side_chats(), [])
        clock[0] += 2
        self.runtime.reap_side_chats()
        self.request("GET", route, status=404, headers={CLIENT_HEADER: owner})


class RetryPrefixJourney:
    def test_transport_recovery_consumes_the_original_signed_group(self):
        project = self.reduction_project()
        self.runtime.providers.save({**self.profile, "protocol": "anthropic", "capabilities": {"anthropic_cache": False}})
        changed = signed_group("sig-before-retry",
                               ("write_file", "single-edit", {"path": "plan.json", "content": '{"block":4}'}))
        self.queue("ticket_coder", changed)
        finish_options = {"close_ticket": True} if self.work_protocol == 2 else {}
        self.queue("ticket_coder", finish("done", "Reviewed the edited draft.", **finish_options))
        complete = self.runtime.providers.complete
        calls = []

        def model(*args, purpose, **kwargs):
            calls.append(purpose)
            if len(calls) == 2:
                raise ProviderError("Model transport failed after its gateway retries", "transient", "response_TimeoutError",
                                    retry_at=time.time() + 0.1)
            return complete(*args, purpose=purpose, **kwargs)

        self.runtime.providers.complete = model
        with patch("ascendfirst.continuation.next_check", side_effect=lambda *args, earliest=None: earliest):
            ticket = self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": "Review the edited block plan",
                "options": {"distill": False, "criteria": {"blocks": {"metric": "blocks", "op": "at_most", "value": 1}}}})
            route = f'/api/tickets/{ticket["id"]}'
            done = self.wait_until(lambda: self.request("GET", route), lambda row: row["status"] == "completed")
        (_, first_scope, first), (_, second_scope, resumed) = self.peer.calls
        self.assertEqual(first_scope, second_scope)
        self.append_only(first, resumed)
        assistant, results = resumed["messages"][len(first["messages"]):]
        self.assertEqual(assistant["content"], changed["content"])
        receipts = [result for result in results["content"] if result["type"] == "tool_result"]
        self.assertEqual([receipt["tool_use_id"] for receipt in receipts], ["single-edit"])
        self.assertFalse(receipts[0].get("is_error"))
        self.assertEqual(calls, ["ticket_coder"] * 3)
        self.assertEqual(done["consumed"]["cycles"], 1)
        self.assertEqual(done["consumed"]["physical_runs"], 1)


class LegacyRetryPrefix(RetryPrefixJourney, HTTPPrefixCase):
    work_protocol = 1


class WorkbenchRetryPrefix(RetryPrefixJourney, HTTPPrefixCase):
    work_protocol = 2
