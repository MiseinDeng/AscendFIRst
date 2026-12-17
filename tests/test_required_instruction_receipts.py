"""Exercise rule-bearing tool receipts through both model transports."""

from unittest.mock import patch

from ascendfirst.providers import ProviderError

if __package__:
    from .test_prefix_journeys import HTTPPrefixCase, encoded, reply, tool_reply
    from .test_work_prefix import signed_group
else:
    from test_prefix_journeys import HTTPPrefixCase, encoded, reply, tool_reply
    from test_work_prefix import signed_group


def long_rule(length, marker):
    offset = (length - len(marker) - 2) // 2
    return "a" * offset + " " + marker + " " + "b" * (length - offset - len(marker) - 2)


class RequiredInstructionReceipts(HTTPPrefixCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("ascendfirst.environments.discover_ssh_targets", return_value=[]))

    def configure(self, protocol, *, window=262144):
        self.protocol = protocol
        self.runtime.providers.save({**self.profile, "protocol": protocol, "context_window": window,
                                     "max_tokens": 4096, "capabilities": {"anthropic_cache": False}})

    def tool(self, name, identifier, **arguments):
        if self.protocol == "anthropic":
            return signed_group("signature-" + identifier, (name, identifier, arguments))
        return tool_reply(name, identifier, **arguments)

    def done(self):
        if self.protocol == "anthropic":
            return {"type": "message", "role": "assistant", "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Reconsidered the current requirements."}]}
        return reply("Applied the current requirements.")

    def nested_project(self, body):
        project = self.runtime.store.save_project({"root": str(self.project_dir)})
        nested = self.project_dir / "src"
        nested.mkdir()
        rules = nested / "AGENTS.md"
        rules.write_text(body, encoding="utf-8")
        (nested / "data.txt").write_text("CONTENTS_OF_TEST_FILE", encoding="utf-8")
        return project["id"], rules

    def check_long_nested_rule(self, protocol):
        self.configure(protocol)
        marker = "NECESSARY_DIRECTORY_INSTRUCTION"
        project, _ = self.nested_project(long_rule(4000, marker))
        self.queue("main_chat", self.tool("read_file", "first-attempt", path="src/data.txt"))
        self.queue("main_chat", self.tool("read_file", "second-attempt", path="src/data.txt"))
        self.queue("main_chat", self.done())

        result = self.runtime.route("Read the data in src.", project_id=project)
        self.assertEqual(result["status"], "completed", result)
        before, gated, after = self.peer.captures["main_chat"]
        self.assertNotIn(marker.encode(), encoded(before))
        self.assertIn(marker.encode(), encoded(gated))
        self.assertNotIn(b"CONTENTS_OF_TEST_FILE", encoded(gated))
        self.assertIn(b"CONTENTS_OF_TEST_FILE", encoded(after))
        if protocol == "anthropic":
            self.assertEqual(before["messages"], gated["messages"][:len(before["messages"])])
            self.assertEqual(gated["messages"], after["messages"][:len(gated["messages"])])
            self.assertEqual(before["system"], after["system"])
        self.assertEqual(before["tools"], after["tools"])

    def check_long_usage_requirements(self, protocol):
        self.configure(protocol)
        self.runtime.environments.probe = lambda *_, **__: {"connection": "verified"}
        markers = [f"REQUIRED_USAGE_RULE_{index}" for index in range(3)]
        for marker in markers:
            self.runtime.memory.save({"topic": f"Receipt test {len(self.runtime.memory.list())}",
                                      "body": long_rule(1800, marker),
                                      "preference": {"phase": "usage", "environment_id": "local"}})
        self.queue("main_chat", self.tool("probe_environment", "first-probe", target_id="local"))
        self.queue("main_chat", self.tool("probe_environment", "second-probe", target_id="local"))
        self.queue("main_chat", self.done())

        result = self.runtime.route("Inspect the local environment and obtain its requirements.")
        self.assertEqual(result["status"], "completed", result)
        before, probe, retry = self.peer.captures["main_chat"]
        for marker in markers:
            self.assertNotIn(marker.encode(), encoded(before))
            self.assertIn(marker.encode(), encoded(probe))
            self.assertIn(marker.encode(), encoded(retry))
        self.assertEqual(before["tools"], retry["tools"])

    def test_anthropic_retains_long_nested_rules(self):
        self.check_long_nested_rule("anthropic")

    def test_openai_retains_long_nested_rules(self):
        self.check_long_nested_rule("openai_compatible")

    def test_anthropic_retains_all_environment_requirements(self):
        self.check_long_usage_requirements("anthropic")

    def test_openai_retains_all_environment_requirements(self):
        self.check_long_usage_requirements("openai_compatible")

    def test_signed_environment_revision_restarts_with_the_current_usage_rule(self):
        self.configure("anthropic")
        runtime = self.runtime
        runtime.environments.probe = lambda *_, **__: {"connection": "verified"}
        card = runtime.memory.save({"topic": "Current environment usage", "body": "ORIGINAL_USAGE_RULE",
                                    "preference": {"phase": "usage", "environment_id": "local"}})
        self.queue("main_chat", self.tool("probe_environment", "inspect", target_id="local"))

        def revise(_):
            runtime.memory.save({"body": "CURRENT_USAGE_RULE"}, card["id"], expected_version=card["version"])
            return self.tool("save_file", "stale-write", path="stale.txt", content="please discard this")

        self.queue("main_chat", revise)
        self.queue("main_chat", self.tool("list_projects", "fresh-read"))
        self.queue("main_chat", self.done())
        result = runtime.route("Check the local environment before taking action.")
        self.assertEqual(result["status"], "completed", result)
        before, old, restarted, continuation = self.peer.captures["main_chat"]
        self.assertIn(b"ORIGINAL_USAGE_RULE", encoded(old))
        self.assertIn(b"CURRENT_USAGE_RULE", encoded(restarted))
        self.assertNotIn(b"ORIGINAL_USAGE_RULE", encoded(restarted))
        self.assertNotIn(b"signature-stale-write", encoded(restarted))
        self.assertIn(b"Reconsider the active task", encoded(restarted))
        self.assertEqual(restarted["messages"], continuation["messages"][:len(restarted["messages"])])
        self.assertEqual(before["system"], continuation["system"])
        self.assertFalse((runtime.default_workspace / "stale.txt").exists())

    def test_signed_directory_revision_restarts_after_the_rules_receipt(self):
        self.configure("anthropic")
        project, rules = self.nested_project("ORIGINAL_DIRECTORY_RULE")
        self.queue("main_chat", self.tool("read_file", "first-attempt", path="src/data.txt"))

        def revise(_):
            rules.write_text("CURRENT_DIRECTORY_RULE", encoding="utf-8")
            return self.tool("save_file", "stale-write", path="src/stale.txt", content="please discard this")

        self.queue("main_chat", revise)
        self.queue("main_chat", self.tool("read_file", "fresh-read", path="src/data.txt"))
        self.queue("main_chat", self.done())
        result = self.runtime.route("Read the project file.", project_id=project)
        self.assertEqual(result["status"], "completed", result)
        before, old, restarted, continuation = self.peer.captures["main_chat"]
        self.assertIn(b"ORIGINAL_DIRECTORY_RULE", encoded(old))
        self.assertNotIn(b"ORIGINAL_DIRECTORY_RULE", encoded(restarted))
        self.assertIn(b"CURRENT_DIRECTORY_RULE", encoded(restarted))
        self.assertIn(b"CONTENTS_OF_TEST_FILE", encoded(continuation))
        self.assertEqual(restarted["messages"], continuation["messages"][:len(restarted["messages"])])
        self.assertEqual(before["system"], continuation["system"])
        self.assertFalse((rules.parent / "stale.txt").exists())

    def test_signed_rules_fail_explicitly_if_they_exceed_the_request(self):
        self.configure("anthropic", window=34500)
        project, _ = self.nested_project(long_rule(24000, "RULES_TOO_LARGE_FOR_CONTEXT"))
        self.queue("main_chat", self.tool("read_file", "first-attempt", path="src/data.txt"))
        with self.assertRaisesRegex(ProviderError, "Applicable instructions exceed"):
            self.runtime.route("Read the project file.", project_id=project)
        self.assertEqual(len(self.peer.captures["main_chat"]), 1)
