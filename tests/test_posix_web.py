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
        for bundle, launcher in [(mac, "AscendFIRst.command"), (linux, "start.sh"), (windows, "打开AscendFIRst.cmd")]:
            manifest = bundle.pop("AscendFIRst/SHA256SUMS")[1]
            self.assertEqual(manifest, b"".join(
                f"{hashlib.sha256(data).hexdigest()}  {name.removeprefix('AscendFIRst/')}\n".encode()
                for name, (_, data) in sorted(bundle.items())))
            mode, script = bundle.pop("AscendFIRst/" + launcher)
            self.assertEqual(mode, 0o755)
            source = launcher if bundle is windows else "start.sh"
            expected = (ROOT / source).read_bytes().replace(b"\r\n", b"\n")
            self.assertEqual(script, expected.replace(b"\n", b"\r\n") if bundle is windows else expected)
            self.assertTrue(all(mode == 0o644 for mode, _ in bundle.values()))
            self.assertFalse(any(set(Path(name).parts) & {".state", ".git", "logs", "__pycache__", "node_modules"}
                                 for name in bundle))
        self.assertEqual(mac, linux)
        self.assertEqual(mac, windows)
        self.assertEqual(mac["AscendFIRst/web/app.js"][1], (ROOT / "web/app.js").read_bytes())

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
