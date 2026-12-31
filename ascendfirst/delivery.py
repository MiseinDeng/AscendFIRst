"""Build an immutable result outside SQLite. Only a ticket settlement may publish it."""

import hashlib
import io
import json
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .actions import ActionConflict
from .eval import EvaluationBlocked, VERIFIED, digest, relative_path, source_identity
from .objectives import assess
from .store import encode, new_id, now


_SOURCE_DIRECTORY = "source"


def describe_met(assessment):
    run_id = assessment["champion_run_id"]
    if run_id == assessment["baseline_run_id"]:
        label = "首个修复版本" if assessment.get("initial_run_id") else "原始版本"
    else:
        label = "候选版本"
    parts = [f"{label} {run_id[:12]} 已通过独立校验并满足验收要求"]
    for item in assessment["criteria"]:
        if item["op"] == "verified":
            continue
        metric, value = item["metric"], item["actual"]
        if item["op"] == "improve_percent":
            pairs = item.get("paired_improvements", ())
            basis = f"{len(pairs)} 对测量的改善中位数" if pairs else "相对性能基线改善"
            parts.append(f"{metric} {basis} {value:.4g}%")
        else:
            parts.append(f"{metric} 实测 {value:.5g} {item['unit']}".rstrip())
    if assessment.get("sampling_note"):
        parts.append(assessment["sampling_note"])
    if assessment.get("initial_run_id"):
        parts.append("原始实现未通过验证，性能起点取首个合格版本" if assessment.get("performance_baseline")
                     else "原始实现未通过验证")
    return "。".join(parts) + "。"


@dataclass(frozen=True)
class PreparedDelivery:
    ticket_id: str
    attempt_no: int
    version: int
    run_id: str
    manifest: dict

    def publish(self, db, current):
        """Publish with the caller's ticket transaction, never during archive I/O."""
        if (current["id"], current["attempt_no"], current["version"], current["champion_run_id"]) != (
                self.ticket_id, self.attempt_no, self.version, self.run_id):
            raise ActionConflict("Ticket or champion changed while preparing the delivery")
        saved = db.execute("SELECT * FROM deliveries WHERE ticket_id=? AND attempt_no=? ORDER BY rowid DESC LIMIT 1",
                           (self.ticket_id, self.attempt_no)).fetchone()
        if saved and saved["run_id"] == self.run_id:
            previous = json.loads(saved["manifest"])
            if previous.get("assessment") == self.manifest.get("assessment"):
                return {**dict(saved), "manifest": previous}, False
        delivery = {"id": new_id(), "ticket_id": self.ticket_id, "attempt_no": self.attempt_no, "run_id": self.run_id,
                    "digest": self.manifest["hash"], "manifest": self.manifest, "created_at": now()}
        db.execute("""INSERT INTO deliveries(id,ticket_id,attempt_no,run_id,digest,manifest,created_at)
                      VALUES (:id,:ticket_id,:attempt_no,:run_id,:digest,:manifest,:created_at)""",
                   {**delivery, "manifest": encode(self.manifest)})
        return delivery, True


def source_available(run):
    return bool(run and run["status"] != "running" and run.get("units") and not run["evidence"].get("probe")
                and (run.get("manifest", {}).get("source") or run.get("manifest", {}).get("source_saved") is True))


def _write_source(store, archive, run):
    source = run["manifest"]["source"]
    identity = {name: {"hash": entry["hash"], "mode": entry["mode"]} for name, entry in source.items()}
    if source_identity(identity) != run["source_hash"] or any(not relative_path(name) for name in source):
        raise EvaluationBlocked("The recorded source manifest does not match this run")
    for name, entry in sorted(source.items()):
        info = zipfile.ZipInfo(f"{_SOURCE_DIRECTORY}/{name}")
        info.external_attr = (0o100600 | entry["mode"]) << 16
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, store.read_object(entry["hash"]))


def candidate_zip(store, run):
    """A reproducible download of recorded input files. Never settles a ticket or publishes a result."""
    if not source_available(run):
        raise EvaluationBlocked("No execution snapshot is available for this run")
    metadata = {key: run[key] for key in ("ticket_id", "id", "attempt_no", "source_hash", "status")}
    metadata.update(kind="run_source", verified=run["evidence"].get("verified") is True,
                    note="该次运行的源码快照。请独立复核，正式交付及验收结论以交付归档为准。")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        _write_source(store, archive, run)
        archive.writestr(zipfile.ZipInfo("candidate.json"), encode(metadata))
    return buffer.getvalue()


def was_champion(run, current_id):
    """Use the committed run, never a ranking recomputed from today's metrics."""
    evidence = run["evidence"]
    return (run["status"] == VERIFIED and evidence.get("verified") is True
            and not evidence.get("probe") and not evidence.get("measurement_issues")
            and not evidence.get("promotion_issues")
            and evidence.get("promoted", run["id"] == current_id) is True)


def _observation(result):
    # A runner can report arbitrary host metadata. Bind the observed conditions
    # by their recorded digest without copying logs, paths or credentials.
    fields = ("status", "verified", "promoted", "metrics", "unit_overrides")
    observed = {key: result[key] for key in fields if key in result}
    if context := result.get("comparison_context"):
        observed["comparison_context_digest"] = digest(context)
    return observed


def champion_zip(store, run):
    """Rebuild a selected run's proof from its own snapshot, with no ticket mutation."""
    if not source_available(run):
        raise EvaluationBlocked("No recorded source for this champion")
    manifest = run["manifest"]
    champion = {key: run[key] for key in ("id", "ticket_id", "attempt_no", "created_at", "parent_run_id",
                                          "ref_run_id", "status", "source_hash", "eval_key")}
    champion.update(source_dir=_SOURCE_DIRECTORY, version_id=manifest.get("version_id"),
                    contract_digest=manifest.get("contract_digest"), evidence=_observation(run["evidence"]))
    measurement = manifest.get("measurement", {})
    champion["measurement"] = {key: measurement[key] for key in ("primary_metric", "metric_units", "directions")
                               if key in measurement}
    if paired := run["evidence"].get("paired"):
        fields = ("metric", "reference_run_id", "reference", "median_improvement_percent",
                  "confidence_interval_95", "sign_p_value", "valid_pairs", "paired_improvements", "mixed_directions")
        comparison = {key: paired[key] for key in fields if key in paired}
        comparison["samples"] = [
            {"order": sample["order"], "a": _observation(sample["a"]), "b": _observation(sample["b"]),
             "improvement_percent": sample.get("improvement_percent")}
            for sample in paired["samples"]]
        champion["evidence"]["paired"] = comparison
    report = {"kind": "champion", "champion": champion,
              "note": "本包记录该版本晋升时的受测源码和评测依据。工单验收结论请查看冻结交付。"}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        _write_source(store, archive, run)
        for name, content in (("champion.diff", run["diff"]), ("evaluation.json", encode(report))):
            archive.writestr(zipfile.ZipInfo(name), content, compress_type=zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def prepare(store, ticket, run_id=None, *, inputs=()):
    run_id = run_id or ticket["champion_run_id"]
    run = store.run(run_id)
    if (not run or run["ticket_id"] != ticket["id"] or run["id"] != ticket["champion_run_id"]
            or run["status"] != VERIFIED or run["evidence"].get("verified") is not True):
        raise EvaluationBlocked("Stage delivery requires the current verified champion")
    manifest = run["manifest"]
    summary = {key: ticket[key] for key in ("id", "goal", "project_id", "attempt_no", "version")}
    summary["originals"] = ticket["spec"].get("originals", [])
    summary["steering"] = [item for item in inputs if item["kind"] == "steer"]
    assessment = assess(ticket, inputs, store.run_summaries(
        ticket["id"], include_comparisons=True, comparison_run_id=ticket["champion_run_id"]))
    exported_manifest = {**manifest, "source_dir": _SOURCE_DIRECTORY}
    exported_run = {**run, "manifest": exported_manifest, "source_dir": _SOURCE_DIRECTORY}
    report = {"ticket": summary, "champion": exported_run, "manifest": exported_manifest, "assessment": assessment}
    related = []
    for label in ("initial", "baseline", "evidence"):
        key = assessment.get(label + "_run_id")
        if key and key != run_id:
            item = store.run(key)
            report[label] = {k: item[k] for k in ("id", "source_hash", "eval_key", "status", "evidence")}
            related.append((label, item["manifest"].get("artifacts", [])))
    with tempfile.TemporaryDirectory(dir=store.state_dir) as temporary:
        path = Path(temporary) / "delivery.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            _write_source(store, archive, run)
            for item in manifest["artifacts"]:
                name = f"artifacts/{item['sample']}/{item['stage']}/{item['name']}"
                archive.writestr(name, store.read_object(item["hash"]))
            archive.writestr("champion.diff", run["diff"])
            for label, artifacts in related:
                for item in artifacts:
                    name = f"{label}/artifacts/{item['sample']}/{item['stage']}/{item['name']}"
                    archive.writestr(name, store.read_object(item["hash"]))
            archive.writestr("evaluation.json", encode(report))
        obj = store.put_object(path)
    metadata = {**obj, "source_hash": run["source_hash"], "eval_key": run["eval_key"],
                "contract_digest": manifest["contract_digest"], "artifacts": manifest["artifacts"],
                "assessment": assessment}
    return PreparedDelivery(ticket["id"], ticket["attempt_no"], ticket["version"], run_id, metadata)


def read_archive(store, delivery):
    # Older records may carry a path to their original ZIP. New deliveries have a single object.
    if "path" in delivery["manifest"]:
        content = Path(delivery["manifest"]["path"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != delivery["digest"]:
            raise ValueError("Delivery archive checksum changed")
        return content
    return store.read_object(delivery["digest"])
