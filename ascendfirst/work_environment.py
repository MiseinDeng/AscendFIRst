"""One-shot diagnostics in a work assignment's frozen execution environment."""

import json
import math
import tarfile
import time

from .actions import ActionOutcome, command_argv
from .environment_methods import contains_secret
from .eval import CleanupUnknown, digest, execution
from .feedback import ToolProblem
from .launch import ExecutionTrace, launch_command, validate_launcher
from .launcher_artifacts import stage_launcher_artifact
from .store import new_id, now


def available(target):
    """A plain host or a legacy shell-text wrapper is not an argv transport."""
    kind = target.get("type")
    if kind == "ssh" and not target.get("route_digest"):
        return False
    launcher = target.get("command") if kind == "custom" else target.get("stage_launcher")
    if launcher is None:
        return kind == "ssh"
    try:
        validate_launcher(launcher)
    except ToolProblem:
        return False
    return kind in {"local", "custom", "ssh"}


def needs_approval(policy, work, target):
    # An argv template (even a saved one) proves neither isolation nor where
    # it runs. A CLI draft grant alone cannot authorize a local host launcher.
    return (policy["mode"] != "unrestricted_turbo" or
            "codex_connection" in work and target.get("type") != "ssh")


def display_command(argv):
    if not command_argv(argv):
        raise ToolProblem("invalid_environment_argv", "Expected an executable and its literal arguments.",
                          "Pass argv as a nonempty array of strings without NUL. Use receipt_id alone for status.",
                          execution_state="not_run")
    return json.dumps(argv, ensure_ascii=False)


def check_input(runtime, argv, reason):
    # The action and its approval are durable. Authentication belongs in the
    # workbench's configured transport, never in reviewable command arguments.
    if any(contains_secret(value) or runtime._redact(value) != value for value in [*argv, reason]):
        raise ToolProblem("private_environment_input", "Credentials cannot be included in a diagnostic request.",
                          "Remove secrets from the arguments and reason. Use the ticket's configured authentication.",
                          execution_state="not_run")


def environment_binding(runtime, target, expected_digest):
    if digest(target) != expected_digest or not available(target):
        raise ToolProblem("environment_unavailable", "No authorized SSH route or argument-array launcher.",
                          "Check the ticket's execution binding. No host command was started.",
                          execution_state="not_run")
    key = target.get("environment_id") or ("local" if target["type"] == "local" else "ticket")
    if target.get("method_version") is not None:
        runtime.environments.read_method(key, frozen=target)
    configured = runtime.environments.configured_target(key) if target.get("environment_id") else None
    name = (configured or {}).get("name") or target.get("host")
    public = {"type": target["type"], "target_id": key,
              "launcher": bool(target.get("stage_launcher") or target["type"] == "custom")}
    if isinstance(name, str) and name.strip():
        public["name"] = runtime._redact(name)
    physical, lock, _ = runtime.evaluator._resource_paths(target)
    return {"execution_target": public, "environment_resource": {"key": lock.stem, "shared": bool(physical)}}


def run_bound(runtime, action, directory, timeout, cancel):
    """Use the evaluation transport and physical lock, without creating an evaluation."""
    evaluator = runtime.evaluator
    args, binding = action["params"], action["bindings"]
    work = binding["work"]
    ticket_id = work["ticket_id"]
    deadline = time.time() + timeout if timeout is not None else math.inf
    receipt = {"execution_location": "ticket_environment", "workspace": "fresh", "started": False}
    started = False
    trace = ExecutionTrace(binding["execution_target"]["type"])

    def stopped():
        return time.time() >= deadline or cancel()

    try:
        contract = evaluator.contract(ticket_id)
        target = contract.target
        trace.begin("resource")
        with evaluator._resource(contract, stopped) as (_, marker):
            trace.begin("resolve")
            # Waiting for another workload may outlive a route, grant or connection.
            if stopped():
                raise InterruptedError("Command deadline or authorization expired while waiting.")
            runtime._control_binding("resume_ticket", ticket_id)
            # The copy was already frozen before waiting. A subsequent edit in
            # the live draft must neither leak into it nor invalidate its receipt.
            current = environment_binding(runtime, target, binding["ticket_target_digest"])
            if any(binding[k] != value for k, value in current.items()) or stopped():
                raise PermissionError("The ticket environment changed before execution.")
            remote = target["type"] == "ssh"
            record = {"kind": "environment_command", "ticket_id": ticket_id, "command_id": action["id"],
                      "receipt_id": new_id(), "status": "unknown", "at": now()}
            if remote:
                record["workspace_prefix"] = f"/tmp/ascendfirst-{record['receipt_id']}."

            def mark_dispatch():
                # Only a dispatch may have side effects. Queued work is safe to
                # reconsider after a restart, even if the pool accepted it.
                if not runtime.store.write("""UPDATE actions SET receipt=json_set(
                        coalesce(receipt,'{}'),'$.environment_dispatch',?)
                        WHERE id=? AND status='running'""", (record["receipt_id"], action["id"])):
                    raise InterruptedError("The command was withdrawn before dispatch.")

            def launcher_state(status, reason):
                nonlocal started
                trace.cleanup = {"status": status, "reason": reason}
                if status == "unknown":
                    evaluator._write_launcher_record(marker, {**record, "reason": reason})
                    if not started:
                        mark_dispatch()
                        started = True

            # Do not leave a resource reusable after a process crash during a launch.
            if remote:
                evaluator._write_launcher_record(marker, record)
            try:
                with execution(contract, directory, stopped, deadline, trace,
                               diagnostic_id=record["receipt_id"]) as (paths, invoke, _):
                    trace.begin("launch")
                    if stopped():
                        raise InterruptedError("Command deadline or authorization expired before launch.")
                    command = launch_command(target, args["environment_argv"], paths)
                    with stage_launcher_artifact(target, command, directory) as staged:
                        options = {} if remote else {"launcher_state": launcher_state}
                        if remote:
                            mark_dispatch()
                            started = True
                        result = invoke(staged, deadline - time.time(), output_limit=256 * 1024, **options)
                        started = result.get("started", True)
                        receipt.update(result)
                        if receipt.get("cleanup_mode") == "ssh_not_started":
                            started = False
                            receipt.update(code="remote_not_started", phase="launch",
                                           error="The SSH host could not start a supervised command.",
                                           next_step="Check stderr for the missing capability or resource conflict.")
                        trace.observe(receipt)
            finally:
                cleanup = trace.cleanup or {}
                if cleanup.get("status") in {"confirmed", "not_started"}:
                    marker.unlink(missing_ok=True)
                if marker.is_file():
                    receipt["cleanup"] = {"status": "unknown", "receipt_id": record["receipt_id"]}
                elif cleanup:
                    receipt["cleanup"] = {"status": cleanup["status"]}
                if cleanup.get("status") == "not_started":
                    started = False
                elif cleanup.get("status") == "unknown" and not remote:
                    started = True
    except (OSError, ValueError, OverflowError, tarfile.TarError, CleanupUnknown) as error:
        receipt.update(error=runtime._redact(str(error)), phase=(trace.failure or trace.current)["phase"])
        if isinstance(error, CleanupUnknown):
            receipt["code"] = "cleanup_unknown"
        elif isinstance(error, ToolProblem):
            receipt.update(code=error.code, next_step=error.next_step)
        elif isinstance(error, InterruptedError):
            receipt["code"] = "interrupted"
    receipt["started"] = started
    for field in ("stdout", "stderr", "cleanup_error"):
        if field in receipt:
            receipt[field] = runtime._redact(receipt[field])
    if receipt.get("cleanup", {}).get("status") == "unknown" or receipt.get("code") == "cleanup_unknown":
        receipt.update(code="cleanup_unknown", next_step="Verify the outstanding job and its cleanup before reusing this resource.")
    if not started:
        return ActionOutcome("failed", receipt)
    if (receipt.get("timed_out") and receipt.get("cleanup_mode") == "ssh_process_group"
            and receipt.get("cleanup", {}).get("status") == "confirmed"):
        receipt.update(code="command_timed_out", error="The command timed out and its process group was stopped.")
        return ActionOutcome("failed", receipt)
    if (receipt.get("error") or receipt.get("code") == "cleanup_unknown" or receipt.get("timed_out")
            or receipt.get("cancelled") or receipt.get("cleanup_error")):
        return ActionOutcome("unknown", receipt)
    return ActionOutcome("succeeded" if receipt.get("exit_code") == 0 else "failed", receipt)
