"""Discover candidate execution routes and bind one inspected route to a ticket."""

import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from .eval import ProjectContract, digest, run_command, ssh_client, ssh_route
from .feedback import ToolProblem
from .inspect_host import parse_request, probe_script
from .vscode import discover_ssh_targets


def _inspect(target, executables, modules, cancel):
    options = json.dumps({"executables": executables, "modules": modules})
    args = ["-I", "-S", "-B", "-", options]
    remote = target["type"] == "ssh"
    if remote:
        ssh, env = ssh_client(target["host"])
        command = [*ssh, shlex.join([target.get("python") or "python3", *args])]
    else:
        command, env = [target.get("python") or sys.executable, *args], None
    with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryFile() as stream:
        stream.write(probe_script().encode("utf8"))
        stream.seek(0)
        result = run_command(command, cwd, 45, cancel, stdin=stream, env=env)
    if result["cancelled"]:
        raise InterruptedError("Environment inspection cancelled")
    if result["timed_out"] or result["exit_code"] == 255:
        raise OSError("The selected SSH connection or its environment probe did not complete")
    if result["exit_code"] != 0:
        raise OSError("Cannot run the read-only Python 3 probe on this target")
    try:
        facts = json.loads(result["stdout"].strip().splitlines()[-1])
        if not isinstance(facts, dict) or not facts.get("interpreters"):
            raise ValueError()
        return facts
    except (ValueError, IndexError):
        raise OSError("Target returned no valid environment report") from None


def _bind_environment(contract, target, cann):
    """Resolve project variables before approval, against a single inspected SDK."""
    installations = cann.get("installations", [])
    env = dict(target.get("env", {}))
    choices = installations
    for key, field in contract.bindings.items():
        if field in ("set_env", "cann_version") and env.get(key):
            attr = "version" if field == "cann_version" else "set_env"
            choices = [item for item in choices if item.get(attr) == env[key]]
    values = {"soc": cann.get("soc")}
    for field, attr in (("set_env", "set_env"), ("cann_version", "version"), ("npu_arch", "npu_arch")):
        observed = {item.get(attr) for item in choices}
        if len(observed) > 1 and field in contract.bindings.values():
            raise ToolProblem("ambiguous_sdk", f"Multiple CANN installations have different {field} values.",
                              "Select one reported installation using the project's setup path or version variable.",
                              bindings=contract.bindings, installations=choices)
        if len(observed) == 1:
            values[field] = observed.pop()
    if not values.get("npu_arch") and len(installations) <= 1 and (choices or not installations):
        values["npu_arch"] = cann.get("npu_arch")
    for key, field in contract.bindings.items():
        value = values.get(field)
        if not isinstance(value, str) or not value:
            raise ToolProblem("missing_environment_fact", f"No matching observed {field} for {key}.",
                              "Check the last probe. Remove conflicting overrides or select a matching installed SDK.",
                              bindings=contract.bindings, installations=installations)
        if key in env and env[key] != value:
            raise ToolProblem("environment_conflict", f"{key} conflicts with observed {field}.",
                              f"Omit the {key} override to use the observed value. Check any existing project constraint.",
                              field=key, observed=value)
        env[key] = value
    if contract.bindings:
        target["env"] = env
    for key, field in (("product", "soc"), ("arch", "npu_arch"), ("cann_version", "cann_version")):
        if values.get(field):
            target[key] = values[field]
    if target["type"] == "ssh":
        target["sdk_observations"] = [{"set_env": entry["set_env"], "version": entry.get("version")}
                                      for entry in choices if entry.get("set_env")]


def project_execution(project, bound):
    """Compare execution authority, retaining probe evidence in the frozen grant."""
    target = bound.target
    if target["type"] == "local":
        return not target.get("packages") or (
            project is not None and project.target["type"] == "local"
            and project.target.get("packages") == target["packages"])
    if project is None:
        return False
    original = project.target
    if target["type"] != "ssh" or original["type"] != "ssh":
        return original == target
    # A probe can pin an unpinned alias, but cannot replace a pinned route.
    if original.get("route_digest", target.get("route_digest")) != target.get("route_digest"):
        return False

    def execution(settings):
        # _bind_environment validates values for project-declared variables against the probe.
        facts = {"product", "arch", "cann_version", "sdk_observations", "route_digest", "env"}
        env = {k: v for k, v in settings.get("env", {}).items()
               if k not in project.bindings or k in original.get("env", {})}
        return {k: v for k, v in settings.items() if k not in facts}, env

    return execution(original) == execution(target)


class Environments:
    def __init__(self, store):
        self.store = store
        self.observations = {}

    def _targets(self, key=None):
        yield "local", {"type": "local"}, {"source": "local"}
        for item in self.store.get_setting("targets", []):
            if item.get("type") in {"local", "ssh"}:
                yield "saved:" + item["id"], item, {"source": "saved", "name": item.get("name")}
        if key is not None and (not isinstance(key, str) or not key.startswith("vscode:")):
            return
        for item in discover_ssh_targets():
            yield ("vscode:" + item["id"][:16], {"type": "ssh", "host": item["host"]},
                   {"source": item["source"], "observed_at": item["observed_at"]})

    def _resolve(self, key):
        matched = [item for identifier, item, _ in self._targets(key) if identifier == key]
        if len(matched) != 1:
            raise ValueError("Target unavailable. List current targets again.")
        target = matched[0]
        if target["type"] == "ssh":
            host = target.get("host")
            if not isinstance(host, str) or not re.fullmatch(r"[\w][\w.@:-]*", host, flags=re.ASCII):
                raise ValueError("Invalid SSH destination")
            try:
                target = {**target, "route_digest": ssh_route(host)}
            except subprocess.TimeoutExpired:
                raise OSError("OpenSSH could not resolve this destination in time") from None
        return target

    def probe(self, target_id=None, executables=(), modules=(), *, cancel=None):
        executables, modules = parse_request(json.dumps({"executables": executables, "modules": modules}))
        if target_id is None or target_id == "":
            targets = [{"id": key, "type": item["type"], **hint} for key, item, hint in self._targets()]
            return {"executables": {name: bool(shutil.which(name)) for name in executables},
                    "targets": targets,
                    "discovery": {"exhaustive": False, "remote_contacted": False,
                                  "executables_scope": "local", "ssh_client": "OpenSSH (BatchMode)",
                                  "target_settings": "工作区设置 → 工程与执行 → 执行目标"},
                    "next": "Current candidates only. Absence does not establish disconnection. "
                            "Re-list after changes. Probe a user-selected target_id before use. "
                            "If ambiguous, ask which target. Selection can be per ticket."}
        target = self._resolve(target_id)
        self.observations.pop(target_id, None)
        facts = _inspect(target, executables, modules, cancel)
        self.observations[target_id] = (digest(target), facts)
        return {"target_id": target_id, "connection": "verified", **facts,
                "ticket_options": {"environment": {"target_id": target_id}},
                "usage": "Use ticket_options in delegate or create_ticket. Optional python must be listed, "
                         "env maps project variable names to strings, packages lists missing distributions "
                         "(name or name==version). Prefer Python with venv and ensurepip for installs. "
                         "Module checks precede SDK setup. python_acl indicates files only. "
                         "The worker handles transfer, build, repair and testing."}

    def bind(self, contract, selection):
        if selection is None:
            if any(not contract.target.get("env", {}).get(key) for key in contract.bindings):
                raise ToolProblem("probe_required", "Probe the target before binding project variables.",
                                  "Call probe_environment with the selected ID, then pass options.environment.target_id.")
            return contract
        if not isinstance(selection, dict) or set(selection) - {"target_id", "python", "env", "packages"}:
            raise ValueError("Use environment {target_id, python?, env?, packages?}")
        key = selection.get("target_id")
        target = self._resolve(key)
        observed = self.observations.get(key)
        if not observed or digest(target) != observed[0]:
            raise ToolProblem("probe_required", "Probe this target_id again before creating a ticket",
                              "Call probe_environment with this exact target_id. Check the returned destination.")
        facts = observed[1]
        python = selection.get("python")
        if python is not None and python not in [p["path"] for p in facts["interpreters"]]:
            raise ToolProblem("interpreter_unavailable", "Select a Python interpreter observed on this target",
                              "Use an exact path from the probe or omit python to use the target default.",
                              choices=[p["path"] for p in facts["interpreters"]])
        # Re-selecting the same endpoint must not drop the project's settings.
        # A change of destination must never forward the old host's paths or secrets.
        original = contract.target
        same_endpoint = (original["type"] == target["type"] and
                         (key == "local" or target["type"] == "ssh" and original.get("host") == target["host"]
                          and original.get("route_digest", target["route_digest"]) == target["route_digest"]))
        if same_endpoint:
            target = {**original, **target, "env": {**original.get("env", {}), **target.get("env", {})}}
        target = {k: v for k, v in target.items() if k not in {"id", "name"}}
        if python:
            target["python"] = python
        if "env" in selection:
            if not isinstance(selection["env"], dict):
                raise ValueError("environment.env must map names to values")
            target["env"] = {**target.get("env", {}), **selection["env"]}
        if "packages" in selection:
            target["packages"] = selection["packages"]
        _bind_environment(contract, target, facts.get("cann", {}))
        return ProjectContract.from_dict({**contract.as_dict(), "target": target})
