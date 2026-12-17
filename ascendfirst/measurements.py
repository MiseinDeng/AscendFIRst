"""Small measurement headers. Only the evaluator can attest to a formal run."""

import hashlib
import json
import math
import re
from itertools import islice


def frozen_header(contract, *, probe=False):
    """Freeze the meaning of each number with the run, independent of a later project edit."""
    metrics = contract.get("metrics") or []
    primary = (contract.get("acceptance") or {}).get("primary_metric")
    return {"schema_version": 1, "kind": "probe" if probe else "formal",
            "primary_metric": primary or (metrics[0]["name"] if metrics else None),
            "metric_units": {m["name"]: m.get("unit") for m in metrics},
            "directions": {m["name"]: m.get("direction") for m in metrics}}


def header_for_run(manifest, spec, *, probe=False):
    header = manifest.get("measurement")
    if isinstance(header, dict) and header.get("schema_version") == 1:
        return header
    # Older records can use the matching frozen grant, never the project on disk.
    grant = spec.get("execution_grant") or {}
    if grant.get("contract_digest") and grant["contract_digest"] == manifest.get("contract_digest"):
        return frozen_header(grant.get("contract") or {}, probe=probe)
    return {}


def metric_units(header, names, redact):
    units = header.get("metric_units") or {}
    return {redact(name)[:120]: redact(unit)[:64] if isinstance(unit := units.get(name), str) and unit else None
            for name in names}


def record_units(evidence, metrics):
    """Use the last producer of each value. Missing labels inherit the frozen contract."""
    declarations = {item["name"]: item.get("unit") for item in metrics}
    pending = set(evidence["metrics"])
    for stage in reversed(evidence["stages"]):
        if not pending:
            break
        report = stage.get("report", {})
        if not isinstance(values := report.get("metrics"), dict):
            continue
        supplied = pending.intersection(values)
        pending.difference_update(supplied)
        units = report.get("metric_units")
        if not isinstance(units, dict):
            continue
        for key in sorted(supplied):
            actual, declared = units.get(key), declarations[key]
            if not isinstance(actual, str) or not actual.strip() or actual.strip() == declared:
                continue
            evidence.setdefault("unit_overrides", {})[key] = actual.strip()
            if declared:
                evidence.setdefault("unit_issues", []).append(
                    f"{key} was reported in {actual.strip()!r} but the contract specifies {declared!r}")


_SECRET_FIELD = re.compile(
    r"password|passwd|credential|secret|access.?token|api.?key|authorization|cookie|private.?key|^(token|key|auth)$", re.I)
_PRIVATE_FIELD = re.compile(
    r"address|serial|username|(^|_)(ip|host|hostname|env|user|path|command|argv|url|args|headers|stdout|stderr|token|key)$",
    re.I)


def _preview(data, redact):
    """Expose a bounded description, not command lines, launcher settings or raw samples."""
    remaining = 64

    def visit(value, depth):
        nonlocal remaining
        if depth > 5 or remaining <= 0:
            return "…"
        remaining -= 1
        if isinstance(value, dict):
            visible = ((k, v) for k, v in value.items() if not (_SECRET_FIELD.search(k) or _PRIVATE_FIELD.search(k)))
            result = {redact(k)[:96]: visit(v, depth + 1) for k, v in islice(visible, 16)}
            if next(visible, None) is not None:
                result["…"] = "…"
            return result
        if isinstance(value, list):
            return [visit(v, depth + 1) for v in value[:8]] + (["…"] if len(value) > 8 else [])
        if isinstance(value, str):
            text = redact(value)
            return text if len(text) <= 160 else text[:159] + "…"
        return value

    return visit(data, 0)


def run_conditions(run, spec, redact):
    manifest, evidence = run["manifest"], run["evidence"]
    identity = manifest.get("identity") or {}
    grant = spec.get("execution_grant") or {}
    contract = {}
    if grant.get("contract_digest") and grant["contract_digest"] == manifest.get("contract_digest"):
        contract = grant.get("contract") or {}
    declared = {k: identity[k] for k in ("measurement_protocol", "target_identity", "trusted_runner_digest",
                                         "evaluator_version") if identity.get(k) is not None}
    if contract.get("input_set") is not None:
        declared["input_set"] = contract["input_set"]
    if evidence.get("unit_overrides"):
        declared["metric_units"] = {m["name"]: m.get("unit") for m in contract.get("metrics", ())}
    if contract.get("input_set_digest") or contract.get("input_set") is not None:
        declared["input_set_digest"] = identity.get("input_set_digest")
    repeat = identity.get("repeat_spec") or {}
    if repeat.get("approved") is not None:
        declared["repeat_spec"] = repeat["approved"]
    if repeat.get("pairs"):
        declared["pairs"] = repeat["pairs"]
    target = contract.get("target")
    if isinstance(target, dict):
        declared["target"] = {k: target[k] for k in ("type", "product", "arch", "cann_version") if k in target}
    observed = evidence.get("comparison_context")
    result = {"declared": _preview(declared, redact),
              "reported": _preview(observed, redact) if isinstance(observed, dict) and observed else None}
    # A single side of a disputed pair is not representative of the comparison.
    if (evidence.get("paired") or {}).get("comparison_context_issues"):
        result.update(reported=None, comparison_context_unconfirmed=True)
    return result


def command_measurement(receipt, redact):
    """An optional single JSON report on stdout is a claim, never an evaluation or a budget event."""
    from .stages import read_report

    output = receipt.get("stdout")
    if (receipt.get("exit_code") != 0 or any(receipt.get(k) for k in (
            "timed_out", "cancelled", "cleanup_error", "stdout_omitted_bytes", "truncated", "running", "session_id"))
            or not isinstance(output, str) or not output.lstrip().startswith("{")):
        return
    try:
        data = read_report(output)
        values = data.get("metrics")
        if not isinstance(values, dict) or not values or any(
                not name.strip() or type(value) not in (int, float) or not math.isfinite(value)
                for name, value in values.items()):
            return
        # Do not let arbitrary stdout make an otherwise valid command receipt unencodable.
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        units = data.get("metric_units")
        names = [name for name in values if not _SECRET_FIELD.search(name) and redact(name) == name]
        if not names:
            return
        record = {"schema_version": 1, "kind": "command", "source": "stdout_json",
                  "metrics": {name: values[name] for name in names},
                  "metric_units": {name: units[name] if isinstance(units, dict) and isinstance(units.get(name), str)
                                   else None for name in names},
                  "reported_verified": data.get("verified") if type(data.get("verified")) is bool else None,
                  "stdout_sha256": hashlib.sha256(output.encode()).hexdigest()}
        if isinstance(context := data.get("comparison_context"), dict) and context:
            record["conditions"] = {"reported": _preview(context, redact)}
        receipt["measurement"] = record
    except (ValueError, OverflowError, RecursionError):
        return


def command_preview(record, redact, *, conditions=False):
    """Keep replay small and keep the raw stdout behind the original command's permissions."""
    metrics = record["metrics"]
    names = list(islice(metrics, 8))
    preview = {"kind": "command", "source": "stdout_json", "reported_verified": record.get("reported_verified"),
               "metrics": {redact(name)[:120]: metrics[name] for name in names},
               "metric_units": metric_units(record, names, redact)}
    if len(metrics) > len(names):
        preview["metric_count"] = len(metrics)
    if conditions and record.get("conditions"):
        preview["conditions"] = _preview(record["conditions"], redact)
    return preview
