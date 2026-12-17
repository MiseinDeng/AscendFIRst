import json
import tempfile
import unittest
from pathlib import Path

from ascendfirst.eval import ProjectContract, manifest, protected, research_contract, run_snapshot
from ascendfirst.launch import stage_command


class StageLauncherTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "source with spaces"
        self.root.mkdir()
        self.wrapper = ["{python}", "enter.py", "{argv}"]
        self.args = ["with spaces", "a'\"b", "$HOME; &", "", "{unknown}"]
        self.work = ["{python}", "check.py", "{result_path}", *self.args]
        self.stages = {"build": self.work, "verify": self.work}
        (self.root / "enter.py").write_text(
            "import os, subprocess, sys\n"
            "assert 'TEST_WRAPPED_PID' not in os.environ\n"
            "os.environ['TEST_WRAPPED_PID'] = str(os.getpid())\n"
            "raise SystemExit(subprocess.call(sys.argv[1:]))\n", encoding="utf-8")
        (self.root / "check.py").write_text(
            "import os, json, sys\nfrom pathlib import Path\n"
            f"assert sys.argv[2:] == {self.args!r}, sys.argv[2:]\n"
            "value = os.environ['TEST_WRAPPED_PID']\n"
            "Path(sys.argv[1]).write_text(json.dumps(dict(verified=True, wrapper=value)))\n",
            encoding="utf-8")

    def test_independent_processes_preserve_argv_and_do_not_publish_the_launcher(self):
        for kind, field in (("local", "stage_launcher"), ("custom", "command")):
            with self.subTest(kind=kind):
                target = {"type": kind, field: self.wrapper}
                contract = ProjectContract({"stages": self.stages, "target": target}, self.root)
                work = self.root.parent / kind
                work.mkdir()
                result = run_snapshot(contract, self.root, protected(contract, manifest(self.root)), work, None)
                self.assertTrue(result["verified"], result)
                self.assertNotIn("execution", result)
                for stage in self.stages:
                    data = json.loads((work / "stages" / stage / "result.json").read_text())
                    self.assertTrue(data["wrapper"])
                self.assertNotIn("enter.py", json.dumps(research_contract(contract.as_dict())))

    def test_rendering_is_not_recursive_and_only_expands_standalone_argv(self):
        self.assertEqual(stage_command({"type": "local", "stage_launcher": ["entry", "{argv}", "--end"]},
                                       ["cmd", "{input}"], {"input": "{python}", "python": "unexpected"}),
                         ["entry", "cmd", "{python}", "--end"])

    def test_invalid_launchers_cannot_silently_change_invocation_mode(self):
        for bad in (None, [], ["{argv}"], ["e"], ["e", "{command}"], ["e", "x{argv}"],
                    ["e", "{argv}", "{argv}"], ["e", "{argv}", "{command}"], "exec {argv}", ["e", 3, "{argv}"]):
            with self.subTest(launcher=bad), self.assertRaises(ValueError):
                ProjectContract({"target": {"type": "local", "stage_launcher": bad}, "stages": self.stages}, self.root)
        with self.assertRaisesRegex(ValueError, "argument array"):
            ProjectContract({"target": {"type": "custom", "command": self.wrapper},
                             "stages": {"verify": "run this"}}, self.root)
        with self.assertRaisesRegex(ValueError, "already has a launcher"):
            ProjectContract({"target": {"type": "custom", "stage_launcher": self.wrapper, "command": self.wrapper},
                             "stages": self.stages}, self.root)
