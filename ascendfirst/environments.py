"""Discover candidate execution routes and bind one inspected route to a ticket."""

import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from .actions import ActionConflict
from .environment_methods import EnvironmentMethods, execution_settings, method_target_id
from .eval import ProjectContract, digest, run_command, ssh_client, ssh_route
from .feedback import ToolProblem
from .inspect_host import parse_request, probe_script
from .launcher_artifacts import verify_launcher_artifact
from .probe_status import inspection_checks
from .store import new_id, now


OBSERVATIONS = "environment.observations"
OBSERVATION_TTL = 900
_TARGET_METADATA = {"id", "name", "active"}
_FROZEN_METADATA = {"environment_id", "method_version", "method_digest", "observed_resource_id",
                    "inspection_target_digest"}


def discover_ssh_targets():
    # This adapter alone owns the optional provider and its legacy identifiers.
    from .vscode import discover_ssh_targets as discover
    return discover()


def _discovered(key):
    namespace = "vscode:"
    if key is not None and (not isinstance(key, str) or not key.startswith(namespace)):
        return
    try:
        rows = list(discover_ssh_targets())
    except Exception:
        # Local hints are best effort. Provider errors may contain private paths.
        return
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k]
                                                for k in ("id", "host", "source")):
            continue
        identifier = namespace + row["id"][:16]
        if key is None or identifier == key:
            observed = row.get("observed_at")
            yield identifier, {"type": "ssh", "host": row["host"]}, {
                "source": row["source"], "discovered_at": observed if isinstance(observed, str) else None,
                "authorization": "unconfirmed"}


def _fresh(record):
    return (record is not None and (datetime.now(timezone.utc) - datetime.fromisoformat(record["observed_at"])).total_seconds()
            <= OBSERVATION_TTL)


def _inventory(cann):
    """An incomplete optional inventory cannot invalidate an independent host report."""
    if not isinstance(cann, dict):
        return {}
    result = dict(cann)
    for key in ("soc", "npu_arch"):
        if result.get(key) is not None and not isinstance(result[key], str):
            result.pop(key)
    entries = result.get("installations", [])
    if not isinstance(entries, list) or any(
            not isinstance(entry, dict) or any(entry.get(key) is not None and not isinstance(entry[key], str)
                for key in ("set_env", "version", "npu_arch")) for entry in entries):
        result.pop("installations", None)
    if not isinstance(result.get("tools", {}), dict):
        result.pop("tools", None)
    return result


def _capabilities(facts):
    cann = _inventory(facts.get("cann"))
    values = ["Python 3"] if facts.get("interpreters") else []
    if isinstance(cann.get("soc"), str) and re.fullmatch(r"[\w .-]{1,48}", cann["soc"]):
        values.append(cann["soc"])
    for prefix, reports in (("CANN", [item.get("version") for item in cann.get("installations", ())]),
                            ("", [name for name, present in cann.get("tools", {}).items() if present is True])):
        values.extend(" ".join(part for part in (prefix, name) if part) for name in dict.fromkeys(reports)
                      if isinstance(name, str) and re.fullmatch(r"[\w .-]{1,48}", name))
    return values


def environment_preferences(runtime, project_id, target_id=None):
    lookup = getattr(runtime.memory, "delivery_cards", None)
    if lookup is None:
        return []
    phases = ("usage",) if target_id else ("selection",)
    cards = lookup(project_id=project_id, environment_id=target_id, phases=phases, allow_reference_pins=False)
    return [{key: card[key] for key in ("id", "version", "digest", "title", "body", "scope", "preference") if key in card}
            for card in cards]


_SSH_CHECK = r"""
for program in flock setsid ps awk sleep tar mktemp; do
    command -v "$program" >/dev/null 2>&1 || printf 'AF_MISSING %s\n' "$program" >&2
done
ps -o pgid=,sid= -p "$$" >/dev/null 2>&1 && ps -eo pgid=,stat= >/dev/null 2>&1 ||
    printf 'AF_MISSING ps_group_fields\n' >&2
setsid --wait sh -c : </dev/null >/dev/null 2>&1 || printf 'AF_MISSING setsid_wait\n' >&2
sleep 0.001 2>/dev/null || printf 'AF_MISSING fractional_sleep\n' >&2
printf 'AF_PREREQUISITES_CHECKED\n' >&2
exec "$@"
"""


def _ssh_prerequisites(result):
    # Never forward free-form transport diagnostics or remote configuration.
    lines = (result.get("stderr") or "").splitlines()
    if "AF_PREREQUISITES_CHECKED" not in lines:
        return {}
    allowed = {"flock", "setsid", "ps", "awk", "sleep", "tar", "mktemp",
               "ps_group_fields", "setsid_wait", "fractional_sleep"}
    missing = sorted({s[11:] for s in lines if s.startswith("AF_MISSING ") and s[11:] in allowed})
    return {"ssh_prerequisites": {"state": "failed" if missing else "verified", "missing": missing}}


def _inspect(target, executables, modules, cancel):
    options = json.dumps({"executables": executables, "modules": modules})
    args = ["-I", "-S", "-B", "-", options]
    remote = target["type"] == "ssh"
    context = {"phase": "read_only_probe", "target_type": target["type"]}
    unconfirmed = "unconfirmed" if remote else "not_applicable"
    responded = "responded" if remote else "not_applicable"
    check_python = ("This built-in inspection requires non-interactive Python 3. "
                    "A responding SSH command channel can still be used without selecting an interpreter or packages.")
    try:
        if remote:
            ssh, env = ssh_client(target["host"])
            # The same SSH connection and stdin carry both independent checks.
            command = [*ssh, shlex.join(["sh", "-c", _SSH_CHECK, "sh", target.get("python") or "python3", *args])]
        else:
            command, env = [target.get("python") or sys.executable, *args], None
        with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryFile() as stream:
            stream.write(probe_script().encode("utf8"))
            stream.seek(0)
            result = run_command(command, cwd, 45, cancel, stdin=stream, env=env)
    except (OSError, subprocess.SubprocessError):
        raise ToolProblem("probe_could_not_run", "The workspace could not run the read-only inspection.",
                          "Check that the workspace can launch its inspection process and that the selected "
                          "environment is available. Then inspect the same target again.",
                          connection=unconfirmed, **context) from None
    if result["cancelled"]:
        raise InterruptedError("Environment inspection cancelled")
    if result["timed_out"]:
        raise ToolProblem("probe_timed_out", "The read-only inspection exceeded its time limit.",
                          "The built-in host and interpreter check has a 45-second limit.",
                          connection=unconfirmed, **context)
    exit_code = result["exit_code"]
    if remote and exit_code == 255:
        raise ToolProblem("ssh_probe_incomplete", "OpenSSH did not complete the inspection.",
                          "Check the approved connection, network route, account authorization and host identity "
                          "using their existing configuration.",
                          connection=unconfirmed, exit_code=exit_code, **context)
    prerequisites = _ssh_prerequisites(result) if remote else {}
    if exit_code:
        code = "interpreter_unavailable" if exit_code in {126, 127} else "probe_failed"
        raise ToolProblem(code, "Python 3 did not complete the read-only inspection.", check_python,
                          connection=responded, exit_code=exit_code, facts=prerequisites, **context)
    try:
        lines = result["stdout"].strip().splitlines()
        facts = json.loads(lines[-1]) if lines else None
    except ValueError:
        facts = None
    interpreters = facts.get("interpreters") if isinstance(facts, dict) else None
    if not isinstance(interpreters, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("path"), str) or not row["path"]
            for row in interpreters):
        raise ToolProblem("invalid_probe_response", "The inspection returned no valid environment report.",
                          "Check that the configured launch lets the read-only Python probe run and return its report. "
                          "Sign-in prompts, substituted commands or wrappers can interfere with it.",
                          connection=responded, exit_code=exit_code, facts=prerequisites, **context)
    report = {key: facts[key] for key in ("platform", "machine", "executables", "interpreters", "cann") if key in facts}
    report.update(prerequisites)
    if "cann" in report:
        report["cann"] = _inventory(report["cann"])
    if not interpreters:
        raise ToolProblem("interpreter_unavailable", "The report lists no selectable Python 3 interpreter.",
                          check_python, connection=responded, exit_code=exit_code, facts=report, **context)
    return report


def _inspection(target, checks, cancel):
    """Keep partial evidence separate from a completed host inspection."""
    kind = target["type"]
    try:
        facts = _inspect(target, *checks, cancel)
    except ToolProblem as problem:
        details = problem.details
        facts = details.pop("facts", None)
        details["checks"] = inspection_checks(kind, result=details, facts=facts, reason=problem.code)
        if details.get("connection") != "responded" and not facts:
            raise
        return facts or {}, {**details, "partial": True, "code": problem.code, "limitation": str(problem),
                             "next_step": problem.next_step}
    return facts, {"connection": "verified", "checks": inspection_checks(kind, facts=facts)}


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
    if target.get("stage_launcher") and (project is None or target.get("env", {}) != project.target.get("env", {})):
        # Values supplied to a wrapper were not checked against a direct host probe.
        return False
    if target["type"] == "local":
        original = project.target if project is not None and project.target["type"] == "local" else {}
        return (target.get("stage_launcher") == original.get("stage_launcher")
                and (not target.get("packages") or original.get("packages") == target["packages"]))
    if project is None:
        return False
    original = project.target
    if target["type"] != "ssh" or original["type"] != "ssh":
        return original == {key: value for key, value in target.items() if key not in _FROZEN_METADATA}
    # A probe can pin an unpinned alias, but cannot replace a pinned route.
    if original.get("route_digest", target.get("route_digest")) != target.get("route_digest"):
        return False

    def execution(settings):
        # _bind_environment validates values for project-declared variables against the probe.
        facts = {"product", "arch", "cann_version", "sdk_observations", "route_digest", "env"} | _FROZEN_METADATA
        env = {k: v for k, v in settings.get("env", {}).items()
               if k not in project.bindings or k in original.get("env", {})}
        return {k: v for k, v in settings.items() if k not in facts}, env

    return execution(original) == execution(target)


class Environments:
    def __init__(self, store, evaluator=None):
        self.store = store
        self.evaluator = evaluator
        self.methods = EnvironmentMethods(self)

    def configured_target(self, key, *, include_inactive=False, db=None):
        if key == "local":
            return {"type": "local", "name": "本机"}
        if not isinstance(key, str) or not key.startswith("saved:"):
            return None
        return next((row for row in self.store.get_setting("targets", [], db=db)
                     if row["id"] == key[6:] and (include_inactive or row.get("active") is not False)), None)

    def observation(self, key):
        return self.store.get_setting(OBSERVATIONS, {}).get(key)

    def _record(self, key, original, target, facts=None, problem=None, origin=None, report=None):
        report = report or {}
        record = {"id": new_id(), "observed_at": now(), "scope": "host_probe", "target_digest": digest(execution_settings(target)),
                  "configuration_digest": digest(execution_settings(original)),
                  "connection": report.get("connection", "unconfirmed" if problem else "verified"),
                  "checks": report.get("checks") or inspection_checks(target["type"], facts=facts, reason=problem),
                  "code": problem or report.get("code"),
                  "resource": {name: target[name] for name in ("type", "observed_resource_id", "resource_id", "host") if name in target},
                  "facts": facts or {}, "origin": origin}
        with self.store.transaction() as db:
            current = self.configured_target(key, db=db)
            if key.startswith("saved:") and (current is None or execution_settings(current) != execution_settings(original)):
                raise ActionConflict("The execution target changed while it was being inspected.")
            records = self.store.get_setting(OBSERVATIONS, {}, db=db)
            records[key] = record
            self.store.set_setting(OBSERVATIONS, records, db=db)
        return record

    def successful_probe(self, key, receipt_id, *, origin=None, record=None):
        captured = record is not None
        record = record if captured else self.observation(key)
        if (not record or record["id"] != receipt_id or record["connection"] != "verified"
                or not captured and not _fresh(record) or origin is not None and origin != record.get("origin")):
            raise ValueError("Inspect this target successfully and use that inspection receipt.")
        target = self._resolve(key)
        if record["target_digest"] != digest(execution_settings(target)):
            raise ActionConflict("The inspected environment has changed.")
        return target, record

    def summary(self, key, original, *, frozen=False):
        record = self.observation(key)
        if record and not frozen and record["configuration_digest"] != digest(execution_settings(original)):
            record = None
        if record and frozen:
            # The same registry ID can be reconfigured after a ticket was granted.
            inspected = original.get("inspection_target_digest") or digest(execution_settings(original))
            if (record["target_digest"] != inspected or any(record["resource"].get(field) != original.get(field)
                    for field in ("type", "resource_id", "observed_resource_id", "host"))):
                record = None
        target = {**original, **(record["resource"] if record else {})}
        occupancy = self.evaluator.resource_status(target) if self.evaluator else "unknown"
        if occupancy == "no_workspace_run" and target["type"] != "local" and not target.get("resource_id") and not record:
            occupancy = "unknown"
        row = {"id": key.removeprefix("saved:"), "target_id": key, "name": original.get("name") or key,
               "type": original["type"], "active": original.get("active") is not False,
               "observed_at": record["observed_at"] if record else None,
               "connection": record["connection"] if _fresh(record) else "stale" if record else "unconfirmed",
               "capabilities": _capabilities(record["facts"]) if record else [],
               "busy": occupancy == "in_use", "occupancy": occupancy, "occupancy_checked_at": now()}
        if record:
            row["checks"] = record.get("checks") or inspection_checks(target["type"], facts=record.get("facts"))
            if record.get("code"):
                row["inspection_code"] = record["code"]
        if not frozen and (method := self.methods.for_target(key, original)):
            row["method_version"] = method["version"]
        return row

    def list_configured(self):
        targets = self.store.get_setting("targets", [])
        return [self.summary("local", self.configured_target("local")),
                *(self.summary("saved:" + item["id"], item) for item in targets)]

    def details(self, identifier):
        key = method_target_id(identifier)
        target = self.configured_target(key, include_inactive=True)
        if not target:
            raise FileNotFoundError("Target not found")
        shown = {"id", "name", "active", "type", "host", "python", "resource_id", "command", "stage_launcher", "packages"}
        config = {name: value for name, value in target.items() if name in shown}
        if target.get("env"):
            config["environment_keys"] = sorted(target["env"])
        return {"target": self.summary(key, target), "configuration": config,
                "method": self.methods.for_target(key, {**target, "active": True})}

    def ticket_summary(self, ticket):
        target = ticket.get("spec", {}).get("execution_grant", {}).get("contract", {}).get("target")
        if not target:
            return None
        selection = ticket["spec"].get("environment") or {}
        key = selection.get("target_id") or target.get("environment_id") or (
            "local" if target["type"] == "local" else "ticket")
        current = self.configured_target(key, include_inactive=True)
        name = current.get("name") if current else None
        summary = self.summary(key, {**target, "name": name or ("本机" if key == "local" else "本单执行环境"),
                                     "active": bool(current) and current.get("active") is not False}, frozen=True)
        if target.get("method_version") is not None:
            summary["method_version"] = target["method_version"]
        return summary

    def read_method(self, key, *, frozen=None):
        configured = self.configured_target(key)
        if frozen is not None and (frozen.get("environment_id") != key or not frozen.get("method_version")):
            raise PermissionError("This ticket has no approved method version for the requested target.")
        method = self.methods.for_target(key, configured, version=frozen.get("method_version") if frozen else None,
                                         method_digest=frozen.get("method_digest") if frozen else None)
        if not method:
            raise ToolProblem("method_unavailable", "The environment method is unavailable, disabled or changed.",
                              "Use a current method ID bound to this ticket." if frozen is not None else
                              "Call read_environment_method without arguments for available target IDs.",
                              execution_state="not_run")
        return {"target_id": key, **method}

    def _targets(self, key=None):
        if key in (None, "local"):
            yield "local", {"type": "local"}, {"source": "local", "authorization": "workspace"}
        if key == "local":
            return
        for item in self.store.get_setting("targets", []):
            identifier = "saved:" + item["id"]
            if (key in (None, identifier) and item.get("type") in {"local", "ssh", "custom"}
                    and item.get("active") is not False):
                yield identifier, item, {"source": "saved", "name": item.get("name"), "authorization": "workspace"}
        yield from _discovered(key)

    def _resolve(self, key, *, candidate_grant=None):
        matched = [(item, hint) for identifier, item, hint in self._targets(key) if identifier == key]
        context = {"phase": "target_selection", "connection": "not_attempted", "execution_state": "not_run"}
        if not matched:
            raise ToolProblem("target_not_found", "Target unavailable in the current candidate list.",
                              "List candidates again. The list is not exhaustive. If the intended target is absent, "
                              "check or configure its authorized connection in this workspace.", **context)
        if len(matched) > 1:
            raise ToolProblem("ambiguous_target", "Multiple candidates match the selected target ID.",
                              "List candidates again and use a unique ID. Ask which destination to use if it remains ambiguous.",
                              matches=len(matched), **context)
        target, hint = matched[0]
        if hint.get("authorization") == "unconfirmed" and candidate_grant is not None:
            approved = candidate_grant()
            if approved is not None:
                if (target["type"] != "ssh" or approved.get("type") != "ssh"
                        or approved.get("host") != target.get("host")):
                    raise ToolProblem("remote_inspection_requires_authority", "No approved route for this candidate.",
                                      "An authorized destination or permission for this connection is required.",
                                      **context)
                # Carry the actual route pin through resolution, before contacting the host.
                if approved.get("route_digest"):
                    target = {**target, "route_digest": approved["route_digest"]}
                if approved.get("stage_launcher"):
                    target = {**target, "stage_launcher": approved["stage_launcher"]}
        return self._resolve_execution(target)

    @staticmethod
    def _resolve_execution(target):
        context = {"connection": "not_attempted", "execution_state": "not_run"}
        if target["type"] == "ssh":
            context = {**context, "phase": "route_resolution", "target_type": "ssh"}
            host = target.get("host")
            if not isinstance(host, str) or not re.fullmatch(r"[\w][\w.@:-]*", host, flags=re.ASCII):
                raise ToolProblem("invalid_ssh_destination", "The configured SSH destination has an invalid format.",
                                  "Correct the selected target in the workspace connection settings, then inspect it again.",
                                  **context)
            try:
                resolved = ssh_route(host)
            except subprocess.TimeoutExpired:
                raise ToolProblem("ssh_route_timed_out", "OpenSSH did not resolve the route within the time limit.",
                                  "Check the selected route's OpenSSH configuration, then inspect the same target again.",
                                  **context) from None
            except FileNotFoundError:
                raise ToolProblem("ssh_client_unavailable", "The workspace could not start its OpenSSH client.",
                                  "Check that OpenSSH is available to the workspace process, then retry the inspection.",
                                  **context) from None
            except OSError:
                raise ToolProblem("ssh_route_unavailable", "OpenSSH could not resolve the selected route.",
                                  "Check the existing authorized connection and its OpenSSH configuration. "
                                  "List candidates again if the route changed.", **context) from None
            if target.get("route_digest") and target["route_digest"] != resolved:
                raise ToolProblem("ssh_route_changed", "The current route differs from the saved destination.",
                                  "Confirm the new destination before saving and inspecting it. "
                                  "The original target's settings have not been sent.", **context)
            target = {**target, "route_digest": str(resolved)}
            if resource := getattr(resolved, "resource", None):
                target["observed_resource_id"] = resource
        if target.get("method_script"):
            try:
                verify_launcher_artifact(target)
            except (OSError, ValueError) as error:
                raise ToolProblem("launcher_changed", str(error),
                                  "Verify the launcher against its approved digest before reuse.", **context) from None
        return target

    @staticmethod
    def _checks(executables, modules):
        try:
            return parse_request(json.dumps({"executables": executables, "modules": modules}))
        except (TypeError, ValueError):
            raise ToolProblem("invalid_probe_request", "The requested executable or module checks are invalid.",
                              "Use at most 16 executable names and 12 Python module names. "
                              "Do not pass commands or paths.", phase="request_validation",
                              connection="not_attempted", execution_state="not_run",
                              checks=inspection_checks("unknown")) from None

    def probe_bound(self, target, key, target_id=None, executables=(), modules=(), *, cancel=None):
        """Inspect only the ticket's frozen destination. Do not refresh the chat's candidate cache."""
        checks = self._checks(executables, modules)
        if target_id is None or target_id == "":
            if any(checks):
                raise ToolProblem("probe_target_required", "Executable and module checks need this ticket's target_id.",
                                  "Call without arguments to list the destination, then pass its target_id to inspect it.",
                                  phase="request_validation", connection="not_attempted", execution_state="not_run")
            return {"targets": [{"id": key, "type": target["type"]}], "scope": "this_ticket",
                    "authorization": "ticket", "discovery": {"exhaustive": False, "remote_contacted": False}}
        if target_id != key:
            raise ToolProblem("unbound_target", "This destination is outside the ticket's approved scope.",
                              "Omit target_id to list this ticket's destination. A change needs authorization.",
                              execution_state="not_run", connection="not_attempted")
        if target["type"] not in {"ssh", "local"} or target.get("stage_launcher"):
            raise ToolProblem("wrapped_target", "A direct Python inspection would bypass the approved launcher.",
                              "Only the authorized launcher can represent this execution environment.",
                              checks=inspection_checks(target["type"], reason="wrapped_target"),
                              execution_state="not_run", connection="not_attempted")
        if target["type"] == "ssh" and target.get("route_digest"):
            try:
                unchanged = ssh_route(target["host"]) == target["route_digest"]
            except (OSError, subprocess.SubprocessError):
                unchanged = False
            if not unchanged:
                raise ToolProblem("unverified_route", "The approved route could not be confirmed.",
                                  "Check the original connection and confirm any changes before retrying.",
                                  execution_state="not_run", connection="not_attempted")
        facts, report = _inspection(target, checks, cancel)
        return {"target_id": key, "scope": "this_ticket", "source": "host_probe", "observed_at": now(),
                **facts, **report}

    def probe(self, target_id=None, executables=(), modules=(), *, cancel=None, origin=None, candidate_grant=None):
        executables, modules = self._checks(executables, modules)
        if target_id is None or target_id == "":
            targets = []
            for key, item, hint in self._targets():
                compact = self.summary(key, item)
                fields = ("connection", "capabilities", "occupancy", "busy", "observed_at", "method_version",
                          "inspection_code")
                targets.append({"id": key, "type": item["type"], **hint,
                                **{name: compact[name] for name in fields if name in compact and compact[name] is not None}})
            return {"executables": {name: bool(shutil.which(name)) for name in executables},
                    "targets": targets,
                    **({"saved_hints": hints} if (hints := self.methods.hints()) else {}),
                    "discovery": {"exhaustive": False, "remote_contacted": False,
                                  "executables_scope": "local", "observed_at": now()}}
        original = self.configured_target(target_id)
        try:
            target = self._resolve(target_id, candidate_grant=candidate_grant)
        except ToolProblem as problem:
            kind = (original or {}).get("type") or problem.details.get("target_type", "unknown")
            problem.details.setdefault("checks", inspection_checks(kind, reason=problem.code))
            if original:
                self._record(target_id, original, original, problem=problem.code, origin=origin, report=problem.details)
            raise
        original = original or {key: value for key, value in target.items() if key not in
                                 {"route_digest", "observed_resource_id"}}
        if target["type"] == "custom" or target.get("stage_launcher"):
            return {"target_id": target_id, "connection": "unconfirmed", "scope": "custom_launcher",
                    "ticket_options": {"environment": {"target_id": target_id}},
                    "source": "configuration", "inspection": "not_run",
                    "checks": inspection_checks(target["type"], reason="wrapped_target"),
                    "limitation": "The built-in host inspection would bypass this launcher."}
        try:
            facts, report = _inspection(target, (executables, modules), cancel)
        except ToolProblem as problem:
            self._record(target_id, original, target, problem=problem.code, origin=origin, report=problem.details)
            raise
        observation = self._record(target_id, original, target, facts, origin=origin, report=report)
        return {"target_id": target_id, "source": "host_probe", **facts, **report,
                "receipt_id": observation["id"], "observed_at": observation["observed_at"],
                **({} if report.get("partial") else {"ticket_options": {"environment": {"target_id": target_id}}})}

    @staticmethod
    def _project_settings(saved):
        # Verification may add route facts after the project was linked.
        # Compare those to the resolved route separately from editable settings.
        settings = execution_settings(saved)
        if settings["type"] == "ssh":
            settings.pop("route_digest", None)
            settings.pop("observed_resource_id", None)
        return digest(settings)

    def link_project(self, project_id, root, target, saved, *, db):
        # A project may have the same endpoint as several registry entries.
        # Preserve only an explicit choice, outside the project's source tree.
        self.store.set_setting("environment.project:" + project_id, {
            "target_id": method_target_id(saved["id"]), "settings": self._project_settings(saved),
            "project_target": digest([str(root), target])}, db=db)

    def _default_target(self, contract, project_id, frozen):
        target = {k: v for k, v in contract.target.items() if k not in _FROZEN_METADATA}
        if target["type"] == "ssh" or target.get("method_script"):
            target = self._resolve_execution(target)
        if frozen is not None:
            # During revalidation retain the original grant's method references.
            # Reads still require that exact version to be enabled and intact.
            return {**target, **{k: frozen[k] for k in _FROZEN_METADATA - {"observed_resource_id"} if k in frozen}}
        link = self.store.get_setting("environment.project:" + project_id) if project_id else None
        if not link or link["project_target"] != digest([str(contract.root), contract.target]):
            return target
        key = link["target_id"]
        saved = self.configured_target(key)
        if (not saved or self._project_settings(saved) != link["settings"]
                or any(saved[field] != target.get(field) for field in ("route_digest", "observed_resource_id")
                       if field in saved)):
            raise ToolProblem("bound_target_changed", "The project's bound environment is unavailable or changed.",
                              "Select another ticket environment or review the project's binding.",
                              execution_state="not_run")
        inspected = {**saved, **{k: target[k] for k in ("route_digest", "observed_resource_id") if k in target}}
        target.update(environment_id=key, inspection_target_digest=digest(execution_settings(inspected)))
        if method := self.methods.for_target(key, saved):
            target.update(method_version=method["version"], method_digest=method["digest"])
        return target

    def bind(self, contract, selection, *, project_id=None, frozen=None):
        if selection is None:
            if any(not contract.target.get("env", {}).get(key) for key in contract.bindings):
                raise ToolProblem("probe_required", "Probe the target before binding project variables.",
                                  "Call probe_environment with the selected ID, then pass options.environment.target_id.")
            target = self._default_target(contract, project_id, frozen)
            if target == contract.target:
                return contract
            return ProjectContract.from_dict({**contract.as_dict(), "target": target})
        if not isinstance(selection, dict) or set(selection) - {"target_id", "python", "env", "packages", "stage_launcher"}:
            raise ValueError("Use environment {target_id, python?, env?, packages?, stage_launcher?}")
        key = selection.get("target_id")
        target = self._resolve(key)
        configured = self.configured_target(key)
        # Inherit a project launcher only on its original route. A host
        # interpreter is not a prerequisite for a wrapper to start.
        original = {k: v for k, v in contract.target.items() if k not in _FROZEN_METADATA}
        same_endpoint = (original["type"] == target["type"] and
                         (key == "local" or target["type"] == "custom" and original.get("command") == target.get("command")
                          or target["type"] == "ssh" and original.get("host") == target["host"]
                          and original.get("route_digest", target["route_digest"]) == target["route_digest"]))
        wrapped = selection.get("stage_launcher") or same_endpoint and original.get("stage_launcher")
        needs_probe = (target["type"] != "custom" and not target.get("stage_launcher")
                       and (not wrapped or selection.get("python") is not None))
        inspected = digest(execution_settings(target))
        # A check of our Python inspector is not a prerequisite for a shell
        # workload. Explicit interpreter, package and SDK choices still need facts.
        packages = selection.get("packages", target.get("packages") or (same_endpoint and original.get("packages")))
        command_only = (target["type"] == "ssh" and selection.get("python") is None
                        and not packages and not contract.bindings)
        facts = self._binding_facts(key, configured, inspected, command_only=command_only) if needs_probe else {}
        python = selection.get("python")
        if python is not None and python not in [p["path"] for p in facts.get("interpreters", ())]:
            raise ToolProblem("interpreter_unavailable", "Select a Python interpreter observed on this target",
                              "Use an exact path from the probe or omit python to use the target default.",
                              choices=[p["path"] for p in facts.get("interpreters", ())])
        # Re-selecting the same endpoint must not drop the project's settings.
        # A change of destination must never forward the old host's paths or secrets.
        if same_endpoint:
            target = {**original, **target, "env": {**original.get("env", {}), **target.get("env", {})}}
        target = {k: v for k, v in target.items() if k not in _TARGET_METADATA}
        target.update(environment_id=key, inspection_target_digest=inspected)
        if method := self.methods.for_target(key, configured):
            target.update(method_version=method["version"], method_digest=method["digest"])
        if "stage_launcher" in selection:
            if "stage_launcher" in target:
                ProjectContract.from_dict({**contract.as_dict(), "target": target})
            target["stage_launcher"] = selection["stage_launcher"]
        if python:
            target["python"] = python
        if "env" in selection:
            if not isinstance(selection["env"], dict):
                raise ValueError("environment.env must map names to values")
            target["env"] = {**target.get("env", {}), **selection["env"]}
        if "packages" in selection:
            target["packages"] = selection["packages"]
        if needs_probe:
            _bind_environment(contract, target, _inventory(facts.get("cann")))
        elif any(not target.get("env", {}).get(key) for key in contract.bindings):
            raise ToolProblem("missing_environment_fact", "This launcher has unfilled project environment bindings.",
                              "Use an approved stage observation and set this ticket's required variables.")
        return ProjectContract.from_dict({**contract.as_dict(), "target": target})

    def _binding_facts(self, key, configured, inspected, *, command_only=False):
        record = self.observation(key)
        retry = "Call probe_environment with this exact target_id and check the returned destination."
        details = {"target_id": key, "execution_state": "not_run"}
        if record is None:
            raise ToolProblem("probe_required", "Probe this target before binding. No inspection receipt exists.", retry,
                              inspection_status="missing", **details)
        details.update(receipt_id=record["id"], observed_at=record["observed_at"])
        configuration_changed = (configured is not None
                                 and record["configuration_digest"] != digest(execution_settings(configured)))
        route_changed = record["connection"] != "not_attempted" and record["target_digest"] != inspected
        if configuration_changed or route_changed:
            raise ToolProblem("probe_required", "The target configuration or route changed after inspection.",
                              "Confirm the current destination, then inspect that target again.",
                              inspection_status="changed", **details)
        if not _fresh(record):
            raise ToolProblem("probe_required", "Probe this target again. The last inspection receipt expired.", retry,
                              inspection_status="expired", **details)
        if record["connection"] == "verified":
            return record["facts"]

        checks = record.get("checks", {})
        if (command_only and record["connection"] == "responded" and record.get("code") == "interpreter_unavailable"
                and all(checks.get(name, {}).get("state") == "verified" for name in ("connection", "command"))):
            return record.get("facts") or {}
        details.update(connection=record["connection"], inspection_code=record.get("code"), checks=checks)
        if record["connection"] == "responded" or checks.get("command", {}).get("state") == "verified":
            code = record.get("code") or "probe_incomplete"
            raise ToolProblem(code, "The command answered, but built-in inspection did not establish a usable Python.",
                              "Fix the target's Python configuration before reprobing, or use an approved launch route.",
                              inspection_status="partial", available={
                                  "python": "Set options.environment.python to an exact path from a successful inspection.",
                                  "custom_target": "Select an existing configured custom launcher by target_id.",
                                  "saved_method": "Use read_environment_method to look up saved launch methods.",
                                  "stage_launcher": "Use an authorized options.environment.stage_launcher with {argv}.",
                              }, **details)
        raise ToolProblem("probe_required", "The last inspection did not establish a usable connection and Python.",
                          "Resolve the last inspection error before retrying the same target.",
                          inspection_status="incomplete", **details)
