"""Research reopens on meaningful evidence while exact receipts remain independently accessible."""

from copy import deepcopy
import unittest

from ascendfirst.continuation import evidence_basis, has_current_stage, has_new_measurements, review_request
from ascendfirst.eval import VERIFIED


def receipt(identifier, source, *, status=VERIFIED, **fields):
    return {"id": identifier, "source_hash": source, "status": status, "verified": status == VERIFIED,
            "units": 1, "eval_key": identifier, **fields}


def pair(reference, effect, **fields):
    return {"reference_run_id": reference, "median_improvement_percent": effect, **fields}


def judgment(status="met", *, revision=0, limit=5, evidence="original-proof", actual=9):
    return {
        "status": status, "revision": revision, "continue_research": True, "needs_baseline_pair": False,
        "evidence_run_id": evidence, "champion_run_id": "winning-run",
        "criteria": [{"id": "speed", "metric": "latency", "op": "improve_percent", "value": limit,
                      "unit": "%", "state": status, "actual": actual}],
    }


class ContinuationSignals(unittest.TestCase):
    def setUp(self):
        self.baseline = receipt("original", "source-A")
        self.ticket = {"baseline_run_id": "original", "champion_run_id": "original"}

    def test_receipt_ids_single_repeats_and_a_a_pairs_do_not_reopen_research(self):
        kept = receipt("candidate", "source-B", metrics={"latency": 95})
        before = [self.baseline, kept]
        again = receipt("new-repeat-nonce", "source-B", metrics={"latency": 91}, error="new log")
        renamed_baseline = receipt("remeasured-original", "source-A")
        self_pair = receipt("measure-a-a", "source-A", paired=pair("remeasured-original", 12))
        after = [*before, again, renamed_baseline, self_pair]
        expected = evidence_basis(self.ticket, before)
        new_ids = {"baseline_run_id": renamed_baseline["id"], "champion_run_id": renamed_baseline["id"]}
        self.assertEqual(evidence_basis(new_ids, after), expected)
        self.assertEqual(review_request({**new_ids, "runs": after}, "Look again", expected)["evidence_refs"],
                         ["original", "candidate"])

    def test_first_independent_loss_and_new_comparison_class_are_material(self):
        loss = receipt("loss", "source-B", paired=pair("original", -3), comparison_context_digest="protocol-1")
        initial = evidence_basis(self.ticket, [self.baseline])
        runs = [self.baseline, loss]
        lost = evidence_basis(self.ticket, runs)
        self.assertNotEqual(lost, initial)

        alias = receipt("original-repeated", "source-A")
        repeat = receipt("loss-repeated", "source-B", paired=pair("original-repeated", -4),
                         comparison_context_digest="protocol-1")
        runs += [alias, repeat]
        self.assertEqual(evidence_basis(self.ticket, runs), lost)

        mixed = receipt("mixed", "source-B", paired=pair("original", 1, mixed_directions=True),
                        comparison_context_digest="protocol-1")
        mixed_opposite = receipt("same-mixed", "source-B", paired=pair("original", -2, mixed_directions=True),
                                 comparison_context_digest="protocol-1")
        mixed_basis = evidence_basis(self.ticket, [*runs, mixed])
        self.assertNotEqual(mixed_basis, lost)
        self.assertEqual(evidence_basis(self.ticket, [*runs, mixed, mixed_opposite]), mixed_basis)
        gain = receipt("gain", "source-B", paired=pair("original", 3), comparison_context_digest="protocol-1")
        self.assertNotEqual(evidence_basis(self.ticket, [*runs, mixed, gain]), mixed_basis)
        other_protocol = receipt("new-protocol", "source-B", paired=pair("original", -3),
                                 comparison_context_digest="protocol-2")
        self.assertNotEqual(evidence_basis(self.ticket, [*runs, other_protocol]), lost)

    def test_a_new_magnitude_wakes_waiting_without_changing_the_review_class(self):
        original = receipt("slight-gain", "source-B", paired=pair("original", 0.5),
                           comparison_context_digest="same-conditions")
        previous = [self.baseline, original]
        repeat = {**original, "id": "same-gain", "eval_key": "new-receipt"}
        changed = {**original, "id": "better-gain", "paired": pair("original", 30)}
        self.assertFalse(has_new_measurements([*previous, repeat], {repeat["id"]}))
        self.assertTrue(has_new_measurements([*previous, changed], {changed["id"]}))
        self.assertEqual(evidence_basis(self.ticket, previous), evidence_basis(self.ticket, [*previous, changed]))

    def test_review_uses_the_first_receipt_for_each_stable_result(self):
        failed = receipt("compiler-error", "source-B", status="failed",
                         diagnostic={"code": "failed", "stage": "build", "error": "log in temporary path A"})
        alternate_stage = receipt("failed-verify", "source-B", status="unverified",
                                  diagnostic={"code": "unverified", "stage": "verify"})
        initial_basis = evidence_basis(self.ticket, [self.baseline])
        runs = [self.baseline, failed]
        failure_basis = evidence_basis(self.ticket, runs)
        self.assertNotEqual(failure_basis, initial_basis)
        runs += [receipt(f"repeat-{index}", "source-B", status="failed",
                         diagnostic={"code": "failed", "stage": "build", "error": f"different log {index}"})
                 for index in range(6)]
        runs += [
            receipt("trial", "source-C", status="failed", probe={"through_stage": "build"}),
            receipt("temporarily-down", "source-D", status="environment_unavailable"),
            receipt("stale", "source-E", status="stale"),
            receipt("disallowed-edit", "source-F", status="protected_changed"),
        ]
        self.assertEqual(evidence_basis(self.ticket, runs), failure_basis)
        runs.append(alternate_stage)
        next_basis = evidence_basis(self.ticket, runs)
        self.assertNotEqual(next_basis, failure_basis)
        self.assertEqual(review_request({**self.ticket, "runs": runs}, "Read the evidence", next_basis)["evidence_refs"],
                         ["original", "compiler-error", "failed-verify"])

    def test_failed_control_does_not_count_as_a_failure_of_each_candidate(self):
        problem = {"code": "failed", "stage": "verify", "failed_side": "reference"}
        failed_control = receipt("first-control-failure", "source-B", status="failed", diagnostic=problem,
                                 paired=pair("original", None))
        same_control = receipt("second-control-failure", "source-C", status="failed", diagnostic=problem,
                               paired=pair("original", None))
        runs = [self.baseline, failed_control]
        before = evidence_basis(self.ticket, runs)
        self.assertNotEqual(before, evidence_basis(self.ticket, [self.baseline]))
        self.assertEqual(evidence_basis(self.ticket, [*runs, same_control]), before)

    def test_failed_initial_source_and_verified_repair_stay_distinct(self):
        failed = receipt("original", "source-A", status="unverified")
        changed_ticket = {**self.ticket, "champion_run_id": None}
        initial = evidence_basis(changed_ticket, [failed])
        repaired = receipt("repair", "source-B")
        repaired_ticket = {"baseline_run_id": "repair", "champion_run_id": "repair",
                           "assessment": {**judgment("insufficient"),
                                          "performance_baseline": {"basis": "first_qualified_repair",
                                                                   "run_id": "repair"}}}
        self.assertNotEqual(evidence_basis(repaired_ticket, [failed, repaired]), initial)
        self.assertEqual(review_request({**repaired_ticket, "runs": [failed, repaired]}, "Review repair", initial)
                         ["evidence_refs"], ["original", "repair"])

    def test_same_conclusion_keeps_stage_until_terms_conclusion_or_champion_changes(self):
        original = judgment()
        delivery = {"run_id": "winning-run", "manifest": {"assessment": deepcopy(original)}}
        current = {"champion_run_id": "winning-run", "last_delivery": delivery}
        drift = judgment(evidence="new-pair-proof", actual=8)
        self.assertTrue(has_current_stage({**current, "assessment": drift}))
        self.assertEqual(delivery["manifest"]["assessment"], original)
        self.assertFalse(has_current_stage({**current, "assessment": judgment("unmet", actual=2)}))
        self.assertFalse(has_current_stage({**current, "assessment": judgment(limit=6)}))
        self.assertFalse(has_current_stage({**current, "assessment": judgment(revision=1)}))
        self.assertFalse(has_current_stage({**current, "assessment": original, "champion_run_id": "new-winner"}))

        runs = [self.baseline]
        before = evidence_basis({**self.ticket, "assessment": original}, runs)
        self.assertEqual(evidence_basis({**self.ticket, "assessment": drift}, runs), before)
        self.assertNotEqual(evidence_basis({**self.ticket, "assessment": judgment("unmet", actual=2)}, runs), before)
        caveat = {**original, "sampling_note": "Measurements disagreed in direction."}
        self.assertNotEqual(evidence_basis({**self.ticket, "assessment": caveat}, runs), before)
