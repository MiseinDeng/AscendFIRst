import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from ascendfirst.coder import TicketCoder
from ascendfirst.eval import ProjectContract, VERIFIED, digest
from ascendfirst.evidence import run_artifact_preview, run_view, ticket_run_reader_tool, ticket_run_view
from ascendfirst.feedback import ToolProblem
from ascendfirst.store import Store, encode


class EvidenceNavigation(unittest.TestCase):
    def setUp(self):
        with_root = tempfile.TemporaryDirectory()
        self.addCleanup(with_root.cleanup)
        self.root = Path(with_root.name).resolve() / "project"
        self.root.mkdir()
        self.store = Store(self.root.parent / "state")
        self.addCleanup(self.store.close)
        self.project = self.store.save_project({"root": str(self.root)})["id"]
        self.digest = "d" * 64
        self.spec = {"execution_grant": {"contract_digest": self.digest,
                                         "trusted_execution_manifest": {"trusted.txt": "seal"}}}
        self.ticket = self.store.create_ticket(self.project, "Measure the candidate", self.spec)["id"]
        self.contract = ProjectContract({"writable": ["*.txt"], "stages": {"check": ["{python}", "check.py"]}}, self.root)
        self.runtime = SimpleNamespace(store=self.store, ticket=self.store.ticket,
                                       evaluator=SimpleNamespace(contract=Mock(return_value=self.contract)),
                                       _redact=lambda text: text.replace("configured-secret", "[redacted]"))

    def record(self, number, status=VERIFIED, *, ticket=None, ref=None, legacy=False, manifest=None, **evidence):
        run = f"run-{number:02}"
        source = hashlib.sha256(run.encode()).hexdigest()
        result = {"status": status, "verified": status == VERIFIED, "metrics": {"cost": number}, **evidence}
        day = number % 28 or 28
        self.store.write("""INSERT INTO runs(id,ticket_id,attempt_no,parent_run_id,ref_run_id,source_hash,eval_key,
                         status,units,manifest,result,created_at) VALUES (?,?,1,NULL,?,?,?,?,1,?,?,?)""",
                         (run, ticket or self.ticket, ref, source, "e" * 64, status, encode(manifest or {}),
                          encode({"evidence": result} if legacy else result), f"2026-12-{day:02}T04:00:00+00:00"))
        return run

    def read(self, *args, **kwargs):
        return ticket_run_view(self.runtime, self.ticket, *args, **kwargs)

    def test_non_champion_receipt_identifies_the_deliverable_without_an_uncertain_effect(self):
        champion, other = self.record(1), self.record(2)
        self.store.write("UPDATE tickets SET champion_run_id=?, status='running' WHERE id=?", (champion, self.ticket))
        save = Mock(return_value={"id": "stage", "manifest": {"assessment": {}}})
        coder = TicketCoder(self.runtime, self.ticket, attempt_no=self.store.ticket(self.ticket)["attempt_no"],
                            save_stage=save)
        self.assertEqual(self.read(other)["champion_run_id"], champion)
        with self.assertRaises(ToolProblem) as caught:
            coder.deliver("Measured the candidate", other)
        self.assertEqual(caught.exception.code, "not_current_champion")
        self.assertEqual(caught.exception.details["execution_state"], "not_run")
        self.assertEqual(caught.exception.details["champion_run_id"], champion)
        save.assert_not_called()
        self.assertEqual(coder.deliver("Freeze current")["run_id"], champion)
        save.assert_called_once_with(champion, "Freeze current")

    def test_read_back_early_failure_through_paged_index_and_filters(self):
        baseline = self.record(1)
        first_failure = self.record(2, "failed", legacy=True, stages={"old-build": {"exit_code": 1}})
        for number in range(3, 10):
            self.record(number)
        probe = self.record(10, "stages_passed", probe={"through_stage": "quick-test"})
        partial = self.record(11, "running")
        first = self.read()
        self.assertEqual(len(first["runs"]), 8)
        self.assertEqual(first["runs"][0]["run_id"], partial)
        self.assertNotIn(first_failure, {item["run_id"] for item in first["runs"]})
        # New records, including an out-of-order timestamp, must not shift this page series.
        self.record(12)
        self.record(29)
        second = self.read(offset=first["next_offset"], through=first["through"])
        self.assertEqual([row["run_id"] for row in second["runs"]], ["run-03", first_failure, baseline])
        self.assertIsNone(second["next_offset"])

        failure, = self.read(kind="failure", status="failed", stage="old-build")["runs"]
        self.assertEqual(failure["run_id"], first_failure)
        self.assertEqual(self.read(first_failure)["stages"], [{"name": "old-build", "exit_code": 1}])
        self.assertEqual(self.read(source_hash=failure["source_hash"][:12])["runs"], [failure])
        self.assertEqual(self.read(query="OLD-BUILD")["runs"], [failure])
        self.assertEqual(self.read(since="2026-12-02T12:00:00+08:00", until="2026-12-02")["runs"], [failure])
        probe_item, = self.read(kind="probe", stage="quick-test")["runs"]
        self.assertEqual(probe_item["run_id"], probe)
        self.assertFalse(probe_item["verified"])
        self.assertFalse(self.read(probe)["evidence"]["promoted"])
        self.assertEqual(self.read(kind="incomplete")["runs"][0]["run_id"], partial)

    def test_bound_scope_covers_frozen_indexes_and_exact_object_reads(self):
        old_source = self.store.put_object(b"original configured-secret source\nneedle\n")
        secret_source = self.store.put_object(b"restricted other evidence")
        work_log = self.store.put_object((str(self.root) + "/kernel.txt\n" + "x" * 2500 + "\nneedle\n").encode())
        old_script = self.store.put_object(b"#!/bin/sh\nprintf done\n")
        manifest = {"contract_digest": self.digest, "source_dir": "private-storage-location",
                    "source": {"kernel.txt": old_source, "checker.py": secret_source, "trusted.txt": secret_source,
                               "../escaped.txt": secret_source, "excluded.txt": secret_source},
                    "artifacts": [{"sample": 1, "stage": "build", "name": "stderr", **work_log},
                                  {"sample": 1, "stage": "build", "name": "script", **old_script}]}
        run = self.record(1, "environment_unavailable", manifest=manifest,
                          execution={"target": "custom", "phase": "run_stage", "stage": "build",
                                     "host": "private-host", "error": "Unavailable configured-secret"})
        frozen = self.store.run(run)
        (self.root / "kernel.txt").write_text("current draft is different", encoding="utf-8")
        opts = {"allows_source": lambda name: name != "excluded.txt"}
        index = self.read(run, **opts)
        self.assertEqual(index["source_files"], ["source/kernel.txt"])
        self.assertEqual(index["source_count"], 1)
        self.assertEqual(index["artifacts"], ["1/build/stderr", "1/build/script"])
        self.assertEqual(index["execution"], index["diagnostic"]["execution"])
        self.assertEqual(index["execution_checks"]["connection"]["state"], "unknown")
        self.assertLess(len(json.dumps(index["execution_checks"]).encode()), 1200)
        self.assertNotIn("execution_checks", self.read())
        self.assertNotIn("execution_checks", self.read(run, offset=1))
        serialized = json.dumps(index)
        for private in ("private-storage-location", "private-host", "configured-secret", "trusted.txt", "checker.py"):
            self.assertNotIn(private, serialized)
        for path in ("trusted.txt", "checker.py", "excluded.txt", "../escaped.txt"):
            with self.assertRaises(ToolProblem) as denied:
                self.read(run, artifact=f"source/{path}", **opts)
            self.assertEqual(denied.exception.code, "artifact_unavailable")
            self.assertEqual(denied.exception.details["source_files"], ["source/kernel.txt"])
        source = self.read(run, artifact="source/kernel.txt", **opts)
        self.assertEqual(source["content"], "original [redacted] source\nneedle\n")
        self.assertNotIn("execution_checks", source)
        logfile = self.read(run, artifact="1/build/stderr", query="needle", **opts)
        self.assertEqual(logfile["line"], 3)
        self.assertEqual(logfile["hash"], work_log["hash"])
        self.assertNotIn(str(self.root), self.read(run, artifact="1/build/stderr", **opts)["content"])
        self.assertEqual(self.read(run, artifact="1/build/script"), run_view(
            self.store, frozen, self.spec, self.contract, redact=self.runtime._redact, artifact="1/build/script"))
        legacy_args = (self.store, frozen, self.spec, self.contract)
        self.assertNotIn("execution_checks", run_view(*legacy_args, redact=self.runtime._redact))
        self.assertEqual(run_view(*legacy_args, redact=self.runtime._redact, include_checks=True)["execution_checks"],
                         index["execution_checks"])
        other = self.store.create_ticket(self.project, "Separate authorization", self.spec)["id"]
        foreign = self.record(8, ticket=other, manifest=manifest)
        with self.assertRaises(ToolProblem) as denied:
            self.read(foreign, artifact="1/build/stderr")
        self.assertEqual(denied.exception.code, "run_unavailable")
        self.assertNotIn(foreign, json.dumps(self.read()))
        with self.assertRaises(ToolProblem) as denied:
            self.read(through=foreign)
        self.assertEqual(denied.exception.code, "run_index_unavailable")

    def test_detail_shares_comparison_but_keeps_large_or_private_raw_data_behind_files(self):
        baseline = self.record(1)
        nested_secret = "configured-secret with a private receipt"
        run = self.record(2, ref=baseline, paired={"metric": "cost", "reference_run_id": "foreign-untrusted-id",
                                                   "median_improvement_percent": -2.5, "paired_improvements": [-2.5],
                                                   "confidence_interval_95": [-3, -2], "valid_pairs": 1,
                                                   "samples": [{"stdout": nested_secret}]},
                          comparison_context={"device": nested_secret}, promoted=False,
                          promotion_issues=["configured-secret: comparison is a measured regression"])
        result = self.read(run)
        evidence = result["evidence"]
        self.assertEqual(evidence["metrics"], {"cost": 2})
        self.assertTrue(evidence["verified"])
        self.assertFalse(evidence["promoted"])
        self.assertEqual(evidence["paired"]["reference_run_id"], baseline)
        self.assertEqual(evidence["paired"]["median_improvement_percent"], -2.5)
        self.assertEqual(result["comparison_context_digest"], digest({"device": nested_secret}))
        self.assertIn("[redacted]", evidence["promotion_issues"][0])
        self.assertNotIn("foreign-untrusted-id", json.dumps(result))
        self.assertNotIn(nested_secret, json.dumps(result))
        self.assertNotIn("samples", evidence["paired"])

    def test_ambiguous_tail_lists_exact_sample_paths_without_reading_a_file(self):
        self.contract.writable.append("inputs/*.txt")
        first = self.store.put_object(b"first cases")
        second = self.store.put_object(b"second cases")
        long_field = "long-" + "x" * 155
        manifest = {"contract_digest": self.digest,
                    "source": {"trusted.txt": first, "inputs/own.txt": second},
                    "artifacts": [{"sample": 1, "stage": "verify", "name": f"files/{long_field}/cases.json", **first},
                                  {"sample": 2, "stage": "verify", "name": "files/cases.json", **second},
                                  {"sample": 1, "stage": "verify", "name": "files/configured-secret.txt", **first}]}
        run = self.record(1, manifest=manifest)
        def read_run(**arguments):
            return self.read(**arguments)

        tool = ticket_run_reader_tool(read_run)
        result = tool.handler(run_id=run, artifact="cases.json")
        self.assertEqual(result["code"], "artifact_ambiguous")
        self.assertEqual(result["execution_state"], "not_run")
        self.assertEqual(result["match_count"], 2)
        self.assertNotIn("content", result)
        self.assertNotIn("configured-secret", json.dumps(result))
        self.assertEqual(result["candidates"], [
            {"key": f"1/verify/files/{long_field}/cases.json", "kind": "artifact", "sample": 1, "stage": "verify"},
            {"key": "2/verify/files/cases.json", "kind": "artifact", "sample": 2, "stage": "verify"},
        ])
        self.assertEqual(self.read(run, artifact=f"{long_field}/cases.json")["content"], "first cases")
        self.assertEqual(self.read(run, artifact="2/verify/files/cases.json")["content"], "second cases")
        self.assertEqual(self.read(run, artifact="own.txt")["artifact"], "source/inputs/own.txt")
        for key in ("trusted.txt", "source/own.txt", "source/cases.json", "ured-secret.txt"):
            with self.assertRaises(ToolProblem) as blocked:
                self.read(run, artifact=key)
            self.assertEqual(blocked.exception.code, "artifact_unavailable")
            self.assertEqual(blocked.exception.details["execution_state"], "not_run")
            self.assertNotIn("trusted.txt", str(blocked.exception.details))

    def test_receipt_index_and_work_filter_can_page_past_the_preview(self):
        payload = self.store.put_object(b"fixture artifact")
        assigned, other_work = "a" * 32, "b" * 32
        files = [{"sample": 1, "stage": "verify", "name": f"files/output-{index}.json", **payload}
                 for index in range(34)]
        files.append({"sample": 1, "stage": "configured-secret", "name": "stderr", **payload})
        original = self.record(1, manifest={"artifacts": files, "work_id": assigned})
        observed = self.store.run(original)
        preview = run_artifact_preview(observed, self.spec, redact=self.runtime._redact)
        self.assertEqual(preview["total"], 34)
        self.assertLess(len(preview["keys"]), 34)
        page = self.read(**preview["next_read_run"])
        self.assertEqual(page["artifact_count"], 34)
        self.assertEqual(page["reader"], {"tool": "read_run", "run_id": original, "key_argument": "artifact"})
        self.assertEqual(page["reader"], preview["reader"])
        self.assertEqual(preview["keys"] + page["artifacts"], self.read(original)["artifacts"] +
                         self.read(original, offset=self.read(original)["next_offset"])["artifacts"])
        for number in range(2, 12):
            self.record(number, manifest={"work_id": assigned})
        self.record(12, manifest={"work_id": other_work})
        first = self.read(work_id=assigned)
        second = self.read(work_id=assigned, offset=first["next_offset"], through=first["through"])
        self.assertNotIn(original, [entry["run_id"] for entry in first["runs"]])
        self.assertIn(original, [entry["run_id"] for entry in second["runs"]])
        self.assertNotIn("run-12", [entry["run_id"] for entry in first["runs"] + second["runs"]])
        self.store.write("""INSERT INTO work_items(id,ticket_id,role,status,input_cut,attempt_no,session_id,
                         brief,context,result,created_at,updated_at) VALUES (?,?,'planner','finished',0,1,?,?,'{}',?,?,?)""",
                         (other_work, self.ticket, "c" * 32, "Check previous observations", encode({"runs": [original]}),
                          "2026-12-12T04:00:00+00:00", "2026-12-12T04:00:00+00:00"))
        self.assertEqual([entry["run_id"] for entry in self.read(work_id=other_work)["runs"]], ["run-12", original])

    def test_unusable_frozen_policy_still_allows_diagnosis_without_reading_sources(self):
        stored = self.store.put_object(b"sensitive legacy source")
        run = self.record(1, "failed", manifest={"source": {"kernel.txt": stored}}, error="Tool could not start")
        self.runtime.evaluator.contract.side_effect = ValueError("No usable grant")
        self.assertEqual(self.read(run)["diagnostic"]["error"], "Tool could not start")
        self.assertEqual(self.read(run)["source_files"], [])
        with self.assertRaises(ToolProblem):
            self.read(run, artifact="source/kernel.txt")

    def test_tool_schema_and_correction_do_not_take_ticket_or_scope_from_model(self):
        def read_run(**arguments):
            return self.read(**arguments)

        tool = ticket_run_reader_tool(read_run)
        self.assertEqual(tool.schema["name"], "read_run")
        self.assertNotIn("required", tool.schema["parameters"])
        self.assertNotIn("ticket_id", tool.schema["parameters"]["properties"])
        self.assertNotIn("allows_source", tool.schema["parameters"]["properties"])
        self.assertTrue(tool.cache)
        self.assertEqual(tool.handler(), {"runs": [], "through": None, "next_offset": None})
        for args in ({"artifact": "source/kernel.txt"}, {"offset": -1}, {"source_hash": "bad-path"}, {"since": "bad"}):
            with self.subTest(args=args):
                with self.assertRaises(ToolProblem) as exc:
                    self.read(**args)
                self.assertTrue(exc.exception.next_step)
