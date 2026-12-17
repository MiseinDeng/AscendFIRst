"""Project one configured metric from recorded ticket evaluations."""

import math

from .eval import VERIFIED, median, observed_context_required
from .measurements import header_for_run
from .objectives import _comparable, _compared_conditions, _number, _usable


_TIME = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "μs": 1e-6, "ms": 1e-3,
         "s": 1, "sec": 1, "min": 60, "h": 3600}
_MEMORY = {"B": 1, "bytes": 1, "kB": 1000, "KB": 1000, "MB": 1000**2, "GB": 1000**3,
           "TB": 1000**4, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
_DIRECTION = {"min": "min", "lower": "min", "max": "max", "higher": "max"}
_REDUCERS = ("sum", "max", "mean")


def _dimension(unit):
    if unit in _TIME:
        return "time", _TIME[unit]
    if unit in _MEMORY:
        return "memory", _MEMORY[unit]
    return "unit:" + unit, 1


def _selection(value, metrics):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - {"view", "metrics", "reduce", "label"}:
        raise ValueError("Track must be an object with view, metrics, and optional reduce and label.")
    view, names = value.get("view"), value.get("metrics", [])
    if view not in ("value", "speedup", "none"):
        raise ValueError("Track view must be value, speedup, or none.")
    if "label" in value:
        label = value["label"]
        if not isinstance(label, str) or not label.strip() or len(label) > 60 or not label.isprintable():
            raise ValueError("Track label must be a short single line of at most 60 characters.")
    if view == "none":
        if names != [] or "reduce" in value:
            raise ValueError("For view=none, leave metrics empty and omit reduce.")
        return None
    if not isinstance(names, list) or not names or any(not isinstance(name, str) or not name for name in names):
        raise ValueError("Select at least one metric by its declared name, or use view=none.")
    if len(set(names)) != len(names):
        raise ValueError("List each selected track metric only once.")
    reduce = value.get("reduce")
    if (len(names) > 1 or "reduce" in value) and reduce not in _REDUCERS:
        raise ValueError("Use reduce=sum, max, or mean to combine multiple metrics.")

    declared = {metric.get("name"): metric for metric in metrics
                if isinstance(metric, dict) and isinstance(metric.get("name"), str)}
    units, directions = [], []
    for name in names:
        if name not in declared:
            raise ValueError(f"Track metric {name!r} is not declared by the project contract.")
        metric = declared[name]
        unit, direction = metric.get("unit"), metric.get("direction")
        if unit is None:
            unit = ""
        if not isinstance(unit, str) or not isinstance(direction, str) or direction not in _DIRECTION:
            raise ValueError(f"Track metric {name!r} needs a valid unit and a min or max direction.")
        units.append(unit.strip())
        directions.append(_DIRECTION[direction])
    dimensions = [_dimension(unit) for unit in units]
    dimension = dimensions[0][0]
    if len(names) > 1 and (not all(units) or len(set(directions)) != 1
                           or any(kind != dimension for kind, _ in dimensions)):
        raise ValueError("Combine only metrics with declared compatible units and the same direction.")
    if view == "speedup" and (dimension != "time" or directions[0] != "min"):
        raise ValueError("Speedup requires duration metrics with time units and a lower-is-better direction.")
    return names, units, directions[0]


def validate_track(value, metrics):
    """Validate the optional selection against the frozen metric declarations."""
    _selection(value, metrics)


def _track_config(spec, metrics):
    if "track" in spec:
        return spec["track"]
    acceptance = (spec.get("contract") or {}).get("acceptance") or {}
    if primary := acceptance.get("primary_metric"):
        return {"view": "value", "metrics": [primary]}
    if metrics and isinstance(metrics[0], dict):
        return {"view": "value", "metrics": [metrics[0].get("name")]}
    return None


def paired_reference_for_track(ticket):
    """Only an explicit speedup view needs paired samples from past runs."""
    config = ticket["spec"].get("track")
    if isinstance(config, dict) and config.get("view") == "speedup":
        return ticket["baseline_run_id"]
    return None


def _finite(value):
    try:
        return _number(value)
    except OverflowError:
        return False


def _measurement(evidence, names, unit, reduce, *, positive=False, recorded_units):
    metrics = evidence.get("metrics")
    if not isinstance(metrics, dict):
        return None
    overrides = evidence.get("unit_overrides", {})
    if not isinstance(overrides, dict):
        return None
    values = []
    dimension, output_scale = _dimension(unit)
    for name in names:
        value = metrics.get(name)
        if not _finite(value) or positive and value <= 0:
            return None
        reported = overrides.get(name, recorded_units.get(name))
        if not isinstance(reported, str):
            return None
        kind, scale = _dimension(reported.strip())
        if kind != dimension:
            return None
        value = value if scale == output_scale else value * (scale / output_scale)
        if not _finite(value) or positive and value <= 0:
            return None
        values.append(value)
    try:
        if len(values) == 1:
            return values[0]
        if reduce == "max":
            return max(values)
        if reduce == "mean":
            return math.fsum(value / len(values) for value in values)
        return math.fsum(values)
    except OverflowError:
        return None


def _usable_run(run):
    evidence = run.get("evidence") if run else None
    if not isinstance(evidence, dict) or "status" not in run or not _usable(run):
        return False
    paired, header = evidence.get("paired"), _header(run)
    return (evidence.get("status", VERIFIED) == VERIFIED and not evidence.get("probe")
            and header.get("kind") != "probe" and not evidence.get("unit_issues")
            and not evidence.get("comparison_context_errors")
            and not (isinstance(paired, dict) and paired.get("comparison_context_issues")))


def _header(run):
    manifest = run.get("manifest")
    header = manifest.get("measurement") if isinstance(manifest, dict) else None
    return header if isinstance(header, dict) else {}


def recorded_metric_units(run, spec):
    """Use units attested by this run. An empty string attests a unitless value."""
    units = _header(run).get("metric_units")
    if not isinstance(units, dict):
        header = header_for_run(run.get("manifest") or {}, spec)
        units = header.get("metric_units")
    if not isinstance(units, dict):
        units = {}
    overrides = run["evidence"].get("unit_overrides")
    units = {**units, **overrides} if isinstance(overrides, dict) else units
    return {name: unit.strip() if isinstance(unit, str) else "" for name, unit in units.items()
            if unit is None or isinstance(unit, str)}


def _identity(run):
    manifest = run.get("manifest")
    return manifest.get("identity", {}) if isinstance(manifest, dict) and manifest else None


def _value_pairs(run):
    identity = _identity(run) or {}
    repeat = identity.get("repeat_spec") if isinstance(identity, dict) else None
    planned = repeat.get("pairs") if isinstance(repeat, dict) else None
    if planned is not None and (type(planned) is not int or planned < 0):
        return None
    paired = run["evidence"].get("paired")
    if paired is None:
        return planned if planned is not None else 0
    if not isinstance(paired, dict):
        return None
    count = paired.get("valid_pairs")
    if count is None and isinstance(samples := paired.get("samples"), list):
        count = len(samples)
    if count is None:
        count = planned
    return count if type(count) is int and count > 0 and planned in (None, count) else None


def _same_conditions(left, right, require_context):
    left_identity, right_identity = _identity(left), _identity(right)
    if (not isinstance(left_identity, dict) or not left_identity
            or not isinstance(right_identity, dict) or not right_identity
            or not left["manifest"].get("contract_digest")):
        return False
    left_repeat, right_repeat = left_identity.get("repeat_spec") or {}, right_identity.get("repeat_spec") or {}
    return (isinstance(left_repeat, dict) and isinstance(right_repeat, dict)
            and left_repeat.get("approved") == right_repeat.get("approved")
            and _comparable(left, right, require_context))


def _ratio(reference, measured):
    if reference is not None and measured is not None and reference > 0 and measured > 0:
        ratio = reference / measured
        if _finite(ratio) and ratio > 0:
            return ratio
    return None


def _paired_speedup(run, paired, baseline, measure, require_context):
    if not isinstance(paired, dict) or paired.get("comparison_context_issues"):
        return None, 0, run
    identity = _identity(run)
    references = [key for key in (run.get("ref_run_id"), paired.get("reference_run_id")) if key is not None]
    if isinstance(identity, dict) and identity.get("reference_run_id") is not None:
        references.append(identity["reference_run_id"])
    if not references or any(key != baseline["id"] for key in references):
        return None, 0, run
    if (isinstance(identity, dict) and identity.get("reference_source_hash") is not None
            and identity["reference_source_hash"] != baseline.get("source_hash")):
        return None, 0, run
    samples = run.get("track_samples", paired.get("samples"))
    if (not isinstance(samples, list) or not samples
            or paired.get("valid_pairs", len(samples)) != len(samples)
            or any(not isinstance(sample, dict) or not all(isinstance(sample.get(side), dict) for side in ("a", "b"))
                   for sample in samples)
            or not _compared_conditions(samples, require_context)):
        return None, 0, run

    evidence = run["evidence"]
    context = samples[0]["a"].get("comparison_context")
    if evidence.get("comparison_context") is not None and evidence["comparison_context"] != context:
        return None, 0, run
    ratios = []
    for sample in samples:
        reference, measured = sample["a"], sample["b"]
        # Older compact observations omit side flags. The full run still proves verification.
        if any(side.get("verified", True) is not True or side.get("status", VERIFIED) != VERIFIED
               or any(side.get(issue) for issue in ("measurement_issues", "unit_issues", "comparison_context_errors"))
               for side in (reference, measured)):
            return None, 0, run
        ratio = _ratio(measure(reference), measure(measured))
        if ratio is None:
            return None, 0, run
        ratios.append(ratio)
    comparison = {**run, "evidence": {**evidence, "comparison_context": context}}
    return median(ratios), len(ratios), comparison


def _speedup(run, baseline, baseline_value, measure, require_context):
    evidence = run["evidence"]
    if run["id"] == baseline["id"]:
        return _ratio(baseline_value, baseline_value), 0, run
    if evidence.get("paired") is not None:
        return _paired_speedup(run, evidence["paired"], baseline, measure, require_context)
    if _same_conditions(baseline, run, require_context):
        return _ratio(baseline_value, measure(evidence)), 0, run
    return None, 0, run


def metric_track(ticket, runs, assessment):
    """Read chronological full-run summaries and project one point per usable evaluation."""
    spec = ticket.get("spec") or {}
    contract = spec.get("contract") or {}
    try:
        metrics = contract.get("metrics") or []
        config = _track_config(spec, metrics)
        chosen = _selection(config, metrics)
    except (TypeError, ValueError):
        return None
    if chosen is None:
        return None

    names, units, direction = chosen
    view, reduce = config["view"], config.get("reduce")
    speedup = view == "speedup"
    require_context = observed_context_required(contract)
    ticket_id = ticket.get("id")
    runs = [run for run in runs if isinstance(run, dict) and run.get("ticket_id", ticket_id) == ticket_id]
    unit = units[0]
    if not unit:
        # A contract can leave a single metric's unit to the report. Anchor the
        # axis to the first traceable value and retain only compatible readings.
        primary = names[0]
        for run in runs:
            if not _usable_run(run):
                continue
            values = run["evidence"].get("metrics")
            if isinstance(values, dict) and _finite(values.get(primary)):
                if (reported := recorded_metric_units(run, spec).get(primary)) is not None:
                    unit = reported
                    break

    def measurement(run):
        recorded_units = recorded_metric_units(run, spec)

        def measure(evidence):
            return _measurement(evidence, names, unit, reduce, positive=speedup, recorded_units=recorded_units)

        return measure

    result = {"view": view, "metrics": names, "unit": "×" if speedup else unit,
              "direction": "max" if speedup else direction, "points": [], "excluded": 0}
    fallback = "耗时加速比" if speedup else names[0] if len(names) == 1 else {
        "sum": "合计", "max": "最大值", "mean": "平均值"}[reduce]
    result["label"] = config.get("label", fallback).strip()
    if reduce is not None:
        result["reduce"] = reduce
    if speedup:
        proof = (assessment or {}).get("performance_baseline") or {}
        baseline_id = proof.get("run_id")
        baseline = next((run for run in runs if baseline_id and run.get("id") == baseline_id), None)
        if (not _usable_run(baseline) or proof.get("basis") not in ("initial_source", "first_qualified_repair")
                or proof.get("source_hash", baseline.get("source_hash")) != baseline.get("source_hash")):
            return None
        result.update(baseline_run_id=baseline_id, baseline_basis=proof["basis"])
        baseline_value = measurement(baseline)(baseline["evidence"])

    points = result["points"]
    previous, previous_pairs = None, None
    for ordinal, run in enumerate(runs, 1):
        if not isinstance(run.get("id"), str) or not run["id"] or not _usable_run(run):
            continue
        comparison, pairs = run, 0
        measure = measurement(run)
        if speedup:
            value, pairs, comparison = _speedup(run, baseline, baseline_value, measure, require_context)
        else:
            value = measure(run["evidence"])
            pairs = _value_pairs(run)
        if not _finite(value) or speedup and value <= 0:
            continue
        point = {"run_id": run["id"], "value": value, "ordinal": ordinal}
        if points and (ordinal != points[-1]["ordinal"] + 1
                       or not speedup and (pairs is None or pairs != previous_pairs)
                       or not _same_conditions(previous, comparison, require_context)):
            point["break_before"] = True
        if pairs:
            point["pairs"] = pairs
        points.append(point)
        previous, previous_pairs = comparison, pairs
    if points:
        result["excluded"] = len(runs) - len(points)
        return result
    return None
