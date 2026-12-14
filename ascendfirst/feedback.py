"""Brief, actionable failures shared by tool calls, ticket summaries and research."""

import re

from .history import model_log


class ToolProblem(ValueError):
    """An operation knows what can be corrected without expanding its authority."""

    def __init__(self, code, error, next_step, **details):
        super().__init__(error)
        self.code = code
        self.next_step = next_step
        self.details = details


def tool_failure(error):
    if isinstance(error, ToolProblem):
        return {"error": str(error), "code": error.code, "next_step": error.next_step, **error.details}
    if isinstance(error, OSError):
        message = error.strerror or (type(error).__name__ if error.filename else str(error))
        if isinstance(error, (FileNotFoundError, IsADirectoryError, NotADirectoryError)):
            return {"error": message, "code": "path_unavailable",
                    "next_step": "List the parent directory and use the returned relative path and file type."}
        if isinstance(error, PermissionError):
            return {"error": message, "code": "permission_denied",
                    "next_step": "Check the authorized scope. Request approval if the required access is outside it."}
        return {"error": message, "code": "io_error"}
    if isinstance(error, KeyError):
        return {"error": f"Unknown key or reference: {str(error)[:160]}", "code": "unknown_reference",
                "next_step": "Use an exact key or ID returned in this project or ticket."}
    return {"error": str(error), "code": "invalid_input" if isinstance(error, (ValueError, TypeError)) else "unavailable"}


def brief(text):
    text = re.sub(r"""(?i)\b(authorization|api[_-]?key|token|password|secret)(["']?\s*[=:]\s*["']?)(?:bearer\s+)?[^\s"']+""",
                  r"\1\2[redacted]", str(text))
    text = re.sub(r"(?i)https?://\S+", "[url]", text)
    text = " ".join(model_log(text).split())
    return text if len(text) <= 700 else text[:295] + " ... " + text[-400:]


def run_diagnostic(run, *, include_stderr=False):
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
    if stage:
        result.update(stage=stage.get("name"), exit_code=stage.get("exit_code"))
        sample = evidence.get("failed_sample", 1)
        keys = [item["name"] for item in run.get("manifest", {}).get("artifacts", ())
                if item["sample"] == sample and item["stage"] == stage.get("name")]
        if keys:
            result["artifacts"] = [f"{sample}/{stage['name']}/{name}" for name in keys[:6]]
        if stage.get("report_excerpt"):
            result["report_excerpt"] = stage["report_excerpt"]
        elif include_stderr and (stage.get("stdout") or "").strip():
            result["stdout_excerpt"] = brief(stage["stdout"])
    if setup.get("status") == "failed":
        result["preparation"] = {key: setup[key] for key in ("step", "category", "packages") if key in setup}
        if setup.get("attempts"):
            result["preparation"]["attempts"] = [
                {k: step[k] for k in ("source", "step", "category", "status") if k in step}
                for step in setup["attempts"][-4:]]
    reason = evidence.get("error") or setup.get("error")
    if status == "cleanup_unknown":
        reason = reason or "The previous process or remote workspace may still be active."
        step = "Wait for confirmed cleanup of the same resource. Do not retry or change aliases to bypass quarantine."
    elif status in {"protected_changed", "snapshot_changed"} and evidence.get("source_changes"):
        step = ("Keep the source copy unchanged during execution. Write build products to {work_dir} or {stage_dir}. "
                "Changing a frozen command needs a new approval.")
    elif status in {"protected_changed", "snapshot_changed", "stale", "cancelled"}:
        step = "Discard this result. Check the active attempt and local frozen source before starting another run."
    elif setup.get("status") == "failed":
        step = ("Check the failing package and source below. A different interpreter, package list or source "
                "requires a new approved configuration.")
    elif status == "environment_unavailable":
        step = ("Check the recorded environment and stage failure. Retry the unchanged snapshot only for a "
                "temporary condition. Re-probe before proposing a changed target or configuration.")
    elif status == "timed_out":
        step = "Check the stage and remaining time. Retry only if the approved timeout can accommodate this run."
    elif evidence.get("report_error"):
        result["code"] = "invalid_stage_report"
        step = ("Inspect the output with read_run. Check the expected field, type and destination before editing "
                "the implementation. A frozen checker or mapping change requires fresh approval.")
    elif evidence.get("verified") and issues:
        result["code"] = "measurement_incomplete"
        reason = ", ".join(str(item) for item in issues)
        step = "Check reported metrics and comparison conditions before comparing performance."
    else:
        if not reason and stage.get("exit_code"):
            reason = f"Stage {stage.get('name')} exited with code {stage['exit_code']}."
            if include_stderr and isinstance(stage.get("stderr"), str) and stage["stderr"].strip():
                reason += " " + stage["stderr"].strip()[-550:]
        if not reason and (stage.get("report") or {}).get("verified") is False:
            reason = "The verification stage explicitly reported false."
        step = ("Review the failed reference and its artifacts before changing the candidate."
                if result.get("failed_side") == "reference" else
                "Inspect the failed stage with read_run using the exact run_id and artifact. Fix permitted files only.")
    result.update(error=brief(reason or status), next_step=step)
    return result
