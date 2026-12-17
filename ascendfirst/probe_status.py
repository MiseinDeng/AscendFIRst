"""Independent observations from an existing host probe or evaluation receipt."""


_INSPECTION_REASONS = {
    "probe_could_not_run", "probe_timed_out", "ssh_probe_incomplete", "interpreter_unavailable",
    "probe_failed", "invalid_probe_response", "ssh_route_timed_out", "ssh_client_unavailable",
    "ssh_route_unavailable", "ssh_route_changed", "invalid_ssh_destination", "wrapped_target",
}
_REMOTE_PHASES = {"create_workspace", "upload", "create_stage", "run_stage", "read_report", "retrieve", "cleanup"}
_AFTER_UPLOAD = {"prepare", "create_stage", "run_stage", "read_report", "retrieve", "validate"}
_COMPLETE_RUN = {"independent_reference_verified", "stages_passed", "unverified"}


def _check(state, evidence):
    return {"state": state, "evidence": evidence}


def _exit(result, *, remote):
    if not result or any(result.get(key) for key in ("timed_out", "cancelled")):
        return None
    code = result.get("exit_code")
    return code if type(code) is int and code >= 0 and not (remote and code == 255) else None


def _unobserved(target_type, reason):
    checks = {key: _check("unknown", reason) for key in (
        "connection", "command", "file_transfer", "python", "toolchain", "device", "workload")}
    if target_type == "local":
        for key in ("connection", "file_transfer"):
            checks[key] = _check("not_applicable", "local_target")
    return checks


def inspection_checks(target_type, *, result=None, facts=None, reason=None):
    """Describe what this inspection observed, without promoting it to execution readiness.

    Pass only facts decoded and validated by the caller. Reason codes are fixed
    ToolProblem codes. An OpenSSH exit status confirms a response from that
    command channel, without establishing which executable ultimately ran.
    """
    reason = reason if isinstance(reason, str) and reason in _INSPECTION_REASONS else "not_observed"
    checks = _unobserved(target_type, reason)
    remote = target_type == "ssh"
    exit_code = _exit(result, remote=remote)
    interpreters = facts.get("interpreters") if isinstance(facts, dict) else None
    has_report = isinstance(interpreters, list) and all(
        isinstance(row, dict) and isinstance(row.get("path"), str) and row["path"] for row in interpreters)
    if exit_code is not None or has_report:
        checks["command"] = _check("verified", "command_exit_status" if exit_code is not None else "host_report")
        if remote:
            checks["connection"] = _check("verified", "ssh_command_response" if exit_code is not None else "host_report")
    checks["workload"] = _check("unknown", "workload_not_run_by_inspection")
    if target_type != "local":
        checks["file_transfer"] = _check("unknown", "transfer_not_tested_by_inspection")
    if not has_report:
        if exit_code in (126, 127):
            checks["python"] = _check("failed", "configured_interpreter_did_not_start")
        return checks

    checks["python"] = _check("verified", "isolated_python_report" if interpreters
                              else "isolated_python_report_without_selectable_interpreter")
    cann = facts.get("cann")
    if not isinstance(cann, dict):
        return checks
    tools = cann.get("tools")
    installations = cann.get("installations")
    sdk_found = isinstance(installations, list) and any(
        isinstance(item, dict) and isinstance(item.get("set_env"), str) and item["set_env"] for item in installations)
    compiler_found = isinstance(tools, dict) and any(tools.get(name) is True for name in ("bisheng", "ccec"))
    if sdk_found or compiler_found:
        checks["toolchain"] = _check("verified", "toolchain_inventory_only")
    else:
        checks["toolchain"] = _check("unknown", "toolchain_not_detected_in_inventory")
    device_count = cann.get("device_count")
    management = cann.get("npu_smi")
    if type(device_count) is int and 0 < device_count <= 4096:
        checks["device"] = _check("verified", "runtime_reported_visible_devices")
    elif type(device_count) is int and device_count == 0:
        checks["device"] = _check("failed", "runtime_reported_no_visible_devices")
    elif isinstance(management, dict) and isinstance(management.get("names"), list) and any(
            isinstance(name, str) and name for name in management["names"]):
        checks["device"] = _check("unknown", "device_management_inventory_only")
    else:
        checks["device"] = _check("unknown", "device_visibility_not_observed")
    return checks


def _transfer(execution, stage_responses, status):
    phase = execution.get("phase")
    exit_code = _exit(execution, remote=True)
    upload = _check("unknown", "upload_receipt_unavailable")
    download = _check("unknown", "download_receipt_unavailable")
    if phase in _AFTER_UPLOAD or stage_responses or status in _COMPLETE_RUN:
        upload = _check("verified", "evaluation_advanced_past_upload")
    elif phase == "upload" and exit_code not in (None, 0) and status != "cleanup_unknown":
        upload = _check("failed", "upload_command_failed")
    if status in _COMPLETE_RUN and phase != "retrieve":
        download = _check("verified", "evaluation_completed_retrieval")
    elif phase == "retrieve" and exit_code not in (None, 0) and status != "cleanup_unknown":
        download = _check("failed", "download_command_failed")
    state = "verified" if upload["state"] == download["state"] == "verified" else (
        "failed" if "failed" in (upload["state"], download["state"]) else "unknown")
    return {**_check(state, "existing_evaluation_transport"), "upload": upload, "download": download}


def execution_checks(target_type, evidence, *, status=None):
    """Project existing evidence only. This result does not alter or grant evaluation acceptance."""
    status = status or evidence.get("status")
    checks = _unobserved(target_type, "not_recorded_by_evaluation")
    remote = target_type == "ssh"
    execution = evidence.get("execution")
    execution = execution if isinstance(execution, dict) else {}
    cleanup = evidence.get("cleanup")
    cleanup = cleanup if isinstance(cleanup, dict) else {}
    stages = evidence.get("stages") or ()
    if isinstance(stages, dict):
        stages = tuple(stages.values())
    elif not isinstance(stages, (list, tuple)):
        stages = ()
    possible_ssh = target_type not in {"local", "custom"}
    stage_responses = [stage for stage in stages if isinstance(stage, dict) and _exit(stage, remote=possible_ssh) is not None]
    cleanup_observed = remote and cleanup.get("status") == "confirmed"
    checks["cleanup"] = _check("not_applicable" if target_type == "local" else "unknown",
                               "local_target" if target_type == "local" else "cleanup_receipt_unavailable")
    if cleanup_observed:
        checks["cleanup"] = _check("verified", "confirmed_cleanup_receipt")
    phase = execution.get("phase")
    workspace_observed = remote and (phase == "upload" or phase in _AFTER_UPLOAD or status in _COMPLETE_RUN)
    command_observed = stage_responses or remote and (
        workspace_observed or cleanup_observed or phase in _REMOTE_PHASES and _exit(execution, remote=True) is not None)
    if command_observed:
        checks["command"] = _check("verified", "evaluation_stage_response" if stage_responses
                                   else "evaluation_housekeeping_response")
        if remote:
            if stage_responses or cleanup_observed:
                response = "evaluation_ssh_response"
            elif workspace_observed:
                response = "evaluation_workspace_response"
            else:
                response = "evaluation_ssh_exit_status"
            checks["connection"] = _check("verified", response)
    if remote:
        checks["file_transfer"] = _transfer(execution, stage_responses, status)
    reports = [report for stage in stage_responses if isinstance(report := stage.get("report"), dict)]
    probe = evidence.get("probe")
    formal = probe is not True and not isinstance(probe, dict)
    if status == "independent_reference_verified" and evidence.get("verified") is True and formal:
        checks["workload"] = _check("verified", "evaluation_reference_verified")
    elif any(report.get("verified") is False for report in reports):
        checks["workload"] = _check("failed", "workload_reported_verification_failure")
    elif any(_exit(stage, remote=possible_ssh) != 0 for stage in stage_responses):
        checks["workload"] = _check("failed", "stage_command_failed")
    elif any(report.get("verified") is True for report in reports):
        checks["workload"] = _check("unknown", "stage_report_present_without_verified_evaluation")
    else:
        checks["workload"] = _check("unknown", "no_verified_workload_report")
    return checks
