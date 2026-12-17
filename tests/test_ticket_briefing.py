import json
import tempfile
import unittest
from unittest.mock import patch

from ascendfirst.agent import REFERENCE_POLICY
from ascendfirst.briefing import TicketBrief, complete_ticket_plan
from ascendfirst.coder import TICKET_PROMPT, TicketCoder
from ascendfirst.context import ContextLimits
from ascendfirst.eval import EvaluationBlocked
from ascendfirst.objectives import assess
from ascendfirst.providers import ProviderRegistry


def steering(seq, text, *, ticket_id="ticket-a", changes=None):
    body = {"message": text, "originals": [{"id": seq + 40, "content": text}]}
    if changes is not None:
        body["changes"] = changes
    return {"ticket_id": ticket_id, "seq": seq, "kind": "steer", "body": body}


def long_steering():
    return [steering(i, f"  Approved instruction {i}\n" + ('a"行\\\n' * 340) + f"\nEnd {i}  ")
            for i in range(1, 13)]


def response(text="", *, calls=()):
    message = {"content": text}
    if calls:
        message["tool_calls"] = [{"type": "function", "id": call_id, "function": {
            "name": name, "arguments": json.dumps(args)}} for call_id, name, args in calls]
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}]}


class TicketBriefTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.registry = ProviderRegistry(scratch.name)
        self.registry.save({"id": "synthetic", "model": "synthetic", "protocol": "openai_compatible",
                            "base_url": "http://provider.invalid/v1", "context_window": 32768})

    def test_originals_are_exact_and_bound_to_ticket_and_approval_cut(self):
        rows = long_steering()
        selected = [*rows, steering(13, "Later instruction"), steering(14, "Other ticket", ticket_id="ticket-b"),
                    steering(99, "Another ticket at an earlier cut", ticket_id="ticket-b")]
        # Sequence 8 exists in the other ticket only for this view.
        selected[7] = steering(8, "Other ticket", ticket_id="ticket-b")
        goal = "  Preserve the public interface.\n"
        brief = TicketBrief("ticket-a", 12, goal, selected)
        self.assertTrue(brief.paged)
        directory = brief.read_ticket_input()
        tail = brief.read_ticket_input(offset=directory["next_offset"])
        self.assertEqual([item["seq"] for item in directory["inputs"] + tail["inputs"]],
                         [i for i in range(13) if i != 8])
        self.assertEqual(brief.read_ticket_input(0)["content"], goal)
        self.assertEqual(brief.read_ticket_input(field="goal"), brief.read_ticket_input(0))
        self.assertEqual(brief.read_ticket_input(seq=0, query="public")["content"], "public interface.\n")
        self.assertFalse(brief.read_ticket_input(field="goal", query="Other ticket")["found"])
        for seq in (1, 12):
            with self.subTest(seq=seq):
                original = rows[seq - 1]["body"]["message"]
                parts, offset = [], 0
                while offset is not None:
                    page = brief.read_ticket_input(seq=seq, offset=offset)
                    parts.append(page["content"])
                    offset = page["next_offset"]
                self.assertEqual("".join(parts), original)
        for seq in (8, 13, 14, True):
            with self.subTest(unapproved_seq=seq), self.assertRaises(ValueError):
                brief.read_ticket_input(seq=seq)

    def test_input_directory_keeps_older_versioned_fields_reachable(self):
        brief = TicketBrief("ticket-a", 0, "Inspect earlier reports", [])
        refs = [brief.reference("report", {"number": n})["field"] for n in range(25)]
        fields, offset = [], 0
        while offset is not None:
            page = brief.read_ticket_input(offset=offset)
            fields.extend(page["fields"])
            offset = page["next_offset"]
        self.assertEqual(fields, list(reversed(refs)))
        self.assertEqual(json.loads(brief.read_ticket_input(field=fields[-1])["content"]), {"number": 0})

    def test_pausing_and_requesting_advice_do_not_rewrite_a_segmented_instruction(self):
        steer = long_steering()
        prior = TicketBrief("ticket-a", 12, "优化，保留接口", steer)
        controls = [{"ticket_id": "ticket-a", "seq": i, "kind": kind, "body": {}}
                    for i, kind in enumerate(("pause_ticket", "resume_ticket", "replan"), start=13)]
        after = TicketBrief("ticket-a", 15, "优化，保留接口", steer + controls)
        self.assertEqual(prior.messages(), after.messages())

    def test_short_brief_keeps_verbatim_inputs_and_replaced_terms_use_current_assessment(self):
        old = {"requirement": "old required behavior"}
        current = {"requirement": "new required behavior"}
        rows = [steering(1, "  Keep the public interface.  ", changes={"criteria": {"quality": old}}),
                steering(2, "Replace that acceptance term and continue.\n", changes={"criteria": {
                    "quality": current, "remove": None}, "continue_research": True})]
        brief = TicketBrief("ticket-a", 2, "Improve the implementation.", rows)
        self.assertFalse(brief.paged)
        self.assertEqual([msg["content"] for msg in brief.messages()][1:], [row["body"]["message"] for row in rows])
        self.assertNotIn("originals", str(brief.model_inputs()))
        ticket = {"id": "ticket-a", "spec": {"criteria": {"remove": old}},
                  "baseline_run_id": None, "champion_run_id": None}
        assessment = assess(ticket, rows, [])
        self.assertEqual([(line["id"], line["requirement"]) for line in assessment["criteria"]],
                         [("quality", current["requirement"])])
        self.assertTrue(assessment["continue_research"])

    def test_long_coder_brief_sends_and_uses_exact_wire_prefix_at_32k(self):
        rows = long_steering()
        brief = TicketBrief("ticket-a", 12, "Keep the interface.", rows)
        coder = TicketCoder.__new__(TicketCoder)
        coder.brief = brief
        coder._active = lambda: None
        coder.official_tools = lambda: []
        tools = [entry.schema for entry in coder.schemas()]
        messages = [{"role": "system", "content": TICKET_PROMPT + "\n\n" + REFERENCE_POLICY}, *brief.messages(),
                    {"role": "user", "content": "Recorded inputs for this cycle:\n{}", "required": True}]
        requests = []

        def simulated(_profile, _key, wire, _budget, _discovery):
            requests.append(json.loads(wire))
            if len(requests) == 1:
                return response(calls=[("first", "read_ticket_input", {"seq": 1})])
            original = json.loads(requests[-1]["messages"][-1]["content"])
            self.assertTrue(rows[0]["body"]["message"].startswith(original["content"]))
            return response("Follow the approved interface instruction.")

        request_options = {"tools": tools, "limits": ContextLimits(32768), "purpose": "ticket_coder",
                           "conversation": "coding-test", "epoch": 0}
        with patch("ascendfirst.providers._request", simulated):
            reply = self.registry.complete(messages, **request_options)
            payload = coder.read_ticket_input(seq=1)
            trail = [{"role": "assistant", **reply}, {"role": "tool", "content": json.dumps(payload, ensure_ascii=False),
                                                     "tool_call_id": "first", "readonly": True}]
            self.registry.complete([*messages, *trail], **request_options)
        self.assertEqual(requests[0]["tools"], requests[1]["tools"])
        self.assertEqual(requests[0]["messages"], requests[1]["messages"][:len(requests[0]["messages"])])
        self.assertFalse(any(row["body"]["message"] in str(requests[0]) for row in rows))

    def test_planner_can_read_long_brief_and_charges_every_logic_turn(self):
        rows = long_steering()
        brief = TicketBrief("ticket-a", 12, "Investigate the baseline.", rows)
        messages = [{"role": "system", "content": "Make a JSON plan."},
                    {"role": "user", "required": True, "content": json.dumps(
                        {"goal": brief.goal, "approved_inputs": brief.model_inputs()}, ensure_ascii=False)}]
        requests, reserves = [], []

        def simulated(_profile, _key, wire, _budget, _discovery):
            requests.append(json.loads(wire))
            if len(requests) == 1:
                schema = requests[0]["tools"]
                self.assertEqual([item["function"]["name"] for item in schema], ["read_ticket_input"])
                return response(calls=[("wrong", "read_ticket_input", {"ticket_id": "ticket-b", "seq": 1})])
            if len(requests) == 2:
                self.assertIn("error", json.loads(requests[-1]["messages"][-1]["content"]))
                return response(calls=[("latest", "read_ticket_input", {"seq": 12})])
            self.assertEqual(json.loads(requests[-1]["messages"][-1]["content"])["seq"], 12)
            return response('{"steps":["Inspect the latest instruction."]}')

        with patch("ascendfirst.providers._request", simulated):
            reply = complete_ticket_plan(self.registry.complete, messages, "synthetic", brief=brief,
                                         reserve_model_call=lambda: reserves.append(True))
        self.assertIn("latest instruction", reply["content"])
        self.assertEqual(len(reserves), len(requests))
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0]["messages"], requests[2]["messages"][:len(requests[0]["messages"])])

    def test_short_plan_needs_no_read_tool_and_exhausted_plan_cannot_dispatch_again(self):
        messages = [{"role": "user", "content": "Investigate.", "required": True}]
        observed = []

        def short_peer(_messages, *, tools, **kwargs):
            observed.append(tools)
            return {"content": "{}"}

        brief = TicketBrief("ticket-a", 0, "Investigate.", [])
        complete_ticket_plan(short_peer, messages, None, brief=brief)
        self.assertEqual(observed, [()])

        def peer(_messages, *, tools, **kwargs):
            observed.append(tools)
            return {"content": "", "tool_calls": [{"id": "one", "name": "read_ticket_input", "arguments": {"seq": 1}}]}

        reserves = iter((True, False))
        brief = TicketBrief("ticket-a", 12, "Investigate.", long_steering())
        with self.assertRaises(EvaluationBlocked):
            complete_ticket_plan(peer, messages, None, brief=brief, reserve_model_call=lambda: next(reserves))
        self.assertEqual(len(observed), 2)

    def test_planner_original_read_preserves_native_signed_thinking_continuation(self):
        self.registry.save({"id": "synthetic-claude", "model": "synthetic-claude", "protocol": "anthropic",
                            "base_url": "http://provider.invalid/v1", "context_window": 32768})
        brief = TicketBrief("ticket-a", 12, "Investigate.", long_steering())
        messages = [{"role": "system", "content": "Plan from approved inputs."},
                    {"role": "user", "content": json.dumps(brief.model_inputs()), "required": True}]
        requests, reserves = [], []
        native = [{"type": "thinking", "thinking": "synthetic reasoning", "signature": "synthetic-signature"},
                  {"type": "tool_use", "id": "read", "name": "read_ticket_input", "input": {"seq": 1}}]

        def simulated(_profile, _key, wire, _budget, _discovery):
            requests.append(json.loads(wire))
            if len(requests) == 1:
                return {"type": "message", "content": native, "stop_reason": "tool_use"}
            self.assertEqual(requests[-1]["messages"][-2]["content"], native)
            self.assertEqual(requests[-1]["messages"][-1]["content"][0]["tool_use_id"], "read")
            return {"type": "message", "content": [{"type": "text", "text": '{"steps":["Inspect."]}'}],
                    "stop_reason": "end_turn"}

        with patch("ascendfirst.providers._request", simulated):
            reply = complete_ticket_plan(self.registry.complete, messages, "synthetic-claude", brief=brief,
                                         reserve_model_call=lambda: reserves.append(True))
        self.assertIn("Inspect", reply["content"])
        self.assertEqual(len(reserves), 2)
        self.assertEqual(requests[0]["messages"][0]["content"][0]["text"],
                         requests[1]["messages"][0]["content"][0]["text"])
