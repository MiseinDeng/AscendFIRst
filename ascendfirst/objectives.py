"""A ticket's approved criteria and the evidence for the current source, independent of selection."""

import math
import operator
import re
from decimal import Decimal, InvalidOperation

from .eval import VERIFIED, failed_initial, improvement, median, median_interval_95, observed_context_required


_COMPARE = {"at_most": operator.le, "below": operator.lt, "at_least": operator.ge,
            "above": operator.gt, "improve_percent": operator.ge}
_UPPER = {"at_most", "below"}
_REFERENCES = ("initial_source", "performance_baseline")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


_BOUND = {
    "at_most": r"<=|≤|不超过|不高于|至多|\bat most|\bno more than",
    "at_least": r">=|≥|不低于|不少于|至少|\bat least|\bno less than",
    "below": r"<|低于|小于|\bbelow|\bless than",
    "above": r">|高于|大于|超过|\babove|\bmore than",
}
_LITERAL = r"\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[Ee][+-]?\d+)?)"
_CLAUSE_END = re.compile(r"[\r\n。！？!?；;]|\.(?=\s|$)")
_SENTENCE_END = re.compile(r"[。！？!?]|\.(?=\s|$)")
_CLAUSE_SEPARATOR = re.compile(r"[\r\n：:；;]|(?<!\d)[，,]|[，,](?!\s*\d)")
_NUMERIC_BOUND = re.compile(r"(?:" + "|".join(_BOUND.values()) + r")" + _LITERAL, re.IGNORECASE)
_NEGATION = re.compile(r"[不没未无勿莫别非否禁]|\b(?:no|not|never|without)\b|n['’]t\b", re.IGNORECASE)


def _literal_clause(text, clause):
    for sentence in _SENTENCE_END.split(text):
        if sentence.strip() == clause:
            return True
        parts = [part.strip() for part in _CLAUSE_SEPARATOR.split(sentence)]
        if clause in parts and not any(_NEGATION.search(_NUMERIC_BOUND.sub("", part))
                                       for part in parts if part != clause):
            return True
    return False


def _quoted_bound(term, originals, metric):
    """Accept a complete, literal metric clause, never a fragment about a number."""
    if not (metric and (quote := term.get("quote"))):
        return False
    clauses = [text.strip() for text in _CLAUSE_END.split(quote) if text.strip()]
    if len(clauses) != 1:
        return False
    clause = clauses[0]
    name = re.escape(metric["name"])
    name = rf"(?-i:{name}|`{name}`)"
    op = term["op"]
    if op == "improve_percent":
        if term.get("reference") == "initial_source":
            return False
        verb = "improve|increase|提高" if metric.get("direction") in {"max", "higher"} else "improve|reduce|降低"
        reference = rf"(?:{verb})\s*{name}\s*(?:by\s+)?"
        pattern = reference + "(?:" + _BOUND["at_least"] + ")?" + _LITERAL + r"\s*(?:[%％]|percent)"
    else:
        unit = term.get("unit") or metric.get("unit")
        pattern = name + r"\s*(?:" + _BOUND[op] + ")" + _LITERAL
        if unit:
            pattern += r"\s*(?-i:" + re.escape(unit) + ")"
    match = re.fullmatch(pattern, clause, re.IGNORECASE)
    if match is None:
        return False
    for row in originals:
        if quote in row["content"] and _literal_clause(row["content"], clause):
            try:
                return Decimal(match[1]) == Decimal(str(term["value"]))
            except InvalidOperation:
                return False
    return False


def unattributed_targets(options, originals, metrics):
    # Free text 'requirement' means mandatory independent review. A model cannot
    # create that external dependency on its own. Direct or approved terms stand.
    declared = {metric["name"]: metric for metric in metrics}
    return [key for key, term in options.get("criteria", {}).items()
            if "requirement" in term or "value" in term and not _quoted_bound(
                term, originals, declared.get(term["metric"]))]


def validate_objectives(contract, options, *, previous=None):
    """Validate at the approval boundary. An unavailable metric remains explicitly unresolved."""
    if not isinstance(options, dict) or not isinstance(options.get("criteria", {}), dict):
        raise ValueError("Criteria must be an object keyed by stable requirement IDs")
    if previous is not None and options.keys() - {"criteria", "continue_research"}:
        raise ValueError("A goal revision cannot change execution permissions or budgets")
    if type(options.get("continue_research", False)) is not bool:
        raise ValueError("continue_research must be boolean")
    if "research_note" in options and not _text(options["research_note"]):
        raise ValueError("Supply a nonempty research note or omit it")
    units = {m["name"]: m.get("unit") for m in contract.metrics}
    for key, term in options.get("criteria", {}).items():
        if not _text(key) or key.strip() != key:
            raise ValueError("Each criterion requires a nonempty ID")
        if term is None and previous and any(row["id"] == key for row in previous["criteria"]):
            continue
        if not isinstance(term, dict):
            raise ValueError(f"Supply a criterion or explicitly remove an existing one: {key}")
        if term == {"op": "verified"} or term.keys() == {"requirement"} and _text(term["requirement"]):
            continue
        if (term.keys() - {"metric", "op", "value", "unit", "reference", "quote"}
                or "quote" in term and not _text(term["quote"]) or not _text(term.get("metric"))
                or not _text(term.get("op")) or term["op"] not in _COMPARE or not _number(term.get("value"))):
            raise ValueError(f"Invalid criterion {key}. Supply metric, op and finite value, or requirement text.")
        if "reference" in term and (term["op"] != "improve_percent" or term["reference"] not in _REFERENCES):
            raise ValueError(f"Criterion {key} may select a reference only for relative improvement")
        expected = "%" if term["op"] == "improve_percent" else units.get(term["metric"])
        if "unit" in term and (not _text(term["unit"]) or expected and term["unit"] != expected):
            raise ValueError(f"Criterion {key} must use the declared unit {expected}")


def _current(spec, inputs):
    terms = dict(spec.get("criteria", {}))
    ongoing = spec.get("continue_research", False)
    revision = 0
    for item in inputs:
        if item["kind"] != "steer" or not isinstance(item["body"], dict):
            continue
        changes = item["body"].get("changes")
        if not changes:
            continue
        revision = item["seq"]
        ongoing = changes.get("continue_research", ongoing)
        for key, term in changes.get("criteria", {}).items():
            if term is None:
                terms.pop(key, None)
            else:
                terms[key] = term
    return terms, ongoing, revision


def _usable(run):
    return (run and run["status"] == VERIFIED and run["evidence"].get("verified") is True
            and not run["evidence"].get("measurement_issues"))


def _has_context(evidence):
    value = evidence.get("comparison_context")
    return isinstance(value, dict) and bool(value)


def _comparable(origin, winner, require_observation):
    left, right = origin["manifest"], winner["manifest"]
    fields = ("trusted_runner_digest", "target_identity", "environment_fingerprint", "input_set_digest",
              "measurement_protocol", "evaluator_version")
    return (left.get("contract_digest") == right.get("contract_digest")
            and all(left.get("identity", {}).get(k) == right.get("identity", {}).get(k) for k in fields)
            and origin["evidence"].get("unit_overrides", {}) == winner["evidence"].get("unit_overrides", {})
            and (not require_observation or all(_has_context(row["evidence"]) for row in (origin, winner)))
            and origin["evidence"].get("comparison_context") == winner["evidence"].get("comparison_context"))


def _against_frozen_source(run, contract_digest):
    manifest = run["manifest"]
    return (bool(contract_digest) and manifest.get("contract_digest") == contract_digest
            and manifest.get("identity", {}).get("source_identity") == run["source_hash"])


def _performance_baseline(ticket, by_id, repair_witness=None):
    origin = by_id.get(ticket["baseline_run_id"])
    if not _usable(origin):
        return None, None
    grant = ticket["spec"].get("execution_grant", {})
    original_hash, contract_digest = grant.get("baseline_source_hash"), grant.get("contract_digest")
    proof = {"basis": "initial_source", "run_id": origin["id"], "source_hash": origin["source_hash"]}
    if not original_hash or origin["source_hash"] == original_hash:
        return origin, proof
    association = origin["evidence"].get("performance_baseline")
    if not isinstance(association, dict) or association.get("basis") != "first_qualified_repair":
        return None, None
    initial_id = association.get("initial_run_id")
    initial = by_id.get(initial_id) if isinstance(initial_id, str) else None
    if (not initial or initial["source_hash"] != original_hash or not failed_initial(initial)
            or initial["manifest"].get("identity", {}).get("comparison_mode") != "baseline"
            or origin["manifest"].get("identity", {}).get("comparison_mode") not in {"single", "baseline_remeasurement"}
            or not all(_against_frozen_source(run, contract_digest) for run in (initial, origin))):
        return None, None
    ids = list(by_id)
    start, finish = ids.index(initial_id), ids.index(origin["id"])
    if start >= finish:
        return None, None
    if repair_witness is None:
        for key in ids[:finish]:
            earlier = by_id[key]
            if not _against_frozen_source(earlier, contract_digest):
                continue
            if _usable(earlier) or (earlier["source_hash"] == original_hash and earlier["status"] == VERIFIED
                                    and earlier["evidence"].get("verified") is True):
                return None, None
    elif repair_witness(origin, original_hash, contract_digest):
        return None, None
    return origin, {**proof, "basis": "first_qualified_repair", "initial_run_id": initial_id,
                    "initial_source_hash": original_hash}


def _compared_conditions(samples, require_observation):
    results = [pair[side] for pair in samples for side in ("a", "b")]
    expected = results[0].get("comparison_context")
    return (all(result.get("comparison_context") == expected for result in results)
            and (not require_observation or all(_has_context(result) for result in results)))


def _observations(ticket, terms, by_id, origin, proof, pair_runs=None):
    """Use one observation for every criterion. Never compose gains across a chain of champions."""
    winner = by_id.get(ticket["champion_run_id"])
    if not _usable(winner):
        return None, None, False
    contract = ticket["spec"].get("contract", {})
    known = {m["name"] for m in contract.get("metrics", [])}
    if not origin or not any(t.get("op") == "improve_percent" and t["metric"] in known
                             and (t.get("reference") != "initial_source" or proof["basis"] == "initial_source")
                             for t in terms.values()):
        return winner, None, False
    require_observation = observed_context_required(contract)
    if winner["source_hash"] == origin["source_hash"]:
        return winner, winner if not require_observation or _has_context(winner["evidence"]) else None, False
    # A fresh paired measurement of this exact source may live in a separate run.
    for run in pair_runs(winner, origin) if pair_runs is not None else reversed(by_id.values()):
        if run["source_hash"] != winner["source_hash"] or not _usable(run):
            continue
        paired = run["evidence"].get("paired")
        if (paired and paired.get("reference_run_id") == origin["id"]
                and run.get("ref_run_id") == origin["id"] and paired.get("samples")
                and _compared_conditions(paired["samples"], require_observation)):
            return run, origin, False
    if winner["evidence"].get("paired") or not _comparable(origin, winner, require_observation):
        return winner, None, True
    return winner, origin, False


def _measure(term, metric, run, origin, proof):
    if "requirement" in term:
        return {"reason": "Requires independent review"}
    if not metric:
        return {"reason": "Metric not declared in the project contract"}
    if not run:
        return {"reason": "No verified champion"}
    name = metric["name"]
    evidence = run["evidence"]
    actual = evidence["metrics"].get(name)
    paired = evidence.get("paired")
    if term["op"] != "improve_percent":
        values = [pair["b"]["metrics"].get(name) for pair in paired["samples"]] if paired else [actual]
        if not values or not all(_number(value) for value in values):
            return {"reason": "Metric not measured for every candidate observation"}
        upper = term["op"] in _UPPER
        return {"actual": (max if upper else min)(values), "unit": metric.get("unit", term.get("unit", "")),
                "aggregation": ("maximum_observed" if upper else "minimum_observed") if len(values) > 1
                else "single_observation", "observations": len(values)}
    if not _number(actual):
        return {"reason": "Metric not measured for this source"}
    if term.get("reference") == "initial_source" and proof and proof["basis"] == "first_qualified_repair":
        return {"reason": "The initial source failed verification; the first verified repair is a different source"}
    if not origin:
        return {"reason": "No comparable measurement against the performance baseline"}
    maximize = metric.get("direction") in {"max", "higher"}
    compared = bool(paired) and origin["id"] != run["id"]
    if compared:
        observations = [(pair["a"]["metrics"].get(name), pair["b"]["metrics"].get(name))
                        for pair in paired["samples"]]
    else:
        observations = [(origin["evidence"]["metrics"].get(name), actual)]
    changes = [improvement(a, b, maximize) if _number(a) and _number(b) else None for a, b in observations]
    if None in changes:
        return {"reason": "Missing or undefined relative measurement"}
    result = {"actual": median(changes), "unit": "%", "baseline": median(a for a, _ in observations),
              "measured": actual, "metric_unit": metric.get("unit", ""), "baseline_basis": proof["basis"],
              "baseline_run_id": proof["run_id"], "baseline_source_hash": proof["source_hash"]}
    if compared:
        result.update(paired_improvements=changes, mixed_directions=min(changes) < 0 < max(changes),
                      confidence_interval_95=median_interval_95(changes))
    return result


def assess(ticket, inputs, runs, *, repair_witness=None, pair_runs=None):
    spec = ticket["spec"]
    terms, ongoing, revision = _current(spec, inputs)
    metrics = {m["name"]: m for m in spec.get("contract", {}).get("metrics", [])}
    by_id = {r["id"]: r for r in runs if r["ticket_id"] == ticket["id"]}
    baseline, proof = _performance_baseline(ticket, by_id, repair_witness)
    run, origin, needs_pair = _observations(ticket, terms, by_id, baseline, proof, pair_runs)
    rows = []
    for key, term in terms.items():
        if term.get("op") == "verified":
            rows.append({"id": key, **term, "state": "met" if run else "insufficient"})
            continue
        measurement = _measure(term, metrics.get(term.get("metric")), run, origin, proof)
        state = "insufficient"
        if "actual" in measurement:
            state = "met" if _COMPARE[term["op"]](measurement["actual"], term["value"]) else "unmet"
        rows.append({"id": key, **term, **measurement, "state": state})
    states = {row["state"] for row in rows}
    status = next((s for s in ("unmet", "insufficient", "met") if s in states), "unspecified")
    result = {"status": status, "revision": revision, "criteria": rows, "continue_research": ongoing,
            "baseline_run_id": ticket["baseline_run_id"], "champion_run_id": ticket["champion_run_id"],
            "evidence_run_id": run["id"] if run else None, "needs_baseline_pair": needs_pair}
    paired = [item for item in rows if item.get("paired_improvements")]
    if any(item["mixed_directions"] for item in paired):
        result["sampling_note"] = "部分指标在不同对测中有快有慢，尚不能确认收益稳定"
    elif any(item["confidence_interval_95"][0] is None for item in paired):
        result["sampling_note"] = "配对数较少，无法给出有限的 95% 中位数区间，验收仅反映本次测量"
    elif any(item["state"] == "met" and item["confidence_interval_95"][0] < item["value"] for item in paired):
        result["sampling_note"] = "改善率中位数达到目标，但配对区间下限低于目标，仍需复验"
    if run and _has_context(run["evidence"]):
        observed = run["evidence"]["comparison_context"].get("protocol")
        if observed and isinstance(observed, (str, dict)):
            result["measured_protocol"] = observed
    if proof and proof["basis"] == "first_qualified_repair":
        result["initial_run_id"] = proof["initial_run_id"]
    if proof and metrics:
        result["performance_baseline"] = proof
        if proof["basis"] == "first_qualified_repair":
            result["baseline_reason"] = ("The initial source failed verification. Relative performance uses "
                                         "the first verified repair as its baseline.")
    return result
