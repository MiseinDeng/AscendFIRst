"""Isolated stdio transport and account lifecycle for the local Codex CLI."""

from __future__ import annotations

from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Queue
import signal
import subprocess
import sys
import tempfile
from threading import Condition, Event, Lock, RLock, Thread
from time import monotonic
from typing import Callable
from urllib.parse import urlsplit
from uuid import uuid4


CODEX_ID = "codex-cli"
MODEL = "gpt-6.2-sol"
EFFORT = "high"
# Do not merge these rules into a same-named personal permission profile.
_SCOPE = "ascendfirst-" + uuid4().hex
READ_PROFILE = _SCOPE + "-read"
WRITE_PROFILE = _SCOPE + "-write"
_START_TIMEOUT = 12
_PROBE_TIMEOUT = 20
_LOGIN_START_TIMEOUT = 6
_PROBE_RETRY_DELAYS = (0, 0.5, 1.5)
_STATUS_TTL = 60
_LOGIN_TIMEOUT = 600
_WINDOWS_BOOTSTRAP = """\
import os, subprocess, sys
if os.read(sys.stdin.fileno(), 1) != b'\\0':
    raise SystemExit(1)
raise SystemExit(subprocess.call(sys.argv[1:]))
"""

_SYSTEM_ENV = frozenset({
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "PROGRAMW6432", "PROGRAMDATA", "SYSTEMDRIVE", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)",
    "COMMONPROGRAMW6432", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "TMPDIR", "TMP", "TEMP",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
})
_PROFILE_ENV = frozenset({
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME",
    "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
})
_SETTINGS = (
    f'model="{MODEL}"', f'model_reasoning_effort="{EFFORT}"', 'model_provider="openai"',
    'chatgpt_base_url="https://chatgpt.com/backend-api/"',
    "agents.enabled=false", "analytics.enabled=false", "features.memories=false",
    "memories.generate_memories=false", "memories.use_memories=false", "features.hooks=false", "notify=[]",
    "features.plugins=false", "features.remote_plugin=false", "features.apps=false",
    "features.skill_mcp_dependency_install=false", 'mcp_oauth_credentials_store="disabled"',
    "features.goals=false", "features.skip_host_skill_discovery=true", "project_doc_max_bytes=0", "project_root_markers=[]",
    "skills.bundled.enabled=false", "skills.include_instructions=false", "allow_login_shell=false",
    # The app-server needs the proxy to reach the model. Its sandboxed
    # commands do not need the proxy credentials or the profile location.
    "shell_environment_policy.experimental_use_profile=false",
    "shell_environment_policy.ignore_default_excludes=false",
    'shell_environment_policy.filters={"*_PROXY"="exclude","CODEX_HOME"="exclude"}',
    'approval_policy="never"', f'default_permissions="{READ_PROFILE}"',
    f'permissions.{READ_PROFILE}.filesystem={{":minimal"="read",":workspace_roots"="read"}}',
    f'permissions.{WRITE_PROFILE}.filesystem={{":minimal"="read",":workspace_roots"="write"}}',
    f"permissions.{READ_PROFILE}.network.enabled=false", f"permissions.{WRITE_PROFILE}.network.enabled=false",
)


class CodexError(RuntimeError):
    pass


class CodexTransportError(CodexError):
    """A dropped local connection, distinct from a rejected request."""


class _ProfileError(CodexError):
    pass


class _MissingCLI(CodexError):
    pass


class _SharedLoginRequired(CodexError):
    pass


def _disable_personal_servers(home: Path) -> tuple[str, ...]:
    # Codex merges tables across config layers. An empty mcp_servers table
    # alone would leave every existing server enabled. Read keys only for
    # the command overrides. No configuration values are copied or logged.
    config = home / "config.toml"
    if not config.is_file():
        return ()
    try:
        try:
            import tomllib
        except ImportError:
            import tomli as tomllib
        with config.open("rb") as stream:
            settings = tomllib.load(stream)
        servers = set(settings.get("mcp_servers", {}))
        for profile in settings.get("profiles", {}).values():
            servers.update(profile.get("mcp_servers", {}))
        if not servers:
            return ()
        entries = ",".join(json.dumps(key, ensure_ascii=False) + "={enabled=false}" for key in sorted(servers))
        return ("mcp_servers={" + entries + "}",)
    except ImportError:
        raise _ProfileError("Python 3.10 复用个人配置需要安装 tomli，也可改用独立登录。") from None
    except (OSError, ValueError, TypeError, AttributeError):
        raise _ProfileError("无法隔离个人 Codex 的 MCP 配置，请检查配置或使用独立登录。") from None


def _launch_spec(home: Path, cwd: Path, *, mode: str) -> tuple[list[str], dict[str, str]]:
    # An explicit absolute path avoids the OS searching cwd, including on Windows.
    blocked = (cwd, Path.cwd().resolve())
    path_dirs = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        try:
            directory = directory.resolve()
            if any(directory.is_relative_to(root) for root in blocked):
                continue
            path_dirs.append(directory)
        except (OSError, RuntimeError):
            continue

    def installed_file(path: Path) -> Path | None:
        try:
            path = path.resolve()
            if not any(path.is_relative_to(root) for root in blocked) and path.is_file() and os.access(path, os.X_OK):
                return path
        except (OSError, RuntimeError):
            pass
        return None

    command = []
    name = "codex.exe" if os.name == "nt" else "codex"
    for directory in path_dirs:
        executable = installed_file(directory / name)
        if executable is not None:
            command = [str(executable)]
            break
        if os.name == "nt" and installed_file(directory / "codex.cmd") is not None:
            entry = installed_file(directory / "node_modules" / "@openai" / "codex" / "bin" / "codex.js")
            if entry is not None:
                node = next((exe for folder in (directory, *path_dirs)
                             if (exe := installed_file(folder / "node.exe")) is not None), None)
                if node is not None:
                    command = [str(node), str(entry)]
                    break
    if not command:
        raise _MissingCLI("Codex CLI was not found on the system PATH.")

    env = {key: value for key, value in os.environ.items() if key.upper() in _SYSTEM_ENV}
    env.update(PATH=os.pathsep.join(map(str, path_dirs)), CODEX_HOME=str(home))
    settings = (*_SETTINGS, f'projects={{{json.dumps(str(cwd), ensure_ascii=False)}={{trust_level="untrusted"}}}}')
    settings += _disable_personal_servers(home)
    if mode == "shared":
        env.update({key: value for key, value in os.environ.items() if key.upper() in _PROFILE_ENV})
    else:
        env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "appdata"),
                   LOCALAPPDATA=str(home / "localappdata"), XDG_CONFIG_HOME=str(home / "config"),
                   XDG_DATA_HOME=str(home / "data"), XDG_CACHE_HOME=str(home / "cache"),
                   XDG_STATE_HOME=str(home / "state"))
        settings += ('cli_auth_credentials_store="file"', 'forced_login_method="chatgpt"')
    if os.name == "nt":
        # MXC places each AppContainer's private temp folder under Windows'
        # LocalAppData. Redirecting that OS path breaks the PowerShell Temp
        # drive. CODEX_HOME, the login store and user config remain separate.
        if os.environ.get("LOCALAPPDATA"):
            env["LOCALAPPDATA"] = os.environ["LOCALAPPDATA"]
        # MXC supports scoped reads without installing a privileged helper.
        # Older hosts must reject the profile instead of weakening it.
        settings += ('windows.sandbox="unelevated"', "features.prefer_mxc=true")
    command.extend(("app-server", "--stdio"))
    for setting in settings:
        command.extend(("-c", setting))
    return command, env


class CodexProcess:
    def __init__(self, home: Path, cwd: Path, *, mode: str = "isolated"):
        self.home = Path(home).resolve()
        self.cwd = Path(cwd).resolve()
        self._mode = mode
        self._process = None
        self._job = None
        self._closed = False
        self._lifecycle = Lock()
        self._changed = Condition()
        self._threads = []
        self._outgoing: Queue[bytes | None] = Queue()
        self._events: deque[dict] = deque()
        self._responses: dict[int, dict | None] = {}
        self._next_id = 0
        self._failure = None

    def __enter__(self) -> CodexProcess:
        try:
            with self._lifecycle:
                if self._closed or self._process is not None:
                    raise CodexError("Codex app-server cannot be started again.")
                argv, env = _launch_spec(self.home, self.cwd, mode=self._mode)
                if self._mode == "isolated":
                    self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
                elif not self.home.is_dir():
                    raise _SharedLoginRequired("Sign in using the existing Codex CLI first, or use isolated sign-in.")
                options = {"start_new_session": True}
                if os.name == "nt":
                    from .eval import WindowsJob

                    self._job = WindowsJob()
                    options = {"creationflags": subprocess.CREATE_NO_WINDOW}
                    argv = [sys.executable, "-I", "-S", "-c", _WINDOWS_BOOTSTRAP, *argv]
                self._process = subprocess.Popen(
                    argv, cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, **options,
                )
                if self._job is not None:
                    self._job.assign(self._process)
                    self._process.stdin.write(b"\0")
                    self._process.stdin.flush()
                self._threads = [
                    Thread(target=self._read, args=(self._process.stdout,), daemon=True),
                    Thread(target=self._write, args=(self._process.stdin,), daemon=True),
                ]
                for thread in self._threads:
                    thread.start()
            self.call("initialize", {
                "clientInfo": {"name": "ascendfirst", "title": "AscendFIRst", "version": "1"},
                "capabilities": {"experimentalApi": True},
            }, timeout=_START_TIMEOUT)
            self._send({"method": "initialized"})
            return self
        except (CodexError, OSError) as error:
            self.close()
            if isinstance(error, CodexError):
                raise
            raise CodexError("Unable to start the isolated Codex app-server.") from None

    def _fail(self, message: str) -> None:
        with self._changed:
            if self._failure is None:
                self._failure = message
            self._changed.notify_all()

    def _read(self, stream) -> None:
        failure = "Codex app-server exited."
        try:
            with stream:
                for line in stream:
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise ValueError
                    with self._changed:
                        request_id = message.get("id")
                        if isinstance(message.get("method"), str):
                            self._events.append(message)
                        elif type(request_id) is int and request_id in self._responses:
                            self._responses[request_id] = message
                        self._changed.notify_all()
        except (ValueError, OSError, RecursionError):
            failure = "Codex app-server returned an invalid or interrupted message."
        finally:
            self._fail(failure)

    def _write(self, stream) -> None:
        try:
            with stream:
                while (line := self._outgoing.get()) is not None:
                    stream.write(line)
                    stream.flush()
        except (OSError, ValueError):
            self._fail("Codex app-server closed its input.")

    def _send(self, message: dict) -> None:
        try:
            data = json.dumps(message, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"
        except (TypeError, ValueError, RecursionError):
            raise CodexError("Unable to encode a Codex app-server request.") from None
        with self._changed:
            if self._failure or self._process is None:
                raise CodexTransportError(self._failure or "Codex app-server is not running.")
            self._outgoing.put(data)

    def call(self, method: str, params: dict, timeout: float = 15) -> dict:
        with self._changed:
            self._next_id += 1
            request_id = self._next_id
            self._responses[request_id] = None
        try:
            self._send({"id": request_id, "method": method, "params": params})
            with self._changed:
                self._changed.wait_for(lambda: self._responses[request_id] is not None or self._failure, timeout)
                response = self._responses[request_id]
                if response is None:
                    raise CodexTransportError(self._failure or "Codex app-server request timed out.")
            result = response.get("result")
            if "error" in response or not isinstance(result, dict):
                # Backend error details may contain credentials or other private values.
                raise CodexError("Codex app-server rejected the request.")
            return result
        finally:
            with self._changed:
                self._responses.pop(request_id, None)

    def receive(self, timeout: float = 0.2) -> dict | None:
        with self._changed:
            self._changed.wait_for(lambda: self._events or self._failure, timeout)
            if self._events:
                return self._events.popleft()
            if self._failure:
                raise CodexTransportError(self._failure)
            return None

    def reply(self, request_id: int | str, result: dict) -> None:
        self._send({"id": request_id, "result": result})

    def close(self) -> None:
        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            self._fail("Codex app-server is closed.")
            self._outgoing.put(None)
            if self._job is not None:
                self._job.close()
            process = self._process
            if process is None:
                return
            if os.name != "nt":
                with suppress(OSError):
                    os.killpg(process.pid, signal.SIGKILL)
            with suppress(OSError):
                if process.poll() is None:
                    process.kill()
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=1)
            if not self._threads:
                process.stdin.close()
                process.stdout.close()
            for thread in self._threads:
                if thread.ident is not None:
                    thread.join(timeout=0.5)

    def __exit__(self, *_exc) -> None:
        self.close()


def _login_url(value) -> str:
    if (not isinstance(value, str) or len(value) > 8192 or "\\" in value
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)):
        raise CodexError("Codex app-server returned an invalid sign-in link.")
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and parts.netloc.lower() in {
            "auth.openai.com", "auth.openai.com:443", "chatgpt.com", "chatgpt.com:443",
        } and parts.path.startswith("/") and not parts.path.startswith("//") and not parts.fragment):
            return value
    except ValueError:
        pass
    raise CodexError("Codex app-server returned an invalid sign-in link.")


@dataclass
class _Attempt:
    mode: str
    previous_status: tuple[str, str | None] | None = None
    stop: Event = field(default_factory=Event)
    process: CodexProcess | None = None
    login_id: str | None = None


def connection_binding(state_dir: Path) -> str:
    """Stable across restart, renewed on every explicit reconnect. No account data."""
    try:
        with (Path(state_dir) / "codex-cli.enabled").open("rb") as marker:
            return sha256(marker.read(128)).hexdigest()
    except OSError:
        raise PermissionError("The issuing Codex CLI connection is no longer active.") from None


class CodexConnection:
    def __init__(self, state_dir: Path, *, on_change: Callable[[bool], None] | None = None):
        self.home = Path(state_dir).absolute() / "codex-cli"
        self._marker = self.home.parent / "codex-cli.enabled"
        self._state = Lock()
        self._callback_lock = RLock()
        self._on_change = on_change
        self._attempt: _Attempt | None = None
        self._status = "disconnected"
        self._status_mode: str | None = None
        self._message = None
        self._checked_at = float("-inf")
        self._closed = False
        self._retiring = False
        self._generation = 0

    @property
    def enabled(self) -> bool:
        return self._marker.is_file()

    @property
    def generation(self) -> int:
        """Identify changes in the enabled connection during this app session."""
        with self._state:
            return self._generation

    def _saved_mode(self) -> str | None:
        try:
            with self._marker.open(encoding="ascii") as marker:
                return "shared" if marker.readline(16).strip() == "shared" else "isolated"
        except (OSError, UnicodeError):
            return None

    def _active_mode(self) -> str:
        return self._saved_mode() or self._status_mode or "isolated"

    @property
    def ready(self) -> bool:
        with self._state:
            return self.enabled and self._status == "ready"

    def process(self, cwd: Path) -> CodexProcess:
        with self._state:
            mode = self._saved_mode()
        if mode is None:
            raise CodexError("Codex CLI is disconnected.")
        return self._process_for(mode, cwd)

    def _process_for(self, mode: str, cwd: Path) -> CodexProcess:
        if mode == "isolated":
            return CodexProcess(self.home, cwd)
        configured = os.environ.get("CODEX_HOME")
        home = Path(configured) if configured else Path.home() / ".codex"
        if not home.is_absolute():
            raise CodexError("The shared Codex profile path must be absolute.")
        return CodexProcess(home, cwd, mode="shared")

    def _snapshot(self, *, login_url: str | None = None) -> dict:
        result = {"status": self._status, "enabled": self.enabled, "model": MODEL, "effort": EFFORT,
                  "mode": self._active_mode()}
        if self._message:
            result["message"] = self._message
        if login_url:
            result["login_url"] = login_url
        return result

    def _set_status(self, status: str, message: str | None = None) -> None:
        self._status = status
        self._message = message

    def _notify(self, enabled: bool) -> None:
        if self._on_change is not None:
            with self._callback_lock:
                if self.enabled == enabled:
                    with suppress(Exception):
                        self._on_change(enabled)

    def status(self) -> dict:
        with self._state:
            if self.enabled and self._attempt is None and not self._closed and not self._retiring:
                if monotonic() - self._checked_at >= _STATUS_TTL:
                    self._start_check(self._active_mode())
            return self._snapshot()

    def connect(self, mode: str = "isolated") -> dict:
        if mode not in ("isolated", "shared"):
            raise CodexError("Invalid Codex CLI connection mode.")
        with self._state:
            saved_mode = self._saved_mode()
            if saved_mode is not None and mode != saved_mode:
                raise CodexError("Disconnect the current Codex CLI connection before changing sign-in mode.")
            if self._attempt is None and not self._closed and not self._retiring:
                self._start_check(mode)
            return self._snapshot()

    def _start_check(self, mode: str) -> None:
        previous = (self._status, self._message) if self.enabled and self._status != "disconnected" else None
        attempt = self._attempt = _Attempt(mode, previous_status=previous)
        self._status_mode = mode
        self._set_status("checking", "Checking the local Codex CLI connection.")
        Thread(target=self._check_connection, args=(attempt,), daemon=True).start()

    def _open(self, attempt: _Attempt) -> CodexProcess:
        cwd = self.home / "connection"
        cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
        process = self._process_for(attempt.mode, cwd)
        with self._state:
            if self._attempt is not attempt:
                raise CodexError("Codex connection was cancelled.")
            attempt.process = process
        return process.__enter__()

    @staticmethod
    def _verify(process: CodexProcess, mode: str) -> tuple[str, str | None]:
        deadline = monotonic() + _PROBE_TIMEOUT
        result = process.call("account/read", {"refreshToken": False}, timeout=_PROBE_TIMEOUT)
        if "account" not in result:
            raise CodexError("Codex app-server did not return an account status.")
        account = result["account"]
        if not isinstance(account, dict) or account.get("type") != "chatgpt":
            if mode == "shared":
                return "login_required", "Sign in using the existing Codex CLI first, or use isolated sign-in."
            return "login_required", "Sign in to ChatGPT for this AscendFIRst profile."

        params: dict = {"includeHidden": False, "limit": 100}
        seen = set()
        for _ in range(5):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise CodexError("Codex app-server request timed out.")
            result = process.call("model/list", params, timeout=remaining)
            data = result.get("data")
            if not isinstance(data, list):
                raise CodexError("Codex app-server did not return a model list.")
            for model in data:
                if not isinstance(model, dict) or model.get("model", model.get("id")) != MODEL or model.get("hidden"):
                    continue
                efforts = model.get("supportedReasoningEfforts")
                if isinstance(efforts, list) and any(
                    isinstance(effort, dict) and effort.get("reasoningEffort") == EFFORT for effort in efforts
                ):
                    return CodexConnection._check_sandbox(process)
            cursor = result.get("nextCursor")
            if cursor is None:
                return "error", f"Codex CLI did not offer {MODEL} with {EFFORT} reasoning."
            if not isinstance(cursor, str) or cursor in seen:
                break
            seen.add(cursor)
            params["cursor"] = cursor
        raise CodexError("Codex app-server returned an incomplete model list.")

    @staticmethod
    def _check_sandbox(process: CodexProcess) -> tuple[str, str | None]:
        # A listed model and a valid login do not prove this host can
        # start the sandbox. Check it without a model call or elevation.
        marker = "ASCENDFIRST_SANDBOX_OK"
        command = ([str(Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"), "/d", "/c", "echo", marker]
                   if os.name == "nt" else ["/bin/echo", marker])
        try:
            result = process.call("command/exec", {"command": command, "cwd": str(process.cwd),
                                  "permissionProfile": WRITE_PROFILE, "timeoutMs": 10000}, timeout=12)
        except CodexTransportError:
            raise
        except CodexError:
            result = {}
        if (type(result.get("exitCode")) is int and result["exitCode"] == 0
                and isinstance(result.get("stdout"), str) and marker in result["stdout"].splitlines()):
            return "ready", None
        return "error", "Codex 无法启动限定目录的沙箱，请检查本机沙箱支持或更新 CLI。"

    def _check_connection(self, attempt: _Attempt, process: CodexProcess | None = None) -> None:
        outcome = ("error", "Unable to verify the Codex CLI connection. Please retry.")
        for delay in _PROBE_RETRY_DELAYS:
            if attempt.stop.wait(delay):
                return
            try:
                process = process or self._open(attempt)
                outcome = self._verify(process, attempt.mode)
                break
            except _MissingCLI as error:
                outcome = ("missing", str(error))
                break
            except _SharedLoginRequired as error:
                outcome = ("login_required", str(error))
                break
            except _ProfileError as error:
                outcome = ("error", str(error))
                break
            except (CodexError, OSError):
                pass
            finally:
                if attempt.process is not None:
                    attempt.process.close()
                process = None
        self._finish(attempt, *outcome)

    def _finish(self, attempt: _Attempt, status: str, message: str | None) -> None:
        changed = False
        with self._state:
            if self._attempt is not attempt:
                return
            saved_mode = self._saved_mode()
            if status == "ready" and saved_mode is None:
                try:
                    self._save_mode(attempt.mode)
                    self._generation += 1
                    changed = True
                except OSError:
                    status, message = "error", "Unable to save the AscendFIRst Codex connection setting."
            elif status == "ready" and saved_mode != attempt.mode:
                status, message = "error", "The saved Codex CLI connection changed during verification."
            self._attempt = None
            self._checked_at = monotonic()
            self._set_status(status, message)
        if changed:
            self._notify(True)

    def _save_mode(self, mode: str) -> None:
        handle = tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=self._marker.parent,
                                             prefix="codex-cli-", delete=False)
        temp = Path(handle.name)
        try:
            with handle:
                handle.write(mode + "\n" + uuid4().hex + "\n")
            temp.replace(self._marker)
        finally:
            temp.unlink(missing_ok=True)

    def login(self) -> dict:
        with self._state:
            if self._attempt is not None or self._closed or self._retiring:
                return self._snapshot()
            if self._active_mode() == "shared":
                return self._snapshot()
            attempt = self._attempt = _Attempt("isolated")
            self._status_mode = "isolated"
            self._set_status("pending", "Waiting for ChatGPT sign-in.")
        try:
            process = self._open(attempt)
            reply = process.call("account/login/start", {"type": "chatgpt"}, timeout=_LOGIN_START_TIMEOUT)
            login_id = reply.get("loginId")
            if reply.get("type") != "chatgpt" or not isinstance(login_id, str) or not login_id:
                raise CodexError("Codex app-server did not start ChatGPT sign-in.")
            url = _login_url(reply.get("authUrl"))
            with self._state:
                if self._attempt is not attempt:
                    return self._snapshot()
                attempt.login_id = login_id
                Thread(target=self._watch_login, args=(attempt, process), daemon=True).start()
                return self._snapshot(login_url=url)
        except _MissingCLI as error:
            status, message = "missing", str(error)
        except (CodexError, OSError):
            status, message = "error", "Unable to start ChatGPT sign-in. Please retry."
        if attempt.process is not None:
            attempt.process.close()
        self._finish(attempt, status, message)
        with self._state:
            return self._snapshot()

    def _watch_login(self, attempt: _Attempt, process: CodexProcess) -> None:
        deadline = monotonic() + _LOGIN_TIMEOUT
        message = "ChatGPT sign-in expired. Please start again."
        try:
            while not attempt.stop.is_set() and monotonic() < deadline:
                event = process.receive()
                if event is None or event.get("method") != "account/login/completed":
                    continue
                params = event.get("params")
                if not isinstance(params, dict) or params.get("loginId") != attempt.login_id:
                    continue
                if params.get("success") is True:
                    with self._state:
                        if self._attempt is not attempt:
                            return
                        self._set_status("checking", "Verifying the Codex CLI connection after sign-in.")
                    self._check_connection(attempt, process)
                    return
                message = "ChatGPT sign-in did not complete successfully. Please retry."
                break
        except CodexError:
            message = "Codex CLI exited while waiting for sign-in. Please retry."
        finally:
            if not attempt.stop.is_set():
                process.close()
        self._finish(attempt, "error", message)

    def _detach(self) -> _Attempt | None:
        attempt, self._attempt = self._attempt, None
        if attempt is not None:
            self._retiring = True
            attempt.stop.set()
        return attempt

    def _stop(self, attempt: _Attempt | None) -> None:
        if attempt is None:
            return
        try:
            if attempt.process is not None:
                if attempt.login_id is not None:
                    with suppress(CodexError):
                        attempt.process.call("account/login/cancel", {"loginId": attempt.login_id}, timeout=0.5)
                attempt.process.close()
        finally:
            with self._state:
                self._retiring = False

    def cancel(self) -> dict:
        with self._state:
            attempt = self._detach()
            if attempt is not None:
                self._checked_at = monotonic()
                if attempt.previous_status is not None and self.enabled:
                    self._set_status(*attempt.previous_status)
                elif attempt.login_id is None and not self.enabled:
                    self._set_status("disconnected")
                else:
                    self._set_status("login_required", "Codex connection check or sign-in was cancelled.")
            snapshot = self._snapshot()
        self._stop(attempt)
        return snapshot

    def disconnect(self) -> dict:
        with self._state:
            changed = self.enabled
            attempt = self._detach()
            try:
                self._marker.unlink(missing_ok=True)
                if changed:
                    self._generation += 1
                self._status_mode = None
                self._set_status("disconnected")
            except OSError:
                changed = False
                self._set_status("error", "Unable to remove the AscendFIRst Codex connection setting.")
            snapshot = self._snapshot()
        self._stop(attempt)
        if changed:
            self._notify(False)
        return snapshot

    def close(self) -> None:
        with self._state:
            self._closed = True
            attempt = self._detach()
        self._stop(attempt)
