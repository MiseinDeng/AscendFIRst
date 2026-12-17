import json

if __package__:
    from .test_prefix_journeys import HTTPPrefixCase, encoded
    from .test_work_prefix import finish, signed_group
else:
    from test_prefix_journeys import HTTPPrefixCase, encoded
    from test_work_prefix import finish, signed_group


class FairTicketJourney:
    def test_two_ready_tickets_rotate_between_complete_signed_groups(self):
        project = self.reduction_project()
        self.runtime.providers.save({**self.profile, "protocol": "anthropic",
                                     "capabilities": {"anthropic_cache": False}})
        first = signed_group("sig-fair-first",
                             ("write_file", "change-once", {"path": "plan.json", "content": '{"block":4}'}),
                             ("read_file", "read-changed", {"path": "plan.json"}))
        second = signed_group("sig-fair-second", ("read_file", "read-baseline-plan", {"path": "plan.json"}))
        measure = signed_group("sig-fair-measure", ("run_eval", "measure-once", {}))
        finish_options = {"close_ticket": True} if self.work_protocol == 2 else {}
        self.queue("ticket_coder", first, hold=True)
        self.queue("ticket_coder", second)
        self.queue("ticket_coder", measure)
        self.queue("ticket_coder", finish("finish-second", "The original block plan is recorded.", **finish_options))
        self.queue("ticket_coder", finish("finish-first", "The candidate was measured once.", **finish_options))

        def submit(goal):
            return self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": goal,
                "options": {"distill": False, "criteria": {"blocks": {"metric": "blocks", "op": "at_most", "value": 1}},
                            "budget_grant": {"max_cycles": 1, "max_seconds": 60, "max_model_calls": 3}}})["id"]

        first_id = submit("First fair ticket changes a block plan")
        try:
            self.assertTrue(self.peer.coder_waiting.wait(5))
            before = self.runtime.ticket_details(first_id)
            second_id = submit("Second fair ticket inspects a block plan")
        finally:
            self.peer.coder_release.set()
        first_detail = self.settled_ticket(f"/api/tickets/{first_id}")
        second_detail = self.settled_ticket(f"/api/tickets/{second_id}")
        calls = [(scope, payload) for role, scope, payload in self.peer.calls if role == "ticket_coder"]
        (a, a1), (b, b1), (a_again, a2), (b_again, b2), (a_final, a3) = calls
        self.assertEqual((a, b, a_again, b_again, a_final), (a, b, a, b, a))
        self.assertNotEqual(a, b)
        self.assertIn(b"First fair ticket", encoded(a1))
        self.assertIn(b"Second fair ticket", encoded(b1))

        def receipts(before_wire, after_wire, response, identifiers):
            self.append_only(before_wire, after_wire)
            assistant, tool_group = after_wire["messages"][len(before_wire["messages"]):]
            self.assertEqual(assistant["content"], response["content"])
            self.assertEqual([block["tool_use_id"] for block in tool_group["content"]], identifiers)
            return [json.loads(block["content"]) for block in tool_group["content"]]

        changed, private_read = receipts(a1, a2, first, ["change-once", "read-changed"])
        (baseline_read,) = receipts(b1, b2, second, ["read-baseline-plan"])
        (measured,) = receipts(a2, a3, measure, ["measure-once"])
        self.assertTrue(changed["changed"])
        self.assertEqual(json.loads(private_read["content"]), {"block": 4})
        self.assertEqual(json.loads(baseline_read["content"]), {"block": 1})
        self.assertEqual(measured["evidence"]["metrics"], {"blocks": 2})
        self.assertEqual(first_detail["consumed"]["model_calls"], 3)
        self.assertEqual(second_detail["consumed"]["model_calls"], 2)
        self.assertEqual(first_detail["consumed"]["physical_runs"], 2)
        self.assertEqual(second_detail["consumed"]["physical_runs"], 1)
        self.assertEqual([first_detail["consumed"]["cycles"], second_detail["consumed"]["cycles"]], [1, 1])
        self.assertEqual(first_detail["timing"]["deadline_at"], before["timing"]["deadline_at"])
        self.assertEqual(first_detail["cycles"][0]["progress"]["started_at"], before["cycles"][0]["progress"]["started_at"])
        self.assertEqual(json.loads((self.project_dir / "plan.json").read_text(encoding="utf-8")), {"block": 1})


class WorkboardFairness(FairTicketJourney, HTTPPrefixCase):
    work_protocol = 2

    def test_waiting_approval_stays_bound_when_the_work_yields(self):
        project = self.reduction_project()
        self.runtime.providers.save({**self.profile, "protocol": "anthropic",
                                     "capabilities": {"anthropic_cache": False}})
        self.queue("ticket_coder", signed_group("sig-pending-fair",
            ("run_command", "initial-approval", {"command": 'python -c "print(123)"',
                                                "approval_reason": "Inspect this candidate's local prerequisites."})), hold=True)
        self.queue("ticket_coder", signed_group("sig-pending-peer", ("read_file", "inspect-peer", {"path": "plan.json"})))
        self.queue("ticket_coder", finish("wait-command", "The original command is still awaiting a decision."))
        self.queue("ticket_coder", finish("finish-peer", "The other ticket has finished.", close_ticket=True))

        def submit(goal):
            return self.runtime.create_ticket(project["id"], goal, {"distill": False,
                "criteria": {"blocks": {"metric": "blocks", "op": "at_most", "value": 1}},
                "budget_grant": {"max_cycles": 1, "max_model_calls": 4}})["id"]

        first_id = submit("The first ticket can wait on a local command")
        try:
            self.assertTrue(self.peer.coder_waiting.wait(5))
            peer_id = submit("The peer ticket can proceed independently")
        finally:
            self.peer.coder_release.set()
        first = self.wait_until(lambda: self.runtime.ticket_details(first_id),
                                lambda detail: detail["wait_reason"] == "work_approval")
        self.settled_ticket(f"/api/tickets/{peer_id}")
        scopes = [scope for _, scope, _ in self.peer.calls]
        self.assertEqual(scopes, [scopes[0], scopes[1], scopes[0], scopes[1]])
        actions = [action for action in self.runtime.actions.list("pending") if action["kind"] == "run_command"]
        action, = actions
        self.assertEqual(action["bindings"]["work"]["ticket_id"], first_id)
        self.assertEqual(action["bindings"]["work"]["attempt_no"], first["attempt_no"])
        self.assertEqual(first["consumed"]["physical_runs"], 1)


class LegacyFairness(FairTicketJourney, HTTPPrefixCase):
    work_protocol = 1

    def test_private_planner_keeps_its_signed_group_while_another_ticket_runs(self):
        project = self.reduction_project()
        self.runtime.providers.save({**self.profile, "protocol": "anthropic",
                                     "capabilities": {"anthropic_cache": False}})
        inspection = signed_group("sig-fair-planner", ("read_file", "inspect-plan", {"path": "plan.json"}))
        self.queue("ticket_planner", inspection, hold=True)
        self.queue("ticket_planner", {"type": "message", "role": "assistant", "stop_reason": "end_turn",
                                     "content": [{"type": "text", "text": "Consider the measured block count."}]})
        self.queue("ticket_coder", signed_group("sig-fair-peer", ("read_file", "read-peer", {"path": "plan.json"})))
        self.queue("ticket_coder", finish("finish-planned", "The planner's result was reviewed."))
        self.queue("ticket_coder", finish("finish-peer", "The peer ticket has finished."))

        def submit(goal):
            return self.runtime.create_ticket(project["id"], goal, {"distill": False,
                "criteria": {"blocks": {"metric": "blocks", "op": "at_most", "value": 1}},
                "budget_grant": {"max_cycles": 1, "max_model_calls": 4}})["id"]

        with self.runtime._condition:
            planned = submit("First ticket requires a private plan")
            self.runtime.replan_ticket(planned, "Inspect the existing block plan first.")
        try:
            self.assertTrue(self.peer.coder_waiting.wait(5))
            peer = submit("Second ticket independently reads the source")
        finally:
            self.peer.coder_release.set()
        planned_detail = self.settled_ticket(f"/api/tickets/{planned}")
        peer_detail = self.settled_ticket(f"/api/tickets/{peer}")
        self.assertEqual([role for role, *_ in self.peer.calls],
                         ["ticket_planner", "ticket_coder", "ticket_planner", "ticket_coder", "ticket_coder"])
        _, original_scope, original = self.peer.calls[0]
        _, resumed_scope, resumed = self.peer.calls[2]
        self.assertEqual(original_scope, resumed_scope)
        self.append_only(original, resumed)
        assistant, results = resumed["messages"][len(original["messages"]):]
        self.assertEqual(assistant["content"], inspection["content"])
        self.assertEqual([block["tool_use_id"] for block in results["content"]], ["inspect-plan"])
        self.assertEqual([planned_detail["consumed"]["cycles"], peer_detail["consumed"]["cycles"]], [1, 1])
        self.assertEqual([planned_detail["consumed"]["model_calls"], peer_detail["consumed"]["model_calls"]], [3, 2])
