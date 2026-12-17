"""The formal work roles share public web tools without exporting private inputs."""

import json
import unittest
from unittest.mock import patch
from urllib.parse import quote

import test_autonomous_work as fixture

from ascendfirst import web_page, web_search
from ascendfirst.workspace_targets import apply_target, target_binding


QUERY = "public compiler ABI reference"
URL = "https://docs.example.org/compiler"


class WorkWebTools(unittest.TestCase):
    def setUp(self):
        self.bench = fixture.AutonomousWork()
        self.addCleanup(self.bench.doCleanups)
        self.bench.setUp()
        self.app = self.bench.app

    @staticmethod
    def public_sources():
        return fixture.tools(("search_web", {"query": QUERY}), ("read_web_page", {"url": URL}))

    def test_both_work_roles_use_the_public_web_tools(self):
        seen = set()

        def respond(facts, messages, role, scope):
            if facts.get("returns"):
                return fixture.tools(fixture.finish("Reviewed public sources.", wait_for="Other measurements"))
            self.assertEqual([name for name in self.bench.calls[-1][3] if name in {"search_web", "read_web_page"}],
                             ["search_web", "read_web_page"])
            if messages[-1]["role"] != "tool":
                return self.public_sources()
            self.assertEqual(json.loads(messages[-2]["content"])["status"], "ok")
            self.assertEqual(json.loads(messages[-1]["content"])["url"], URL)
            seen.add(role)
            if role == "ticket_planner":
                return fixture.tools(fixture.delegate("Inspect the public docs", read_only=True), fixture.finish())
            return fixture.tools(fixture.finish("Read the page."))

        def search_result(query, limit, *, cancel):
            self.assertFalse(cancel())
            self.assertEqual((query, limit), (QUERY, 5))
            return {"status": "ok", "results": [{"url": URL}]}

        def page_result(url, *, cancel):
            self.assertFalse(cancel())
            self.assertEqual(url, URL)
            return {"url": url, "text": "Public source text"}

        with (patch.object(web_search, "search_web", side_effect=search_result) as search,
              patch.object(web_page, "read_web_page", side_effect=page_result) as read):
            self.bench.submit(respond)
            self.bench.wait()
        self.assertEqual(seen, {"ticket_planner", "ticket_coder"})
        self.assertEqual(search.call_count, 2)
        self.assertEqual(read.call_count, 2)

    def check_offline(self, declaration):
        directory = self.bench.root / ".cann"
        directory.mkdir()
        (directory / "context.json").write_text(json.dumps(declaration), encoding="utf-8")
        self.assert_web_offline()

    def assert_web_offline(self):
        def respond(facts, messages, role, scope):
            if messages[-1]["role"] != "tool":
                return self.public_sources()
            receipts = [json.loads(message["content"]) for message in messages[-2:]]
            self.assertEqual([receipt["code"] for receipt in receipts], ["web_offline", "web_offline"])
            self.assertTrue(all(receipt["execution_state"] == "not_run" for receipt in receipts))
            return fixture.tools(fixture.finish("Used offline evidence.", wait_for="Other measurements"))

        with patch.object(web_search, "search_web") as search, patch.object(web_page, "read_web_page") as read:
            self.bench.submit(respond)
            self.bench.wait()
        search.assert_not_called()
        read.assert_not_called()

    def test_project_offline_flag_disables_both_web_requests(self):
        self.check_offline({"offline": True})

    def test_project_target_network_setting_disables_both_web_requests(self):
        self.check_offline({"target": {"network": "disabled"}})

    def test_offline_contract_target_disables_both_web_requests(self):
        descriptor = self.bench.root / "ascendfirst.json"
        contract = json.loads(descriptor.read_text(encoding="utf-8"))
        self.app.save_contract(self.bench.root, {**contract, "target": {"type": "local", "network": False}})
        self.assert_web_offline()

    def test_private_environment_method_and_credential_never_reach_public_web(self):
        method = "Fixture private launcher wording 7f19"
        credential = "FixtureOnlyForWebPrivacy1379"
        self.app.providers.save({"id": "work-web-fixture", "model": "fixture", "base_url": "http://localhost:9/v1",
                                 "api_key": credential})
        environments = self.app.environments
        with patch("ascendfirst.environments._inspect", return_value={"interpreters": []}):
            probe = environments.probe("local", origin="turn")
            saved = environments.methods.propose(self.app, name="Fixture", method=method, target_id="local",
                                                 receipt_id=probe["receipt_id"], turn_id="turn")
        args = {"project_id": self.bench.project, "target_id": saved["target_id"]}
        apply_target(self.app, "bind_target", args, target_binding(self.app, "bind_target", args))

        def respond(facts, messages, role, scope):
            if messages[-1]["role"] != "tool":
                return fixture.tools(("read_environment_method", {}))
            receipt = json.loads(messages[-1]["content"])
            if "method" in receipt:
                return fixture.tools(("search_web", {"query": receipt["method"]}),
                                     ("read_web_page", {"url": URL + "/" + quote(quote(receipt["method"]), safe="")}),
                                     ("search_web", {"query": f"public query {credential}"}),
                                     ("read_web_page", {"url": URL + "/%2546" + credential[1:]}))
            errors = [json.loads(message["content"]) for message in messages[-4:]]
            self.assertEqual([error["code"] for error in errors], ["web_private_input"] * 4)
            self.assertNotIn(method, json.dumps(errors))
            self.assertNotIn(credential, json.dumps(errors))
            return fixture.tools(fixture.finish("Kept the private material local.", wait_for="Other measurements"))

        with patch.object(web_search, "search_web") as search, patch.object(web_page, "read_web_page") as read:
            self.bench.submit(respond)
            self.bench.wait()
        search.assert_not_called()
        read.assert_not_called()
