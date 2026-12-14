"""Normalize stage descriptions before approval and interpret their output during execution."""

import ast
import json

from .feedback import ToolProblem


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
    """An inline check needs an explicit way to return a verdict to its caller."""
    unknown = data.keys() - contract.as_dict().keys() - {"python_check"}
    if unknown:
        raise ToolProblem("unknown_contract_fields", "Unused contract fields: " + ", ".join(sorted(unknown)),
                          "Use writable, python_check or stages for the execution contract. "
                          "The user goal travels separately. Goals are assessed using options.criteria.")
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
            "Return a boolean or a JSON object with a boolean verified field. Do not invoke check yourself.")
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


def validate_stdout_fields(stage, metrics, verify):
    mapping = stage["stdout_json"]
    if not isinstance(mapping, dict) or not mapping or set(mapping) - {"verified", "metrics"}:
        raise ValueError("stdout_json maps verified to a boolean field and metrics to {metric: numeric_field}")
    columns = mapping.get("metrics", {})
    if not isinstance(columns, dict) or set(columns) - metrics:
        raise ValueError("stdout_json.metrics must map declared metric names to JSON field names")
    if verify != ("verified" in mapping):
        raise ValueError("Set verify=true and map stdout_json.verified on each verification stage")
    keys = [*columns.values(), *([mapping["verified"]] if verify else [])]
    if not keys or any(not isinstance(name, str) or not name.strip() for name in keys):
        raise ValueError("stdout_json requires non-empty field names")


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
    report["metrics"] = {metric: data.get(field) for metric, field in mapping.get("metrics", {}).items()}
    return report


def read_report(text):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON field in stage report")
        return result

    return json.loads(text, object_pairs_hook=unique_fields)
