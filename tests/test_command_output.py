"""Check bounded command receipts with real, local fixture processes."""

import sys
import tempfile
import unittest
from pathlib import Path

from ascendfirst.eval import COMMAND_OUTPUT_LIMIT_BYTES, run_command


class CommandOutputTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def run_python(self, script, *args, **options):
        return run_command([sys.executable, "-I", "-S", "-c", script, *map(str, args)],
                           self.root, timeout=10, **options)

    def test_small_output_keeps_the_existing_receipt_shape(self):
        script = "import sys\nsys.stdout.buffer.write('first\u4e2d'.encode())\nsys.stderr.buffer.write(b'second\\r\\n')\n"
        original = self.run_python(script)
        bounded = self.run_python(script, output_limit=COMMAND_OUTPUT_LIMIT_BYTES)
        self.assertEqual(bounded, original)
        self.assertEqual(bounded["exit_code"], 0)
        self.assertEqual(bounded["stdout"], "first中")
        self.assertEqual(bounded["stderr"], "second\r\n")

    def test_large_stdout_and_stderr_keep_independent_heads_and_tails(self):
        limit = 96
        size = 2 * COMMAND_OUTPUT_LIMIT_BYTES
        script = (
            "import sys\n"
            f"sys.stdout.buffer.write(b'out-start:' + b'A' * {size} + b':out-end')\n"
            f"sys.stderr.buffer.write(b'err-start:' + b'B' * {size * 2} + b':err-end')\n"
        )
        receipt = self.run_python(script, output_limit=limit)
        self.assertEqual(receipt["exit_code"], 0)
        self.assertFalse(receipt["timed_out"])
        for field, count, start, end in (("stdout", size, "out-start:", ":out-end"),
                                         ("stderr", size * 2, "err-start:", ":err-end")):
            with self.subTest(field=field):
                omitted = count + len(start) + len(end) - limit
                self.assertEqual(receipt[f"{field}_omitted_bytes"], omitted)
                head, marker, tail = receipt[field].splitlines()
                self.assertTrue(head.startswith(start))
                self.assertEqual(len(head), limit // 3)
                self.assertEqual(marker, f"[... {omitted} bytes omitted ...]")
                self.assertTrue(tail.endswith(end))
                self.assertEqual(len(tail), limit - limit // 3)

    def test_utf8_boundaries_are_trimmed_without_corrupting_the_kept_fragments(self):
        script = "import sys\nsys.stdout.buffer.write(('界' * 10).encode())\nsys.stderr.buffer.write(b'keep')\n"
        receipt = self.run_python(script, output_limit=12)
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["stdout"], "界\n[... 21 bytes omitted ...]\n界界")
        self.assertEqual(receipt["stdout_omitted_bytes"], 21)
        self.assertEqual(receipt["stderr"], "keep")
        self.assertNotIn("stderr_omitted_bytes", receipt)

    def test_default_and_explicitly_bounded_receipts_keep_complete_log_files(self):
        raw_out = b"out" * 600_000
        raw_err = b"err" * 540_000
        script = ("import sys\nsys.stdout.buffer.write(b'out' * 600000)\n"
                  "sys.stderr.buffer.write(b'err' * 540000)\n")
        default_logs = self.root / "default-logs"
        bounded_logs = self.root / "bounded-logs"
        default = self.run_python(script, log_dir=default_logs)
        bounded = self.run_python(script, log_dir=bounded_logs, output_limit=COMMAND_OUTPUT_LIMIT_BYTES)
        self.assertEqual(default["exit_code"], 0)
        self.assertEqual(bounded["exit_code"], 0)
        self.assertEqual(default["stdout"].encode(), raw_out)
        self.assertEqual(default["stderr"].encode(), raw_err)
        self.assertNotIn("stdout_omitted_bytes", default)
        self.assertEqual(bounded["stdout_omitted_bytes"], len(raw_out) - COMMAND_OUTPUT_LIMIT_BYTES)
        self.assertEqual(bounded["stderr_omitted_bytes"], len(raw_err) - COMMAND_OUTPUT_LIMIT_BYTES)
        for path in (default_logs, bounded_logs):
            with self.subTest(logs=path.name):
                self.assertEqual((path / "stdout").read_bytes(), raw_out)
                self.assertEqual((path / "stderr").read_bytes(), raw_err)

    def test_cancelled_child_retains_bounded_partial_output_from_both_streams(self):
        ready = self.root / "ready"
        script = (
            "from pathlib import Path\nimport sys, time\n"
            "sys.stdout.buffer.write(b'partial-out-' * 10000)\nsys.stdout.buffer.flush()\n"
            "sys.stderr.buffer.write(b'partial-err-' * 10000)\nsys.stderr.buffer.flush()\n"
            "Path(sys.argv[1]).touch()\ntime.sleep(60)\n"
        )
        receipt = self.run_python(script, ready, cancel=ready.exists, output_limit=80)
        self.assertTrue(receipt["cancelled"])
        self.assertFalse(receipt["timed_out"])
        self.assertIsNotNone(receipt["exit_code"])
        self.assertNotIn("cleanup_error", receipt)
        self.assertTrue(receipt["stdout"].startswith("partial-out"))
        self.assertTrue(receipt["stderr"].startswith("partial-err"))
        self.assertEqual(receipt["stdout_omitted_bytes"], 120_000 - 80)
        self.assertEqual(receipt["stderr_omitted_bytes"], 120_000 - 80)
