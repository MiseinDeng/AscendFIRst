import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from ascendfirst.terminal import MAX_INPUT_BYTES, MAX_OUTPUT_BYTES, TerminalProcess


class TerminalProcessTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)

    def launch(self, source, **options):
        script = self.root / "local_terminal_child.py"
        script.write_text(source, encoding="utf-8")
        argv = [sys.executable, "-u", "-X", "utf8", str(script)]
        command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
        terminal = TerminalProcess(command, str(self.root), **options)
        self.addCleanup(terminal.close)
        return terminal

    def until(self, predicate, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.025)
        self.fail("Timed out waiting for terminal state")

    def collect(self, terminal, done, first=None):
        output = ["", ""]
        latest = first

        def step():
            nonlocal latest
            if latest is None:
                latest = terminal.exchange("", 125)
            output[0] += latest["stdout"]
            output[1] += latest["stderr"]
            if done(*output, latest):
                return True
            latest = None
            return False

        self.until(step)
        return (*output, latest)

    def test_stepwise_stdout_stderr_and_exit(self):
        terminal = self.launch('''
import sys
print("ready", flush=True)
print("diagnostic", file=sys.stderr, flush=True)
for line in sys.stdin.buffer:
    if line == b"exit\\n":
        break
    sys.stdout.buffer.write(b"received " + line)
    sys.stdout.flush()
raise SystemExit(7)
''')
        self.collect(terminal, lambda stdout, stderr, _: "ready\n" in stdout.replace("\r\n", "\n")
                     and "diagnostic\n" in stderr.replace("\r\n", "\n"))
        self.assertEqual(terminal.exchange("保留原样", 35)["stdout"], "")
        sent = terminal.exchange("\n", 100)
        out, _, state = self.collect(terminal, lambda stdout, stderr, _: "received 保留原样\n" in stdout, sent)
        self.assertEqual(out, "received 保留原样\n")
        self.assertTrue(state["running"])
        self.assertIsNone(state["exit_code"])
        finishing = terminal.exchange("exit\n", 100)
        _, _, state = self.collect(terminal, lambda stdout, stderr, reply: not reply["running"], finishing)
        self.assertEqual(state["exit_code"], 7)

    def test_streams_are_drained_and_bounded(self):
        terminal = self.launch('''
from pathlib import Path
import sys
sys.stdout.buffer.write(b"s" * 160000 + b"stdout-end")
sys.stderr.buffer.write(b"e" * 160000 + b"stderr-end")
Path("complete").touch()
''')
        self.until((self.root / "complete").exists)
        terminal.close()
        result = terminal.exchange("", 0)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["stdout"].encode()), MAX_OUTPUT_BYTES)
        self.assertLessEqual(len(result["stderr"].encode()), MAX_OUTPUT_BYTES)
        self.assertTrue(result["stdout"].endswith("stdout-end"))
        self.assertTrue(result["stderr"].endswith("stderr-end"))
        self.assertFalse(result["running"])

    def test_exit_keeps_unread_pages_and_rejects_late_input(self):
        terminal = self.launch('import sys\nsys.stdout.buffer.write("测试".encode() * 1400)\nraise SystemExit(9)')
        self.until(lambda: not terminal.running)
        with self.assertRaises(BrokenPipeError):
            terminal.exchange("do not replay", 0)
        pieces = []
        for _ in range(15):
            page = terminal.exchange("", 100, page_bytes=1024)
            pieces.append(page["stdout"])
            if not page["running"] and not page.get("has_more"):
                break
        self.assertEqual(page["exit_code"], 9)
        self.assertEqual("".join(pieces), "测试" * 1400)

    def test_close_reaps_a_child_without_waiting_on_stdin(self):
        terminal = self.launch('''
from pathlib import Path
import subprocess
import sys
import time
child = "import pathlib,time;time.sleep(1.5);pathlib.Path('orphan').touch()"
subprocess.Popen([sys.executable, "-c", child])
Path("descendant-ready").touch()
time.sleep(60)
''')
        self.until((self.root / "descendant-ready").exists)
        begin = time.monotonic()
        self.assertTrue(terminal.exchange("x" * MAX_INPUT_BYTES, 10)["running"])
        self.assertLess(time.monotonic() - begin, 1)
        terminal.close()
        terminal.close()
        self.assertTrue(terminal.expired)
        self.assertIsNotNone(terminal.exchange("", 0)["exit_code"])
        time.sleep(1.6)
        self.assertFalse((self.root / "orphan").exists())

    def test_idle_timeout_without_an_exchange_closes_the_process(self):
        terminal = self.launch("import time; time.sleep(60)", idle_seconds=0.3)
        self.until(lambda: terminal.expired)
        result = terminal.exchange("", 0)
        self.assertFalse(result["running"])
        self.assertIsNotNone(result["exit_code"])


if __name__ == "__main__":
    unittest.main()
