"""Follow environment method privacy through the persisted and model-facing chat."""

from unittest.mock import patch

from ascendfirst.workspace_targets import change_target

if __package__:
    from .test_prefix_journeys import HTTPPrefixCase, encoded, reply, tool_reply
    from .test_work_prefix import signed_group
else:
    from test_prefix_journeys import HTTPPrefixCase, encoded, reply, tool_reply
    from test_work_prefix import signed_group


SHORT = "lab-run"
LONG = ("Only use the fixture launcher marked METHOD_PRIVACY_ALPHA for the synthetic environment.\n"
        "Keep the private replay recipe METHOD_PRIVACY_BRAVO with the verified target.")


class EnvironmentMethodPrivacy(HTTPPrefixCase):
    def setUp(self):
        super().setUp()
        self.inspection = self.enterContext(patch("ascendfirst.environments._inspect",
            return_value={"interpreters": [{"path": "/synthetic/bin/python"}], "cann": {"installations": []}}))
        self.enterContext(patch("ascendfirst.environments.discover_ssh_targets", return_value=[]))
        self.project_id = self.runtime.store.save_project({"root": str(self.project_dir)})["id"]

    def configure(self, protocol):
        self.protocol = protocol
        self.runtime.providers.save({**self.profile, "protocol": protocol,
                                     "capabilities": {"anthropic_cache": False}})

    def tool(self, name, call_id, *, text="", **arguments):
        if self.protocol == "anthropic":
            result = signed_group("signature-" + call_id, (name, call_id, arguments))
            if text:
                result["content"].insert(-1, {"type": "text", "text": text})
        else:
            result = tool_reply(name, call_id, **arguments)
            result["choices"][0]["message"]["content"] = text
        return result

    def stop(self, text):
        if self.protocol == "anthropic":
            return {"type": "message", "role": "assistant", "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": text}]}
        return reply(text)

    def seed(self, method, target):
        runtime = self.runtime

        def respond(_):
            turn = runtime.store.chat_page()["turn"]["id"]
            probe = runtime.environments.probe("local", origin=turn)
            result = runtime.environments.methods.propose(runtime, name="Fixture private method", method=method,
                note="Use the verified fixture environment.", receipt_id=probe["receipt_id"], target_id="local",
                project_id=self.project_id, turn_id=turn)
            target.append(result["target_id"])
            return self.tool("read_environment_method", "read-method", target_id=target[-1])

        return respond

    def assert_private(self, method, *values):
        needles = method.splitlines()
        if method == LONG:
            needles.extend(("METHOD_PRIVACY_ALPHA", "METHOD_PRIVACY_BRAVO"))
        for value in values:
            wire = encoded(value)
            for needle in needles:
                self.assertNotIn(needle.encode(), wire)

    def assert_public_transcript_private(self, method):
        persisted = self.runtime.store.query("SELECT role,body,wire,meta FROM messages ORDER BY seq")
        self.assert_private(method, persisted,
            self.request("GET", "/api/chat/messages"),
            self.request("GET", "/api/environments"),
            self.request("GET", "/api/decisions"))

    def check_revoked(self, protocol, method):
        self.configure(protocol)
        runtime = self.runtime
        target = []
        self.queue("main_chat", self.seed(method, target))
        self.queue("main_chat", self.tool("search_files", "echo-method", text=f"I read {method}", query=method))

        def revoke(_):
            change_target(runtime, target[0].removeprefix("saved:"), {"active": False}, metadata=True)
            return self.tool("save_file", "stale-write", path="stale-method.txt", content=method)

        self.queue("main_chat", revoke)
        self.queue("main_chat", self.stop("I reconsidered using the current environment settings."))
        result = runtime.route("Check the registered execution environment.", project_id=self.project_id)
        self.assertEqual(result["status"], "completed", result)
        initial, after_read, in_flight, restarted = self.peer.captures["main_chat"]
        self.assert_private(method, initial, restarted, result)
        for line in method.splitlines():
            self.assertIn(line.encode(), encoded(after_read))
            self.assertIn(line.encode(), encoded(in_flight))
        self.assertIn(b"echo-method", encoded(in_flight))
        self.assertNotIn(b"stale-write", encoded(restarted))
        self.assertFalse((self.project_dir / "stale-method.txt").exists())
        if protocol == "anthropic":
            self.assertEqual(initial["messages"], after_read["messages"][:len(initial["messages"])])
            self.assertEqual(after_read["messages"], in_flight["messages"][:len(after_read["messages"])])
            self.assertEqual(initial["system"], restarted["system"])
            self.assertIn(b"Reconsider the active task", encoded(restarted))
        self.assertEqual(initial["tools"], restarted["tools"])
        self.assert_public_transcript_private(method)
        self.inspection.assert_called_once()

        self.queue("main_chat", self.stop("Acknowledged the unrelated request."))
        runtime.route("Summarize this unrelated fixture request.", project_id=self.project_id)
        self.assert_private(method, self.peer.captures["main_chat"][-1])
        self.assert_public_transcript_private(method)

    def test_openai_short_method_is_removed_after_revocation(self):
        self.check_revoked("openai_compatible", SHORT)

    def test_openai_long_method_is_removed_after_revocation(self):
        self.check_revoked("openai_compatible", LONG)

    def test_signed_short_method_is_removed_after_revocation(self):
        self.check_revoked("anthropic", SHORT)

    def test_signed_long_method_is_removed_after_revocation(self):
        self.check_revoked("anthropic", LONG)

    def test_active_method_is_not_carried_into_unrelated_later_turn(self):
        self.configure("anthropic")
        runtime = self.runtime
        target = []
        self.queue("main_chat", self.seed(SHORT, target))
        self.queue("main_chat", self.stop(f"I read {SHORT}."))
        first = runtime.route("Check the registered execution environment.", project_id=self.project_id)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(runtime.environments.read_method(target[0])["method"], SHORT)
        self.assert_private(SHORT, first)
        self.assert_public_transcript_private(SHORT)

        self.queue("main_chat", self.stop("Acknowledged the unrelated request."))
        result = runtime.route("Summarize this unrelated fixture request.", project_id=self.project_id)
        self.assertEqual(result["status"], "completed")
        first_request = self.peer.captures["main_chat"][-1]
        self.assert_private(SHORT, first_request)
        self.assert_public_transcript_private(SHORT)
