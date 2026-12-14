"""User criteria are measured on one winner, independently of its promotion path."""

import unittest
from copy import deepcopy

from ascendfirst.eval import ProjectContract, VERIFIED, promotable
from ascendfirst.objectives import assess, unattributed_targets, validate_objectives


TIME = {"metric": "elapsed", "op": "improve_percent", "value": 10}
SPACE = {"metric": "memory", "op": "at_most", "value": 2048, "unit": "MiB"}
METRICS = [{"name": "elapsed", "unit": "us", "direction": "min"},
           {"name": "memory", "unit": "MiB", "direction": "min"}]


def result(name, latency, memory=None, *, context="device"):
    metrics = {"elapsed": latency}
    if memory is not None:
        metrics["memory"] = memory
    return {"id": name, "ticket_id": "job", "source_hash": "source-" + name, "status": VERIFIED,
            "manifest": {"contract_digest": "abc", "identity": {"input_set_digest": "inputs"}},
            "evidence": {"status": VERIFIED, "verified": True, "metrics": metrics,
                         "comparison_context": {"target": context}}}


def repair_lineage():
    initial = result("empty", None)
    initial["status"] = "failed"
    initial["evidence"] = {"status": "failed", "verified": False, "metrics": {},
                           "stages": [{"exit_code": 0, "report": {"verified": False}}]}
    first = result("first", 100, 1000)
    first["evidence"]["performance_baseline"] = {"basis": "first_qualified_repair", "initial_run_id": initial["id"]}
    best = result("best", 80, 1000)
    for run, mode in ((initial, "baseline"), (first, "single"), (best, "single")):
        run["manifest"]["identity"].update(source_identity=run["source_hash"], comparison_mode=mode)
    return [initial, first, best]


class ObjectiveTests(unittest.TestCase):
    def test_check_literal_goal_against_the_whole_user_message(self):
        for goal, quote, op, supported in (
                ("耗时不低于59us。", "低于59us", "below", False),
                ("耗时不超过59us。", "超过59us", "above", False),
                ("No more than 59 us", "more than 59", "above", False),
                ("Not less than 59 us", "less than 59", "below", False),
                ("At most 59,000 us", "At most 59", "at_most", False),
                ("耗时不超过59e2us", "不超过59", "at_most", False),
                ("耗时不超过59 ms。", "不超过59", "at_most", False),
                ("At most 59.", "At most 59", "at_most", False),
                ("Launch overhead at most 59 us.", "at most 59 us", "at_most", False),
                ("other_metric at most 59 us.", "other_metric at most 59 us", "at_most", False),
                ("Elapsed at most 59 us.", "Elapsed at most 59 us", "at_most", False),
                ("elapsed at most 59 US.", "elapsed at most 59 US", "at_most", False),
                ("There is no requirement for elapsed to be below 59 us.", "below 59 us", "below", False),
                ("No requirement: elapsed below 59 us.", "elapsed below 59 us", "below", False),
                ("保留正确性。elapsed 不超过59 us。", "elapsed 不超过59 us。", "at_most", True),
                ("elapsed 低于5.9e1us。", "elapsed 低于5.9e1us。", "below", True)):
            with self.subTest(goal=goal, quote=quote):
                options = {"criteria": {"target": {"metric": "elapsed", "op": op, "quote": quote, "value": 59}}}
                missing = unattributed_targets(options, [{"content": goal}], METRICS)
                self.assertEqual(missing, [] if supported else ["target"])

    def test_metric_clause_after_punctuation_keeps_its_sentence_scope(self):
        quote = "elapsed 不超过 2"
        options = {"criteria": {"target": {"metric": "elapsed", "op": "at_most", "quote": quote, "value": 2}}}
        metrics = [{"name": "elapsed", "direction": "min"}]
        for goal, supported in (
            (f"请助手先试一下，再按原工程的指标验收，{quote}。", True),
            (f"memory 不超过 4，{quote}。", True),
            (f"这不是验收要求，{quote}。", False),
            (f"不要强制这项门槛：{quote}。", False),
            (f"禁止把示例作为验收要求，{quote}。", False),
            (f"{quote}；没有要求据此验收。", False),
            (f"This isn't a requirement: {quote}.", False),
            (f"This isn't a requirement:\n{quote}.", False),
            (f"{quote},000。", False),
            (f"{quote}， 000。", False),
        ):
            with self.subTest(goal=goal):
                self.assertEqual(unattributed_targets(options, [{"content": goal}], metrics),
                                 [] if supported else ["target"])

    def setUp(self):
        self.ticket = {"id": "job", "baseline_run_id": "start", "champion_run_id": "last",
                       "spec": {"contract": {"metrics": METRICS}, "criteria": {"faster": TIME, "peak": SPACE}}}
        self.runs = [result("start", 100, 1000), result("middle", 94, 1600), result("last", 89)]
        self.contract = ProjectContract.from_dict(
            {"root": ".", "metrics": METRICS, "stages": {"verify": {"command": ["fixture"]}}})

    def test_two_small_steps_meet_the_speed_target_without_inventing_memory_evidence(self):
        for current, candidate in zip(self.runs, self.runs[1:]):
            self.assertTrue(promotable(self.contract, current, candidate["evidence"], False, current, current["id"]))
        first = assess({**self.ticket, "champion_run_id": "middle"}, [], self.runs)
        self.assertEqual(first["status"], "unmet")
        final = assess(self.ticket, [], self.runs)
        self.assertEqual(final["status"], "insufficient")
        measured, unknown = final["criteria"]
        self.assertEqual((measured["state"], measured["baseline"], measured["actual"]), ("met", 100, 11))
        self.assertEqual(unknown["state"], "insufficient")
        self.assertEqual(final["evidence_run_id"], "last")

    def test_timing_summary_comes_from_observed_conditions_only(self):
        self.ticket["spec"]["contract"]["measurement_protocol"] = "declared-only"
        self.assertNotIn("measured_protocol", assess(self.ticket, [], self.runs))
        for row in self.runs:
            row["evidence"]["comparison_context"]["protocol"] = {"id": "observed", "samples": 9}
        report = assess(self.ticket, [], self.runs)
        self.assertEqual(report["measured_protocol"], {"id": "observed", "samples": 9})

    def test_pairing_exposes_order_and_disagreement_separately_for_each_metric(self):
        from ascendfirst.delivery import describe_met

        self.ticket["spec"]["criteria"]["peak"] = {**TIME, "metric": "memory", "value": 0}
        winner = self.runs[-1]
        winner.update(ref_run_id="start")
        winner["evidence"]["metrics"].update(elapsed=90, memory=980)
        winner["evidence"]["paired"] = {"reference_run_id": "start", "samples": [
            {"a": result("a", 100, 1000)["evidence"], "b": result("b", 70, 960)["evidence"]},
            {"a": result("a", 100, 1000)["evidence"], "b": result("b", 110, 1000)["evidence"]}]}
        verdict = assess(self.ticket, [], self.runs)
        speed, peak = verdict["criteria"]
        self.assertEqual(speed["paired_improvements"], [30, -10])
        self.assertTrue(speed["mixed_directions"])
        self.assertEqual(peak["paired_improvements"], [4, 0])
        self.assertFalse(peak["mixed_directions"])
        self.assertEqual((speed["actual"], verdict["status"]), (10, "met"))
        self.assertIn("尚不能确认收益稳定", describe_met(verdict))
        self.assertNotIn("paired_improvements", assess({**self.ticket, "champion_run_id": "start"},
                                                       [], self.runs)["criteria"][0])

    def test_two_favorable_pairs_can_meet_the_target_without_proving_stability(self):
        from ascendfirst.delivery import describe_met
        self.ticket["spec"]["criteria"] = {"faster": TIME}
        winner = self.runs[-1]
        winner["ref_run_id"] = "start"
        pairs = [{"a": result("a", 100)["evidence"], "b": result("b", x)["evidence"]} for x in (81, 84)]
        winner["evidence"]["paired"] = {"reference_run_id": "start", "samples": pairs}
        verdict = assess(self.ticket, [], self.runs)
        self.assertEqual(verdict["status"], "met")
        self.assertEqual(verdict["criteria"][0]["confidence_interval_95"], [None, None])
        self.assertIn("验收仅反映本次测量", describe_met(verdict))
        pairs.extend({"a": result("a", 100)["evidence"], "b": result("b", x)["evidence"]}
                     for x in (80, 83, 81, 82))
        measured = assess(self.ticket, [], self.runs)
        self.assertEqual(measured["criteria"][0]["confidence_interval_95"], [16, 20])
        self.assertNotIn("sampling_note", measured)

    def test_revising_one_clause_preserves_the_other_and_the_original(self):
        self.ticket["champion_run_id"] = "middle"
        correction = {"kind": "steer", "seq": 17,
                      "body": {"message": "5% is enough.", "changes": {"criteria": {"faster": {**TIME, "value": 5}}}}}
        tip = {"kind": "steer", "seq": 18, "body": "Try another tile size."}
        current = assess(self.ticket, [correction, tip], self.runs)
        self.assertEqual((current["revision"], current["status"]), (17, "met"))
        self.assertEqual([row["id"] for row in current["criteria"]], ["faster", "peak"])
        self.assertEqual(assess(self.ticket, [], self.runs)["status"], "unmet")
        self.assertEqual(self.ticket["spec"]["criteria"]["faster"]["value"], 10)

    def test_mixed_evidence_displays_both_the_known_failure_and_the_gap(self):
        self.runs[-1]["evidence"]["metrics"]["elapsed"] = 95
        final = assess(self.ticket, [], self.runs)
        self.assertEqual(final["status"], "unmet")
        self.assertEqual([row["state"] for row in final["criteria"]], ["unmet", "insufficient"])

    def test_unknown_metric_or_unmeasurable_clause_remains_visible(self):
        self.ticket["spec"]["criteria"] = {"api": {"requirement": "Keep ABI compatibility."},
                                           "peak": {**SPACE, "metric": "unreported_peak"}}
        validate_objectives(self.contract, self.ticket["spec"])
        self.assertEqual([row["state"] for row in assess(self.ticket, [], self.runs)["criteria"]],
                         ["insufficient", "insufficient"])
        self.ticket["spec"]["criteria"] = {}
        self.assertEqual(assess(self.ticket, [], self.runs)["status"], "unspecified")

    def test_invalid_measurements_or_wrong_bindings_cannot_establish_a_gain(self):
        for key, value in (("comparison_context", {"target": "other"}), ("verified", False),
                           ("measurement_issues", ["different inputs"])):
            with self.subTest(key):
                first = result("start", 100)
                first["evidence"][key] = value
                report = assess(self.ticket, [], [first, self.runs[-1]])
                self.assertEqual(report["criteria"][0]["state"], "insufficient")
        self.runs[0]["manifest"]["identity"]["input_set_digest"] = "other"
        self.assertEqual(assess(self.ticket, [], self.runs)["criteria"][0]["state"], "insufficient")

    def test_thresholds_and_units_are_validated_when_proposed(self):
        for malformed in ({**TIME, "value": True}, {**TIME, "value": float("inf")}, {**SPACE, "unit": "GiB"},
                          {**SPACE, "op": "arbitrary"}, {**TIME, "direction": "max"},
                          {**TIME, "reference": "latest_champion"}, {**SPACE, "reference": "initial_source"}, {}, None):
            with self.subTest(malformed), self.assertRaises(ValueError):
                validate_objectives(self.contract, {"criteria": {"speed": malformed}})
        previous = assess(self.ticket, [], self.runs)
        with self.assertRaises(ValueError):
            validate_objectives(self.contract, {"criteria": {"typo": None}}, previous=previous)
        validate_objectives(self.contract, {"criteria": {"peak": None}}, previous=previous)
        with self.assertRaises(ValueError):
            validate_objectives(self.contract, {"budget_grant": {"max_cycles": 8}}, previous=previous)

    def test_absolute_limits_apply_to_every_observation_with_the_worst_value_reported(self):
        self.ticket["spec"]["criteria"] = {
            "ceiling": SPACE,
            "strict_ceiling": {**SPACE, "op": "below", "value": 3072},
            "floor": {**SPACE, "op": "at_least", "value": 1024},
            "strict_floor": {**SPACE, "op": "above", "value": 1000},
        }
        winner = result("last", 89, 2036)
        winner["evidence"]["paired"] = {"samples": [
            {"a": {"metrics": {"memory": 900}}, "b": {"metrics": {"memory": 1000}}},
            {"a": {"metrics": {"memory": 1100}}, "b": {"metrics": {"memory": 3072}}},
        ]}
        rows = assess(self.ticket, [], [self.runs[0], winner])["criteria"]
        self.assertEqual([(r["state"], r["actual"], r["aggregation"], r["observations"]) for r in rows], [
            ("unmet", 3072, "maximum_observed", 2), ("unmet", 3072, "maximum_observed", 2),
            ("unmet", 1000, "minimum_observed", 2), ("unmet", 1000, "minimum_observed", 2),
        ])
        del winner["evidence"]["paired"]["samples"][1]["b"]["metrics"]["memory"]
        self.assertTrue(all(r["state"] == "insufficient"
                            for r in assess(self.ticket, [], [self.runs[0], winner])["criteria"]))

    def test_first_verified_repair_is_a_performance_baseline_and_keeps_initial_evidence(self):
        self.ticket.update(baseline_run_id="first", champion_run_id="best")
        self.ticket["spec"]["execution_grant"] = {"baseline_source_hash": "source-empty", "contract_digest": "abc"}
        explicit = {**TIME, "reference": "initial_source"}
        self.ticket["spec"]["criteria"] = {"gain": TIME, "initial_gain": explicit}
        validate_objectives(self.contract, self.ticket["spec"])
        initial, first, winner = repair_lineage()
        # An actual direct remeasurement wins over the earlier standalone readings.
        winner["ref_run_id"] = "first"
        winner["evidence"]["paired"] = {"reference_run_id": "first", "samples": [
            {"a": result("x", 125)["evidence"], "b": result("y", 80)["evidence"]},
        ]}
        report = assess(self.ticket, [], [initial, first, winner])
        gain, from_initial = report["criteria"]
        self.assertEqual((gain["state"], gain["actual"], gain["baseline"]), ("met", 36.0, 125))
        self.assertEqual(gain["baseline_basis"], "first_qualified_repair")
        self.assertEqual(gain["baseline_run_id"], "first")
        self.assertEqual(gain["baseline_source_hash"], "source-first")
        self.assertEqual(from_initial["state"], "insufficient")
        self.assertIn("initial source failed", from_initial["reason"])
        self.assertEqual(report["initial_run_id"], "empty")
        self.assertEqual(report["performance_baseline"]["initial_source_hash"], "source-empty")
        self.assertFalse(report["needs_baseline_pair"])

    def test_initial_validation_history_and_earliest_repair_prevent_replacing_the_baseline(self):
        self.ticket.update(baseline_run_id="first", champion_run_id="best")
        self.ticket["spec"]["execution_grant"] = {"baseline_source_hash": "source-empty", "contract_digest": "abc"}
        runs = repair_lineage()
        for variant in ("environment_missing", "initial_passed_without_timer", "unattested_repair", "mismatched_contract",
                        "wrong_initial", "reset_to_later_run"):
            with self.subTest(variant):
                initial, first, winner = deepcopy(runs)
                ticket = dict(self.ticket)
                if variant == "environment_missing":
                    initial["status"] = "environment_unavailable"
                elif variant == "initial_passed_without_timer":
                    initial.update(status=VERIFIED)
                    initial["evidence"].update(verified=True, measurement_issues=["timer omitted"])
                elif variant == "unattested_repair":
                    del first["evidence"]["performance_baseline"]
                elif variant == "mismatched_contract":
                    first["manifest"]["contract_digest"] = "different-contract"
                elif variant == "wrong_initial":
                    first["evidence"]["performance_baseline"]["initial_run_id"] = "best"
                else:
                    ticket["baseline_run_id"] = winner["id"]
                    winner["evidence"]["performance_baseline"] = first["evidence"]["performance_baseline"]
                report = assess(ticket, [], [initial, first, winner])
                self.assertEqual(report["criteria"][0]["state"], "insufficient")
                self.assertNotIn("performance_baseline", report)

    def test_remote_declaration_alone_does_not_support_relative_acceptance(self):
        self.ticket["spec"]["contract"]["target"] = {"type": "ssh", "environment_fingerprint": "declared"}
        start, winner = self.runs[0], self.runs[-1]
        for run in (start, winner):
            del run["evidence"]["comparison_context"]
            run["manifest"]["identity"]["environment_fingerprint"] = "declared"
        report = assess(self.ticket, [], [start, winner])
        self.assertEqual(report["criteria"][0]["state"], "insufficient")
        self.assertTrue(report["needs_baseline_pair"])
        # Fresh paired observations can establish the actual conditions even when the saved runs lack them.
        comparison = deepcopy(winner)
        comparison["id"] = "direct-remeasurement"
        comparison["ref_run_id"] = "start"
        comparison["evidence"]["paired"] = {"reference_run_id": "start", "samples": [
            {"a": result("new-a", 100)["evidence"], "b": result("new-b", 89)["evidence"]},
        ]}
        measured = assess(self.ticket, [], [start, winner, comparison])
        self.assertEqual(measured["criteria"][0]["actual"], 11)
        self.assertEqual(measured["evidence_run_id"], "direct-remeasurement")
        comparison["evidence"]["paired"]["samples"][0]["b"]["comparison_context"] = {"target": "other-device"}
        mismatched = assess(self.ticket, [], [start, winner, comparison])
        self.assertEqual(mismatched["criteria"][0]["state"], "insufficient")
