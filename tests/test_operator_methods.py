"""Operator methods must stay usable without a private library, device or server."""

import json
import re
import sys
import threading
from pathlib import PurePosixPath
from unittest.mock import patch

from ascendfirst.feedback import ToolProblem
from ascendfirst.tickets import Tickets
from ascendfirst.work_agent import WorkAgent
from ascendfirst.workboard import WorkBoard

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


class OperatorMethodsTests(WorkspaceCase):
    def test_bundled_methods_are_on_demand_and_references_are_readable(self):
        chat = self.runtime.router
        self.assertFalse(list(chat.skill_prefix()))
        schema = next(tool.schema for tool in chat.schemas() if tool.schema["name"] == "skill_read")
        self.assertNotIn("path", schema["parameters"].get("required", []))
        methods = chat.skill_read()["operator_skills"]
        self.assertEqual(len(methods), 6)
        with self.assertRaises(ToolProblem) as unknown:
            chat.skill_read("missing-method")
        self.assertEqual(unknown.exception.details["execution_state"], "not_run")
        self.assertEqual(set(unknown.exception.details["available_paths"]), {item["virtual_path"] for item in methods})
        self.assertNotIn(str(self.root), json.dumps(methods))
        attachments = []
        for method in methods:
            self.assertEqual(set(method), {"name", "virtual_path", "description"})
            self.assertTrue(method["description"])
            path = method["virtual_path"]
            original = chat.skill_read(path)["content"]
            self.assertIn("name: " + method["name"], original)
            for ref in re.findall(r"\]\((references/[^)]+\.md)\)", original):
                linked = str(PurePosixPath(path).parent / ref)
                self.assertTrue(chat.skill_read(linked)["content"])
                attachments.append(linked)
        self.assertGreaterEqual(len(attachments), 2)
        self.assertEqual(self.runtime.store.tickets(), [])
        self.assertFalse(list(chat.skill_prefix()))
        self.assertFalse(self.runtime.store.one("SELECT 1 FROM fragments WHERE kind='skill'"))
        self.assertTrue(any(hit["path"] in attachments for hit in chat.knowledge_search("msprof")))

    def test_web_and_workspace_toggle_retain_frozen_ticket_material(self):
        skills = self.request("GET", "/api/skills")
        self.assertFalse(skills["skills"])
        method = next(m for m in skills["operator_skills"] if m["name"] == "ascendc-performance")
        self.assertTrue(any(m["id"] == method["id"] and m["builtin"]
                            for m in self.runtime.router.workspace("list_skills")))
        queue = patch.object(Tickets, "_queue_head", return_value=None)
        with queue:
            project = self.runtime.save_contract(self.project_dir, {
                "writable": ["source.cpp"], "stages": {"check": ["{python}", "-c", "pass"]},
            })["project"]["id"]
            ticket = self.runtime.create_ticket(project, "Check an existing operator")["id"]
        self.request("POST", f"/api/skills/{method['id']}/toggle", {"enabled": False})
        path = method["virtual_path"]
        with self.assertRaises(ToolProblem):
            self.runtime.router.skill_read(path)
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.runtime.knowledge.delete_skill(method["id"])
        self.assertNotIn(path, {h["path"] for h in self.runtime.knowledge.search("调优")})
        service = self.runtime.tickets_service
        claimed, cut = service._claim(ticket)
        board = WorkBoard(service, claimed, cut, threading.Event(), self.project_dir)
        for role in ("planner", "coder"):
            board.dispatch(role, "Review the frozen method", read_only=True)
            worker = WorkAgent(board, board.claim())
            entry = next(t for t in worker.schemas() if t.schema["name"] == "skill_read")
            self.assertIn(path, [m["virtual_path"] for m in entry.handler()["operator_skills"]])
            self.assertEqual(entry.handler(path)["digest"], method["digest"])
        snapshot = self.runtime.knowledge.capture()
        self.assertFalse(next(m for m in self.runtime.knowledge.operator_skills(snapshot=snapshot)
                              if m["id"] == method["id"])["enabled"])
        del snapshot["operator_skills"]
        self.assertEqual(self.runtime.knowledge.operator_skills(snapshot=snapshot), [])

    def test_disabled_adapters_do_not_remove_general_tools(self):
        with patch.dict(sys.modules, {"ascendfirst.profile_evidence": None, "ascendfirst.knowledge_mcp": None}):
            tools = {entry.schema["name"] for entry in self.runtime.router.schemas()}
            self.assertNotIn("analyze_profile", tools)
            self.assertTrue({"skill_read", "read_file", "run_command", "search_official_docs"} <= tools)
            self.assertEqual(self.runtime.router.list_official_docs()["optional_sources"], {})

    def test_source_discovery_leaves_config_and_network_private(self):
        with (patch.dict("os.environ", {"ASCENDFIRST_ASCEND_DOC_MCP_URL": "https://test.invalid/private",
                                       "ASCENDFIRST_ASCEND_DOC_MCP_COMMAND": ""}),
              patch("ascendfirst.knowledge_mcp.package_version", return_value="2.3.0"),
              patch("ascendfirst.knowledge_mcp._client", side_effect=AssertionError("started server"))):
            settings = self.runtime.router.list_official_docs()
            self.assertFalse(settings["online_search"])
            self.assertEqual(settings["optional_sources"]["ascend_doc"], "configured")
            self.assertNotIn("test.invalid", json.dumps(settings))

    def test_search_tool_advertises_only_configured_mcp_backends(self):
        for status, extra in [
            ({}, []),
            ({"ascend_doc": "sdk_unavailable", "knowledge_card": "unconfigured"}, []),
            ({"ascend_doc": "configured"}, ["ascend_doc", "ascend_repo"]),
            ({"knowledge_card": "configured"}, ["knowledge_card"]),
        ]:
            with self.subTest(status=status), patch.object(self.runtime.knowledge.official, "optional_sources", return_value=status):
                schema = next(tool.schema for tool in self.runtime.router.schemas()
                              if tool.schema["name"] == "search_official_docs")
                self.assertEqual(schema["parameters"]["properties"]["source"]["enum"], ["auto", "devkit", "manual", *extra])
                for candidate in ("ascend_doc", "ascend_repo", "knowledge_card"):
                    self.assertEqual(candidate in schema["description"], candidate in extra)
