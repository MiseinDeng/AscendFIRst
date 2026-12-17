"""Exercise independent Planner and Coder sessions through the real model HTTP gateway."""

import json

if __package__:
    from .test_prefix_journeys import HTTPPrefixCase, encoded, record
else:
    from test_prefix_journeys import HTTPPrefixCase, encoded, record


def signed_group(signature, *calls):
    blocks = [{"type": "thinking", "thinking": "Private fixture reasoning", "signature": signature},
              {"type": "redacted_thinking", "data": f"private-{signature}"}]
    blocks.extend({"type": "tool_use", "name": name, "id": identifier, "input": arguments}
                  for name, identifier, arguments in calls)
    return {"type": "message", "role": "assistant", "stop_reason": "tool_use", "content": blocks}


def finish(identifier, summary, **details):
    return {"type": "message", "role": "assistant", "stop_reason": "tool_use", "content": [
        {"type": "tool_use", "name": "finish", "id": identifier, "input": {"summary": summary, **details}}]}


def work_facts(payload):
    for message in reversed(payload["messages"]):
        for block in reversed(message["content"]):
            if message["role"] != "user" or block["type"] != "text":
                continue
            text = block["text"].removeprefix("Recorded inputs for this cycle:\n")
            if text.startswith("{"):
                data = json.loads(text)
                if "work_id" in data:
                    return data
    raise AssertionError("No work brief on the model wire")


class WorkPrefixJourney(HTTPPrefixCase):
    def assert_native_continuation(self, before, after, raw, *identifiers):
        stats = self.append_only(before, after)
        self.assertEqual(before["system"], after["system"])
        assistant, results = after["messages"][len(before["messages"]):]
        self.assertEqual(assistant, {"role": "assistant", "content": raw["content"]})
        self.assertEqual(results["role"], "user")
        self.assertEqual([item["type"] for item in results["content"]], ["tool_result"] * len(identifiers))
        self.assertEqual([item["tool_use_id"] for item in results["content"]], list(identifiers))
        self.assertTrue(all(not item.get("is_error") for item in results["content"]), results)
        return stats, [json.loads(item["content"]) for item in results["content"]]

    def test_planner_coder_and_independent_review_keep_closed_signed_groups_across_slices(self):
        project = self.reduction_project()
        self.runtime.providers.save({**self.profile, "protocol": "anthropic",
                                     "capabilities": {"anthropic_cache": False}})
        goal = "Preserve correctness and reduce the number of reduction blocks. Keep the result for later review."
        assignment = "Try blocks of four and record the verification result."
        old_plan = "PLANNER-RETURN-ONLY: The candidate is probably warranted."
        coder_report = "CODER-RETURN-ONLY: The experiment ran; read its observed cost."
        chat_opinion = "CHAT-PRIOR-ONLY: Someone preferred the baseline."
        wait_for = "Wait for a new input distribution."

        planner_group = signed_group("sig-initial-planner",
                                     ("read_run", "inspect-baseline", {}),
                                     ("assign_work", "assign-coder", {"role": "coder", "brief": assignment}))
        coder_group = signed_group("sig-implementer",
                                   ("write_file", "change-block-size", {"path": "plan.json", "content": '{"block":4}'}),
                                   ("run_eval", "measure-block-size", {}))
        review_groups = []

        def review(payload):
            facts = work_facts(payload)
            raw = signed_group("sig-independent-review",
                               ("read_work", "review-return", {"work_id": facts["related_work"]}),
                               ("read_run", "review-measured-run", {"run_id": facts["champion_run_id"]}))
            review_groups.append(raw)
            return raw

        self.queue("ticket_planner", planner_group)
        self.queue("ticket_planner", finish("return-plan", old_plan))
        self.queue("ticket_planner", review)
        self.queue("ticket_planner", finish("return-review", "The new run is verified.", wait_for=wait_for))
        self.queue("ticket_coder", coder_group)
        self.queue("ticket_coder", finish("return-candidate", coder_report))
        submitted = self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": goal,
            "options": {"continue_research": True, "research_note": chat_opinion,
                        "criteria": {"blocks": {"metric": "blocks", "op": "at_most", "value": 2}},
                        "budget_grant": {"max_model_calls_per_cycle": 1, "max_model_calls": 10,
                                         "max_cycles": 9, "max_evals": 4}}})
        route = f"/api/tickets/{submitted['id']}"
        settled = self.wait_until(lambda: self.request("GET", route),
                                  lambda result: result["wait_reason"] or result["status"] not in {"queued", "running"})
        self.assertEqual(settled["wait_reason"], "no_new_evidence", settled.get("summary"))
        self.assertEqual(settled["summary"], wait_for)
        self.assertEqual(settled["consumed"]["model_calls"], 6)
        self.assertEqual(settled["consumed"]["evals"], 2)
        self.assertEqual(settled["consumed"]["physical_runs"], 2)
        calls_per_cycle = [cycle["progress"].get("model_calls", 0) for cycle in settled["cycles"]]
        self.assertEqual(sum(calls_per_cycle), 6)
        self.assertLessEqual(max(calls_per_cycle), 1)
        baseline, measured = settled["runs"]
        self.assertEqual((baseline["metrics"]["blocks"], measured["metrics"]["blocks"]), (8, 2))
        self.assertTrue(measured["verified"])
        self.assertEqual(settled["last_delivery"]["run_id"], measured["id"])
        self.assertEqual(json.loads((self.project_dir / "plan.json").read_text(encoding="utf-8")), {"block": 1})

        planners = [(conversation, payload) for role, conversation, payload in self.peer.calls if role == "ticket_planner"]
        coders = [(conversation, payload) for role, conversation, payload in self.peer.calls if role == "ticket_coder"]
        (plan_scope, plan), (plan_return_scope, plan_return), (review_scope, review_open), (review_return_scope, reviewed) = planners
        (code_scope, code), (code_return_scope, code_return) = coders
        self.assertEqual((plan_scope, code_scope, review_scope), (plan_return_scope, code_return_scope, review_return_scope))
        self.assertEqual(len({plan_scope, code_scope, review_scope}), 3)
        self.assertEqual(self.peer.captures["main_chat"], [])
        self.assertEqual(plan["tools"], code["tools"])
        self.assertEqual(code["tools"], review_open["tools"])
        self.assertTrue({"run_eval", "write_file", "read_run", "read_work", "assign_work"}
                        <= {entry["name"] for entry in plan["tools"]})
        self.assertEqual(work_facts(code)["assignment"], assignment)
        for marker in (old_plan, coder_report, chat_opinion, "sig-initial-planner", "sig-implementer"):
            self.assertNotIn(marker.encode(), encoded(review_open), marker)
        self.assertNotIn(b"sig-initial-planner", encoded(code))

        plan_stats, (index, accepted) = self.assert_native_continuation(
            plan, plan_return, planner_group, "inspect-baseline", "assign-coder")
        self.assertEqual(index["runs"][0]["id"], baseline["id"])
        self.assertEqual(accepted["work_id"], work_facts(code)["work_id"])
        code_stats, (_, evaluation) = self.assert_native_continuation(
            code, code_return, coder_group, "change-block-size", "measure-block-size")
        self.assertEqual(evaluation["id"], measured["id"])
        review_group, = review_groups
        review_stats, (returned, observation) = self.assert_native_continuation(
            review_open, reviewed, review_group, "review-return", "review-measured-run")
        self.assertEqual(returned["work_id"], accepted["work_id"])
        self.assertEqual(returned["content"], coder_report)
        self.assertEqual(observation["run_id"], measured["id"])
        self.assertEqual(observation["evidence"]["metrics"], {"blocks": 2})
        record("autonomous_work_signed_slices", {"planner": plan_stats, "coder": code_stats, "review": review_stats})
