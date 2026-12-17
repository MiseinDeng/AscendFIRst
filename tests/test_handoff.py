"""Original user instructions and their approval, through the workspace API."""

import json
import shutil
from collections import deque
from pathlib import Path

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


def call(name, **arguments):
    return {"content": "", "tool_calls": [{"id": "fixture-" + name, "name": name, "arguments": arguments}]}


class HandoffTests(WorkspaceCase):
    work_protocol = 1  # Replay the original serial handoff protocol.

    def setUp(self):
        super().setUp()
        self.example = Path(__file__).resolve().parents[1] / "examples" / "vector_add"
        self.project = self.project_at(self.project_dir)
        self.replies = deque()
        self.model_requests = []
        self.research_requests = {"ticket_planner": [], "ticket_coder": []}
        self.runtime.providers.complete = self.model
        self.turn = 0

    def project_at(self, root):
        shutil.copytree(self.example, root, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        return self.request("POST", "/api/projects", {"root": str(root)})["id"]

    def model(self, messages, *, purpose, **_):
        if purpose != "main_chat":
            self.research_requests[purpose].append(messages)
            if purpose == "ticket_planner":
                return {"content": '{"steps":["Check the recorded constraints."]}', "tool_calls": []}
            return call("finish", summary="Conclude this local comparison.")
        self.model_requests.append(messages)
        action = self.replies.popleft() if self.replies else None
        if callable(action):
            return action()
        return action or {"content": "A scripted reply containing no user constraints.", "tool_calls": []}

    def chat(self, text, *, project=None, proposal=None):
        self.turn += 1
        if proposal is not None:
            self.replies.append(proposal)
        body = {"message": text, "client_turn_id": "handoff-" + str(self.turn)}
        if project is not None:
            body["project_id"] = project
        turn = self.request("POST", "/api/chat/messages", body, status=202)
        page = self.wait_until(lambda: self.request("GET", "/api/chat/messages"), lambda row:
                               (row.get("turn") or {}).get("id") == turn["turn_id"]
                               and row["turn"]["status"] not in {"queued", "running"})
        self.assertEqual(page["turn"]["status"], "completed", page)
        return max(row["id"] for row in page["messages"] if row["role"] == "user" and row["content"] == text)

    def latest_tool_result(self):
        message = self.model_requests[-1][-1]
        self.assertEqual(message["role"], "tool")
        return json.loads(message["content"])

    def accepted_ticket(self):
        page = self.request("GET", "/api/chat/messages")
        card, = [row for row in page["messages"] if row["turn_id"] == page["turn"]["id"] and row.get("ticket_id")]
        self.assertEqual(card["role"], "assistant")
        ticket = self.runtime.ticket(card["ticket_id"])
        approval = self.latest_tool_result()["approval"]
        self.assertEqual(approval["receipt"]["id"], ticket["id"])
        return self.runtime.actions.get(ticket["grant_id"])

    def approval(self):
        pending, = self.request("GET", "/api/approvals?status=pending")["approvals"]
        return pending

    def approve(self, approval, status=200):
        return self.request("POST", f'/api/approvals/{approval["id"]}/approve',
                            {"expected_digest": approval["digest"]}, status=status)

    def settled(self, ticket_id):
        return self.wait_until(lambda: self.request("GET", "/api/tickets/" + ticket_id),
                               lambda ticket: ticket["status"] not in {"running", "queued"})

    def test_three_originals_and_revision_are_confirmed_and_reach_the_ticket(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        # These first two messages predate selecting an engineering project.
        goal, guard, confirm = "  降低端到端耗时 10%。\n接口保持不变。\n", " 峰值显存上限 2 GiB。 ", " 好，按刚才说的做。 "
        goal_id, guard_id = self.chat(goal), self.chat(guard)
        criteria = {"speed": {"metric": "elapsed_ns", "op": "improve_percent", "value": 10, "unit": "%"},
                    "memory": {"requirement": guard}}

        def draft():
            latest = self.runtime.store.handoff_messages(self.project, turn_id=self.runtime._chat_active)[-1]["id"]
            return call("delegate", outcome="ongoing_research", project_id=self.project,
                        message_ids=[guard_id, latest, goal_id, guard_id], options={"criteria": criteria})

        confirm_id = self.chat(confirm, project=self.project, proposal=draft)
        proposed = self.approval()
        originals = [{"id": seq, "content": text} for seq, text in zip((goal_id, guard_id, confirm_id), (goal, guard, confirm))]
        self.assertEqual(proposed["arguments"]["originals"], originals)
        self.assertEqual(proposed["arguments"]["goal"], "\n\n".join((goal, guard, confirm)))
        self.assertEqual(proposed["arguments"]["options"]["criteria"], criteria)
        self.assertFalse(self.research_requests["ticket_planner"])
        ticket_id = self.approve(proposed)["result"]["id"]
        def waiting_after_review(revision_count):
            return self.wait_until(lambda: self.request("GET", "/api/tickets/" + ticket_id),
                                   lambda d: d["wait_reason"] == "no_new_evidence"
                                   and sum(i["kind"] == "steer" for i in d["inputs"]) == revision_count
                                   and d["cycles"][-1]["cut"] == max((i["seq"] for i in d["inputs"]), default=0))

        result = waiting_after_review(0)
        self.assertEqual(result["spec"]["originals"], originals)
        self.assertTrue(result["assessment"]["continue_research"])
        self.assertEqual(result["cycles"][0]["plan"]["status"], "not_requested")
        review, = self.research_requests["ticket_planner"]
        review_facts = json.loads(review[-1]["content"])
        self.assertEqual(review_facts["phase"], "research_review")
        self.assertEqual(review_facts["goal"], proposed["arguments"]["goal"])
        self.assertEqual(len(self.research_requests["ticket_coder"]), 2)
        for coding in self.research_requests["ticket_coder"]:
            self.assertIn(proposed["arguments"]["goal"], [message["content"] for message in coding])

        first = " 只把耗时目标改成 5%。\n"
        reference = self.chat(first, project=self.project)
        change = {"criteria": {"speed": {**criteria["speed"], "value": 5}}}
        user_steer = " 其他要求保持不变。 "

        def steer():
            latest = self.runtime.store.handoff_messages(self.project, turn_id=self.runtime._chat_active)[-1]["id"]
            return call("steer_ticket", ticket_id=ticket_id, message_ids=[latest, reference], changes=change)

        current = self.chat(user_steer, proposal=steer)
        proposed = self.approval()
        self.assertEqual(proposed["arguments"]["originals"], [{"id": reference, "content": first},
                                                             {"id": current, "content": user_steer}])
        self.assertEqual(proposed["arguments"]["changes"], change)
        self.approve(proposed)
        updated = waiting_after_review(1)
        terms = {term["id"]: term for term in updated["assessment"]["criteria"]}
        self.assertEqual(terms["speed"]["value"], 5)
        self.assertEqual(terms["memory"]["requirement"], guard)
        self.assertEqual(updated["spec"]["originals"], originals)
        steer_row = next(item for item in updated["inputs"] if item["kind"] == "steer")
        self.assertEqual(steer_row["body"]["message"], "\n\n".join((first, user_steer)))
        self.assertEqual(steer_row["body"]["changes"], change)
        steering_facts = json.loads(self.research_requests["ticket_planner"][1][-1]["content"])
        self.assertIn({"seq": steer_row["seq"], "kind": "steer", "body": steer_row["body"]["message"]},
                      steering_facts["approved_inputs"])

    def test_wrong_role_project_epoch_and_malformed_ids_cannot_become_originals(self):
        other = self.project_at(self.root / "other-project")
        old_epoch = self.chat("The contract before reset.")
        self.request("POST", "/api/chat/reset")
        explicit = self.chat("Private requirement in the first project.", project=self.project)
        implicit = self.chat("A private follow-up in the same active project.")
        page = self.request("GET", "/api/chat/messages")
        assistant = next(row["id"] for row in page["messages"] if row["role"] == "assistant")
        self.runtime._submit("A private side result forwarded to main history.", None, None, None, origin="forwarded")
        forwarded = self.wait_until(lambda: self.runtime.store.chat_page()["messages"],
                                    lambda messages: any(row["content"] == "A private side result forwarded to main history."
                                                         for row in messages))
        forwarded_id = next(row["id"] for row in forwarded if row["content"] == "A private side result forwarded to main history.")
        for selection in ([explicit], [implicit], [assistant], [forwarded_id], [old_epoch], [10**9], [True], [], [1.5]):
            with self.subTest(selection=selection):
                self.chat("Select only valid originals for this other project.", project=other,
                          proposal=call("delegate", outcome="verified_delivery", project_id=other,
                                        message_ids=selection))
                self.assertIn("error", self.latest_tool_result())
        self.chat("Do not substitute an older message for this wrong project.", project=other,
                  proposal=call("delegate", outcome="verified_delivery", project_id=self.project))
        self.assertIn("error", self.latest_tool_result())
        self.assertFalse(self.request("GET", "/api/approvals")["approvals"])
        self.assertEqual(self.request("GET", "/api/tickets")["tickets"], [])

    def test_pending_handoff_expires_on_chat_epoch_reset(self):
        self.runtime.actions.set_policy("confirm", expected_version=0)
        self.chat(" Keep my exact wording.\n", project=self.project,
                  proposal=call("delegate", outcome="verified_delivery", project_id=self.project))
        proposed = self.approval()
        self.request("POST", "/api/chat/reset")
        failure = self.approve(proposed, status=409)
        self.assertIn("Original user messages", failure["error"])
        self.assertEqual(self.request("GET", "/api/approvals/" + proposed["id"])["status"], "expired")
        self.assertEqual(self.request("GET", "/api/tickets")["tickets"], [])

    def test_pending_target_edit_expires_when_another_revision_is_applied(self):
        def target(value):
            return {"criteria": {"speed": {"metric": "elapsed_ns", "op": "improve_percent", "value": value}}}

        created = self.request("POST", "/api/tickets", {"project_id": self.project, "goal": "Compare CPU candidates.",
                                                       "options": target(10)})
        ticket_id = created["id"]
        self.settled(ticket_id)
        self.chat(" lower it to 5 percent.\n", project=self.project,
                  proposal=call("steer_ticket", ticket_id=ticket_id, changes=target(5), approval_reason="Adjust target."))
        preview = self.approval()
        route = "/api/tickets/" + ticket_id + "/steer"
        self.request("POST", route, {"message": "Use 7 percent instead.", "changes": target(7)})
        self.settled(ticket_id)
        self.approve(preview, status=409)
        self.assertEqual(self.request("GET", "/api/approvals/" + preview["id"])["status"], "expired")
        final = self.settled(ticket_id)
        self.assertEqual(final["assessment"]["criteria"][0]["value"], 7)
        steers = [item["body"]["message"] for item in final["inputs"] if item["kind"] == "steer"]
        self.assertEqual(steers, ["Use 7 percent instead."])

    def test_forged_originals_and_unpermitted_goal_revision_are_rejected(self):
        source = self.chat("Use the real baseline.", project=self.project)
        self.chat("Try passing fabricated provenance.", project=self.project,
                  proposal=call("delegate", outcome="verified_delivery", project_id=self.project,
                                options={"originals": [{"id": source, "content": "Made up"}]}))
        self.assertIn("error", self.latest_tool_result())
        with self.assertRaisesRegex(ValueError, "Original user messages"):
            self.runtime.request_approval("create_ticket", {"project_id": self.project, "goal": "Made up",
                                                            "originals": [{"id": source, "content": "Made up"}]})
        created = self.request("POST", "/api/tickets", {"project_id": self.project, "goal": "Review the baseline."})
        ticket = self.settled(created["id"])
        route = "/api/tickets/" + ticket["id"] + "/steer"
        refused = self.request("POST", route, {"message": "Change the goal.",
                                               "changes": {"budget_grant": {"max_evals": 99}}}, status=400)
        self.assertIn("permissions or budgets", refused["error"])
        self.request("POST", route, {"message": "A timing target is now required.", "changes": {"criteria": {
            "time": {"metric": "elapsed_ns", "op": "at_most", "value": 100, "unit": "ns"}}}})
        revised = self.settled(created["id"])
        self.assertEqual(revised["assessment"]["criteria"][0]["id"], "time")

    def test_optimizing_without_a_fixed_target_keeps_a_trial_result_advisory(self):
        goal = "  尽可能降低耗时。保持输出一致，有可靠结果就保留。\n"
        trial = {"metric": "elapsed_ns", "op": "at_most", "value": 59, "unit": "ns"}
        note = "试跑读数为 59 ns，供后续比较。"

        def correct_handoff():
            feedback = self.latest_tool_result()
            self.assertEqual(feedback["code"], "outside_grant")
            self.assertEqual(feedback["criteria"], ["trial"])
            self.assertIn("brief", feedback["next_step"])
            self.assertEqual(self.request("GET", "/api/tickets")["tickets"], [])
            self.assertEqual(self.request("GET", "/api/approvals?status=pending")["approvals"], [])
            return call("delegate", outcome="verified_delivery", brief=note)

        self.replies.extend([call("delegate", outcome="verified_delivery", options={"criteria": {"trial": trial}}),
                             correct_handoff])
        message_id = self.chat(goal, project=self.project)
        page = self.request("GET", "/api/chat/messages")
        receipt, = [row for row in page["messages"] if row["turn_id"] == page["turn"]["id"] and row.get("ticket_id")]
        ticket = self.settled(receipt["ticket_id"])
        self.assertEqual(ticket["goal"], goal)
        self.assertEqual(ticket["spec"]["originals"], [{"id": message_id, "content": goal}])
        self.assertEqual(ticket["spec"]["research_note"], note)
        self.assertEqual(ticket["assessment"]["criteria"], [])
        self.assertEqual(ticket["assessment"]["status"], "unspecified")
        inputs, = [json.loads(item["content"].split("\n", 1)[1]) for item in self.research_requests["ticket_coder"][0]
                   if isinstance(item.get("content"), str) and item["content"].startswith("Recorded inputs for this cycle:\n")]
        self.assertEqual(inputs["advisory_from_chat"], note)
        self.assertEqual(self.request("GET", "/api/approvals?status=pending")["approvals"], [])
        self.assertEqual([row["id"] for row in self.request("GET", "/api/tickets")["tickets"]], [ticket["id"]])

    def test_numeric_threshold_must_be_supported_by_the_selected_user_instruction(self):
        previous = "另一项检查的验收门槛是 59 ns。"
        self.chat(previous, project=self.project)
        tests = (
            ("previous turn not selected", "这次尽可能缩短耗时。", previous),
            ("invented quotation", "观察目前的速度。", "耗时必须低于 59 ns。"),
            ("numeric suffix", "确实要求耗时不高于 159 ns。", "59 ns"),
            ("truncated decimal", "要求耗时不高于 59.8 ns。", "不高于 59"),
            ("another unit", "要求耗时不高于 59 ms。", "不高于 59"),
            ("historical observation", "上一版测过 59 ns。这次尽可能优化。", "上一版测过 59 ns。"),
        )
        for label, goal, quote in tests:
            with self.subTest(label=label):
                before = self.request("GET", "/api/tickets")["tickets"]
                self.chat(goal, project=self.project, proposal=call("delegate", outcome="verified_delivery",
                          options={"criteria": {"limit": {
                    "metric": "elapsed_ns", "op": "at_most", "value": 59, "unit": "ns", "quote": quote,
                }}}))
                self.assertEqual([row["id"] for row in self.request("GET", "/api/tickets")["tickets"]],
                                 [row["id"] for row in before], "This quote cannot authorize a new ticket with that threshold")
                self.assertEqual(self.latest_tool_result()["code"], "outside_grant")
                self.assertEqual(self.request("GET", "/api/approvals?status=pending")["approvals"], [])

    def test_user_can_authorize_a_proposed_threshold_or_enter_it_directly(self):
        target = {"metric": "elapsed_ns", "op": "at_most", "value": 59, "unit": "ns"}
        direct = self.request("POST", "/api/tickets", {"project_id": self.project, "goal": "从表单提交验收。",
                                                       "options": {"criteria": {"limit": target}}})
        self.assertEqual(self.settled(direct["id"])["assessment"]["criteria"][0]["value"], 59)

        goal = "先给我确认建议的验收值，再开始。"
        message_id = self.chat(goal, project=self.project, proposal=call("delegate", outcome="verified_delivery",
                               options={"criteria": {"limit": target}}, approval_reason="请用户决定是否采用建议值。"))
        proposal = self.approval()
        self.assertEqual(proposal["arguments"]["options"]["criteria"], {"limit": target})
        self.assertEqual([row["id"] for row in self.request("GET", "/api/tickets")["tickets"]], [direct["id"]])
        accepted = self.approve(proposal)
        approved = self.settled(accepted["result"]["id"])
        self.assertEqual(approved["spec"]["originals"], [{"id": message_id, "content": goal}])
        self.assertEqual(approved["assessment"]["criteria"][0]["value"], 59)

    def test_project_grant_reuse_binds_exact_originals_and_terms(self):
        goal = "Reduce elapsed_ns by at least 10%."
        terms = {"speed": {"metric": "elapsed_ns", "op": "improve_percent", "value": 10, "quote": goal}}
        source = self.chat(goal, project=self.project,
                           proposal=call("delegate", outcome="verified_delivery", project_id=self.project,
                                         options={"criteria": terms}))
        first = self.accepted_ticket()
        self.assertEqual(first["status"], "succeeded")
        self.assertFalse(self.runtime.actions.get(first["id"])["bindings"]["valid_grant"])
        applied = self.settled(first["receipt"]["id"])["assessment"]["criteria"][0]
        self.assertEqual((applied["value"], applied["quote"]), (10, goal))
        self.chat("Use the same approved source and target again.",
                  proposal=call("delegate", outcome="verified_delivery", project_id=self.project, message_id=source,
                                options={"criteria": terms}))
        result = self.accepted_ticket()
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(self.runtime.actions.get(result["id"])["bindings"]["valid_grant"])
        self.settled(result["receipt"]["id"])
        revised = dict(project_id=self.project, message_id=source,
                       options={"criteria": {"speed": {**terms["speed"], "value": 5}}})

        def request_review():
            self.assertEqual(self.latest_tool_result()["code"], "outside_grant")
            self.assertFalse(self.runtime.actions.list("pending"))
            return call("delegate", outcome="verified_delivery", **revised,
                        approval_reason="Change the earlier acceptance target.")

        self.replies.extend([call("delegate", outcome="verified_delivery", **revised), request_review])
        self.chat("Use the approved text with a different acceptance target.")
        changed = self.approval()
        self.assertEqual(changed["arguments"]["options"]["criteria"]["speed"]["value"], 5)
        self.request("POST", f'/api/approvals/{changed["id"]}/reject', {})
        self.chat(goal, proposal=call("delegate", outcome="verified_delivery", project_id=self.project,
                                      options={"criteria": terms}))
        fresh = self.accepted_ticket()
        self.assertEqual(fresh["status"], "succeeded")
        self.assertNotEqual(fresh["params"]["originals"][0]["id"], source)
        self.assertFalse(fresh["bindings"]["valid_grant"])
        self.settled(fresh["receipt"]["id"])

    def test_project_turbo_preserves_review_of_the_new_acceptance_scope(self):
        current = self.request("GET", "/api/settings/approval")
        self.request("PUT", "/api/settings/approval", {"mode": "project_turbo", "expected_version": current["version"]})
        created = self.request("POST", "/api/tickets", {"project_id": self.project, "goal": "Check correctness."})
        before = self.settled(created["id"])
        self.chat("Change the time target to ten percent.", project=self.project,
                  proposal=call("steer_ticket", ticket_id=created["id"], approval_reason="Accept the new target.", changes={"criteria": {
                      "speed": {"metric": "elapsed_ns", "op": "improve_percent", "value": 10}}}))
        pending = self.approval()
        self.assertEqual(pending["arguments"]["changes"]["criteria"]["speed"]["value"], 10)
        self.assertEqual(before["version"], self.settled(created["id"])["version"])
