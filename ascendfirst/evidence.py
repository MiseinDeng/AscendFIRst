"""Read a frozen run without consulting the current project, draft or champion."""

import hashlib
import json
import math
import re
from datetime import datetime, time, timezone
from functools import lru_cache
from pathlib import PurePosixPath
from types import SimpleNamespace

from .feedback import ToolProblem, brief, run_diagnostic
from .history import log_text, model_log
from .measurements import header_for_run, metric_units, run_conditions
from .probe_status import execution_checks
from .store import StoreError


_RUN_PAGE = 8
_FILE_PAGE = 30
_ARTIFACT_PREVIEW = 6
_INCOMPLETE = ("running", "cancelled", "stale", "cleanup_unknown", "timed_out")
_SUCCESS = ("independent_reference_verified", "stages_passed")
_KINDS = ("formal", "probe", "failure", "incomplete")


def ticket_run_reader_tool(handler):
    # The agent module also consumes run_view.
    from .agent import tool

    def read_run(**arguments):
        try:
            return handler(**arguments)
        except ToolProblem as error:
            if error.code != "artifact_ambiguous":
                raise
            # These are already scoped file keys. Preserve the full spelling for an exact retry.
            return {**error.details, "code": error.code, "error": str(error), "next_step": error.next_step}

    return tool(read_run, "Read this ticket's recorded runs without starting a job. Omit run_id for the index. "
                         "Filter it by work_id, source hash prefix, exact status or stage, kind, or inclusive ISO dates. "
                         "Index query matches run ID, source hash, status and stage; keep filters and through "
                         "with next_offset. Use run_id for metrics, comparison, diagnostics and frozen file keys. "
                         "Select artifact by its exact key or a unique relative path suffix. "
                         "With artifact, query searches file text. Without artifact, query filters file keys. "
                         "Probes are diagnostics only.", cache=True,
                run_id="string", artifact="string", offset="integer", query="string", work_id="string", source_hash="string",
                status="string", stage="string", kind={"type": "string", "enum": list(_KINDS)},
                since="string", until="string", through="string")


def _invalid_read(message, next_step):
    return ToolProblem("invalid_run_read", message, next_step, execution_state="not_run")


def _time_bound(value, *, end_of_day=False):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if end_of_day and len(value) == 10:
            stamp = datetime.combine(stamp.date(), time.max, timezone.utc)
        return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat()
    except (OverflowError, ValueError):
        raise _invalid_read("Invalid run date.", "Use an ISO date or timestamp, such as 2026-12-15T00:00:00Z.") from None


def _numbers(values, limit):
    if not isinstance(values, dict):
        return {}
    return {key: value for key, value in list(values.items())[:limit]
            if type(value) is int or type(value) is float and math.isfinite(value)}


def _kind(status, probe):
    return "probe" if probe else "incomplete" if status in _INCOMPLETE else "formal"


def _is_probe(value):
    return value is True or isinstance(value, dict)


def _run_index(store, ticket_id, *, offset, through, query, work_id, source_hash, status, stage, kind, since, until, redact):
    if kind is not None and kind not in _KINDS:
        raise _invalid_read("Unknown run kind.", "Use formal, probe, failure or incomplete.")
    if source_hash is not None and not re.fullmatch(r"[0-9a-fA-F]{1,64}", source_hash):
        raise _invalid_read("Invalid source hash filter.", "Copy a source_hash from a run or use its hexadecimal prefix.")
    if work_id is not None and not re.fullmatch(r"[0-9a-f]{32}", work_id):
        raise _invalid_read("Invalid work ID filter.", "Copy the work_id from read_work.")
    since = _time_bound(since) if since is not None else None
    until = _time_bound(until, end_of_day=True) if until is not None else None
    if since and until and since > until:
        raise _invalid_read("Run date range is reversed.", "Use a since date no later than until.")
    anchor_sql = "SELECT rowid,id FROM runs WHERE ticket_id=?"
    if through is None:
        anchor = store.one(anchor_sql + " ORDER BY rowid DESC LIMIT 1", (ticket_id,))
    else:
        anchor = store.one(anchor_sql + " AND id=?", (ticket_id, through))
        if anchor is None:
            raise ToolProblem("run_index_unavailable", "This run index anchor is unavailable for the current ticket.",
                              "Omit through and start again at offset 0.", execution_state="not_run")
    if anchor is None:
        return {"runs": [], "next_offset": None, "through": None}
    conditions, args = [], [ticket_id, anchor["rowid"]]
    if work_id is not None:
        conditions.append("""(work_id=? OR id IN (
            SELECT item.value FROM work_items w, json_each(w.result,'$.runs') item WHERE w.ticket_id=? AND w.id=?))""")
        args.extend((work_id, ticket_id, work_id))
    for condition, value in (("instr(source_hash,?)=1", source_hash.lower() if source_hash else None),
                             ("status=?", status), ("created_at>=?", since), ("created_at<=?", until)):
        if value is not None:
            conditions.append(condition)
            args.append(value)
    stages = """SELECT coalesce(json_extract(step.value,'$.name'),
                                  CASE WHEN typeof(step.key)='text' THEN step.key END) AS name
                FROM json_each(observation,'$.stages') step WHERE step.type='object'
                UNION ALL SELECT json_extract(observation,'$.execution.stage')
                UNION ALL SELECT json_extract(observation,'$.probe.through_stage')"""
    if stage is not None:
        conditions.append(f"EXISTS(SELECT 1 FROM ({stages}) WHERE name=?)")
        args.append(stage)
    if query:
        conditions.append(f"(instr(lower(id || ' ' || source_hash || ' ' || status), lower(?)) > 0 "
                          f"OR EXISTS(SELECT 1 FROM ({stages}) WHERE instr(lower(name), lower(?)) > 0))")
        args.extend((query, query))
    if kind == "probe":
        conditions.append("probe")
    elif kind == "formal":
        conditions.append("NOT probe AND status NOT IN (?,?,?,?,?)")
        args.extend(_INCOMPLETE)
    elif kind == "failure":
        conditions.append("status NOT IN (?,?) AND status NOT IN ('running','stale','cancelled')")
        args.extend(_SUCCESS)
    elif kind == "incomplete":
        conditions.append("status IN (?,?,?,?,?)")
        args.extend(_INCOMPLETE)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    args.extend((_RUN_PAGE + 1, offset))
    rows = store.query(f"""WITH selected AS (
        SELECT id,source_hash,status,created_at,units,manifest,json_extract(manifest,'$.work_id') AS work_id,
               CASE WHEN json_type(result,'$.evidence')='object' THEN json_extract(result,'$.evidence')
                    ELSE result END AS observation
        FROM runs WHERE ticket_id=? AND rowid<=?
    ), observations AS (
        SELECT *, coalesce(json_type(observation,'$.probe') IN ('object','true'),0) AS probe FROM selected
    )
    SELECT id,source_hash,status,created_at,units,probe,
           json_type(observation,'$.verified')='true' AS verified,
           json_extract(manifest,'$.measurement') AS measurement,
           json_extract(manifest,'$.contract_digest') AS contract_digest,
           json_extract(manifest,'$.version_id') AS version_id,
           json_array_length(observation,'$.measurement_issues') AS measurement_issues,
           json_extract(observation,'$.metrics') AS metrics
    FROM observations{where} ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?""", args)
    runs = []
    legacy = None
    for row in rows[:_RUN_PAGE]:
        metrics = json.loads(row.pop("metrics") or "null")
        probe = bool(row["probe"])
        header = json.loads(row.pop("measurement") or "null")
        digest = row.pop("contract_digest")
        if not header and digest:
            if legacy is None:
                legacy = store.ticket(ticket_id)["spec"]
            header = header_for_run({"contract_digest": digest}, legacy, probe=probe)
        if not row["version_id"]:
            row.pop("version_id")
        if row.pop("measurement_issues"):
            row["measurement_incomplete"] = True
        fields = _numbers(metrics, 8)
        runs.append({**row, "run_id": row["id"], "probe": probe, "verified": bool(row["verified"] and not probe),
                     "kind": _kind(row["status"], probe),
                     "metrics": {redact(k)[:120]: v for k, v in fields.items()},
                     "metric_units": metric_units(header or {}, fields, redact)})
    return {"runs": runs, "through": anchor["id"], "next_offset": offset + _RUN_PAGE if len(rows) > _RUN_PAGE else None}


def _safe_frozen_path(path):
    if not isinstance(path, str) or not path or any(char in path for char in "\\:\x00"):
        return False
    logical = PurePosixPath(path)
    return not logical.is_absolute() and ".." not in logical.parts and logical.as_posix() == path and path != "."


def _run_redactor(redact, root):
    @lru_cache(maxsize=128)
    def clean(text):
        text = model_log(redact(text), root)
        return re.sub(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)",
                      "[credential omitted]", text)

    return clean


def _with_visible_artifacts(run, redact):
    manifest = run["manifest"]
    files = [item for item in manifest.get("artifacts", ())
             if isinstance(item, dict) and type(item.get("sample")) is int
             and _safe_frozen_path(item.get("stage")) and "/" not in item["stage"]
             and _safe_frozen_path(item.get("name")) and redact(item["stage"]) == item["stage"]
             and redact(item["name"]) == item["name"]]
    return {**run, "manifest": {**manifest, "artifacts": files}}


def _artifact_keys(files):
    # Prefer authored result files over logs in the short receipt and on its continuation page.
    return sorted(files, key=lambda key: not key.split("/", 2)[2].startswith("files/"))


def _artifact_reader(run_id):
    return {"tool": "read_run", "run_id": run_id, "key_argument": "artifact"}


def run_artifact_preview(run, spec, *, redact):
    root = spec.get("contract", {}).get("root")
    scoped = _with_visible_artifacts(run, _run_redactor(redact, root))
    keys = _artifact_keys(run_artifacts(scoped, spec))
    result = {"keys": keys[:_ARTIFACT_PREVIEW], "total": len(keys)}
    if keys:
        result["reader"] = _artifact_reader(run["id"])
    if len(keys) > _ARTIFACT_PREVIEW:
        result["next_read_run"] = {"run_id": run["id"], "offset": _ARTIFACT_PREVIEW}
    return result


def _launcher_cleanup_view(evidence, redact):
    cleanup = evidence.get("cleanup")
    if not isinstance(cleanup, dict) or cleanup.get("kind") != "launcher":
        return None
    return _redact_value({key: cleanup[key] for key in ("kind", "status", "target", "stage", "reason", "receipt_id",
                                                      "ticket_id", "run_id", "resource_id", "at") if key in cleanup}, redact)


def _run_observation(run, redact, can_read_source, fields):
    evidence = run["evidence"]
    result = {name: run.get(name) for name in ("id", "attempt_no", "parent_run_id", "ref_run_id", "source_hash",
                                               "status", "units", "created_at", "eval_key")}
    if version := run.get("manifest", {}).get("version_id"):
        result["version_id"] = version
    probe = evidence.get("probe")
    observed = {name: evidence[name] is True for name in ("verified", "promoted") if name in evidence}
    observed["metrics"] = {redact(k)[:120]: v for k, v in fields.items()}
    if cleanup := _launcher_cleanup_view(evidence, redact):
        observed["cleanup"] = cleanup
    if "status" in evidence:
        observed["status"] = run["status"]
    if _is_probe(probe):
        observed.update(probe=True, verified=False, promoted=False)
        if isinstance(probe, dict):
            probe_details = {}
            if isinstance(through_stage := probe.get("through_stage"), str):
                probe_details["through_stage"] = redact(through_stage)[:120]
            if isinstance(temporary_files := probe.get("temporary_files"), list):
                probe_details["temporary_files"] = [name for name in temporary_files if can_read_source(name)][:16]
            observed["probe"] = probe_details
    for name in ("measurement_issues", "promotion_issues"):
        if isinstance(items := evidence.get(name), list):
            observed[name] = [brief(item, redact=redact, limit=240) for item in items[:8]]
    if isinstance(paired := evidence.get("paired"), dict):
        comparison = {name: value for name, value in paired.items()
                      if name in ("median_improvement_percent", "mixed_directions", "valid_pairs", "sign_p_value")
                      and type(value) in (int, float, bool, type(None))}
        for name in ("paired_improvements", "confidence_interval_95"):
            if isinstance(values := paired.get(name), list):
                comparison[name] = [value for value in values[:24] if type(value) in (int, float, type(None))]
        if isinstance(metric := paired.get("metric"), str):
            comparison["metric"] = redact(metric)[:120]
        if run.get("ref_run_id") is not None:
            comparison["reference_run_id"] = run["ref_run_id"]
        if paired.get("reference") in ("baseline", "champion"):
            comparison["reference"] = paired["reference"]
        if isinstance(issues := paired.get("comparison_context_issues"), list):
            comparison["comparison_context_issues"] = [brief(item, redact=redact, limit=240) for item in issues[:8]]
        observed["paired"] = comparison
    stages = evidence.get("stages") or []
    if isinstance(stages, dict):
        stages = [{"name": name, **stage} for name, stage in stages.items() if isinstance(stage, dict)]
    result["stages"] = [{"name": redact(stage["name"])[:120],
                          **{key: stage[key] for key in ("exit_code", "timed_out", "cancelled")
                             if type(stage.get(key)) in (int, bool)}}
                         for stage in stages[:16] if isinstance(stage, dict) and isinstance(stage.get("name"), str)]
    if isinstance(context := evidence.get("comparison_context"), dict) and context:
        frozen = json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        result["comparison_context_digest"] = hashlib.sha256(frozen.encode("utf-8")).hexdigest()
    identity = run["manifest"].get("identity") or {}
    if isinstance(target := identity.get("target_identity"), str) and re.fullmatch(r"[0-9a-f]{64}", target):
        result["target_identity"] = target
    if (mode := identity.get("comparison_mode")) in ("baseline", "baseline_remeasurement", "single", "paired:baseline", "paired:champion"):
        result["comparison_mode"] = mode
    result["evidence"] = observed
    return result


def _run_execution_checks(run, spec):
    evidence = run["evidence"]
    execution = evidence.get("execution")
    target = execution.get("target") if isinstance(execution, dict) else None
    cleanup = evidence.get("cleanup")
    cleanup = cleanup if isinstance(cleanup, dict) else {}
    launcher = cleanup.get("kind") == "launcher"
    if target not in ("local", "ssh", "custom"):
        if launcher and cleanup.get("target") in ("custom", "local"):
            target = cleanup["target"]
        elif not launcher and cleanup.get("status") in ("not_started", "confirmed", "unknown"):
            target = "ssh"
        else:
            grant = spec.get("execution_grant") or {}
            digest = run["manifest"].get("contract_digest")
            declared = grant.get("contract", {}).get("target") if digest and grant.get("contract_digest") == digest else None
            target = declared.get("type") if isinstance(declared, dict) else declared
    checks = execution_checks(target if target in ("local", "ssh", "custom") else "unknown", evidence, status=run["status"])
    if launcher:
        checks["cleanup"] = {
            "confirmed": {"state": "verified", "evidence": "launcher_exited"},
            "not_started": {"state": "not_applicable", "evidence": "launcher_not_started"},
        }.get(cleanup.get("status"), {"state": "unknown", "evidence": "launcher_completion_unconfirmed"})
    return checks


def ticket_run_view(runtime, ticket_id, run_id=None, artifact=None, offset=0, query=None, *,
                    work_id=None, source_hash=None, status=None, stage=None, kind=None, since=None, until=None, through=None,
                    allows_source=None, artifact_max_bytes=None, artifact_raw_bytes=False, reader="read_run"):
    """Read only records and immutable file objects of the caller's bound ticket."""
    if type(offset) is not int or not 0 <= offset <= 2**63 - 1:
        raise _invalid_read("Invalid run read offset.", "Use a nonnegative offset or copy next_offset from the previous page.")
    filters = {"work_id": work_id, "source_hash": source_hash, "status": status, "stage": stage, "kind": kind, "since": since,
               "until": until, "through": through}
    for value in (run_id, artifact, *filters.values()):
        if value is not None and (not isinstance(value, str) or not value.strip() or "\x00" in value):
            raise _invalid_read("Invalid run read field.", "Use nonempty text or omit the field. Copy run IDs and file keys exactly.")
    if query is not None and (not isinstance(query, str) or artifact is not None and not query):
        raise _invalid_read("Invalid run search.", "Pass text to query, or omit query to read a page.")
    store = runtime.store
    if run_id is None:
        if artifact is not None:
            raise _invalid_read("An artifact needs a run ID.", "Call read_run with no arguments to find a run ID.")
        return _run_index(store, ticket_id, offset=offset, query=query, redact=runtime._redact, **filters)
    if any(value is not None for value in filters.values()):
        raise _invalid_read("Run index filters require an omitted run ID.", "For one run, use only run_id, artifact, offset and query.")
    run = store.run(run_id)
    if run is None or run["ticket_id"] != ticket_id:
        raise ToolProblem("run_unavailable", "No such run in this ticket.",
                          "Omit run_id to list this ticket's runs and use a returned ID.", execution_state="not_run")
    ticket = store.ticket(ticket_id)
    spec = ticket["spec"]
    grant = spec.get("execution_grant") or {}
    manifest = run["manifest"]
    try:
        contract = runtime.evaluator.contract(ticket_id)
    except (KeyError, TypeError, ValueError):
        # An old or interrupted run can still have diagnostics even if its source policy is unavailable.
        contract = None
    trusted = grant.get("trusted_execution_manifest") or {}
    digest = manifest.get("contract_digest")
    source_policy = contract is not None and (not digest or digest == grant.get("contract_digest"))
    root = contract.root if contract is not None else None

    redact = _run_redactor(runtime._redact, root)

    def can_read_source(name):
        return (source_policy and _safe_frozen_path(name) and name not in trusted and contract.allows(name)
                and (allows_source is None or allows_source(name)) and redact(name) == name)

    # Share file paging with the legacy reader while applying the ticket grant.
    scoped = _with_visible_artifacts(run, redact)
    try:
        view = _run_file_view(store, scoped, spec if contract is not None else {},
                              SimpleNamespace(root=root, allows=can_read_source),
                              redact=redact, artifact=artifact, offset=offset, query=query,
                              artifact_max_bytes=artifact_max_bytes, artifact_raw_bytes=artifact_raw_bytes)
    except (FileNotFoundError, StoreError):
        raise ToolProblem("artifact_object_unavailable", "The recorded file bytes are missing or invalid.",
                          "Read this run without artifact to review its diagnostics and other frozen files.",
                          execution_state="not_run") from None
    if artifact is not None:
        return view
    fields = _numbers(run["evidence"].get("metrics"), 24)
    result = _run_observation(run, redact, can_read_source, fields)
    if view.get("artifacts") or view.get("source_files"):
        view["reader"] = _artifact_reader(run["id"])
        if reader == "read_ticket":
            view["reader"].update(tool=reader, ticket_id=ticket_id)
    if offset == 0 and query is None:
        view["champion_run_id"] = ticket.get("champion_run_id")
        view["execution_checks"] = _run_execution_checks(run, spec)
        header = header_for_run(manifest, spec, probe=_is_probe(run["evidence"].get("probe")))
        view["metric_units"] = metric_units(header, fields, redact)
        view["kind"] = _kind(run["status"], _is_probe(run["evidence"].get("probe")))
        view["conditions"] = run_conditions(run, spec, redact)
        if header.get("primary_metric"):
            view["primary_metric"] = redact(header["primary_metric"])[:120]
        if directions := header.get("directions"):
            view["directions"] = {redact(k)[:120]: v for k, v in list(directions.items())[:24]}
    if problem := run_diagnostic(scoped, include_stderr=True, redact=redact, reader=reader):
        problem = {**problem}
        if isinstance(problem.get("stage"), str):
            problem["stage"] = redact(problem["stage"])[:120]
        if isinstance(problem.get("execution", {}).get("stage"), str):
            problem["execution"]["stage"] = redact(problem["execution"]["stage"])[:120]
        if "preparation" in problem:
            problem["preparation"] = _redact_value(problem["preparation"], redact)
        result["evidence"].update(diagnostic=problem, error=problem["error"])
        view["diagnostic"] = {key: value for key, value in problem.items() if key != "stderr_excerpt"}
        if "execution" in problem:
            view["execution"] = problem["execution"]
    return {**result, **view}


def _redact_value(value, redact):
    if isinstance(value, dict):
        return {redact(key)[:120]: _redact_value(item, redact) for key, item in list(value.items())[:12]}
    if isinstance(value, (tuple, list)):
        return [_redact_value(item, redact) for item in value[:12]]
    return brief(value, redact=redact, limit=240) if isinstance(value, str) else value


def run_artifacts(run, spec):
    manifest = run["manifest"]
    items = manifest.get("artifacts", ())
    files = {f"{item['sample']}/{item['stage']}/{item['name']}": item for item in items}
    # The model authored inline commands. Private launcher arguments from a saved
    # project are not part of the research view. Never substitute the live contract.
    grant = spec.get("execution_grant", {})
    if (spec.get("contract_source") == "inline" and grant.get("contract_digest")
            and grant["contract_digest"] == manifest.get("contract_digest")):
        stages = grant["contract"]["stages"]
        for item in items:
            name = item["stage"]
            if item["name"] == "stdout" and name in stages:
                stage = stages[name]
                recipe = dict(stage) if isinstance(stage, dict) else {"command": stage}
                recipe.pop("script", None)  # separate, verbatim artifact
                key = f"{item['sample']}/{name}/command.json"
                files[key] = {"template": recipe}
    return files


def run_view(store, run, spec, contract, *, redact, artifact=None, offset=0, query=None, include_checks=False):
    """Both agents see the same frozen observations and the same author files."""
    view = _run_file_view(store, run, spec, contract, redact=redact, artifact=artifact, offset=offset, query=query)
    if include_checks and artifact is None and offset == 0 and query is None:
        view["execution_checks"] = _run_execution_checks(run, spec)
    if artifact is None and (cleanup := _launcher_cleanup_view(run["evidence"], redact)):
        view["cleanup"] = cleanup
    if artifact is None and (diagnostic := run_diagnostic(run, redact=lambda text: model_log(redact(text), contract.root))):
        view["diagnostic"] = diagnostic
        if "execution" in diagnostic:
            view["execution"] = diagnostic["execution"]
    return view


def _run_file_view(store, run, spec, contract, *, redact, artifact, offset, query,
                   artifact_max_bytes=None, artifact_raw_bytes=False):
    files = run_artifacts(run, spec)
    trusted = (spec.get("execution_grant") or {}).get("trusted_execution_manifest") or {}
    sources = {f"source/{name}": record for name, record in run["manifest"].get("source", {}).items()
               if _safe_frozen_path(name) and name not in trusted and contract.allows(name)}
    identity = {"run_id": run["id"], "source_hash": run["source_hash"]}
    if version := run["manifest"].get("version_id"):
        identity["version_id"] = version
    keys = _artifact_keys(files)
    if artifact is None:
        if type(offset) is not int or offset < 0 or (query is not None and not isinstance(query, str)):
            raise ValueError("Supply a nonnegative index offset and a text filter")
        needle = (query or "").casefold()
        keys = [key for key in keys if needle in key.casefold()]
        paths = [path for path in sources if needle in path.casefold()]
        end = offset + _FILE_PAGE
        return {**identity, "artifacts": keys[offset:end], "artifact_count": len(keys), "source_files": paths[offset:end],
                "source_count": len(paths), "next_offset": end if max(len(keys), len(paths)) > end else None}

    if not isinstance(artifact, str):
        raise _invalid_read("Invalid artifact key.", "Copy a listed key or supply a relative path suffix.")
    visible = {**files, **sources}
    if artifact not in visible:
        # Keep an explicit source key in the source namespace. Never try another file with a similar name.
        matches = ([key for key in visible if key.endswith("/" + artifact)]
                   if _safe_frozen_path(artifact) and not artifact.startswith("source/") else [])
        if len(matches) > 1:
            candidates = []
            paired = run["evidence"].get("paired")
            pairs = paired.get("samples") if isinstance(paired, dict) else None
            order = ""
            if isinstance(pairs, list) and all(isinstance(pair, dict) and pair.get("order") in {"AB", "BA"}
                                               for pair in pairs):
                order = "".join(pair["order"] for pair in pairs)
            for key in matches[:_ARTIFACT_PREVIEW]:
                if key in sources:
                    candidates.append({"key": key, "kind": "source"})
                else:
                    sample, stage, _ = key.split("/", 2)
                    sample = files[key].get("sample", sample)
                    entry = {"key": key, "kind": "artifact", "sample": sample, "stage": stage}
                    if type(sample) is int and 0 < sample <= len(order):
                        entry["side"] = "reference" if order[sample - 1] == "A" else "candidate"
                    candidates.append(entry)
            raise ToolProblem("artifact_ambiguous", "More than one readable file has this relative path suffix.",
                              "Select an exact candidate key. Pass run_id and query to list more matches.",
                              **identity, candidates=candidates, match_count=len(matches), execution_state="not_run")
        if not matches:
            raise ToolProblem("artifact_unavailable", "This file is unavailable for the recorded run.",
                              "Use an exact listed key, or pass run_id and query to find a file.",
                              **identity, artifacts=keys[:_ARTIFACT_PREVIEW], artifact_count=len(keys),
                              source_files=list(sources)[:_ARTIFACT_PREVIEW], source_count=len(sources),
                              execution_state="not_run")
        artifact = matches[0]
    return {**identity, **artifact_page(store, visible, artifact, root=contract.root, redact=redact,
                                       offset=offset, query=query, max_bytes=artifact_max_bytes, raw_bytes=artifact_raw_bytes)}


def artifact_page(store, files, artifact, *, root=None, redact, offset=0, query=None, max_bytes=None, raw_bytes=False):
    if type(offset) is not int or offset < 0 or (query is not None and (not isinstance(query, str) or not query)):
        raise ValueError("Supply a nonnegative character offset and a nonempty search string")
    if not isinstance(artifact, str) or artifact not in files:
        raise ToolProblem("artifact_unavailable", "This file is unavailable for the recorded run.",
                          "Copy an exact key. Omit artifact to list keys.", artifacts=list(files)[:12])
    obj = files[artifact]
    if raw_bytes and (max_bytes is None or "hash" not in obj or artifact.startswith("source/")):
        raise ToolProblem("invalid_binary_artifact", "Supply a recorded output artifact for whole-byte analysis.",
                          "Use the exact key of a saved result artifact in this run.", execution_state="not_run")
    if max_bytes is not None:
        if offset or query is not None:
            raise ValueError("A whole artifact read cannot use an offset or filter")
        if "hash" in obj and store.object_path(obj["hash"]).lstat().st_size > max_bytes:
            raise ToolProblem("artifact_too_large", "The recorded file exceeds the analysis size limit.",
                              "Read selected rows with read_run or read_ticket and identify them as an excerpt.",
                              execution_state="not_run", max_bytes=max_bytes)
    if raw_bytes:
        digest = obj["hash"]
        content = store.read_object(digest)
        if len(content) > max_bytes:
            raise ToolProblem("artifact_too_large", "The recorded file exceeds the analysis size limit.",
                              "Use matching excerpts of the two outputs for diagnosis.", execution_state="not_run",
                              max_bytes=max_bytes)
        return {"artifact": artifact, "hash": digest, "content": content}
    if "template" in obj:
        text = json.dumps(obj["template"], ensure_ascii=False, indent=2)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    else:
        digest = obj["hash"]
        text = log_text(store.read_object(digest))
    text = model_log(redact(text), root)
    page = {"artifact": artifact, "total_chars": len(text), "hash": digest}
    if max_bytes is not None:
        if len(text.encode("utf-8")) > max_bytes:
            raise ToolProblem("artifact_too_large", "The readable text exceeds the analysis size limit.",
                              "Read selected rows with read_run or read_ticket and identify them as an excerpt.",
                              execution_state="not_run", max_bytes=max_bytes)
        return {**page, "offset": 0, "content": text, "next_offset": None}
    if query is not None:
        position = text.find(query, offset)
        if position < 0:
            return {**page, "match": None, "next_offset": None}
        page.update(match=position, line=text.count("\n", 0, position) + 1)
        offset = max(0, position - 600)
        next_offset = position + len(query)
    else:
        next_offset = offset + 2400
    return {**page, "offset": offset, "content": text[offset:offset + 2400],
            "next_offset": next_offset if next_offset < len(text) else None}
