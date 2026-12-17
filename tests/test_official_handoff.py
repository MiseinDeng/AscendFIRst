"""Exercise selected official materials through the default model and ticket entry points."""

import json
from collections import deque

from ascendfirst.actions import ActionConflict
from ascendfirst.official_handoff import MAX_REFERENCES

if __package__:
    from .test_official_docs import SOURCE, TARGET, public_fixture
    from .test_prefix_journeys import HTTPPrefixCase, encoded, reply, tool_group, tool_reply
else:
    from test_official_docs import SOURCE, TARGET, public_fixture
    from test_prefix_journeys import HTTPPrefixCase, encoded, reply, tool_group, tool_reply


SEARCH = {"query": "TQue::AllocTensor", "cann_version": TARGET["cann_version"]}
WORKSPACE_HISTORY = "knowledge.official_refs:workspace"


def tool_results(payload):
    return {message["tool_call_id"]: json.loads(message["content"])
            for message in payload["messages"] if message["role"] == "tool"}


def work_facts(payload):
    for message in reversed(payload["messages"]):
        if message["role"] != "user":
            continue
        content = message["content"].removeprefix("Recorded inputs for this cycle:\n")
        if content.startswith("{") and "work_id" in (facts := json.loads(content)):
            return facts
    raise AssertionError("Missing work input")


class OfficialHandoffTest(HTTPPrefixCase):
    def setUp(self):
        super().setUp()
        self.project = self.reduction_project()["id"]
        self.pages = public_fixture()
        self.runtime.knowledge.official.fetch = self.pages.__getitem__
        self.runtime.actions.set_policy("confirm", expected_version=0)

    def workspace_document(self):
        trace = self.chat("Find the public tensor allocation documentation.",
                          tool_reply("search_official_docs", "source-search", **SEARCH), project_id=self.project)
        return tool_results(trace[-1])["source-search"]["results"][0]["reference"]

    def proposal(self, references, goal="Research this operator with the selected reference."):
        self.queue("main_chat", tool_reply("delegate", "delegate-docs", outcome="ongoing_research",
                                           references=references))
        response = self.runtime.route(goal, project_id=self.project)
        self.assertEqual(response["status"], "approval_required", response)
        proposal, = response["approvals"]
        return self.runtime.actions.get(proposal["id"])

    def approve(self, proposal):
        return self.runtime.confirm_approval(proposal["id"], expected_digest=proposal["digest"])["result"]

    def test_selected_original_reaches_planner_coder_and_fresh_review_offline(self):
        unselected = self.workspace_document()
        self.pages[SOURCE] = self.pages[SOURCE].replace("分配张量。".encode(), b"Selected original wording.")
        selected = self.workspace_document()
        self.assertNotEqual(selected, unselected)
        proposal = self.proposal([selected, selected])
        self.assertEqual(proposal["bindings"]["official_document_refs"], [selected])
        self.assertEqual(self.runtime.store.tickets(), [])
        self.runtime.knowledge.official.fetch = lambda url: self.fail(f"Offline read fetched {url}")

        def inspect(role):
            self.queue(role, tool_group(("list_official_docs", "saved-original", {}),
                                       ("read_official_doc", "read-original", {"reference": selected})))

        inspect("ticket_planner")
        self.queue("ticket_planner", tool_reply("assign_work", "invalid-evidence", role="coder", brief="Read the original.",
                                                evidence_refs=[selected]))
        self.queue("ticket_planner", tool_group(("assign_work", "assign-coder", {"role": "coder", "brief": "Read the original."}),
                                               ("finish", "return-plan", {"summary": "Assigned the independent check."})))
        self.queue("ticket_coder", tool_reply("read_official_doc", "unselected-original", reference=unselected))
        inspect("ticket_coder")
        self.queue("ticket_coder", tool_reply("finish", "return-code", summary="Read the same original."))
        inspect("ticket_planner")
        self.queue("ticket_planner", tool_reply("finish", "return-review", summary="Rechecked the original.",
                                                wait_for="Next objective."))

        ticket = self.approve(proposal)
        ticket_id = ticket["id"]
        detail = self.wait_until(lambda: self.runtime.tickets_service.detail(ticket_id),
                                 lambda item: item.get("summary") == "Next objective.", timeout=12)
        self.assertEqual(detail["spec"]["work_protocol"], 2)
        self.assertEqual(detail["spec"]["official_document_refs"], [selected])
        self.assertNotIn("official_document_refs", detail["spec"]["knowledge_snapshot"])
        starts, results, scopes = [], [], set()
        for role, scope, payload in self.peer.calls:
            if role not in ("ticket_planner", "ticket_coder"):
                continue
            output = tool_results(payload)
            if scope not in scopes:
                scopes.add(scope)
                starts.append(role)
                self.assertEqual(work_facts(payload)["official_document_refs"], [selected])
                self.assertNotIn(b"Selected original wording.", encoded(payload))
                self.assertNotIn(selected.encode(), encoded(payload["messages"][0]))
                self.assertNotIn(unselected.encode(), encoded(payload))
            if "read-original" in output and "invalid-evidence" not in output:
                results.append(output)
            if "invalid-evidence" in output:
                self.assertEqual(output["invalid-evidence"]["code"], "invalid_evidence")
                self.assertEqual(output["invalid-evidence"]["execution_state"], "not_run")
        self.assertEqual(starts, ["ticket_planner", "ticket_coder", "ticket_planner"])
        self.assertEqual(len(results), 3)
        for output in results:
            self.assertEqual([row["reference"] for row in output["saved-original"]["results"]], [selected])
            self.assertIn("Selected original wording.", output["read-original"]["content"])
        denied, = [output["unselected-original"] for output in results if "unselected-original" in output]
        self.assertEqual(denied["code"], "unknown_reference")

    def test_rejects_malformed_excess_and_other_ticket_references_before_proposal(self):
        foreign = self.root / "other-project"
        foreign.mkdir()
        foreign_project = self.runtime.register_project({"root": str(foreign)})
        other = self.runtime.store.create_ticket(foreign_project["id"], "Other ticket", status="paused")
        document, = self.runtime.knowledge.search_official(**SEARCH, ticket_id=other["id"])["results"]
        reference = document["reference"]
        self.assertIsNone(self.runtime.store.get_setting(WORKSPACE_HISTORY))
        for references, expected in (([reference], "official_reference_unavailable"),
                                     (["not-a-reference"], "invalid_official_references"),
                                     ([reference] * (MAX_REFERENCES + 1), "invalid_official_references")):
            with self.subTest(expected=expected):
                trace = self.chat("Open a research ticket with this source.",
                                  tool_reply("delegate", "invalid-reference", outcome="ongoing_research",
                                             references=references), project_id=self.project)
                self.assertEqual(tool_results(trace[-1])["invalid-reference"]["code"], expected)
        self.assertEqual(self.runtime.actions.list(), [])
        self.assertEqual([ticket["id"] for ticket in self.runtime.store.tickets()], [other["id"]])

    def test_selected_original_is_readable_offline_in_legacy_coder_and_planner(self):
        self.runtime.work_protocol = 1
        unselected = self.workspace_document()
        self.pages[SOURCE] = self.pages[SOURCE].replace("分配张量。".encode(), b"Selected legacy wording.")
        reference = self.workspace_document()
        proposal = self.proposal([reference])
        self.assertEqual(proposal["bindings"]["official_document_refs"], [reference])
        self.runtime.knowledge.official.fetch = lambda url: self.fail(f"Offline read fetched {url}")

        def review(role, suffix, finish):
            self.queue(role, tool_group(
                ("list_official_docs", "list-" + suffix, {}),
                ("read_official_doc", "read-" + suffix, {"reference": reference}),
                ("read_official_doc", "deny-" + suffix, {"reference": unselected}),
            ))
            self.queue(role, finish)

        review("ticket_coder", "coder", tool_reply("finish", "finish-coder", summary="Coder checked the original."))
        review("ticket_planner", "planner", reply(json.dumps({"wait_for": "Need a new numerical question."})))
        ticket = self.approve(proposal)
        route = f"/api/tickets/{ticket['id']}"
        checked = self.wait_until(lambda: self.request("GET", route),
                                  lambda item: item.get("wait_reason") or item["status"] in {"blocked", "failed"},
                                  timeout=12)
        self.assertEqual(checked["wait_reason"], "no_new_evidence", checked.get("summary"))
        self.assertEqual(checked["spec"]["work_protocol"], 1)
        self.assertEqual(checked["spec"]["official_document_refs"], [reference])

        for role, suffix in (("ticket_coder", "coder"), ("ticket_planner", "planner")):
            trace = self.peer.captures[role]
            self.assertIn(reference.encode(), encoded(trace[0]))
            self.assertNotIn(unselected.encode(), encoded(trace[0]))
            receipts = next(receipts for request in trace if "read-" + suffix in (receipts := tool_results(request)))
            self.assertEqual([row["reference"] for row in receipts["list-" + suffix]["results"]], [reference])
            self.assertIn("Selected legacy wording.", receipts["read-" + suffix]["content"])
            self.assertEqual(receipts["deny-" + suffix]["code"], "unknown_reference")
        planner_tools = {tool["function"]["name"] for tool in self.peer.captures["ticket_planner"][0]["tools"]}
        self.assertNotIn("search_official_docs", planner_tools)
        self.assertNotIn("check_sdk_declaration", planner_tools)

    def test_revalidates_visibility_and_original_snapshot_before_approval(self):
        reference = self.workspace_document()
        docs = self.runtime.knowledge.official
        source = docs.directory / f"{reference}.json"
        first = self.proposal([reference])
        original_history = self.runtime.store.get_setting(WORKSPACE_HISTORY)
        self.runtime.store.set_setting(WORKSPACE_HISTORY, {})
        with self.assertRaisesRegex(ActionConflict, "outside main chat's saved history"):
            self.approve(first)
        self.runtime.store.set_setting(WORKSPACE_HISTORY, original_history)
        second = self.proposal([reference], goal="Try a new ticket with the reference again.")
        source.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ActionConflict, "failed its contents check"):
            self.approve(second)
        self.assertEqual(self.runtime.store.tickets(), [])

    def test_inline_project_preparation_preserves_the_selection(self):
        reference = self.workspace_document()
        source = self.project_dir / "ascendfirst.json"
        contract = json.loads(source.read_text(encoding="utf-8"))
        source.unlink()
        self.peer.scripts["project_intake"] = deque()
        self.peer.captures["project_intake"] = []
        self.queue("project_intake", tool_reply("create_ticket", "freeze-intake", contract=contract))
        proposal = self.proposal([reference])
        self.assertEqual(proposal["bindings"]["contract_source"], "inline")
        self.assertEqual(proposal["bindings"]["official_document_refs"], [reference])
        for payload in self.peer.captures["project_intake"]:
            self.assertNotIn(reference.encode(), encoded(payload))
        self.queue("ticket_planner", tool_reply("finish", "return-intake", summary="Frozen setup checked."))
        ticket = self.approve(proposal)
        self.assertEqual(ticket["spec"]["official_document_refs"], [reference])
        self.assertEqual([row["reference"] for row in self.runtime.knowledge.previous_official(ticket["id"])["results"]],
                         [reference])
