import json
import tempfile
import unittest
from pathlib import Path

from ascendfirst.agent import file_search
from ascendfirst.feedback import ToolProblem
from ascendfirst.history import approval_output, public_approval
from ascendfirst.runtime import Runtime


class LargeLogSearchTests(unittest.TestCase):
    def test_main_chat_finds_a_late_match_in_a_selected_project_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "project"
            project.mkdir()
            path = project / "runtime.plog"
            signal = "vector core exception 507035"
            filler = ("ordinary log " + "x" * 90 + "\n") * 20_000
            path.write_text(filler + "ready\n" + signal + "\n", encoding="utf-8")
            runtime = Runtime(root / "state", work_protocol=2)
            try:
                project_id = runtime.save_contract(project, {
                    "writable": ["kernel.asc"], "stages": {"check": ["{python}", "-c", "pass"]},
                })["project"]["id"]
                found = runtime.router.search_files("CORE EXCEPTION", project_id=project_id, path=path.name)
                self.assertEqual(found, [{"path": path.name, "line": 20_002, "text": signal}])
                self.assertEqual(runtime.router.search_files("missing", project_id=project_id, path=path.name), [])
                self.assertEqual(runtime.router.search_files("507035", project_id=project_id), found)
            finally:
                runtime.close()

    def test_an_explicit_oversized_file_reports_the_search_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "runtime.plog"
            with path.open("wb") as stream:
                stream.truncate(64 * 1024 * 1024 + 1)
            with self.assertRaises(ToolProblem) as raised:
                file_search(root, "507035", path=path.name)
            self.assertEqual(raised.exception.code, "file_search_limit")
            self.assertEqual(raised.exception.details["searched_lines"], 0)
            (root / "summary.log").write_text("signal 507035\n", encoding="utf-8")
            partial = file_search(root, "507035")
            self.assertEqual(partial["hits"], [{"path": "summary.log", "line": 1, "text": "signal 507035"}])
            self.assertEqual(partial["coverage"], {"status": "partial", "skipped_count": 1,
                              "skipped": [{"path": "runtime.plog", "reason": "file_limit"}]})
            approval = {"approval": {"kind": "search_files", "status": "succeeded", "receipt": partial}}
            summary = public_approval(approval)["result"]
            self.assertEqual(summary["coverage"], partial["coverage"])
            self.assertEqual(summary["entries"], 1)
            self.assertEqual(json.loads(approval_output(approval, "entries", 0)["text"]), partial["hits"])
