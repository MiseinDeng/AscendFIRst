"""Command-line entry points for the local workspace."""

import argparse
import http.client
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import webbrowser
from contextlib import closing, contextmanager
from pathlib import Path

from . import __version__
from .runtime import Runtime
from .server import ROOT, WorkspaceServer
from .store import new_id


class WorkspaceBusy(OSError):
    pass


@contextmanager
def workspace_lock(state_dir):
    """Prevent multiple launcher processes from running the same workspace."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "workspace.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise WorkspaceBusy("Workspace startup is already in progress") from error
        yield


def active_url(state_dir):
    try:
        port = int((state_dir / "workspace-port").read_text(encoding="utf-8"))
        workspace_id = (state_dir / "workspace-id").read_text(encoding="utf-8").strip()
        if not workspace_id or not 1 <= port <= 65535:
            return None
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET", "/api/session")
            response = connection.getresponse()
            if response.status == 200:
                session = json.loads(response.read(65536))
                if (session.get("service") == "AscendFIRst" and session.get("version")
                        and session.get("workspace_id") == workspace_id
                        and Path(session["state_dir"]).resolve() == state_dir):
                    return f"http://127.0.0.1:{port}"
        finally:
            connection.close()
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        return None
    return None


def display(url, open_browser):
    print(f"AscendFIRst  {url}/", flush=True)
    if open_browser:
        webbrowser.open(url)


def user_state_dir():
    """Keep user data outside both the calling project and the tool environment."""
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/AscendFIRst"
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", ""))
        if not base.is_absolute():
            base = Path.home() / "AppData/Local"
        return base / "AscendFIRst/state"
    base = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not base.is_absolute():
        base = Path.home() / ".local/state"
    return base / "ascendfirst"


def local_browser():
    if any(os.environ.get(key) for key in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")):
        return False
    return os.name == "nt" or sys.platform == "darwin" or any(
        os.environ.get(key) for key in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"))


def serve(args):
    state_dir = args.state_dir.expanduser().resolve()
    if url := active_url(state_dir):
        display(url, not args.no_browser)
        return 0
    try:
        return _serve_locked(state_dir, args)
    except WorkspaceBusy:
        end = time.monotonic() + 3
        while time.monotonic() < end:
            if url := active_url(state_dir):
                display(url, not args.no_browser)
                return 0
            time.sleep(0.05)
        raise


def _serve_locked(state_dir, args):
    with workspace_lock(state_dir):
        runtime = Runtime(state_dir, web_dir=args.web_dir)
        try:
            with WorkspaceServer(runtime, args.port) as server:
                port_file = state_dir / "workspace-port"
                temp_file = state_dir / f".port-{new_id()}"
                try:
                    temp_file.write_text(str(server.server_port) + "\n", encoding="utf-8")
                    temp_file.replace(port_file)
                finally:
                    temp_file.unlink(missing_ok=True)
                try:
                    display(server.url, False)
                    if not args.no_browser:
                        # A text browser can wait for the page before returning.
                        threading.Thread(target=webbrowser.open, args=(server.url,), daemon=True).start()
                    server.serve_forever(poll_interval=0.1)
                except KeyboardInterrupt:
                    pass
                finally:
                    server.stopping.set()
                    port_file.unlink(missing_ok=True)
        finally:
            runtime.close()
    return 0


def main(argv=None, *, launcher=False, installed=False):
    parser = argparse.ArgumentParser(prog="ascendfirst" if installed else None,
                                     description="AscendFIRst 本机工作台")
    version = __version__
    if installed:
        from importlib.metadata import version as package_version
        version = package_version("ascendfirst")
    parser.add_argument("--version", action="version", version="AscendFIRst " + version)
    start = parser
    if not launcher:
        commands = parser.add_subparsers(dest="command", required=True)
        start = commands.add_parser("web", aliases=["serve"], help="启动本机 Web 工作台")
    default_state = os.environ.get("ASCENDFIRST_STATE_DIR") or (user_state_dir() if installed else ROOT / ".state")
    start.add_argument("--state-dir", type=Path, default=Path(default_state), help="指定持久工作区目录")
    start.add_argument("--port", type=int, default=8765, help="回环端口，默认 8765，0 表示自动选择")
    start.add_argument("--no-open", "--no-browser", dest="no_browser", action="store_true",
                       help="仅打印本机地址，不自动打开浏览器")
    args = parser.parse_args(argv)
    args.no_browser = args.no_browser or not local_browser()
    args.web_dir = Path(__file__).resolve().with_name("web") if installed else ROOT / "web"
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if installed:
        for filename in ("index.html", "app.js", "style.css"):
            if not (args.web_dir / filename).is_file():
                parser.error(f"安装缺少 {filename}，请重新安装完整的 AscendFIRst wheel。")
        try:
            with closing(sqlite3.connect(":memory:")) as db:
                db.execute("SELECT json_extract('{}', '$')")
                db.execute("CREATE VIRTUAL TABLE probe USING fts5(text, tokenize=trigram)")
        except sqlite3.Error:
            parser.error("当前 Python 的 SQLite 缺少 JSON 或 FTS5 trigram 支持，请更换 Python 解释器。")
        if os.name != "nt":
            os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    try:
        return serve(args)
    except OSError as error:
        print(f"AscendFIRst startup failed: {error}", file=sys.stderr)
        return 1


def workspace_main(argv=None):
    return main(argv, launcher=True)


def installed_main():
    return main(installed=True)


if __name__ == "__main__":
    raise SystemExit(main(installed=Path(__file__).with_name("web").is_dir()))
