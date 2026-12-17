"""Approval-bound execution-target changes for the PC workspace."""

import ipaddress
import json
import re
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from .actions import ActionConflict, file_write_binding
from .environment_methods import METHODS, execution_settings
from .environments import OBSERVATIONS
from .eval import ProjectContract, digest
from .launch import validate_launcher
from .launcher_artifacts import verify_launcher_artifact
from .store import encode, new_id


_FIELDS = {"id", "name", "type", "host", "python", "resource_id", "command"}
_CONTRACT_FIELDS = (_FIELDS - {"id", "name"}) | {
    "env", "packages", "timeout", "route_digest", "environment_fingerprint", "stage_launcher", "method_script"}
_TYPES = {"local", "ssh", "custom"}


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _ssh_host(host):
    if not _text(host):
        return False
    user, separator, address = host.rpartition("@")
    if separator and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user):
        return False
    if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", address):
        return True
    try:
        return isinstance(ipaddress.ip_address(address), ipaddress.IPv6Address) and "%" not in address
    except ValueError:
        return False


def _summary(runtime, target):
    result = {key: runtime._redact(target[key]) for key in ("id", "name", "type", "resource_id")
              if _text(target.get(key))}
    if target.get("type") == "ssh" and _ssh_host(target.get("host")):
        result["host"] = runtime._redact(target["host"])
    env = target.get("env")
    if isinstance(env, dict) and env:
        result["environment_keys"] = sorted(runtime._redact(key) for key in env if _text(key))
    if target.get("type") == "custom":
        result["has_command"] = bool(target.get("command"))
    return result


def target_list(runtime):
    return [_summary(runtime, target) for target in runtime.store.get_setting("targets", [])]


def _target(targets, target_id):
    if not _text(target_id) or "/" in target_id or "\\" in target_id:
        raise ValueError("Choose an ID from the saved execution targets.")
    for item in targets:
        if item["id"] == target_id:
            return item
    raise KeyError(target_id)


def _invalidate_reuse(store, target_id, db):
    key = "saved:" + target_id
    for setting in (OBSERVATIONS, METHODS):
        entries = store.get_setting(setting, {}, db=db)
        if key in entries:
            del entries[key]
            store.set_setting(setting, entries, db=db)


def change_target(runtime, target_id, changes=None, *, metadata=False):
    """Apply a trusted workspace settings edit while preserving frozen grants."""
    store = runtime.store
    if target_id == "local":
        raise ValueError("The built-in local destination cannot be edited or removed.")
    if metadata and (not isinstance(changes, dict) or not changes or set(changes) - {"name", "active"}
                     or "name" in changes and not _text(changes["name"])
                     or "active" in changes and type(changes["active"]) is not bool):
        raise ValueError("Supply a new name or active flag.")
    with store.transaction() as db:
        targets = store.get_setting("targets", [], db=db)
        before = next((item for item in targets if item["id"] == target_id), None)
        if before is None and (metadata or changes is None):
            raise FileNotFoundError("Target not found")
        updated = None
        if changes is not None:
            updated = {**(before if metadata else {"active": (before or {}).get("active", True)}),
                       **changes, "id": target_id}
        reset = before is not None and (updated is None or execution_settings(before) != execution_settings(updated))
        if reset:
            _invalidate_reuse(store, target_id, db)
        targets = [item for item in targets if item["id"] != target_id]
        if updated is not None:
            targets.append(updated)
        store.set_setting("targets", targets, db=db)
    runtime.events.emit("settings.updated", {"section": "targets"})
    return {"deleted": True} if updated is None else updated


def _same_endpoint(old, selected):
    if not isinstance(old, dict) or old.get("type") != selected["type"]:
        return False
    if selected["type"] == "ssh":
        return (old.get("host") == selected.get("host") and
                ("route_digest" not in old or "route_digest" not in selected
                 or old["route_digest"] == selected["route_digest"]))
    return selected["type"] != "custom" or old.get("command") == selected.get("command")


def _edited_target(targets, values):
    if not isinstance(values, dict) or set(values) - _FIELDS:
        raise ValueError("Supply an execution target without credential or environment fields.")
    kind = values.get("type")
    if not _text(values.get("name")) or not isinstance(kind, str) or kind not in _TYPES:
        raise ValueError("Execution targets require a name and type: local, ssh or custom.")
    for key in ("python", "resource_id"):
        if key in values and not _text(values[key]):
            raise ValueError(f"Invalid target {key}.")
    if ("host" in values and kind != "ssh") or ("command" in values and kind != "custom"):
        raise ValueError("Use host only for SSH and command only for a custom target.")
    existing = _target(targets, values["id"]) if "id" in values else {}
    edited = {**existing, **values}
    if not _same_endpoint(existing, edited):
        # Match the settings editor. Never move private fields to another destination.
        edited = dict(values)
    if kind == "ssh" and not _ssh_host(edited.get("host")):
        raise ValueError("Supply an OpenSSH destination without a password or URL.")
    if kind == "custom":
        validate_launcher(edited.get("command"), custom=True)
    if kind != "ssh":
        edited.pop("host", None)
    if kind != "custom":
        edited.pop("command", None)
    return edited


def _project_target(previous, saved):
    verify_launcher_artifact(saved)
    old = {"type": previous} if isinstance(previous, str) else previous
    selected = {key: value for key, value in saved.items() if key in _CONTRACT_FIELDS}
    if not _same_endpoint(old, selected):
        return selected
    merged = {**old, **selected}
    if "env" in old or "env" in selected:
        merged["env"] = {**old.get("env", {}), **selected.get("env", {})}
    return merged


def _target_update(original, saved):
    contract = json.loads(original)
    previous = contract.get("target", "local")
    contract["target"] = _project_target(previous, saved)
    contents = original if previous == contract["target"] else (encode(contract) + "\n").encode("utf-8")
    return previous, contract, contents


def _bound_project(store, binding):
    project = store.project(binding.get("project_id"))
    if (project and not project["archived"] and project["version"] == binding.get("project_version")
            and project["root"] == binding.get("root")):
        return project


def _bound_target(store, binding, *, db=None):
    record = store.get_setting_record("targets", db=db)
    if record and record["version"] == binding.get("targets_version"):
        return next((target for target in record["value"] if digest(target) == binding.get("target_digest")), None)


def reuses_saved_execution_target(store, binding, *, db):
    """Authorize only a binding that leaves the project's execution settings identical."""
    project = _bound_project(store, binding)
    target = _bound_target(store, binding, db=db)
    change = binding.get("file_change")
    if project is None or target is None or not isinstance(change, dict):
        return False
    path = Path(project["root"]) / "ascendfirst.json"
    try:
        if change.get("path") != str(path) or path.resolve() != path or path.is_symlink():
            return False
        identity = path.parent.stat()
        if [identity.st_dev, identity.st_ino] != binding.get("root_identity"):
            return False
        original = path.read_bytes()
        if sha256(original).hexdigest() != change.get("before"):
            return False
        previous, updated, contents = _target_update(original, target)
        before = {"type": previous} if isinstance(previous, str) else previous
        return (digest(before) == digest(updated["target"])
                and sha256(contents).hexdigest() == change.get("after"))
    except (KeyError, OSError, TypeError, ValueError, RuntimeError):
        return False


def target_approval_preview(runtime, action):
    """Resolve display fields only while their records match the frozen approval."""
    binding = action.get("bindings", {})
    if action.get("kind") != "workspace" or binding.get("operation") != "bind_target":
        return {}
    result = {}
    project = _bound_project(runtime.store, binding)
    if project and _text(project.get("name")):
        result["project_name"] = runtime._redact(project["name"])
    target = _bound_target(runtime.store, binding)
    if target:
        summary = _summary(runtime, target)
        result.update({key: summary[key] for key in ("type", "host") if key in summary})
        if "name" in summary:
            result["target_name"] = summary["name"]
    return result


def _plan(runtime, operation, args, *, db=None):
    if not isinstance(args, dict):
        raise ValueError("Supply execution-target arguments as an object.")
    record = runtime.store.get_setting_record("targets", db=db)
    targets = record["value"] if record else []
    binding = {"operation": operation, "targets_version": record["version"] if record else 0}
    if operation == "save_target" and set(args) == {"target"}:
        edited = _edited_target(targets, args["target"])
        return {**binding, "target_digest": digest(edited)}, (targets, edited)
    if operation != "bind_target" or set(args) != {"project_id", "target_id"} or not _text(args["project_id"]):
        raise ValueError("Bind an execution target with a registered project_id and a saved target_id.")
    identifier = args["target_id"]
    if isinstance(identifier, str) and identifier.startswith("saved:") and not any(
            item["id"] == identifier for item in targets):
        identifier = identifier.removeprefix("saved:")
    selected = _target(targets, identifier)
    if selected.get("active") is False:
        raise ValueError("Activate this destination before selecting it.")
    project = runtime._project(args["project_id"])
    root = Path(project["root"])
    resource = runtime._root_binding(root)
    path = runtime._workspace_path(root, "ascendfirst.json")
    if path != root / "ascendfirst.json" or path.is_symlink():
        raise ValueError("The project contract must be an original ascendfirst.json file.")
    original = path.read_bytes()
    _, contract, contents = _target_update(original, selected)
    ProjectContract.from_dict(contract, root=root)
    change = file_write_binding(path, contents)
    if change["before"] != sha256(original).hexdigest():
        raise ActionConflict("The project contract changed while preparing the target binding.")
    binding.update(resource, project_id=project["id"], project_version=project["version"],
                   target_digest=digest(selected), protected=True, file_change=change)
    return binding, (selected, path, contents)


def target_binding(runtime, operation, args):
    binding, _ = _plan(runtime, operation, args)
    return binding


def apply_target(runtime, operation, args, binding):
    with runtime.store.transaction() as db:
        current, data = _plan(runtime, operation, args, db=db)
        if current != binding:
            raise ActionConflict("The execution target settings or project contract changed before approval.")
        if operation == "save_target":
            targets, edited = data
            target_id = edited.get("id") or new_id()
            selected = {**edited, "id": target_id}
            updated = [selected if item["id"] == target_id else item for item in targets]
            if "id" not in edited:
                updated.append(selected)
            elif execution_settings(_target(targets, target_id)) != execution_settings(selected):
                _invalidate_reuse(runtime.store, target_id, db)
            runtime.store.set_setting("targets", updated, db=db)
            result = {"target": _summary(runtime, selected)}
        else:
            selected, path, contents = data
            change = binding["file_change"]
            if change["before"] != change["after"]:
                with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
                    staging = Path(handle.name)
                try:
                    staging.write_bytes(contents)
                    if file_write_binding(path, contents) != change:
                        raise ActionConflict("The project contract changed before it could be written.")
                    staging.replace(path)
                finally:
                    staging.unlink(missing_ok=True)
            runtime.environments.link_project(args["project_id"], path.parent, json.loads(contents)["target"],
                                              selected, db=db)
            result = {"project_id": args["project_id"], "target": _summary(runtime, selected)}
    runtime.events.emit("settings.updated", {"section": "targets"})
    return result
