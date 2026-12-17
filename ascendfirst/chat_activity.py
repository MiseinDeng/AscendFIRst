"""Allowlisted operation details for the main chat's public timeline."""

import re
import sys
from urllib.parse import urlsplit


ACTIVITY_TOOLS = (
    "list_projects", "list_files", "read_file", "search_files", "list_tickets", "read_ticket",
    "probe_environment", "run_command", "terminal", "save_file", "save_contract", "list_knowledge", "search_materials",
    "knowledge_search", "read_knowledge", "search_official_docs", "read_official_doc", "list_official_docs",
    "check_sdk_declaration", "analyze_profile", "compare_outputs", "read_environment_method", "search_web", "read_web_page",
)
_WORKSPACE_STEPS = {
    "list_targets", "ticket_history", "consult", "list_skills", "list_mounts", "memory_versions",
}
TIMELINE_TOOLS = (*ACTIVITY_TOOLS, "workspace", "delegate")
TIMELINE_NAMES = (*ACTIVITY_TOOLS, "delegate", *(f"workspace:{name}" for name in sorted(_WORKSPACE_STEPS)))
TIMELINE_STEPS_PER_TURN = 32
TIMELINE_TURNS_PER_PAGE = 201  # A page of up to 200 messages plus the active turn.

_FILE_PART = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}")
_FILE_SUFFIXES = {"asc", "c", "cc", "cpp", "cs", "css", "cu", "go", "h", "hpp", "html", "java", "js", "json",
                  "cjs", "md", "mjs", "py", "rs", "rst", "sh", "toml", "ts", "txt", "vue", "yaml", "yml"}
_PRIVATE_PART = re.compile(r"(?:^|[._-])(?:credentials?|secrets?|tokens?|passwords?|private[_-]keys?|api[_-]keys?)"
                           r"(?:$|[._-])", re.IGNORECASE)


def step_name(name, arguments):
    if name in ACTIVITY_TOOLS:
        return name
    if name == "workspace" and isinstance(operation := arguments.get("operation"), str) and operation in _WORKSPACE_STEPS:
        return f"workspace:{operation}"
    if name == "delegate" and arguments.get("outcome") == "temporary_reply":
        return name
    return None


def file_target(path):
    if not isinstance(path, str) or len(path) > 512:
        return None
    parts = path.replace("\\", "/").split("/")
    if any(not _FILE_PART.fullmatch(part) or part.endswith(".") or _PRIVATE_PART.search(part) for part in parts):
        return None
    name = parts[-1]
    if "." in name and name.rsplit(".", 1)[-1].lower() in _FILE_SUFFIXES:
        return name
    return None


_COMMANDS = {"python": "Python", "python3": "Python", "py": "Python", "node": "Node.js", "git": "Git",
             "rg": "ripgrep", "cmake": "CMake", "npm": "npm", "pytest": "pytest", "bash": "Bash",
             "pwsh": "PowerShell", "powershell": "PowerShell", "ssh": "SSH", "make": "Make", "curl": "curl",
             "dir": "dir", "cd": "cd", "pwd": "pwd", "ls": "ls", "where": "where", "which": "which"}
_TERMINAL = {"start", "ssh", "read", "write", "list", "close"}
_SCRIPTS = {"Python": (".py",), "Node.js": (".mjs", ".cjs", ".js")}
_SUBCOMMANDS = {
    "Git": {"status", "diff", "show", "log", "ls-files", "rev-parse", "branch", "add", "commit", "fetch", "pull"},
    "npm": {"test", "run", "install", "ci", "ls", "view"},
    "Python": {"-V", "--version", "-c", "-m"},
    "CMake": {"--build", "--version", "--install"},
}
_KNOWN_COMMANDS = set(_COMMANDS.values()) | {
    f"{name} {option}" for name, options in _SUBCOMMANDS.items() for option in options
}
_MODULES = {"pytest", "pip", "unittest", "compileall", "py_compile", "venv", "timeit", "json.tool"}
_KNOWN_COMMANDS.update(f"Python -m {module}" for module in _MODULES)
# These are fixed labels, never a slice of a user command. Even an inline
# program may contain credentials, literal file contents or private paths.
_INLINE_LABELS = {module: f"Python -c · import {module}" for module in sys.stdlib_module_names
                  if not module.startswith("_")}
_KNOWN_COMMANDS.update(_INLINE_LABELS.values())


def _command_label(command):
    if isinstance(command, str):
        token = re.match(r'''^\s*(?:"([^"]+)"|'([^']+)'|([^\s]+))''', command)
        if not token:
            return None
        command = [next(filter(None, token.groups())), *command[token.end():token.end() + 1024].split(None, 3)]
    if not isinstance(command, list) or not command or not isinstance(command[0], str):
        return None
    exe = command[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    name = _COMMANDS.get(exe)
    if not name:
        return None
    args = command[1:5]
    while name == "Python" and args and args[0] in ("-u", "-B", "-I", "-Xutf8"):
        args.pop(0)
    if not args or not isinstance(args[0], str):
        return name
    arg = args[0]
    if name in _SCRIPTS and arg.endswith(_SCRIPTS[name]) and (target := file_target(arg)):
        return target
    if name == "Python" and len(args) > 1 and isinstance(args[1], str):
        if arg == "-m" and args[1] in _MODULES:
            return f"Python -m {args[1]}"
        if arg == "-c":
            prefix = " ".join(a[:128] for a in args[1:3] if isinstance(a, str))
            match = re.match(r'''["']?\s*import\s+(\w+)\b''', prefix)
            if match and match[1] in _INLINE_LABELS:
                return _INLINE_LABELS[match[1]]
    return f"{name} {arg}" if arg in _SUBCOMMANDS.get(name, ()) else name


def live_target(name, arguments):
    """Never forward command text, terminal input, search queries or host aliases."""
    if name in {"read_file", "save_file"}:
        return file_target(arguments.get("path"))
    if name == "terminal":
        action = arguments.get("operation")
        return action if isinstance(action, str) and action in _TERMINAL else None
    if name == "run_command":
        return _command_label(arguments.get("command"))


def valid_target(name, target):
    """Recheck projections on replay, including those produced by older releases."""
    if not isinstance(target, str):
        return False
    if name == "run_command":
        return (target in _KNOWN_COMMANDS
                or target.endswith((".py", ".js", ".mjs", ".cjs")) and file_target(target) == target)
    if name == "terminal":
        return target in _TERMINAL
    if name == "search_web":
        return target in "012345678" and len(target) == 1
    if name == "read_web_page":
        return len(target) <= 120 and bool(re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,24}", target))
    return name in {"read_file", "save_file"} and file_target(target) == target


def step_metadata(name, arguments, status, result, redact):
    """Expose only a minimal operation summary without payloads or local paths."""
    display = step_name(name, arguments)
    if display is None or status not in {"succeeded", "failed"}:
        return None
    if isinstance(result, dict):
        if result.get("code") == "invalid_tool_call":
            return None
        if display in {"delegate", "workspace:consult"}:
            outcome = result.get("status")
            if outcome == "interrupted":
                return None
            if outcome in {"blocked", "failed", "paused"}:
                status = "failed"
    step = {"name": display, "status": status}
    target = None if name in {"read_file", "save_file"} else live_target(name, arguments)
    if status == "succeeded" and isinstance(result, dict):
        path = arguments.get("path")
        saved = name == "save_file" and (result.get("approval") or {}).get("status") == "succeeded"
        read = name == "read_file" and path == result.get("path")
        if read or saved:
            target = file_target(path)
        elif name == "search_web" and isinstance(result.get("results"), list):
            target = str(len(result["results"]))
        elif name == "read_web_page" and isinstance(result.get("url"), str):
            try:
                target = urlsplit(result["url"]).hostname
            except ValueError:
                pass
    if target and valid_target(display, target) and redact(target) == target:
        step["target"] = target
    return step
