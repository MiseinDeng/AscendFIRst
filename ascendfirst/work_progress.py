"""Small, read-only progress facts for a Planner's opening brief."""

import math
from collections import Counter

from .eval import VERIFIED
from .store import encode
from .workboard import work_returned


_HANDOFF_WINDOW = 16
_RUN_WINDOW = 16


def _handoffs(board, item):
    # An intent omits the issuing work ID. Matching it across issues still
    # requires the same role, brief, access, starting draft and supplied refs.
    # A cached handoff never creates a second work row.
    matching = board.store.query("""WITH recent AS (
        SELECT id FROM work_items WHERE ticket_id=? AND input_cut=? AND id<>?
        ORDER BY rowid DESC LIMIT ?
    ), handoffs AS (
        SELECT w.id,w.rowid,json_extract(w.context,'$.kind') AS kind,json_extract(w.context,'$.intent') AS intent
        FROM recent JOIN work_items w USING(id)
        WHERE json_extract(w.context,'$.kind') IN ('delegation','question')
    ), repeated AS (
        SELECT kind,intent FROM handoffs WHERE intent IS NOT NULL
        GROUP BY kind,intent HAVING count(*)>1 ORDER BY max(rowid) DESC LIMIT 1
    ) SELECT w.id,w.status,json_extract(w.context,'$.origin_hash') AS origin,
        json_extract(w.result,'$.source_hash') AS source,
        json_array_length(w.result,'$.pending') AS pending,
        coalesce(json_extract(w.result,'$.wait_for')<>'',0) AS explicit_wait,
        json_array_length(w.result,'$.runs') AS run_refs,
        json_type(w.context,'$.evidence') IS NOT NULL AND EXISTS (
            SELECT 1 FROM json_each(w.result,'$.runs') refs JOIN runs r
                ON r.id=refs.value AND r.ticket_id=w.ticket_id
            WHERE r.rowid>coalesce(json_extract(w.context,'$.evidence'),0)
                AND r.status NOT IN ('running','stale')
        ) AS new_run_ref
    FROM repeated JOIN handoffs USING(kind,intent) JOIN work_items w USING(id) ORDER BY w.rowid DESC""",
        (board.ticket_id, board.cut, item["id"], _HANDOFF_WINDOW))
    if not matching:
        return {}

    latest = matching[0]
    returned = [row for row in matching if work_returned(row["status"], row)]
    known_drafts = [row for row in returned if row["origin"] and row["source"]]
    # The dispatch records a ticket-local high-water mark. A receipt reused
    # from before that point still supplies a reference, but no new run row.
    facts = {"matching": len(matching), "last_work_id": latest["id"], "last_status": latest["status"],
             "changed_drafts": sum(row["origin"] != row["source"] for row in known_drafts),
             "unchanged_drafts": sum(row["origin"] == row["source"] for row in known_drafts),
             "returns_with_refs": sum(bool(row["run_refs"]) for row in returned),
             "returns_with_new_run_refs": sum(row["new_run_ref"] for row in returned)}
    counts = {"unknown_drafts": len(returned) - len(known_drafts),
              "explicit_waits": sum(row["status"] == "waiting" and row["explicit_wait"] for row in returned),
              "pending_commands": sum(bool(row["pending"]) for row in matching),
              "in_flight": sum(row["status"] in {"queued", "running", "suspended"} for row in matching)}
    facts.update({key: count for key, count in counts.items() if count})
    if returned and latest is not returned[0]:
        facts["last_returned_work_id"] = returned[0]["id"]
    return facts


def _paired_median(run, reference_source):
    paired = run.get("paired") or {}
    effect = paired.get("median_improvement_percent")
    if (paired.get("reference_run_id") and paired["reference_run_id"] == run["ref_run_id"]
            and reference_source and reference_source != run["source_hash"]
            and run["status"] == VERIFIED and run["verified"] and not run.get("measurement_issues")
            and paired.get("valid_pairs", 0) > 0 and type(effect) in {int, float} and math.isfinite(effect)):
        return effect


def _evaluations(board, detail):
    recent = detail["runs"][-_RUN_WINDOW:]
    if not recent:
        return {}
    # Only work-owned runs are experimental work in this brief. Automatic
    # champion-to-baseline comparisons lack a work owner. Reused receipts do
    # not insert a run row. Retain the recorded context and control in the
    # repeat identity, dropping only the nonce for a forced remeasurement.
    rows = board.store.query("""SELECT r.id,reference.source_hash AS reference_source,
        json_extract(r.manifest,'$.identity.comparison_mode') AS mode,
        json_remove(json_extract(r.manifest,'$.identity'),'$.repeat_spec.repeat_id') AS setup
    FROM json_each(?) ids JOIN runs r ON r.id=ids.value AND r.ticket_id=?
    JOIN work_items w ON w.id=json_extract(r.manifest,'$.work_id') AND w.ticket_id=r.ticket_id AND w.input_cut=?
    LEFT JOIN runs reference ON reference.id=r.ref_run_id AND reference.ticket_id=r.ticket_id
    WHERE r.units>0 AND r.status NOT IN ('running','stale')""",
        (encode([run["id"] for run in recent]), board.ticket_id, board.cut))
    owned = {row["id"]: row for row in rows}
    setups = Counter()
    sources = set()
    formal = probes = promoted = paired_count = nonpositive = 0
    last_run = last_probe_id = None
    for run in reversed(recent):
        row = owned.get(run["id"])
        if not row or not run["units"] or run["status"] in {"running", "stale"}:
            continue
        mode = row["mode"] or ""
        if run.get("probe") or mode.startswith("probe:"):
            probes += 1
            if last_probe_id is None:
                last_probe_id = run["id"]
            continue
        if mode != "single" and not mode.startswith("paired:"):
            continue
        formal += 1
        sources.add(run["source_hash"])
        promoted += bool(run.get("promoted"))
        setups[row["setup"], run.get("comparison_context_digest")] += 1
        effect = _paired_median(run, row["reference_source"])
        if effect is not None:
            paired_count += 1
            nonpositive += effect <= 0
        if last_run is None:
            last_run = {"id": run["id"], "status": run["status"]}
            if run["ref_run_id"]:
                last_run["ref_run_id"] = run["ref_run_id"]
            if effect is not None:
                last_run.update(paired_median_pct=effect, valid_pairs=run["paired"]["valid_pairs"])
    if not formal and not probes:
        return {}
    facts = {"formal_runs": formal, "probe_runs": probes}
    if formal:
        facts.update(sources=len(sources), repeat_measurements=sum(n - 1 for n in setups.values()),
                     promoted=promoted, last_run=last_run)
    elif last_probe_id:
        facts["last_probe_id"] = last_probe_id
    if paired_count:
        facts.update(paired_medians=paired_count, nonpositive_paired_medians=nonpositive)
    return facts


def planner_progress(board, item, detail):
    """Summarize recent persisted work within the current ticket and input cut."""
    facts = {}
    if handoffs := _handoffs(board, item):
        facts["handoffs"] = handoffs
    if evaluations := _evaluations(board, detail):
        facts["evaluations"] = evaluations
    return facts
