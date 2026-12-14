import ast
import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst import inspect_host


class InspectHostTests(unittest.TestCase):
    def test_isolated_process_returns_one_bounded_json_line(self):
        script = inspect_host.probe_script()
        request = {"executables": ["ascendfirst-no-such-command"], "modules": ["json", "ascendfirst_no_such_module"]}
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-B", "-c", script, json.dumps(request)],
                cwd=temporary, check=True, capture_output=True, timeout=20,
            )
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertLessEqual(len(result.stdout.rstrip()), 8192)
        output = json.loads(result.stdout)
        self.assertEqual(output["platform"], platform.system())
        self.assertTrue(output["machine"])
        self.assertEqual(output["executables"], {"ascendfirst-no-such-command": False})
        for interpreter in output["interpreters"]:
            self.assertEqual(interpreter["modules"], {"json": True, "ascendfirst_no_such_module": False})
            self.assertTrue(all(type(interpreter[key]) is bool for key in ("pip", "venv", "ensurepip")))
            self.assertFalse(Path(interpreter["path"]).is_relative_to(Path.home()))

    def test_commands_are_only_found_and_modules_are_not_imported(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "must_not_import.py").write_text("raise RuntimeError('module was imported')\n", encoding="utf-8")
            paths = {key: temporary for key in ("stdlib", "platstdlib", "purelib", "platlib")}
            with patch.object(inspect_host.sysconfig, "get_paths", return_value=paths):
                self.assertTrue(inspect_host._module_available("must_not_import"))
        with patch.object(inspect_host.shutil, "which", return_value="present") as which, \
                patch.object(inspect_host, "_python_rows", return_value=[]), \
                patch.object(inspect_host, "_cann", return_value={}), \
                patch.object(inspect_host, "_run", side_effect=AssertionError("requested executable was run")):
            output = inspect_host.inspect_host(["npu-smi", "whoami"], [], "")
        self.assertEqual(output["executables"], {"npu-smi": True, "whoami": True})
        self.assertEqual([invocation.args for invocation in which.call_args_list], [("npu-smi",), ("whoami",)])

    def test_request_rejects_paths_shell_arguments_dotted_modules_and_extra_fields(self):
        for request in ({"executables": ["../../bin/python"]}, {"executables": ["--help"]},
                        {"executables": ["name;hostname"]}, {"modules": ["json.tool"]},
                        {"modules": ["json"] * 13}, {"executables": [42]}, {"script": "print(42)"}):
            with self.subTest(request=request), self.assertRaises(ValueError):
                inspect_host.parse_request(json.dumps(request))
        self.assertEqual(inspect_host.parse_request('{"executables":["g++","g++"],"modules":["venv"]}'),
                         (("g++",), ("venv",)))

    def test_wire_child_has_interpreter_facts_and_rejects_arbitrary_library(self):
        assignment = ast.parse(inspect_host.probe_script().splitlines()[0]).body[0]
        script = ast.literal_eval(assignment.value)
        command = [sys.executable, "-I", "-S", "-B", "-c", script]
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.check_output([*command, "--interpreter", '["sys", "json"]'], cwd=temporary, timeout=5)
            self.assertEqual(json.loads(result)["modules"], {"sys": True, "json": True})
            fake = Path(temporary) / "libascendcl.so"
            fake.write_bytes(b"invalid library outside the CANN installation")
            result = subprocess.check_output([*command, "--acl", str(fake)], cwd=temporary, timeout=5)
            self.assertEqual(json.loads(result), {})

    def test_sdk_version_and_exact_soc_config_are_used_without_running_setup(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve() / "Ascend"
            home = base / "ascend-toolkit"
            sdk = home / "824.2.9"
            definitions = sdk / "fixture64-linux" / "data" / "platform_config"
            definitions.mkdir(parents=True)
            setup = sdk / "set_env.sh"
            setup.write_text("exit 42\n", encoding="utf-8")
            (sdk / "version.info").write_text("Version=8.2.RC1\n", encoding="utf-8")
            pyacl = sdk / "fixture64-linux" / "pyACL" / "python" / "site-packages" / "acl.cpython-311-linux.so"
            pyacl.parent.mkdir(parents=True)
            pyacl.write_bytes(b"fixture installation file, not imported")
            (definitions / "AscendFixture012.ini").write_text("SoC_version=AscendFixture013\nNpuArch=bogus\n", encoding="utf-8")
            (definitions / "fixture-alias.ini").write_text("SoC_version=AscendFixture012\nNpuArch=4321\n", encoding="utf-8")
            with patch.object(inspect_host, "_run", side_effect=AssertionError("setup was executed")), \
                    patch.object(Path, "home", return_value=base / "elsewhere"):
                self.assertEqual(list(inspect_host._installations((base,), "fixture64")),
                                 [(sdk, {"set_env": str(setup), "version": "8.2.RC1", "python_acl": True})])
                pyacl.unlink()
                self.assertFalse(inspect_host._sdk_has_pyacl(sdk, "fixture64"))
                self.assertEqual(inspect_host._ini_arch(sdk, "AscendFixture012", "fixture64"), "4321")
                self.assertIsNone(inspect_host._ini_arch(sdk, "AscendFixture011", "fixture64"))

    def test_device_facts_only_use_fixed_calls_and_do_not_return_other_output(self):
        where = Path("/usr/bin/npu-smi")
        fixture = "HOST_OUTPUT: 192.0.2.1 secret\n| 2     910B3vir05_1c_16g   | OK     | 91.2  48  0 / 0 |\n"
        with patch.object(inspect_host, "_system_dirs", return_value=(where.parent,)), \
                patch.object(inspect_host.shutil, "which", return_value=str(where)), \
                patch.object(inspect_host, "_binary", return_value=where), \
                patch.object(inspect_host, "_run", return_value=fixture) as run:
            self.assertEqual(inspect_host._npu_smi(()), {"names": ["910B3vir05_1c_16g"], "health": ["OK"]})
            run.assert_called_once_with([str(where), "info"], timeout=3)

    def test_sdk_child_keeps_visibility_and_uses_matching_runtime_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve() / "Ascend"
            sdk = base / "ascend-toolkit" / "824.2.9"
            lib = sdk / "lib64" / "libascendcl.so"
            lib.parent.mkdir(parents=True)
            lib.write_bytes(b"fixture file, not executed")
            with patch.object(inspect_host.sys, "platform", "linux"), \
                    patch.object(inspect_host, "_SDK_BASES", (str(base),)), \
                    patch.object(inspect_host, "_installations", return_value=iter(((sdk, {"set_env": "fixture"}),))), \
                    patch.object(inspect_host, "_ini_arch", return_value="4321") as arch, \
                    patch.object(inspect_host, "_npu_smi", return_value={"names": ["910B3vir05_1c_16g"], "health": ["OK"]}), \
                    patch.dict(os.environ, {"ASCEND_RT_VISIBLE_DEVICES": "", "UNRELATED_TOKEN": "private"}), \
                    patch.object(inspect_host, "_run", return_value='private log\n{"device_count":0,"soc":"AscendFixture012"}\n') as run:
                result = inspect_host._cann("fixture64", "/usr/bin/python3", "fixed child")
            self.assertEqual((result["device_count"], result["soc"], result["npu_arch"]), (0, "AscendFixture012", "4321"))
            self.assertEqual(result["npu_smi"]["health"], ["OK"])
            arch.assert_called_once_with(sdk, "AscendFixture012", "fixture64")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/python3", "-I", "-S", "-B", "-c", "fixed child", "--acl", str(lib)])
            child_environment = run.call_args.kwargs["env"]
            self.assertEqual(child_environment["ASCEND_RT_VISIBLE_DEVICES"], "")
            self.assertNotIn("UNRELATED_TOKEN", child_environment)


if __name__ == "__main__":
    unittest.main()
