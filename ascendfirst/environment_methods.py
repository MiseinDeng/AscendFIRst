"""Verified, user-wide environment methods kept outside the Skill library."""

import json
import os
import re
import shlex
from hashlib import sha256
from pathlib import Path

from .actions import ActionConflict
from .eval import digest
from .feedback import ToolProblem
from .launch import validate_launcher
from .launcher_artifacts import MAX_LAUNCHER_BYTES, verify_launcher_artifact
from .store import new_id, now


METHODS = "environment.methods"
HINTS = "environment.hints"
PRIVATE_TOOLS = {"propose_environment_method", "read_environment_method", "draft_private_skill"}
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:sshpass\b|authorization\s*[:=]\s*bearer\s+)|"
    r"(?:password|passwd|passphrase|secret|api[_-]?key|access[_-]?token|token)"
    r"\s*(?:[:=]\s*|\s+)['\"]?[a-z0-9_+/.-]{3,}|"
    r"\b(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{20,}|akia[a-z0-9]{16})\b|"
    r"[a-z][a-z0-9+.-]*://[^\s/]+:[^\s/]+@", re.IGNORECASE)


def execution_settings(target):
    return {key: value for key, value in target.items() if key not in {"id", "name", "active"}}


def method_target_id(target_id):
    return target_id if target_id == "local" else "saved:" + target_id


def contains_secret(value):
    return bool(_SECRET.search(value))


def private_text(value, label, *, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 and char not in "\r\n\t" for char in value) or contains_secret(value)):
        raise ValueError(f"Invalid {label}. Use references to existing sign-in and avoid credential values.")
    return value.strip()


def _direct_argv(command):
    """Recognize a literal invocation, with no shell substitutions or chained result."""
    if isinstance(command, list):
        return command if command and all(isinstance(arg, str) and arg for arg in command) else None
    unsafe = "\0\r\n%!'`^*?" if os.name == "nt" else "\0\r\n$`*?[~\\"
    if any(char in command for char in unsafe):
        return None
    lexer = shlex.shlex(command, posix=os.name != "nt", punctuation_chars=";&|<>()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    if not tokens or any(not token or all(char in ";&|<>()" for char in token) for token in tokens):
        return None
    if os.name == "nt":
        # Cmd quote handling can differ from POSIX. Only accept whole quoted arguments.
        tokens = [token[1:-1] if token.startswith('"') and token.endswith('"') else token for token in tokens]
        if any('"' in token for token in tokens):
            return None
    return tokens


def _same_path(token, destination, cwd):
    try:
        return (cwd / token).resolve() == destination
    except (OSError, RuntimeError, ValueError):
        return False


def _match_launcher(launcher, tested, cwd, script=None):
    slot = launcher.index("{argv}")
    suffix = launcher[slot + 1:]
    if len(tested) < slot + len(suffix) + 1:
        return None
    fixed = [*tested[:slot], *(tested[-len(suffix):] if suffix else [])]
    result = []
    for expected, observed in zip([*launcher[:slot], *suffix], fixed):
        if script and _same_path(observed, script, cwd) and _same_path(expected, script, cwd):
            result.append(str(script))
        elif expected == observed:
            result.append(expected)
        else:
            return None
    if script and result.count(str(script)) != 1:
        return None
    return [*result[:slot], "{argv}", *result[slot:]]


class PrivateEnvironmentExchange:
    """Keep native continuation payloads in one active agent loop only."""

    def __init__(self):
        self.assistants = {}
        self.tools = {}
        self.saved = {}
        self.literals = set()

    @property
    def active(self):
        return bool(self.assistants or self.tools or self.literals)

    def assistant(self, message):
        calls = message.get("tool_calls") or []
        private = [call for call in calls if call["name"] in PRIVATE_TOOLS]
        if not private:
            public = self.scrub(message)
            if calls and public != message:
                self.assistants[calls[0]["id"]] = message
            return public
        self.assistants[calls[0]["id"]] = message
        for call in private:
            self.remember(call.get("arguments", {}))
        safe_calls = [{**call, "arguments": {}} if call in private else call for call in calls]
        public = {"role": "assistant", "content": "", "tool_calls": safe_calls}
        for field in ("memory_refs", "decision_instructions"):
            if field in message:
                public[field] = message[field]
        return self.scrub(public)

    def remember(self, values):
        for field in ("method", "note", "command", "markdown"):
            entries = values.get(field)
            for value in entries if isinstance(entries, list) else [entries]:
                if isinstance(value, str):
                    for line in value.splitlines():
                        text = line.strip()
                        if text and (field in ("method", "note") or len(text) >= 10):
                            self.literals.add(text)

    def expired_reads(self, runtime):
        # Later assistant messages can quote private results in prose or in unrelated
        # calls. On revocation keep only the already scrubbed, persisted transcript.
        references = [*(ref for _, ref in self.tools.values()), *self.saved.values()]
        for reference in references:
            try:
                current = runtime.environments.read_method(reference["target_id"])
            except (ValueError, PermissionError):
                break
            if any(reference[k] != current[k] for k in ("id", "digest", "version") if k in reference):
                break
        else:
            return False
        self.assistants.clear()
        self.tools.clear()
        self.saved.clear()
        return True

    def scrub(self, value):
        if not self.literals:
            return value
        if isinstance(value, dict):
            # Preserve protocol identifiers even if a short method is also a tool name.
            stable = {"role", "id", "tool_call_id", "target_id", "digest", "locator", "decision_instructions"}
            if "arguments" in value:
                stable.add("name")
            return {key: item if key in stable else self.scrub(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.scrub(item) for item in value]
        if isinstance(value, str):
            for item in sorted(self.literals, key=len, reverse=True):
                if len(item) < 4:
                    value = re.sub(r"(?<!\w)" + re.escape(item) + r"(?!\w)", "[private draft or method]", value)
                else:
                    value = value.replace(item, "[private draft or method]")
        return value

    def outbound(self, messages):
        restored = []
        for message in messages:
            calls = message.get("tool_calls") or []
            if calls and (original := self.assistants.get(calls[0]["id"])):
                restored.append({**message, **original})
            elif result := self.tools.get(message.get("tool_call_id")):
                restored.append({**message, "content": result[0]})
            else:
                restored.append(message)
        return restored


class EnvironmentMethods:
    def __init__(self, environments):
        self.environments = environments
        self.store = environments.store

    @staticmethod
    def _portable(runtime, values):
        # A global method can be proposed without an active project. Check all
        # registered roots, including escaped paths in reproduced script text.
        def normalized(text):
            return re.sub(r"[\\/]+", "/", text).casefold()

        roots = set()
        for row in runtime.store.query("SELECT root FROM projects"):
            if row["root"] and Path(row["root"]).name:
                roots.add(normalized(row["root"]))
                # A script may contain a JSON-escaped non-ASCII project path.
                roots.add(normalized(json.dumps(row["root"], ensure_ascii=True)[1:-1]))
        for value in values:
            text = normalized(value)
            if runtime._redact(value) != value or any(root in text for root in roots):
                raise ValueError("Use existing authentication references and leave project-specific paths in the project.")

    def _command_receipt(self, runtime, receipt_id, launcher, *, turn_id, project_id):
        action = runtime.actions.get(receipt_id)
        if not action or action["kind"] != "run_command" or action["status"] != "succeeded":
            return None
        receipt = action.get("receipt") or {}
        binding = action["bindings"]
        scope = binding.get("_authority", {}).get("scope", {})
        project = self.store.project(project_id) if project_id else None
        root = Path(binding.get("root", ""))
        default = binding.get("default_workspace") is True and root == runtime.default_workspace
        params = action["params"]
        completed_at = action["updated_at"]
        if params.get("terminal_op") == "start" and receipt.get("running") and runtime.terminals:
            completed_at = runtime.terminals.completed_at(receipt_id, turn_id, str(root), params["terminal_project"])
            if completed_at:
                receipt = {**receipt, "running": False, "exit_code": 0}
        if (action["origin"] != "main" or turn_id is None or scope.get("turn_id") != turn_id
                or project is not None and not default and root != Path(project["root"])
                or params.get("terminal_op") not in (None, "start")
                or receipt.get("exit_code") != 0 or receipt.get("running") or receipt.get("cancelled")
                or receipt.get("timed_out") or receipt.get("cleanup_error")):
            return None
        tested = _direct_argv(params["command"])
        if tested is None:
            return None
        cwd = Path(receipt["working_directory"]) if receipt.get("working_directory") else root
        script = None
        artifact = None
        if params.get("runner_path") is not None:
            # A runner in a per-turn copy can disappear as soon as the reply finishes.
            # Its bytes cannot vouch for a separately stored script at the same relative path.
            if not default or cwd != root:
                raise ValueError("A project copy cannot pin a workspace launcher. Reproduce with workspace='default', "
                                 "runner_path and runner_content. Omit root and project_id.")
            content = params.get("runner_content")
            private_text(content, "launcher script", limit=MAX_LAUNCHER_BYTES)
            self._portable(runtime, [content])
            change = binding.get("file_change") or {}
            script = (cwd / params["runner_path"]).resolve()
            if (not script.is_relative_to(root) or Path(change.get("path", "")) != script
                    or sha256(content.encode("utf-8")).hexdigest() != change.get("after")):
                return None
            artifact = {"path": str(script), "sha256": change["after"]}
        normalized = _match_launcher(launcher, tested, cwd, script)
        if normalized is None:
            return None
        target = {"type": "custom", "command": normalized}
        if artifact:
            target["method_script"] = artifact
            verify_launcher_artifact(target)
        else:
            if len(normalized) < 3:
                raise ValueError("Bind the fixed launcher arguments actually reproduced, or verify the exact launcher script.")
            missing_proof = ("A launcher file requires a receipt for the exact script bytes. "
                             "Reproduce with workspace='default', runner_path and runner_content.")
            cwd_available = cwd.is_dir()
            for argument in normalized[1:]:
                candidate = Path(argument)
                if argument == "{argv}":
                    continue
                if (candidate.is_absolute() or (cwd / candidate).is_file() or (root / candidate).is_file()
                        or not cwd_available and not argument.startswith("-")):
                    raise ValueError(missing_proof)
            executable = Path(normalized[0])
            if (executable.is_absolute() or executable.parent != Path(".")
                    or (cwd / executable).is_file() or (root / executable).is_file()):
                raise ValueError(missing_proof)
        evidence = {"id": receipt_id, "kind": "completed_command", "at": completed_at,
                    "invocation_digest": digest(tested)}
        if artifact:
            evidence["script"] = artifact
        return target, evidence

    def propose(self, runtime, *, name, method, note=None, receipt_id, target_id=None, command=None,
                turn_id=None, project_id=None, source=None, remote_connection=False):
        """Only a verified current-turn observation or reproduction can update the registry."""
        name = private_text(name, "environment name", limit=96)
        method = private_text(method, "environment method", limit=6000)
        note = private_text(note, "plain-language hint", limit=320) if note is not None else ""
        receipt_id = private_text(receipt_id, "receipt identifier", limit=128)
        if any(char in note for char in "\n\r`") or not name.isprintable():
            raise ValueError("Enter a short name and a plain-language hint without paths or code.")
        if (command is None) == (target_id is None):
            raise ToolProblem("method_receipt_type", "Supply exactly one of target_id and command.",
                              "Use target_id alone with a probe receipt, or command alone with a successful launcher receipt.",
                              execution_state="not_run")
        if command is not None:
            if not isinstance(command, list) or len(command) > 32:
                raise ValueError("Use a short launcher argument list.")
            validate_launcher(command, custom=True)
            if command.count("{argv}") != 1 or any("{" in arg or "}" in arg for arg in command if arg != "{argv}"):
                raise ValueError("Use one literal launch argument slot and fixed reproducible launcher arguments.")
            for arg in command:
                private_text(arg, "launcher argument", limit=1024)
        self._portable(runtime, [name, method, note, *(command or [])])
        observation = None
        resolved = None
        if target_id is not None:
            if not isinstance(target_id, str):
                raise ValueError("Use the exact target ID from the probe receipt.")
            target, observation = self.environments.successful_probe(target_id, receipt_id, origin=turn_id)
            resolved = target
            receipt = {"id": receipt_id, "kind": "host_probe", "at": observation["observed_at"]}
            target = {key: target[key] for key in ("type", "host", "python", "route_digest", "resource_id")
                      if key in target}
        else:
            reproduction = self._command_receipt(runtime, receipt_id, command, turn_id=turn_id, project_id=project_id)
            if reproduction is None:
                raise ToolProblem("launcher_not_verified", "No matching completed command from this turn.",
                                  "Use the successful command's receipt_id with the same fixed arguments and a single {argv} slot.",
                                  execution_state="not_run")
            target, receipt = reproduction
        self._portable(runtime, [value for value in (target.get("host"), target.get("python")) if value])
        label = digest({"name": name, "target": target, "method": method, "note": note, "scope": "workspace"})
        if resolved is not None:
            target.update({k: resolved[k] for k in ("route_digest", "observed_resource_id") if k in resolved})
        verify_launcher_artifact(target)
        return self._save(target_id, target, name, method, note, receipt, source, observation, label)

    def _save(self, original, target, name, method, note, receipt, source, observation, identifier):
        """One atomic registry edit. The saved instructions are never an execution grant."""
        from .environments import OBSERVATIONS

        with self.store.transaction() as db:
            targets = self.store.get_setting("targets", [], db=db)
            methods = self.store.get_setting(METHODS, {}, db=db)
            records = self.store.get_setting(OBSERVATIONS, {}, db=db)
            if observation and records.get(original, {}).get("id") != receipt["id"]:
                raise ActionConflict("Inspection was superseded. Use the latest successful receipt.")
            if original and original.startswith("saved:"):
                existing = next((item for item in targets if "saved:" + item["id"] == original), None)
                if not existing or observation["configuration_digest"] != digest(execution_settings(existing)):
                    raise ActionConflict("The inspected target changed. Inspect its current configuration.")
            else:
                # A repeated discovery or a new receipt must not create another copy of the same destination.
                existing = next((item for item in targets if execution_settings(item) == target), None)
            if existing is not None and existing.get("active") is False:
                raise ActionConflict("This destination is disabled. No method was saved.")
            changed = existing is None
            if existing is None:
                existing = {**target, "id": new_id(), "name": name, "active": True}
                targets.append(existing)
            elif observation:
                pin = {key: target[key] for key in ("route_digest", "observed_resource_id") if key in target}
                changed = any(existing.get(k) != v for k, v in pin.items())
                existing.update(pin)
            key = method_target_id(existing["id"])
            if changed:
                self.store.set_setting("targets", targets, db=db)
            settings_digest = digest(execution_settings(existing))
            if observation:
                records[key] = {**observation, "configuration_digest": settings_digest, "target_digest": settings_digest}
                self.store.set_setting(OBSERVATIONS, records, db=db)
            previous = methods.get(key, {})
            if previous.get("digest") == identifier and previous.get("target_digest") == settings_digest:
                return {"status": "already_saved", "target_id": key, "version": previous["version"],
                        "id": previous["id"], "digest": identifier}
            if previous.get("receipt_id") == receipt["id"]:
                raise ActionConflict("This receipt already saved a different method. Reproduce the changed method first.")
            version = previous.get("version", 0) + 1
            methods[key] = {"id": new_id(), "name": name, "version": version, "digest": identifier,
                            "target_digest": settings_digest, "receipt_id": receipt["id"], "receipt": receipt,
                            "scope": "workspace", "method": method, "note": note, "saved_at": now()}
            if source is not None:
                methods[key]["source"] = source
            self.store.set_setting(METHODS, methods, db=db)
        return {"status": "saved", "target_id": key, "version": version, "id": methods[key]["id"],
                "digest": identifier}

    def for_target(self, target_id, target, *, version=None, method_digest=None):
        method = self.store.get_setting(METHODS, {}).get(target_id)
        return self._verified(method, target, version, method_digest)

    @staticmethod
    def _verified(method, target, version=None, method_digest=None):
        if not method or not target or target.get("active") is False:
            return None
        if method["target_digest"] != digest(execution_settings(target)):
            return None
        if version is not None and (method["version"] != version or method["digest"] != method_digest):
            return None
        try:
            verify_launcher_artifact(target)
        except (OSError, ValueError):
            return None
        return {key: value for key, value in method.items() if key != "target_digest"}

    def index(self):
        entries = []
        methods = self.store.get_setting(METHODS, {})
        for target in self.store.get_setting("targets", []):
            key = method_target_id(target["id"])
            if method := self._verified(methods.get(key), target):
                entries.append({"target_id": key, "name": target.get("name") or key, "version": method["version"]})
        return {"scope": "workspace", "methods": entries}

    def hints(self):
        return list(self.store.get_setting(HINTS, {}).values())

    def forget_hint(self, identifier):
        with self.store.transaction() as db:
            entries = self.store.get_setting(HINTS, {}, db=db)
            remaining = {key: item for key, item in entries.items() if item["id"] != identifier}
            if remaining == entries:
                raise FileNotFoundError("Environment hint not found")
            self.store.set_setting(HINTS, remaining, db=db)
        return {"deleted": True}
