"""Conditions for waking long-running research, independent of model prose."""

from hashlib import sha256
import shutil

from .budget import timed
from .eval import VERIFIED
from .store import encode


# Preserve space for the database, the last receipts and user controls.
RESERVE_BYTES = 256 * 1024 * 1024
EVIDENCE_CHECKS = (1800, 7200, 28800, 115200)


class FairYield(Exception):
    """Release the scheduler after a complete tool group for another ready ticket."""


class WorkYield(Exception):
    """Release one work slot for an older queued assignment in the same ticket."""


def extended(ticket):
    grant = ticket["spec"].get("execution_grant", {})
    return ticket["spec"].get("continue_research", False) or timed(grant.get("budget_grant", {}))


def ordinary_without_cycle_limit(ticket, limits):
    return "max_cycles" not in limits and not extended(ticket)


def storage_available(state_dir):
    return shutil.disk_usage(state_dir).free >= RESERVE_BYTES


def _acceptance_signal(assessment):
    if not assessment:
        return None
    fields = ("revision", "status", "continue_research", "needs_baseline_pair", "sampling_note", "measured_protocol")
    terms = ("op", "metric", "value", "unit", "reference", "requirement", "state")
    return {
        **{key: assessment[key] for key in fields if key in assessment},
        "baseline_basis": (assessment.get("performance_baseline") or {}).get("basis"),
        "criteria": {row["id"]: {key: row[key] for key in terms if key in row}
                     for row in assessment.get("criteria", ())},
    }


def has_current_stage(detail):
    last = detail.get("last_delivery")
    current = _acceptance_signal(detail.get("assessment"))
    return bool(last and last["run_id"] == detail["champion_run_id"]
                and current and _acceptance_signal(last["manifest"].get("assessment")) == current)


def _observation_key(run, sources):
    source = run.get("source_hash")
    if not source or run.get("probe") or not run.get("units"):
        return None
    context = run.get("comparison_context_digest")
    status = run["status"]
    pair = run.get("paired") or {}
    reference_id = pair.get("reference_run_id")
    reference = sources.get(reference_id)
    if reference_id and (not reference or reference == source):
        return None
    if status == VERIFIED and run.get("verified") and not run.get("measurement_issues"):
        if not reference:
            return ("verified", source, context)
        median = pair.get("median_improvement_percent")
        if median is not None:
            direction = "mixed" if pair.get("mixed_directions") else (median > 0) - (median < 0)
            return ("comparison", source, reference, context, direction)
    if status in {"failed", "unverified"} or (status == VERIFIED and run.get("measurement_issues")):
        problem = run.get("diagnostic") or {}
        # A failed control does not establish anything about an untested candidate.
        subject = reference if problem.get("failed_side") == "reference" else source
        return ("failure", subject, context, problem.get("code", status), problem.get("stage"))
    return None


def _observations(runs):
    runs = tuple(runs)
    sources = {run["id"]: run.get("source_hash") for run in runs}
    representatives = {}
    for run in runs:
        if key := _observation_key(run, sources):
            representatives.setdefault(encode(key), run["id"])
    return sources, representatives


def review_request(detail, summary, basis):
    """Give a second decision-maker actual counterexamples, not a no-gain counter."""
    _, observations = _observations(detail["runs"])
    refs = list(observations.values())[-4:]
    return {"reason": "Review the remaining research options", "review_basis": basis,
            "unresolved": summary[:1000], "evidence_refs": refs}


def evidence_basis(ticket, runs):
    """Wake for distinct results or changes in acceptance, independently of receipt IDs."""
    sources, observations = _observations(runs)
    return _basis(ticket, sources, observations)


def selection_basis(ticket, runs):
    """The part of a wait decision which can change independently of new run observations."""
    return _basis(ticket, {run["id"]: run.get("source_hash") for run in runs}, ())


def _basis(ticket, sources, observations):
    selected = [sources.get(ticket.get(key)) for key in ("baseline_run_id", "champion_run_id")]
    facts = [selected, sorted(observations), _acceptance_signal(ticket.get("assessment"))]
    return sha256(encode(facts).encode()).hexdigest()


def observation_signals(runs, sources, *, measurements=True):
    """Emit stable classes, plus measured values for waits that also care about remeasurement."""
    for run in runs:
        key = _observation_key(run, sources)
        if not key:
            continue
        yield run["id"], key, None
        if not measurements or key[0] not in {"verified", "comparison"}:
            continue
        metrics = run.get("metrics") or {}
        paired = run.get("paired") or {}
        median = paired.get("median_improvement_percent")
        if not metrics and median is None:
            continue
        signature = encode([key, metrics, median, paired.get("paired_improvements"), paired.get("valid_pairs")])
        yield run["id"], key, signature


def has_new_measurements(runs, arrivals):
    """Compare completed observations, not receipt IDs, when waking an idle ticket."""
    if not arrivals:
        return False
    sources = {run["id"]: run.get("source_hash") for run in runs}
    previous, incoming = set(), set()
    for run_id, _, signature in observation_signals(runs, sources):
        if signature is not None:
            (incoming if run_id in arrivals else previous).add(signature)
    return bool(incoming - previous)


def next_check(reason, count, now, deadline, *, earliest=None):
    if reason in {"no_new_evidence", "work_dependency"}:
        delay = EVIDENCE_CHECKS[min(count, len(EVIDENCE_CHECKS) - 1)]
    elif reason == "waiting_storage":
        delay = 60
    else:
        # The gateway has already tried the immediate transport retries.
        delay = min(900, 5 * (2 ** min(count, 8)))
    wake = max(now + delay, earliest or 0)
    return min(wake, deadline) if deadline is not None else wake


def queue_head(store, now):
    """Oldest eligible ticket, otherwise the first timer. New instructions take precedence."""
    return store.one("""SELECT t.id,
        CASE WHEN EXISTS(SELECT 1 FROM inputs i WHERE i.ticket_id=t.id
                         AND i.seq>coalesce(json_extract(c.progress,'$.wait_cut'),c.cut))
                  OR (json_extract(c.progress,'$.wait_reason') IN ('no_new_evidence','work_dependency') AND (
                      EXISTS(SELECT 1 FROM runs r WHERE r.ticket_id=t.id
                             AND r.rowid>json_extract(c.progress,'$.wait_through') AND r.status!='running')
                      OR EXISTS(SELECT 1 FROM json_each(c.progress,'$.wait_running') h
                                CROSS JOIN runs r ON r.id=h.value WHERE r.ticket_id=t.id AND r.status!='running')
                      OR (json_type(c.progress,'$.wait_anchors')='array' AND (
                          t.baseline_run_id IS NOT json_extract(c.progress,'$.wait_anchors[0]')
                          OR t.champion_run_id IS NOT json_extract(c.progress,'$.wait_anchors[1]')))))
                 THEN 0 ELSE coalesce(json_extract(c.progress,'$.retry_at'),0) END AS wake
        FROM tickets t LEFT JOIN cycles c ON c.ticket_id=t.id AND c.attempt_no=t.attempt_no
        WHERE t.status='queued'
        ORDER BY CASE WHEN wake<=? THEN 0 ELSE wake END,t.queued_at,t.id LIMIT 1""", (now,))
