"""Normalize stage descriptions before approval and interpret their output during execution."""

import ast
import json
import math

from .feedback import ToolProblem


PROTOCOL_FIELDS = ("input_set", "input_set_digest", "measurement_protocol", "repeat_spec", "environment_bindings",
                   "trusted_execution", "trusted_execution_paths", "budget")
_INLINE_FIELDS = {"name", "root", "writable", "stages", "python_check", "metrics", "target", "acceptance",
                  *PROTOCOL_FIELDS}
_ACCEPTANCE_FIELDS = {"require_verify", "require_comparison_context", "primary_metric", "max_metric",
                      "max_regression_percent", "min_improvement_percent", "comparison_anchor", "paired_pairs"}


def validate_inline_fields(data):
    """Diagnose the supplied envelope before interpreting stage code or reserving an action."""
    unknown = sorted(data.keys() - _INLINE_FIELDS)
    issues = [{"kind": "unknown", "field": "arguments.contract." + field} for field in unknown]
    messages = ["Unused contract fields: " + ", ".join(unknown)] if unknown else []
    rules = data.get("acceptance", {})
    if not isinstance(rules, dict):
        issues.insert(0, {"kind": "type", "field": "arguments.contract.acceptance", "expected_types": ["object"]})
        messages.insert(0, "contract.acceptance must be an object of comparison rules, not a description.")
    elif extra := sorted(rules.keys() - _ACCEPTANCE_FIELDS):
        issues.extend({"kind": "unknown", "field": "arguments.contract.acceptance." + key} for key in extra)
        messages.append("Unknown acceptance rules: " + ", ".join(extra))
    if issues:
        raise ToolProblem("unknown_contract_fields" if unknown else "invalid_acceptance", " ".join(messages),
                          "Omit unused fields. Keep the check and metrics. Omit acceptance or use a rules object. "
                          "User instructions are already retained. Extra goals belong in options.criteria.",
                          argument_issues=issues, acceptance_fields=sorted(_ACCEPTANCE_FIELDS), execution_state="not_run")


def resolve_scripts(contract, read_copy):
    """Capture referenced text before binding the action, never at execution time."""
    def source(value):
        if not isinstance(value, dict) or set(value) != {"from_copy"}:
            return value
        return read_copy(value["from_copy"])

    data = dict(contract)
    if "python_check" in data:
        data["python_check"] = source(data["python_check"])
    if "stages" in data:
        stages = ordered_stages(data["stages"])
        for name, stage in stages.items():
            if isinstance(stage, dict) and "script" in stage:
                stages[name] = {**stage, "script": source(stage["script"])}
        data["stages"] = stages
    return data


def validate_inline_checks(data, contract):
    """Check explicit report channels before binding an inline contract."""
    checks = 0
    for name, stage in contract.stages.items():
        step = stage if isinstance(stage, dict) else {"command": stage}
        if not step.get("verify", name == "verify"):
            continue
        checks += 1
        if name == "python_check" and _constant_true_check(step.get("script")):
            raise ToolProblem("constant_verdict", "The proposed Python check only returns a success literal.",
                              "Use a reference or assertion that actually examines the implementation, or run this as a diagnostic stage.")
        command = str(step["command"])
        if "stdout_json" not in step and not any(key in command for key in ("{result_path}", "{stage_dir}", "{work_dir}")):
            raise ToolProblem("missing_report_channel", f"{name} declares verification but has no report destination or stdout mapping.",
                              "Exit status alone does not provide a verified verdict. Pass {result_path} for a JSON "
                              "object with boolean verified, map a boolean via stdout_json, or leave this step "
                              "as verify=false and provide a separate python_check.")
    if not checks:
        raise ToolProblem("missing_verification", "No verification stage in the inline contract.",
                          "Supply python_check defining check(source_dir, work_dir) returning bool or a report, "
                          "or a verify=true stage with a verified boolean in {result_path} or stdout_json.")

    # Any stage using a result file can report metrics at runtime. With only
    # stdout adapters, metrics can reach the evaluator only through their mappings.
    if contract.metrics and all(isinstance(stage, dict) and "stdout_json" in stage
                                for stage in contract.stages.values()):
        mapped = {metric for stage in contract.stages.values() for metric in stage["stdout_json"].get("metrics", {})}
        missing = [(index, metric["name"]) for index, metric in enumerate(contract.metrics)
                   if metric["name"] not in mapped]
        if missing:
            raise ToolProblem("unmapped_metrics", "The stdout adapters omit declared metrics.",
                              "Map each missing name in a stage's stdout_json.metrics to the emitted field, or add "
                              "a stage that writes finite numbers in the metrics object to {result_path}.",
                              missing_metrics=[name for _, name in missing], execution_state="not_run",
                              argument_issues=[{"kind": "unmapped_metric", "field": f"arguments.contract.metrics[{index}].name"}
                                               for index, _ in missing])


def _constant_true_check(script):
    if not isinstance(script, str):
        return False
    try:
        tree = ast.parse(script)
    except (SyntaxError, ValueError):
        return False
    check = next((node for node in reversed(tree.body) if isinstance(node, ast.FunctionDef) and node.name == "check"), None)
    if check is None or check.decorator_list:
        return False
    body = [statement for statement in check.body if not isinstance(statement, ast.Pass) and not (
        isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str))]
    if len(body) != 1 or not isinstance(body[0], ast.Return):
        return False
    result = body[0].value
    if isinstance(result, ast.Dict):
        try:
            report = ast.literal_eval(result)
        except (ValueError, TypeError):
            return False
        return report.get("verified") is True
    return isinstance(result, ast.Constant) and result.value is True


def ordered_stages(stages):
    """Keep dependency order explicit across model replays and accept existing project files."""
    if isinstance(stages, dict):
        return dict(stages)
    hint = ("Provide python_check defining check(source_dir, work_dir), or stages in execution order. "
            "Each array entry needs a unique name and command.")
    if not isinstance(stages, list) or not stages:
        raise ToolProblem("invalid_stages", "Missing or invalid contract.stages.", hint)
    result = {}
    for index, entry in enumerate(stages):
        step = dict(entry) if isinstance(entry, dict) else {}
        name = step.pop("name", None)
        if not isinstance(name, str) or not name.strip() or name in result:
            raise ToolProblem("invalid_stages", f"Missing or duplicate name in contract.stages[{index}].", hint)
        result[name] = step
    return result


def contract_stages(data):
    """Expand an optional, reviewable Python check into an ordinary frozen stage."""
    if "python_check" not in data:
        return ordered_stages(data.get("stages"))
    hint = ("Supply Python source defining check(source_dir, work_dir). Both are pathlib.Path objects. "
            "Return bool for correctness or {verified: bool, metrics: {declared_name: finite_number}}.")
    code = data["python_check"]
    if not isinstance(code, str):
        raise ToolProblem("invalid_check", "python_check must be source text.", hint)
    try:
        tree = ast.parse(code, filename="<python_check>")
        compile(tree, "<python_check>", "exec")
    except (SyntaxError, ValueError) as error:
        raise ToolProblem("invalid_check", f"python_check line {getattr(error, 'lineno', '?')}: {error}", hint) from None
    check = next((node for node in reversed(tree.body) if isinstance(node, ast.FunctionDef) and node.name == "check"), None)
    if check is None:
        raise ToolProblem("invalid_check", "python_check is missing the check function.", hint)
    args = check.args
    positional = len(args.posonlyargs) + len(args.args)
    if not check.decorator_list and (positional - len(args.defaults) > 2 or (positional < 2 and not args.vararg)
                                     or None in args.kw_defaults):
        raise ToolProblem("invalid_check", "check cannot be called with two positional arguments.", hint)
    stages = ordered_stages(data["stages"]) if "stages" in data else {}
    if "python_check" in stages:
        raise ToolProblem("invalid_stages", "Duplicate python_check stage.", "Rename the other stage.")
    program = """import json, runpy, sys
from pathlib import Path
script, source, work, result = map(Path, sys.argv[1:])
report = runpy.run_path(str(script))["check"](source, work)
if type(report) is bool:
    report = {"verified": report}
if not isinstance(report, dict) or type(report.get("verified")) is not bool:
    raise TypeError("check must return a bool or an object with a boolean verified field")
result.write_text(json.dumps(report, allow_nan=False), encoding="utf-8")
"""
    stages["python_check"] = {
        "command": ["{python}", "-c", program, "{script}", "{source_dir}", "{work_dir}", "{result_path}"],
        "script": code, "verify": True}
    return stages


def validate_stdout_fields(stage, metrics, verify, *, field="arguments.contract.stages.stdout_json"):
    def reject(suffix, kind, message, step, **details):
        raise ToolProblem("invalid_stdout_mapping", message, step, execution_state="not_run",
                          argument_issues=[{"kind": kind, "field": field + suffix, **details}])

    mapping = stage["stdout_json"]
    if not isinstance(mapping, dict):
        reject("", "type", "stdout_json must be an object.",
               "Map verified to a boolean field and metrics to an object of metric names and output fields.",
               expected_types=["object"])
    if mapping.keys() - {"verified", "metrics"}:
        reject("", "unknown", "stdout_json contains unsupported keys.",
               "Keep only verified and metrics in stdout_json. Put individual metric mappings under metrics.")
    columns = mapping.get("metrics", {})
    if not isinstance(columns, dict):
        reject(".metrics", "type", "stdout_json.metrics must be an object.",
               "Use declared metric names as keys and the script's output fields as values.", expected_types=["object"])
    if unknown := columns.keys() - metrics:
        reject(".metrics", "unknown_metric", "stdout_json.metrics names undeclared metrics.",
               "Use names from contract.metrics or declare the intended metrics there.",
               unknown_metrics=sorted(map(str, unknown)), available_metrics=sorted(metrics))
    if verify and "verified" not in mapping:
        reject(".verified", "required", "A verification stage needs stdout_json.verified.",
               "Supply the top-level JSON field emitted as a boolean verdict by this stage.")
    if not verify and "verified" in mapping:
        reject(".verified", "unexpected", "stdout_json.verified is set on a non-verification stage.",
               "Remove this mapping or set verify=true if this stage independently verifies correctness.")
    if verify and (not isinstance(mapping["verified"], str) or not mapping["verified"].strip()):
        reject(".verified", "type", "stdout_json.verified requires a non-empty field name.",
               "Use the exact name of the top-level JSON boolean field.", expected_types=["string"])
    if any(not isinstance(name, str) or not name.strip() for name in columns.values()):
        reject(".metrics", "type", "stdout_json.metrics requires non-empty field names.",
               "Map each metric to a JSON field name or a dotted path to a nested field.", expected_types=["string"])
    if not verify and not columns:
        reject(".metrics", "required", "The stdout adapter has no fields to read.",
               "Map a declared metric or remove stdout_json from this stage.")


def read_stdout(stage, text):
    """Adapt an existing script's single JSON object. Preserve the entire original stream as evidence."""
    data = read_report(text)
    if not isinstance(data, dict):
        raise ValueError("Expected a single JSON object on stdout")
    mapping = stage["stdout_json"]
    report = {key: data[key] for key in ("clocks", "comparison_context", "status", "error") if key in data}
    if report.get("status") == "environment_unavailable" and data.get(mapping.get("verified")) is not True:
        return {**report, "verified": False}
    if "verified" in mapping:
        field = mapping["verified"]
        value = data.get(field)
        if type(value) is not bool:
            issue = "missing" if field not in data else f"of type {type(value).__name__}"
            raise ValueError(f"stdout_json.verified expects a JSON boolean at top-level field {field!r}, which is {issue}")
        report["verified"] = value
    fields = mapping.get("metrics", {})
    report["metrics"] = {}
    for metric, field in fields.items():
        try:
            report["metrics"][metric] = _stdout_metric(data, field, metric)
        except ValueError:
            # Failed correctness checks can legitimately stop before timing.
            if report.get("verified") is not False:
                raise
    if isinstance(units := data.get("metric_units"), dict):
        report["metric_units"] = {key: units.get(key, units.get(field)) for key, field in fields.items()
                                  if key in units or field in units}
    return report


def _stdout_metric(data, field, metric):
    # A literal top-level key keeps its meaning even when it contains dots.
    missing = object()
    value = data.get(field, missing)
    if value is missing and "." in field:
        value = data
        for key in field.split("."):
            value = value.get(key, missing) if isinstance(value, dict) else missing
            if value is missing:
                break
    try:
        if type(value) in (int, float) and math.isfinite(value):
            return value
    except OverflowError:
        pass
    issue = "missing" if value is missing else "not a finite JSON number"
    raise ValueError(f"stdout_json.metrics maps {metric!r} to JSON field {field!r}, which is {issue}.")


def read_report(text):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON field in stage report")
        return result

    return json.loads(text, object_pairs_hook=unique_fields)
