"""Brief, actionable failures shared by tool calls, ticket summaries and research."""

import re
from itertools import islice

from .history import model_log


_EXECUTION_TARGETS = ("local", "ssh", "custom")
_EXECUTION_PHASES = ("resolve", "create_workspace", "upload", "prepare", "create_stage", "run_stage",
                     "read_report", "retrieve", "cleanup", "validate")
_STAGE_PHASES = ("create_stage", "run_stage", "read_report")


class ToolProblem(ValueError):
    """An operation knows what can be corrected without expanding its authority."""

    def __init__(self, code, error, next_step, **details):
        super().__init__(error)
        if code == "outside_grant":
            details.setdefault("execution_state", "not_run")
            details.setdefault("requestable", True)
        self.code = code
        self.next_step = next_step
        self.details = details

    def as_exception(self, exception_type):
        """Keep an existing exception contract while giving tools a structured receipt."""
        error = exception_type(str(self))
        error.tool_problem = self
        return error


def invalid_tool_receipt(problem, argument_help=""):
    if problem is None:
        return {"code": "invalid_tool_call", "error": "Another call has invalid arguments. No calls in this group were run.",
                "execution_state": "not_run", "next_step": "Inspect the other receipts and resubmit this call only if still needed."}
    if isinstance(problem, str):
        problem = {"error": problem}
    error = _receipt_text(problem["error"], None, 360)
    help_text = brief(argument_help, limit=180)
    explanation = ". ".join(text.rstrip(".") for text in (error, help_text) if text)
    return {**problem, "code": "invalid_tool_call", "error": explanation + ". No calls in this group were run.",
            "execution_state": "not_run", "next_step": "Correct this call before resubmitting it."}


def _receipt_text(value, redact, limit):
    text = redact(str(value)) if redact else str(value)
    # Host paths, secrets and raw console output are not correction parameters.
    text = re.sub(r"-----BEGIN [^-\r\n]+-----[\s\S]*", "[credential omitted]", text)
    text = re.sub(r"(?i)\bBearer\s+[^\s,;\"']+", "Bearer [redacted]", text)
    path_start = r"(?:[a-z]:[\\/]|\\\\|/(?!/))"
    text = re.sub(rf"""(?i)(["'`]){path_start}[^\r\n"'`]+\1""", "[path omitted]", text)
    path_part = r"[^\s\x22\x27`,;:)\]}]+"
    text = re.sub(rf"(?i)(?<![\w/]){path_start}{path_part}(?: {path_part}[\\/]{path_part})*", "[path omitted]", text)
    return brief(text, limit=limit)


def _receipt_details(details, redact, remaining, depth=0):
    if next(remaining, None) is None:
        return None
    if isinstance(details, str):
        return _receipt_text(details, redact, 150)
    if type(details) in (bool, int, float, type(None)):
        return details
    if depth >= 5:
        return None
    if isinstance(details, dict):
        return {key: _receipt_details(item, redact, remaining, depth + 1) for key, item in islice(details.items(), 12)
                if isinstance(key, str) and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,63}", key)
                and not re.search(r"(?i)(token|password|secret|api_?key|private_?key|authorization|credential|^env$|^headers$)", key)
                and (redact is None or redact(key) == key)}
    if isinstance(details, (tuple, list)):
        return [_receipt_details(item, redact, remaining, depth + 1) for item in details[:12]]
    return None


def _semantic_fields(text, properties):
    # A plain exception may mention an argument but does not prove a specific constraint.
    return [{"kind": "related_field", "field": f"arguments.{name}"} for name in properties
            if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I)][:4]


def _omit_supplied_text(message, arguments):
    pending = [arguments]
    for _ in range(64):
        if not pending:
            break
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(islice(value.values(), 24))
        elif isinstance(value, (tuple, list)):
            pending.extend(value[:24])
        elif isinstance(value, str) and len(value) >= 5:
            message = message.replace(value, "[value omitted]")
    return message


def tool_failure(error, *, redact=None, properties=(), argument_help="", arguments=None, check_effect=False):
    supplied = getattr(error, "tool_problem", None)
    if isinstance(supplied, ToolProblem):
        error = supplied
    execution_state = "unknown"
    next_step = argument_help or "Adjust the arguments using the diagnostic and the tool's declared parameters."
    if isinstance(error, ToolProblem):
        failure = _receipt_details(error.details, redact, iter(range(48)))
        execution_state = error.details.get("execution_state", "unknown")
        if execution_state not in ("not_run", "applied"):
            execution_state = "unknown"
        if error.next_step:
            next_step = error.next_step
        message, code = str(error), error.code
    elif isinstance(error, OSError):
        failure = {}
        if isinstance(error, (FileNotFoundError, IsADirectoryError, NotADirectoryError)):
            code, message = "path_unavailable", "The referenced path is missing or has the wrong type."
            next_step = "List the parent directory and use the returned relative path and file type."
        elif isinstance(error, PermissionError):
            code, message = "permission_denied", "The operation did not have the required access."
            next_step = "Check the authorized scope. Request approval if the required access is outside it."
        else:
            code, message = "io_error", "The operation encountered an I/O failure."
    elif isinstance(error, KeyError):
        failure, code, message = {}, "unknown_reference", "Unknown key or reference."
        if error.args == ("History locator is outside authorized scopes",):
            message = "History locator is outside authorized scopes. Use a locator from this conversation."
        next_step = "Use an exact key or ID returned in this project or ticket."
    else:
        failure = {}
        if isinstance(error, (ValueError, TypeError)):
            code, message = "invalid_input", str(error)
        else:
            code, message = "unavailable", "The operation could not complete."
    if arguments and isinstance(error, (ValueError, TypeError)):
        message = _omit_supplied_text(message, arguments)
    message = _receipt_text(message, redact, 320) or "The operation could not complete."
    next_step = _receipt_text(next_step, redact, 192)
    if "argument_issues" not in failure and (issues := _semantic_fields(message + " " + next_step, properties)):
        failure["argument_issues"] = issues
    if check_effect and execution_state != "not_run":
        failure["retry"] = "Check the original receipt or current state before repeating an operation with side effects."
    return {**failure, "error": message, "code": code, "next_step": next_step, "execution_state": execution_state}


def brief(text, *, redact=None, limit=700):
    text = str(text)
    if redact is not None:
        text = redact(text)
    text = re.sub(r"""(?i)\b(authorization|api[_-]?key|token|password|secret)(["']?\s*[=:]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|(?:bearer\s+)?[^\s"',;]+)""",
                  r"\1\2[redacted]", text)
    text = re.sub(r"(?i)https?://\S+", "[url]", text)
    text = " ".join(model_log(text).split())
    if len(text) <= limit:
        return text
    head = min(295, limit - 5)
    tail = limit - head - 5
    return text[:head] + " ... " + (text[-tail:] if tail else "")


def _execution_summary(execution, redact):
    if not isinstance(execution, dict):
        return {}
    target, phase = execution.get("target"), execution.get("phase")
    if target not in _EXECUTION_TARGETS or phase not in _EXECUTION_PHASES:
        return {}
    result = {"target": target, "phase": phase}
    if phase in _STAGE_PHASES and isinstance(execution.get("stage"), str) and execution["stage"]:
        result["stage"] = execution["stage"]
    for key, expected_type in (("exit_code", int), ("timed_out", bool)):
        if type(execution.get(key)) is expected_type:
            result[key] = execution[key]
    if isinstance(execution.get("error"), str) and execution["error"].strip():
        result["error"] = brief(execution["error"], redact=redact)
    return result


def run_diagnostic(run, *, include_stderr=False, redact=None, reader="read_run"):
    """Expose failure location and next steps. Large logs stay behind explicit artifact reads."""
    evidence = run["evidence"]
    status = run["status"]
    issues = evidence.get("measurement_issues")
    if status == "running" or (evidence.get("verified") and not issues):
        return None
    if evidence.get("probe") and status == "stages_passed" and not evidence.get("report_error"):
        return None
    result = {"code": status, "run_id": run["id"]}
    if "failed_side" in evidence:
        result["failed_side"] = evidence["failed_side"]
    setup = evidence.get("preparation") or {}
    stages = evidence.get("stages") or []
    stage = stages[-1] if isinstance(stages, list) and stages else {}
    execution = _execution_summary(evidence.get("execution"), redact)
    stage_name = stage.get("name")
    if execution:
        result["execution"] = execution
        stage_name = execution.get("stage")
        stage = {}
        if stage_name and isinstance(stages, list):
            stage = next((item for item in reversed(stages) if item.get("name") == stage_name), {})
    if stage_name:
        exit_code = execution.get("exit_code")
        if not execution or (execution["phase"] == "run_stage" and exit_code is None):
            exit_code = stage.get("exit_code")
        result.update(stage=stage_name, exit_code=exit_code)
        sample = evidence.get("failed_sample", 1)
        keys = [item["name"] for item in run.get("manifest", {}).get("artifacts", ())
                if item["sample"] == sample and item["stage"] == stage_name]
        if keys:
            result["artifacts"] = [f"{sample}/{stage_name}/{name}" for name in keys[:6]]
    if stage:
        if stage.get("report_excerpt"):
            result["report_excerpt"] = brief(stage["report_excerpt"], redact=redact)
        elif include_stderr and isinstance(stage.get("stdout"), str) and stage["stdout"].strip():
            result["stdout_excerpt"] = brief(stage["stdout"], redact=redact)
        if include_stderr and isinstance(stage.get("stderr"), str) and stage["stderr"].strip():
            result["stderr_excerpt"] = brief(stage["stderr"], redact=redact)
    if setup.get("status") == "failed":
        result["preparation"] = {key: setup[key] for key in ("step", "category", "packages") if key in setup}
        if setup.get("attempts"):
            result["preparation"]["attempts"] = [
                {k: step[k] for k in ("source", "step", "category", "status") if k in step}
                for step in setup["attempts"][-4:]]
    reason = execution.get("error") or evidence.get("error") or setup.get("error")
    if status == "cleanup_unknown":
        reason = (evidence.get("error") or (reason if not execution or execution["phase"] == "cleanup" else None)
                  or "The previous process or remote workspace may still be active.")
        step = "Wait for confirmed cleanup of the same resource. Do not retry or change aliases to bypass quarantine."
    elif status in {"protected_changed", "snapshot_changed"} and evidence.get("source_changes"):
        step = ("Keep the source copy unchanged during execution. Write build products to {work_dir} or {stage_dir}. "
                "Changing a frozen command needs a new approval.")
    elif status in {"protected_changed", "snapshot_changed", "stale", "cancelled"}:
        step = "Discard this result. Check the active attempt and local frozen source before starting another run."
    elif setup.get("status") == "failed":
        step = ("Check the failing package and source below. A different interpreter, package list or source "
                "requires a new approved configuration.")
        if execution:
            step += " Bring a configuration change to the main chat for approval."
    elif status == "environment_unavailable":
        if execution:
            step = ("Inspect the failed step. Retry the same source and configuration only for a temporary "
                    "condition. Re-probe a changed target in the main chat before requesting approval for "
                    "target or frozen configuration changes.")
        else:
            step = ("Check the recorded environment and stage failure. Retry the unchanged snapshot only for a "
                    "temporary condition. Re-probe before proposing a changed target or configuration.")
    elif status == "timed_out":
        step = "Check the recorded execution step and remaining time. Retry only if the approved timeout can accommodate this run."
        if execution:
            step += " Take a proposed change to the frozen timeout to the main chat for approval."
    elif evidence.get("report_error"):
        result["code"] = "invalid_stage_report"
        step = (f"Inspect the output with {reader}. Check the expected field, type and destination before editing "
                "the implementation. A frozen checker or mapping change requires fresh approval.")
        if execution and reader == "read_run":
            step += " Take a proposed frozen change to the main chat."
    elif evidence.get("verified") and issues:
        result["code"] = "measurement_incomplete"
        reason = ", ".join(str(item) for item in issues)
        missing = evidence.get("missing_metrics")
        if isinstance(missing, (list, tuple)) and missing:
            result["missing_metrics"] = [_receipt_text(name, redact, 120) for name in missing[:12] if isinstance(name, str)]
            step = (f"Use {reader} to inspect the stage reports. Emit the missing values as finite numbers in the "
                    "metrics object in {result_path}, or in the fields configured by stdout_json.metrics. "
                    "Changes to a frozen checker or mapping require fresh approval.")
        elif "measurement protocol" in reason:
            step = (f"Use {reader}. Follow measurement_protocol and report the matching actual comparison_context.protocol. "
                    "Get fresh approval for frozen checker changes. Retry after fixing the evidence.")
        elif any(term in reason for term in ("comparison context", "comparison_context", "comparison conditions")):
            step = (f"Use {reader}. Report each metric stage's observed comparison_context and align actual run conditions. "
                    "Get fresh approval for frozen checker changes. Retry after fixing the evidence.")
        else:
            step = (f"Inspect the reported metrics and comparison conditions with {reader}. Resolve the listed "
                    "evidence gaps before comparing performance.")
    else:
        if not reason and result.get("exit_code"):
            reason = f"Stage {stage_name} exited with code {result['exit_code']}."
            if not execution and result.get("stderr_excerpt"):
                reason += " " + result["stderr_excerpt"][-550:]
        if not reason and (stage.get("report") or {}).get("verified") is False:
            reason = "The verification stage explicitly reported false."
        step = ("Review the failed reference and its artifacts before changing the candidate."
                if result.get("failed_side") == "reference" else
                f"Inspect the failed stage with {reader} using the exact run_id and artifact. Fix permitted files only.")
        if execution and reader == "read_run" and result.get("failed_side") != "reference":
            if execution["phase"] == "run_stage":
                step += (" If the evidence points to the writable draft, use run_probe on the smallest approved "
                         "stage needed to check the change. Bring frozen configuration changes to the main chat.")
            else:
                step = ("Inspect the recorded execution failure with read_run. Bring required changes to the "
                        "target or frozen execution configuration to the main chat for approval.")
    result.update(error=brief(reason or status, redact=redact), next_step=step)
    return result
