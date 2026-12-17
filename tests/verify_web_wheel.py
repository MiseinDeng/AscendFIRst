"""Check the installed Web workbench offline in an isolated user profile."""

import argparse
import hashlib
from http.client import HTTPConnection
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def tray_digest(wheel):
    resource = "ascendfirst/windows/AscendFIRst.exe"
    with ZipFile(wheel) as archive:
        require(resource in archive.namelist(), "Wheel is missing the Windows tray launcher")
        executable = archive.read(resource)
    require(len(executable) >= 64 and executable.startswith(b"MZ"), "Tray launcher is not a Windows executable")
    header = int.from_bytes(executable[60:64], "little")
    require(executable[header:header + 4] == b"PE\0\0" and executable[header + 92:header + 94] == b"\x02\x00",
            "Tray launcher does not use the Windows GUI subsystem")
    return hashlib.sha256(executable).hexdigest()


def http(port, path, body=None, token=""):
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
        headers = {"Content-Type": "application/json", "X-Workspace-Token": token} if body is not None else {}
        connection.request("POST" if body is not None else "GET", path,
                           None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        require(response.status == 200, f"{path} returned HTTP {response.status}")
        return response.headers.get_content_type(), response.read()


def stop(process):
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            # The installed console executable owns a child Python process on Windows.
            taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
            subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"], timeout=8,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=8)


def verify(wheel, root):
    expected_tray = tray_digest(wheel)
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "PATHEXT", "LANG", "LC_ALL"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    for key in ("HOME", "APPDATA", "LOCALAPPDATA", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR"):
        folder = root / key.lower()
        folder.mkdir()
        env[key] = str(folder)
    cwd, state, venv = root / "caller", root / "workspace", root / "venv"
    cwd.mkdir()
    env.update(USERPROFILE=env["HOME"], TEMP=env["TMPDIR"], TMP=env["TMPDIR"], ASCENDFIRST_STATE_DIR=str(state),
               PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INDEX="1", PYTHONUTF8="1")
    options = {"cwd": cwd, "env": env, "stdin": subprocess.DEVNULL}

    def run(*command):
        result = subprocess.run(command, **options, text=True, encoding="utf-8", errors="replace",
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
        require(result.returncode == 0, f"{command[0]} exited with {result.returncode}:\n{result.stdout}")
        return result.stdout

    run(sys.executable, "-I", "-B", "-m", "venv", str(venv))
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    suffix = ".exe" if os.name == "nt" else ""
    python, launcher = bin_dir / ("python" + suffix), bin_dir / ("ascendfirst" + suffix)
    run(str(python), "-I", "-B", "-m", "pip", "install", "--no-index", "--no-deps", "--no-cache-dir", str(wheel))
    version = run(str(launcher), "--version").strip()
    require("--tray" in run(str(launcher), "web", "--help"), "Installed Web command does not advertise --tray")
    installed_tray = run(str(python), "-I", "-B", "-c",
                         "from hashlib import sha256; from ascendfirst.cli import tray_resource; "
                         "print(sha256(tray_resource(installed=True).read_bytes()).hexdigest())").strip()
    require(installed_tray == expected_tray, "Installed tray launcher differs from the wheel resource")
    command = [str(launcher), "web", "--no-open", "--port", "0"]
    server_log = root / "server.log"
    url = re.compile(r"^AscendFIRst  http://127\.0\.0\.1:(\d{1,5})/$", re.M)
    token = None
    with server_log.open("wb") as log, subprocess.Popen(
        command, **options, stdout=log, stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
    ) as server:
        try:
            for _ in range(300):
                output = server_log.read_text(encoding="utf-8", errors="replace")
                if match := url.search(output):
                    break
                require(server.poll() is None, f"Web launcher exited before becoming ready:\n{output}")
                time.sleep(0.1)
            else:
                raise RuntimeError(f"Web launcher did not publish a loopback URL:\n{output}")
            port = int(match[1])
            session = json.loads(http(port, "/api/session")[1])
            require(session.get("service") == "AscendFIRst" and version == f"AscendFIRst {session['version']}",
                    "Installed CLI and running service must report the same version")
            require(Path(session["state_dir"]).resolve() == state, "Web workbench used a different workspace")
            require((state / "workspace-id").read_text().strip() == session["workspace_id"], "Unexpected workspace ID")
            token = session["csrf_token"]
            catalog = json.loads(http(port, "/api/skills")[1])
            require(len(catalog.get("operator_skills", [])) >= 6, "Missing bundled operator methods")
            require(not catalog["skills"], "Clean installation unexpectedly has personal skills")
            kind, page = http(port, "/")
            require(kind == "text/html" and b"AscendFIRst" in page, "Packaged workbench homepage was not served")
            for attribute, name, media in ((b"src", b"app.js", "javascript"), (b"href", b"style.css", "text/css")):
                require(attribute + b'="./' + name + b'"' in page, f"Homepage does not reference {name.decode()}")
                mime, content = http(port, "/" + name.decode())
                require(bool(content) and media in mime, f"Packaged resource was not served: {name.decode()}")
            project = json.loads(http(port, "/api/projects", {"root": str(cwd), "name": "Wheel smoke project"}, token)[1])
            with subprocess.Popen(command, **options, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, encoding="utf-8", start_new_session=os.name != "nt") as repeat:
                try:
                    repeated = url.search(repeat.communicate(timeout=10)[0])
                    require(repeat.returncode == 0 and repeated and int(repeated[1]) == port, "Web launch did not reuse the server")
                finally:
                    stop(repeat)
            current = json.loads(http(port, "/api/session")[1])
            require(all(current[key] == session[key] for key in ("pid", "event_epoch", "workspace_id")), "Workspace restarted")
        finally:
            try:
                if token and server.poll() is None:
                    http(port, "/api/desktop/shutdown", {"mode": "graceful"}, token)
                    require(server.wait(timeout=10) == 0, "Web launcher did not exit cleanly")
            finally:
                stop(server)

    run(str(python), "-I", "-B", "-m", "pip", "uninstall", "-y", "AscendFIRst")
    require(not launcher.exists(), "Uninstall did not remove the console entry point")
    require((state / "workspace-id").read_text(encoding="utf-8").strip() == session["workspace_id"], "Workspace ID was lost")
    database = (state / "workspace-v2.sqlite3").as_uri()
    with closing(sqlite3.connect(database + "?mode=ro", uri=True)) as db:
        require(db.execute("SELECT name FROM projects WHERE id=?", (project["id"],)).fetchone()
                == ("Wheel smoke project",), "Uninstall removed the saved project")
    print(f"{version}: offline install, tray resource, Web launch, reuse and workspace retention passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    wheel = parser.parse_args().wheel.resolve()
    if not wheel.is_file() or wheel.suffix.lower() != ".whl":
        parser.error("provide the path to a local .whl file")
    with TemporaryDirectory(prefix="ascendfirst-wheel-test-") as directory:
        verify(wheel, Path(directory).resolve())
