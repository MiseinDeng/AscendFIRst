"""Package checks on all hosts, loopback startup and clean shutdown on POSIX."""
import hashlib
import http.client
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("package_web", ROOT / "tools/package_web.py")
packager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packager)


class PosixWeb(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="AscendFIRst test ")
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.mac, self.linux, self.windows = packager.build(self.base, "test", windows=True)

    def test_archives(self):
        with zipfile.ZipFile(self.mac) as archive:
            mac = {item.filename: (item.external_attr >> 16 & 0o777, archive.read(item))
                   for item in archive.infolist()}
        with tarfile.open(self.linux) as archive:
            linux = {item.name: (item.mode, archive.extractfile(item).read()) for item in archive}
        with zipfile.ZipFile(self.windows) as archive:
            windows = {item.filename: (item.external_attr >> 16 & 0o777, archive.read(item))
                       for item in archive.infolist()}
        for bundle, launcher, checksum in [(mac, "AscendFIRst.command", "SHA256SUMS"),
                                           (linux, "start.sh", "SHA256SUMS"),
                                           (windows, "AscendFIRst.exe", "resources/SHA256SUMS")]:
            self.assertEqual(bundle["AscendFIRst/" + checksum][0], 0o644)
            manifest = bundle.pop("AscendFIRst/" + checksum)[1]
            self.assertEqual(manifest, b"".join(
                f"{hashlib.sha256(data).hexdigest()}  {name.removeprefix('AscendFIRst/')}\n".encode()
                for name, (_, data) in sorted(bundle.items())))
            mode, script = bundle.pop("AscendFIRst/" + launcher)
            self.assertEqual(mode, 0o755)
            if bundle is windows:
                self.assertEqual(script, (ROOT / launcher).read_bytes())
                self.assertEqual({Path(name).parts[1] for name in bundle}, {"README.md", "resources"})
                self.assertFalse(any(Path(name).suffix.lower() in {".cmd", ".sh", ".command"} for name in bundle))
                self.assertEqual(bundle["AscendFIRst/README.md"][1], (ROOT / "tools/windows/README.md").read_bytes())
                self.assertIn(b"resources/examples/vector_add", bundle["AscendFIRst/README.md"][1])
                pe = int.from_bytes(script[60:64], "little")
                self.assertEqual(script[pe:pe + 4], b"PE\x00\x00")
                self.assertEqual(int.from_bytes(script[pe + 92:pe + 94], "little"), 2)  # Windows GUI
                for name in (b"AscendFIRst.TrayB", b"AscendFIRst.TrayBReverse"):
                    self.assertIn(name, script)
            else:
                self.assertEqual(script, (ROOT / "tools/posix/start.sh").read_bytes().replace(b"\r\n", b"\n"))
            self.assertTrue(all(mode == 0o644 for mode, _ in bundle.values()))
            self.assertFalse(any(set(Path(name).parts) & {".state", ".git", "logs", "__pycache__", "node_modules"}
                                 for name in bundle))
        self.assertEqual(mac, linux)
        windows.pop("AscendFIRst/README.md")
        self.assertTrue(all(name.startswith("AscendFIRst/resources/") for name in windows))
        self.assertEqual({name.removeprefix("AscendFIRst/"): value for name, value in mac.items()
                          if name != "AscendFIRst/README.md"},
                         {name.removeprefix("AscendFIRst/resources/"): value for name, value in windows.items()})
        for path in ("ascendfirst/terminal.py", "ascendfirst/terminal_sessions.py", "ascendfirst/launch.py",
                     "ascendfirst/codex_cli.py", "ascendfirst/codex_work.py", "ascendfirst/codex_draft.py",
                     "ascendfirst/codex_assist_draft.py",
                     "ascendfirst/source_versions.py", "ascendfirst/version_merge.py", "ascendfirst/work_progress.py",
                     "ascendfirst/work_activity.py",
                     "examples/skills/remote-execution/SKILL.md", "docs/knowledge-mcp.md", "docs/work-versions.md",
                     "ascendfirst/operator_skills/ascendc-performance/references/performance-evidence.md"):
            self.assertEqual(mac["AscendFIRst/" + path][1], (ROOT / path).read_bytes())
        self.assertEqual(mac["AscendFIRst/web/app.js"][1], (ROOT / "web/app.js").read_bytes())

    @unittest.skipUnless(os.name == "posix", "POSIX shell required")
    def test_launcher_resolves_source_and_package_roots_without_using_the_current_directory(self):
        source, package = self.base / "source tree", self.base / "extracted package"
        interpreter = self.base / "fake python"
        interpreter.write_text("#!/bin/sh\nif [ \"$3\" = -B ] && [ \"$4\" = -c ]; then exit 0; fi\n"
                               "printf '%s\\n' \"$ASCENDFIRST_STATE_DIR\" \"$@\"\n", encoding="utf-8")
        interpreter.chmod(0o755)
        script = (ROOT / "tools/posix/start.sh").read_bytes()
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.base), "ASCENDFIRST_PYTHON": str(interpreter)}
        for root, launcher in ((source, source / "tools/posix/start.sh"), (package, package / "start.sh")):
            with self.subTest(layout=root.name):
                launcher.parent.mkdir(parents=True)
                launcher.write_bytes(script)
                (root / "workspace.py").touch()
                (root / ".state").mkdir()
                run = subprocess.run(["sh", launcher, "--port", "0"], cwd=self.base, env=env,
                                     capture_output=True, check=True, timeout=10, encoding="utf-8")
                state, *arguments = run.stdout.splitlines()
                self.assertEqual(state, str(root / ".state"))
                self.assertEqual(arguments[:4], ["-X", "utf8", "-B", str(root / "workspace.py")])
                self.assertEqual(arguments[-2:], ["--port", "0"])

    def test_packaging_and_import_without_optional_discovery(self):
        source = self.base / "without-editor"
        for path in [*packager.FILES, "tools/posix/README.md"]:
            (source / path).parent.mkdir(parents=True, exist_ok=True)
            (source / path).write_bytes((ROOT / path).read_bytes())
        with patch.object(packager, "ROOT", source):
            content = packager.payload()
            self.assertNotIn("ascendfirst/vscode.py", content)
            self.assertIn("ascendfirst/terminal_sessions.py", content)
            subprocess.run([sys.executable, "-I", "-B", "-c",
                            "import sys; sys.path.insert(0,'.'); from ascendfirst.runtime import Runtime; "
                            "from ascendfirst.environments import _discovered; assert not list(_discovered(None))"],
                           cwd=source, check=True, timeout=20)
            (source / "ascendfirst/unreviewed.py").write_text("", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unreviewed"):
                packager.payload()

    @unittest.skipUnless(os.name == "posix", "POSIX shell and signals required")
    def test_loopback(self):
        home = self.base / "用户 home"
        home.mkdir()
        mac = sys.platform == "darwin"
        if mac:
            subprocess.run(["/usr/bin/unzip", "-q", self.mac], cwd=home, check=True)
            launch = home / "AscendFIRst/AscendFIRst.command"
            state = home / "Library/Application Support/AscendFIRst"
        else:
            subprocess.run(["tar", "-xzf", self.linux], cwd=home, check=True)
            launch = home / "AscendFIRst/start.sh"
            state = home / "state/ascendfirst"
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "XDG_STATE_HOME": str(home / "state"),
               "ASCENDFIRST_PYTHON": sys.executable}
        command = [launch, "--port", "0", "--no-browser"]
        with subprocess.Popen(command, env=env, cwd=self.base, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, encoding="utf-8") as proc:
            try:
                ready = state / "workspace-port"
                for _ in range(200):
                    if proc.poll() is not None:
                        self.fail(proc.stdout.read())
                    if ready.exists():
                        break
                    time.sleep(.05)
                port = int(ready.read_text())
                response = subprocess.run(command, env=env, cwd=self.base, capture_output=True,
                                          check=True, timeout=10, encoding="utf-8")
                self.assertIn(f"http://127.0.0.1:{port}/", response.stdout)

                def request(path, payload=None, token=""):
                    client = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
                    try:
                        body = json.dumps(payload).encode() if payload else None
                        client.request("POST" if body else "GET", path, body, headers={
                            "Content-Type": "application/json", "X-Workspace-Token": token})
                        result = client.getresponse()
                        data = result.read()
                        self.assertEqual(result.status, 200, data[:160])
                        return json.loads(data) if path.startswith("/api/") else data
                    finally:
                        client.close()

                session = request("/api/session")
                self.assertEqual(Path(session["state_dir"]).resolve(), state)
                self.assertFalse(session["models"])
                self.assertEqual(request("/api/chat/messages")["messages"], [])
                for name in ("index.html", "app.js", "style.css"):
                    self.assertEqual(request("/" + name), (ROOT / "web" / name).read_bytes())
                sample = launch.parent / "examples/vector_add"
                request("/api/projects", {"root": str(sample)}, session["csrf_token"])
                self.assertEqual(Path(request("/api/projects")["projects"][0]["root"]), sample)
                result = home / "result.json"
                subprocess.run([sys.executable, "-B", sample / "measure.py", result],
                               cwd=home, env=env, check=True, timeout=10)
                self.assertTrue(json.loads(result.read_text())["verified"])
            finally:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        raise
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(ready.exists())
        self.assertFalse((launch.parent / ".state").exists())


if __name__ == "__main__":
    unittest.main()
