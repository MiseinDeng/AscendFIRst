"""Find SSH aliases from current VS Code windows or recent resolver success."""

import hashlib
import json
import os
import re
import stat
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit


_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SESSION = re.compile(r"\d{8}T\d{6}")
_WINDOW = re.compile(r"window\d+")
_CHANNEL = re.compile(r"(?:\d+-)?Remote - SSH\.log")
_CLOCK = re.compile(r"\[(\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)\]\s+(.+)")
_DATED = re.compile(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d{1,6})?)\s+(?:\[\w+\]\s+)?(.+)")
_RESOLVED = re.compile(r"Resolved\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))\s+to\s+\S")
_INVALIDATES = re.compile(r"(?:SSH Resolver called for\s+|Resolver error\b|Failed to parse remote port\b|"
                          r"Could not establish connection\b|(?:SSH )?[Cc]onnection (?:closed|lost)\b|Disconnected\b)")
_MAX_LOG_BYTES = 128 * 1024
_MAX_WINDOWS = 32
_MAX_CHANNELS = 6
_SSH_TITLE = re.compile(r"\[SSH\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9._-]{0,127})\](?:\s*[-—–]\s*.*)?$", re.I)


def _editor_titles():
    """Read visible editor windows in this Windows session without launching an editor or SSH."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes as w

    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    user.EnumWindows.argtypes = (callback, w.LPARAM)
    user.IsWindowVisible.argtypes = (w.HWND,)
    user.GetWindowThreadProcessId.argtypes = (w.HWND, ctypes.POINTER(w.DWORD))
    user.GetWindowTextW.argtypes = (w.HWND, w.LPWSTR, ctypes.c_int)
    kernel.OpenProcess.argtypes = (w.DWORD, w.BOOL, w.DWORD)
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD))
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    titles, editors = [], {}

    def is_editor(pid):
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            path = ctypes.create_unicode_buffer(1024)
            size = w.DWORD(len(path))
            return (kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size))
                    and Path(path.value).name.casefold() in {"code.exe", "code - insiders.exe", "vscodium.exe"})
        finally:
            kernel.CloseHandle(handle)

    @callback
    def visit(hwnd, _):
        if user.IsWindowVisible(hwnd):
            pid = w.DWORD()
            user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in editors:
                editors[pid.value] = is_editor(pid.value)
            if editors[pid.value]:
                title = ctypes.create_unicode_buffer(1024)
                if 0 < user.GetWindowTextW(hwnd, title, len(title)) < len(title) - 1:
                    titles.append(title.value)
        return len(titles) < _MAX_WINDOWS

    user.EnumWindows(visit, 0)
    return titles


def _live_window_uris():
    # A workspace can influence its caption. Never turn arbitrary caption text
    # into a destination. Only accept an exact, literal local OpenSSH Host alias.
    try:
        matches = [m[1] for title in _editor_titles() if (m := _SSH_TITLE.search(title))]
        if not matches:
            return []
        config = Path.home() / ".ssh" / "config"
        hosts = {}
        for line in _lines(config):
            if match := re.fullmatch(r"\s*Host(?:\s*=\s*|\s+)([^#]+)(?:#.*)?", line, re.I):
                for host in match[1].split():
                    if _ALIAS.fullmatch(host):
                        hosts[host.casefold()] = host
        return ["vscode-remote://ssh-remote+" + hosts[name.casefold()] + "/"
                for name in matches if name.casefold() in hosts]
    except (OSError, AttributeError, RuntimeError):
        return []


def _roots():
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return (base / name for name in ("Code", "Code - Insiders", "VSCodium"))


def _alias(value):
    if not isinstance(value, str) or len(value) > 2048 or not value.isprintable():
        return None
    try:
        if value.lower().startswith("vscode-remote://"):
            authority = urlsplit(value).netloc
        else:
            authority = value
        authority = unquote(authority, errors="strict")
    except ValueError:
        return None
    if not authority.lower().startswith("ssh-remote+"):
        return None
    host = authority[len("ssh-remote+"):]
    if re.fullmatch(r"7b(?:[0-9a-f]{2})*7d", host, re.I):
        try:
            descriptor = json.loads(bytes.fromhex(host))
        except (ValueError, UnicodeError):
            return None
        # Extra fields can alter how VS Code connects. A plain alias cannot represent them.
        host = descriptor.get("hostName") if isinstance(descriptor, dict) and set(descriptor) == {"hostName"} else None
    return host if isinstance(host, str) and _ALIAS.fullmatch(host) else None


def _children(path, name):
    try:
        if path.resolve() != path:
            return []
        return [item for item in path.iterdir() if name.fullmatch(item.name) and item.is_dir() and item.resolve() == item]
    except (OSError, RuntimeError, ValueError):
        return []


def _lines(path):
    try:
        identity = path.lstat()
        if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1 or path.resolve() != path:
            return []
        with path.open("rb") as source:
            physical = os.fstat(source.fileno())
            if (physical.st_dev, physical.st_ino) != (identity.st_dev, identity.st_ino):
                return []
            if physical.st_size > _MAX_LOG_BYTES:
                source.seek(-_MAX_LOG_BYTES, os.SEEK_END)
                source.readline(_MAX_LOG_BYTES)
            return source.read(_MAX_LOG_BYTES).decode("utf-8-sig", errors="replace").splitlines()
    except (OSError, RuntimeError, ValueError):
        return []


def _session_time(name, zone):
    try:
        return datetime.strptime(name, "%Y%m%dT%H%M%S").replace(tzinfo=zone)
    except ValueError:
        return None


def _events(path, session_time, now):
    suffix = path.parent.name.removeprefix("output_logging_")
    start = _session_time(suffix, now.tzinfo) if _SESSION.fullmatch(suffix) else session_time
    if start is None:
        return
    for line in _lines(path):
        try:
            if match := _CLOCK.fullmatch(line):
                instant, message = datetime.combine(start.date(), time.fromisoformat(match[1]), now.tzinfo), match[2]
                if instant < start - timedelta(seconds=1):
                    instant += timedelta(days=1)
            elif match := _DATED.fullmatch(line):
                instant, message = datetime.fromisoformat(match[1]).replace(tzinfo=now.tzinfo), match[2]
            else:
                continue
        except ValueError:
            continue
        if not session_time <= instant <= now:
            continue
        if match := _RESOLVED.match(message):
            yield instant, _alias(next(value for value in match.groups() if value is not None))
        elif _INVALIDATES.match(message):
            yield instant, None


def _window_events(window, session_time, now):
    exthost = window / "exthost"
    directories = [window, exthost, exthost / "ms-vscode-remote.remote-ssh"]
    rotated = _children(exthost, re.compile(r"output_logging_\d{8}T\d{6}"))
    directories.extend(sorted(rotated)[-_MAX_CHANNELS:])
    for directory in directories:
        try:
            if directory.resolve() != directory:
                continue
            logs = [item for item in sorted(directory.iterdir()) if _CHANNEL.fullmatch(item.name)]
        except (OSError, RuntimeError, ValueError):
            continue
        for path in logs[-_MAX_CHANNELS:]:
            yield from _events(path, session_time, now)


def discover_ssh_targets(*, data_roots=None, window_uris=None, now=None, max_age=timedelta(days=1)):
    """Return SSH target hints, never paths, ports, or log contents.

    Optional window_uris must come from a live window inventory, not VS Code's
    saved windows or recent workspace history. A resolver success is retained
    for one day by default and says nothing about current connectivity.
    """
    now = now or datetime.now()
    if now.tzinfo is None:
        now = now.astimezone()
    candidates = {}

    def record(host, source, instant):
        if not host:
            return
        canonical = host.casefold()
        previous = candidates.get(canonical)
        if previous is None or instant > previous[0]:
            candidates[canonical] = (instant, host, source)

    if window_uris is None:
        window_uris = _live_window_uris() if data_roots is None else ()
    for uri in window_uris:
        if isinstance(uri, str) and uri.lower().startswith("vscode-remote://"):
            record(_alias(uri), "vscode_window", now)

    for root in _roots() if data_roots is None else data_roots:
        try:
            logs = Path(root).resolve() / "logs"
        except (OSError, RuntimeError, ValueError):
            continue
        sessions = sorted(_children(logs, _SESSION), reverse=True)
        newest = sessions[0] if sessions else None
        started = _session_time(newest.name, now.tzinfo) if newest else None
        if started is None or started > now:
            continue
        for window in sorted(_children(newest, _WINDOW), key=lambda path: int(path.name[6:]), reverse=True)[:_MAX_WINDOWS]:
            instant, host = started, None
            for stamp, candidate in _window_events(window, started, now):
                if stamp >= instant:
                    instant, host = stamp, candidate
            if now - instant <= max_age:
                record(host, "remote_ssh_resolved", instant)

    return [{"id": hashlib.sha256(f"vscode-ssh\0{host.casefold()}".encode("ascii")).hexdigest()[:32],
             "host": host, "source": source,
             "observed_at": instant.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}
            for instant, host, source in sorted(candidates.values(), reverse=True)]
