"""Test the optional WASI calculation through a real local worker when installed."""

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from ascendfirst import calculation


ENV = "ASCENDFIRST_WASI_PYTHON"
LOCAL_VALIDATION = Path(__file__).resolve().parents[1] / ".state" / "validation-tools" / "py-wasi"


class CalculationBoundaryTests(unittest.TestCase):
    def test_default_relative_or_incomplete_install_does_not_dispatch(self):
        with tempfile.TemporaryDirectory() as empty:
            for path in ("", "relative-installation", empty):
                with (self.subTest(path=path), patch.dict(os.environ, {ENV: path}),
                      patch("ascendfirst.eval.run_command", side_effect=AssertionError("no fallback"))):
                    self.assertFalse(calculation.available())
                    result = calculation.calculate("raise RuntimeError('must not run')", {})
                    self.assertIsNone(result["exit_code"])
                    self.assertIn(ENV, result["error"])

    def test_worker_launch_uses_fixed_arguments_and_bounded_utf8_payload(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            package = directory / "vendor" / "wasmtime"
            package.mkdir(parents=True)
            (package / "__init__.py").touch()
            (directory / "python.wasm").touch()
            code = "print('source only on stdin')"
            files = {"proof.txt": "字"}

            def scripted(argv, cwd, timeout, cancel, *, stdin, env):
                self.assertEqual(argv[1:4], ["-I", "-B", "-S"])
                self.assertEqual(argv[-1], "--worker")
                self.assertNotIn(code, " ".join(argv))
                self.assertNotIn("CALC_BOUNDARY_SENTINEL", env)
                self.assertEqual(json.load(stdin), {"code": code, "files": files})
                return {"exit_code": 0, "cancelled": False, "timed_out": False, "stdout": '{"exit_code":0}'}

            with (patch.dict(os.environ, {ENV: folder, "CALC_BOUNDARY_SENTINEL": "public sentinel"}),
                  patch("ascendfirst.eval.run_command", side_effect=scripted) as run):
                self.assertTrue(calculation.available())
                self.assertEqual(calculation.calculate(code, files)["exit_code"], 0)
                with self.assertRaisesRegex(ValueError, "each|Each"):
                    calculation.calculate(code, {"before.txt": "字" * 24000})
                with self.assertRaisesRegex(ValueError, "in total"):
                    calculation.calculate(code, {str(i): "x" * calculation.MAX_FILE_BYTES for i in range(3)})
                with self.assertRaisesRegex(ValueError, "Calculation code"):
                    calculation.calculate("x" * (calculation.MAX_CODE_BYTES + 1), {})
                run.assert_called_once()


class InstalledCalculationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {ENV: str(LOCAL_VALIDATION), "CALC_BOUNDARY_SENTINEL": "public sentinel"}))
        if not calculation.available():
            self.skipTest("No locally provisioned validation WASI installation")

    def test_real_python_has_only_selected_text_and_empty_environment_and_stdin(self):
        with tempfile.TemporaryDirectory() as folder:
            outside = Path(folder) / "outside.txt"
            outside.write_text("public outside sentinel", encoding="utf-8")
            guest = f"""
import json, math, os, socket, sys
assert not os.environ
assert sys.stdin.read() == ''
assert os.read(0, 16) == b''
try:
    open({str(outside)!r}).close()
    raise AssertionError('unexpected host file access')
except OSError:
    pass
try:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM):
        raise AssertionError('unexpected network capability')
except OSError:
    pass
try:
    bytearray(96 << 20)
    raise AssertionError('unexpected memory growth')
except MemoryError:
    pass
print(json.dumps({{'proof': files['proof.txt'], 'value': math.comb(8, 2)}}))
"""
            result = calculation.calculate(guest, {"proof.txt": "例子"})
            self.assertEqual(result["exit_code"], 0, result)
            self.assertEqual(json.loads(result["stdout"]), {"proof": "例子", "value": 28})
            self.assertEqual(outside.read_text(encoding="utf-8"), "public outside sentinel")

    def test_real_timeout_and_cancellation_stop_an_infinite_calculation(self):
        result = calculation.calculate("while True: pass", {}, timeout=3)
        self.assertTrue(result["timed_out"], result)
        self.assertFalse(result["cancelled"])
        stop = time.monotonic() + 0.5
        result = calculation.calculate("while True: pass", {}, cancel=lambda: time.monotonic() >= stop)
        self.assertTrue(result["cancelled"], result)
        self.assertFalse(result["timed_out"])

    def test_real_output_limit_interrupts_before_later_python_code(self):
        code = "import sys; sys.stdout.write('x'*16000); print('must not run', file=sys.stderr)"
        result = calculation.calculate(code, {})
        self.assertEqual(result["exit_code"], 125, result.get("error"))
        self.assertTrue(result["output_truncated"])
        self.assertNotIn("must not run", result["stderr"])
        self.assertLessEqual(len(result["stdout"] + result["stderr"]), 8192)


if __name__ == "__main__":
    unittest.main()
