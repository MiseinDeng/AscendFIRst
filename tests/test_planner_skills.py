import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ascendfirst.agent import MaterialsTools
from ascendfirst.briefing import PlannerSession, PlannerView, complete_ticket_plan
from ascendfirst.knowledge import Knowledge
from ascendfirst.store import Store


class PlannerSkillTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        state = self.root / "state"
        self.store = Store(state)
        self.addCleanup(self.store.close)
        self.knowledge = Knowledge(state, self.store)
        self.runtime = SimpleNamespace(knowledge=self.knowledge, store=self.store)
        self.project = self.register("project")
        self.project_id = self.store.projects()[0]["id"]
        self.messages = [{"role": "system", "content": "Advise the engineer."},
                         {"role": "user", "content": "Consider the recorded evidence."}]

    def register(self, name):
        project = self.root / name
        project.mkdir()
        self.store.save_project({"root": str(project)})
        return project

    def skill(self, project, name, body):
        source = project / "skills" / name / "SKILL.md"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(f"---\nname: {name}\ndescription: Reference for {name}\n---\n{body}\n".encode())

    def catalog(self, project):
        return {skill["name"]: skill for skill in self.knowledge.skills(project)}

    def plan(self, spec, complete):
        ticket = {"id": "ticket", "project_id": self.project_id, "spec": spec}
        view = PlannerView(self.runtime, ticket, self.project, "research:ticket", PlannerSession(None))
        return complete_ticket_plan(complete, self.messages, "model", view=view, reserve_model_call=lambda: True)

    def test_planner_lists_and_reads_enabled_frozen_skills_only(self):
        self.skill(self.project, "remote-execution", "frozen instructions")
        example = self.project / "skills" / "remote-execution" / "entry.md"
        example.write_text("original example", encoding="utf-8")
        self.skill(self.project, "disabled", "disabled instructions")
        skills = self.catalog(self.project)
        active, disabled = skills["remote-execution"], skills["disabled"]
        self.knowledge.toggle_skill(disabled["id"], False, root=self.project)
        spec = {"knowledge_snapshot": self.knowledge.capture(self.project)}

        self.skill(self.project, "remote-execution", "live instructions")
        example.write_text("changed", encoding="utf-8")
        self.knowledge.toggle_skill(active["id"], False, root=self.project)
        self.knowledge.toggle_skill(disabled["id"], True, root=self.project)
        self.skill(self.project, "late", "added after approval")
        late = self.catalog(self.project)["late"]
        other_project = self.register("other")
        self.skill(other_project, "outside", "instructions for another project")
        other = self.catalog(other_project)["outside"]

        def call(call_id, **arguments):
            return {"id": call_id, "name": "skill_read", "arguments": arguments}

        def complete(messages, *, tools, **_):
            self.assertEqual(tools[-1]["name"], "skill_read")
            if messages[-1]["role"] == "user":
                self.assertEqual(messages, self.messages)
                return {"content": "", "tool_calls": [call("catalog")]}
            receipts = {m["tool_call_id"]: m for m in messages if m["role"] == "tool"}
            if "original" not in receipts:
                catalog = json.loads(receipts["catalog"]["content"])
                methods = catalog.pop("operator_skills")
                self.assertTrue(methods)
                self.assertTrue(all(entry["name"].startswith("ascendc-") for entry in methods))
                self.assertEqual(catalog, {
                    "skills": [{"virtual_path": active["virtual_path"], "name": "remote-execution",
                                "description": "Reference for remote-execution"}], "next_offset": None})
                return {"content": "", "tool_calls": [
                    call("original", path=active["virtual_path"], start_line=5, end_line=5),
                    call("example", path=active["prefix"] + "/entry.md"),
                    call("disabled", path=disabled["virtual_path"]), call("late", path=late["virtual_path"]),
                    call("other", path=other["virtual_path"]), call("path", path=str(example))]}
            self.assertTrue(receipts["original"]["readonly"])
            self.assertEqual(json.loads(receipts["example"]["content"])["content"].strip(), "original example")
            original = json.loads(receipts["original"]["content"])
            self.assertEqual(original["content"], "frozen instructions\n")
            self.assertEqual(original["digest"], active["content_digest"])
            for call_id in ("disabled", "late", "other", "path"):
                self.assertEqual(json.loads(receipts[call_id]["content"])["code"], "skill_unavailable")
            return {"content": "Use the frozen reference."}

        with patch.object(self.knowledge, "discover", side_effect=AssertionError("Read live skill configuration")):
            self.assertEqual(self.plan(spec, complete)["content"], "Use the frozen reference.")

    def test_builtin_catalog_makes_skill_tool_available_without_custom_skills(self):
        builtin_only = self.knowledge.capture(self.project)
        self.skill(self.project, "reference", "reference body")
        reference = self.catalog(self.project)["reference"]
        available = self.knowledge.capture(self.project)
        self.knowledge.toggle_skill(reference["id"], False, root=self.project)
        disabled = self.knowledge.capture(self.project)
        empty = {**builtin_only, "operator_skills": []}
        captures = []

        def complete(messages, *, tools, **_):
            self.assertEqual(messages, self.messages)
            captures.append(tools)
            return {"content": "An approach."}

        for spec in ({}, {"knowledge_snapshot": empty}, {"knowledge_snapshot": builtin_only},
                     {"knowledge_snapshot": disabled},
                     {"knowledge_snapshot": available}):
            self.plan(spec, complete)
        legacy, empty_tools, builtin_tools, disabled_tools, enabled_tools = captures
        self.assertEqual(legacy, empty_tools)
        self.assertEqual(builtin_tools, disabled_tools)
        self.assertEqual(builtin_tools, enabled_tools)
        self.assertEqual(legacy[-1]["name"], "history_read")
        self.assertEqual(enabled_tools[:-1], legacy)
        main_tool_name = next(entry.schema["name"] for entry in MaterialsTools().reference_tools()
                              if entry.handler.__name__ == "skill_read")
        self.assertEqual(enabled_tools[-1]["name"], main_tool_name)

    def test_skill_catalog_is_paged(self):
        for i in range(10):
            self.skill(self.project, f"reference-{i}", "reference body")
        snapshot = self.knowledge.capture(self.project)
        view = PlannerView(self.runtime, {"id": "ticket", "spec": {"knowledge_snapshot": snapshot}},
                           self.project, "research:ticket", PlannerSession(None))
        first = view.skill_read()
        self.assertEqual(len(first["skills"]), first["next_offset"])
        self.assertGreater(first["next_offset"], 0)
        last = view.skill_read(offset=first["next_offset"])
        self.assertIsNone(last["next_offset"])
        self.assertEqual([skill["name"] for skill in first["skills"] + last["skills"]],
                         [f"reference-{i}" for i in range(10)])
