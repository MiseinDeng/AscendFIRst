"""Opt-in Windows test of the real portable launcher with no browser or user data."""

from contextlib import closing
import ctypes
from ctypes import wintypes
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


def launcher_binary():
    return Path(os.environ.get("ASCENDFIRST_TEST_BINARY", ROOT / "AscendFIRst.exe")).resolve()


def request(port, path, token=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
        if token:
            client.request("POST", path, b'{"mode":"graceful"}',
                           {"Content-Type": "application/json", "X-Workspace-Token": token})
        else:
            client.request("GET", path)
        response = client.getresponse()
        if response.status != 200:
            raise AssertionError((path, response.status))
        return json.loads(response.read())


def dismiss_error_dialog(pid):
    user32 = ctypes.WinDLL("user32")
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    @callback_type
    def visit(window, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value == pid:
            name = ctypes.create_unicode_buffer(32)
            if user32.GetClassNameW(window, name, len(name)) and name.value == "#32770":
                user32.PostMessageW(window, 0x0010, 0, 0)  # WM_CLOSE, only the fixture process's error dialog.
        return True

    user32.EnumWindows(visit, 0)


@unittest.skipUnless(sys.platform == "win32" and os.getenv("ASCENDFIRST_TEST_TRAY") == "1",
                     "Run with ASCENDFIRST_TEST_TRAY=1 on Windows to briefly display a tray icon")
class TrayLaunch(unittest.TestCase):
    def test_lost_tray_releases_the_real_listener_and_allows_restart(self):
        import _winapi
        from tools.windows.build_launcher import compile_launcher

        with tempfile.TemporaryDirectory(prefix="tray lifetime ") as scratch:
            state = Path(scratch).resolve() / "workspace"
            marker = state / "workspace-port"
            # Run the exact C# shutdown path used by the tray button. A direct
            # HTTP request would miss identity checks and the process wait.
            source = state.parent / "Quit.cs"
            quit_test = state.parent / "Quit.exe"
            source.write_text("""
using System;
using System.Diagnostics;
internal static class Preview {
    public static int Main(string[] args) {
        var address = new Uri("http://127.0.0.1:" + args[0] + "/");
        var session = LocalSession.Get(address);
        if (session.WorkspaceId != args[1] || session.Pid != int.Parse(args[2])) return 1;
        using (var listener = Process.GetProcessById(session.Pid)) {
            if (session.Stop(address, listener) != ShutdownResult.Ended) return 2;
            return listener.HasExited ? 0 : 3;
        }
    }
}
""", encoding="utf-8")
            compile_launcher(quit_test, harness=source)
            first = None
            port = 0
            for attempt in range(2):
                command = [str(launcher_binary()), "--no-open", "--state-dir", str(state),
                           "--port", str(port)]
                tray = subprocess.Popen(command, cwd=scratch, env={**os.environ, "ASCENDFIRST_PYTHON": sys.executable})
                current = handle = None
                try:
                    for _ in range(300):
                        if marker.exists():
                            break
                        self.assertIsNone(tray.poll())
                        time.sleep(.05)
                    port = int(marker.read_text(encoding="utf-8"))
                    current = request(port, "/api/session")
                    self.assertEqual(Path(current["state_dir"]).resolve(), state)
                    handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, current["pid"])
                    if not attempt:
                        first = current
                        # Simulate loss of only this temporary launcher, not its Python child.
                        tray.terminate()
                    else:
                        self.assertEqual(first["workspace_id"], current["workspace_id"])
                        self.assertNotEqual(first["event_epoch"], current["event_epoch"])
                        subprocess.run([quit_test, str(port), current["workspace_id"], str(current["pid"])],
                                       cwd=scratch, check=True, timeout=20)
                    tray.wait(timeout=12)
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 10000), _winapi.WAIT_OBJECT_0)
                    self.assertFalse(marker.exists())
                    with self.assertRaises(ConnectionRefusedError):
                        request(port, "/api/session")
                finally:
                    if handle is not None:
                        _winapi.CloseHandle(handle)
                    if current and Path(current["state_dir"]).resolve() == state and marker.exists():
                        request(port, "/api/desktop/shutdown", current["token"])
                    if tray.poll() is None:
                        tray.terminate()
                        tray.wait(timeout=5)

    def test_launch_reuse_and_graceful_exit(self):
        with tempfile.TemporaryDirectory(prefix="工作台 tray ") as scratch:
            state = Path(scratch) / "隔离工作区"
            command = [str(launcher_binary()), "--no-open", "--port", "0", "--state-dir", str(state), "--no-terminal"]
            env = dict(os.environ)
            env.setdefault("ASCENDFIRST_PYTHON", sys.executable)
            port_file = state / "workspace-port"
            # Race cold openers, then try a warm relaunch against the sole owner.
            openers = []
            session = None
            try:
                for _ in range(3):
                    openers.append(subprocess.Popen(command, cwd=scratch, env=env))
                for _ in range(300):
                    alive = [process for process in openers if process.poll() is None]
                    if port_file.exists() and len(alive) == 1:
                        break
                    self.assertTrue(alive, "All launchers exited")
                    time.sleep(.05)
                self.assertTrue(port_file.exists(), "Launcher did not publish its port")
                self.assertEqual(len(alive), 1, "More than one persistent launcher")
                main = alive[0]
                self.assertTrue(all(p.returncode == 0 for p in openers if p is not main))
                port = int(port_file.read_text(encoding="utf-8"))
                session = request(port, "/api/session")
                self.assertEqual(Path(session["state_dir"]).resolve(), state.resolve())
                self.assertEqual(session["workspace_id"], (state / "workspace-id").read_text().strip())
                self.assertEqual(session["models"], [])
                self.assertNotEqual(main.pid, session["pid"])
                # A short-lived opener must not take over the original tray.
                subprocess.run(command, cwd=scratch, env=env, timeout=15, check=True)
                self.assertIsNone(main.poll())
                again = request(port, "/api/session")
                self.assertEqual(again["pid"], session["pid"])
                self.assertEqual(again["event_epoch"], session["event_epoch"])
                self.assertEqual(again["workspace_id"], session["workspace_id"])
                self.assertEqual(request(port, "/api/model-providers"), {"providers": []})
            finally:
                if session and port_file.exists() and Path(session["state_dir"]).resolve() == state.resolve():
                    self.assertTrue(request(port, "/api/desktop/shutdown", session["token"])["shutting_down"])
                for process in openers:
                    if process.poll() is None:
                        try:
                            process.wait(timeout=12 if session else 1)
                        except subprocess.TimeoutExpired:
                            process.terminate()
                            process.wait(timeout=5)
            self.assertEqual(main.returncode, 0)
            self.assertFalse(port_file.exists())

    def test_unpacked_launcher_prefers_resources_and_resolves_relative_state_from_package_root(self):
        with tempfile.TemporaryDirectory(prefix="工作台 package ") as scratch:
            root = Path(scratch).resolve()
            bundle, caller = root / "解压 目录", root / "另一个目录"
            resources = bundle / "resources"
            resources.mkdir(parents=True)
            caller.mkdir()
            binary = shutil.copy2(launcher_binary(), bundle / "AscendFIRst.exe")
            # Both entries can serve the fixture, so a stale root entry is observable without a modal error.
            for location in (bundle, resources):
                (location / "workspace.py").write_text(
                    "import sys\nfrom pathlib import Path\n"
                    "Path(__file__).with_name('entry-used').touch()\n"
                    f"sys.path.insert(0, {str(ROOT)!r})\n"
                    "from ascendfirst.cli import workspace_main\nraise SystemExit(workspace_main())\n", encoding="utf-8")
            relative = "相对 工作区"
            expected = bundle / relative
            candidates = (expected, resources / relative, caller / relative)
            env = {**os.environ, "ASCENDFIRST_INSTALLED": "0", "ASCENDFIRST_PYTHON": sys.executable,
                   "ASCENDFIRST_STATE_DIR": relative}
            process = subprocess.Popen([binary, "--no-open", "--port", "0", "--no-terminal"], cwd=caller, env=env)
            session = None
            try:
                for _ in range(300):
                    marker = next((path / "workspace-port" for path in candidates if (path / "workspace-port").is_file()), None)
                    if marker:
                        break
                    self.assertIsNone(process.poll())
                    time.sleep(.05)
                self.assertIsNotNone(marker, "No isolated workspace published its port")
                port = int(marker.read_text(encoding="utf-8"))
                session = request(port, "/api/session")
                self.assertEqual(Path(session["state_dir"]).resolve(), marker.parent)
                self.assertEqual(marker.parent, expected)
                self.assertTrue((resources / "entry-used").is_file())
                self.assertFalse((bundle / "entry-used").exists())
                for unexpected in (*candidates[1:], bundle / ".state", resources / ".state"):
                    self.assertFalse(unexpected.exists())
            finally:
                try:
                    if session and Path(session["state_dir"]).resolve() in candidates:
                        self.assertTrue(request(port, "/api/desktop/shutdown", session["token"])["shutting_down"])
                        process.wait(timeout=12)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)
            self.assertEqual(process.returncode, 0)
            self.assertFalse((expected / "workspace-port").exists())

    def test_direct_launch_failure_returns_nonzero(self):
        with tempfile.TemporaryDirectory(prefix="工作台 rejected launch ") as scratch:
            process = subprocess.Popen([launcher_binary(), "--invalid-test-option"], cwd=scratch)
            try:
                for _ in range(200):
                    if process.poll() is not None:
                        break
                    dismiss_error_dialog(process.pid)
                    time.sleep(.05)
                self.assertEqual(process.poll(), 1, "Failed launch should dismiss its dialog and exit with code 1")
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
