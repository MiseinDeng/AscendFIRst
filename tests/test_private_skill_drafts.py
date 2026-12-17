"""Private Skill creation only publishes after the user's reviewed approval."""

import json

if __package__:
    from .test_autonomous_work import tools
    from .test_server import WorkspaceCase
else:
    from test_autonomous_work import tools
    from test_server import WorkspaceCase


class PrivateSkillDrafts(WorkspaceCase):
    request_text = "请给我创建一个私有 Skill，帮我整理测量日志。"
    skill_name = "review-measurement-logs"
    body_marker = "Record unit conversions in MEASUREMENT-NOTE-771."

    def offer(self, *, ask=None, quote=None, markdown=None):
        ask = ask or self.request_text
        markdown = markdown or (
            f"---\nname: {self.skill_name}\ndescription: Review experimental logs.\n---\n"
            f"# Review experimental logs\n\n{self.body_marker}\n")
        emitted = []

        def respond(messages, **kwargs):
            if emitted:
                return {"content": "请审核草稿。"}
            emitted.append(1)
            user = self.runtime.store.chat_page()["messages"][-1]
            return tools(("draft_private_skill", {"name": self.skill_name, "markdown": markdown,
                        "source_quote": {"message_id": user["id"], "text": quote or ask}}))

        self.runtime.providers.complete = respond
        return self.runtime.route(ask)

    def test_review_uses_only_in_memory_draft_then_publishes_plain_markdown(self):
        self.runtime.actions.set_policy("unrestricted_turbo", expected_version=0)
        offered, = self.offer()["approvals"]
        self.assertEqual(offered["kind"], "create_private_skill")
        self.assertEqual(offered["status"], "pending")
        self.assertEqual(self.request("GET", "/api/skills")["skills"], [])
        self.assertFalse(self.runtime.knowledge.skill_directory.exists())
        assistant_trace = json.dumps(self.runtime.store.messages("router"), ensure_ascii=False)
        self.assertNotIn(self.body_marker, assistant_trace)
        self.assertNotIn(self.body_marker, json.dumps(offered, ensure_ascii=False))
        draft_path = "/api/skills/drafts/" + offered["params"]["draft_id"]
        draft = self.request("GET", draft_path)
        self.assertIn(self.body_marker, draft["markdown"])
        self.assertEqual(draft["digest"], offered["params"]["digest"])
        response = self.request("POST", f"/api/approvals/{offered['id']}/approve",
                                {"expected_digest": offered["digest"]})
        self.assertEqual(response["approval"]["status"], "succeeded")
        receipt = response["result"]
        installed, = self.request("GET", "/api/skills")["skills"]
        self.assertEqual((installed["id"], installed["content_digest"]), (receipt["id"], draft["digest"]))
        folder, = self.runtime.knowledge.skill_directory.iterdir()
        self.assertEqual([path.name for path in folder.iterdir()], ["SKILL.md"])
        self.assertEqual((folder / "SKILL.md").read_text(encoding="utf-8"), draft["markdown"])

    def test_rejection_and_fabricated_source_leave_no_skill(self):
        fabricated = self.offer(ask="讨论一下我们是否还需要这种能力。", quote=self.request_text)
        self.assertEqual(fabricated["approvals"], [])
        offered, = self.offer()["approvals"]
        receipt = self.request("POST", f"/api/approvals/{offered['id']}/reject",
                               {"expected_digest": offered["digest"]})
        self.assertEqual(receipt["approval"]["status"], "rejected")
        self.assertEqual(self.request("GET", "/api/skills")["skills"], [])
        self.assertFalse(self.runtime.knowledge.skill_directory.exists())
        self.request("GET", "/api/skills/drafts/" + offered["params"]["draft_id"], status=409)
