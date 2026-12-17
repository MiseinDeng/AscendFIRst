import unittest

from ascendfirst.eval import VERIFIED
from ascendfirst.measurements import frozen_header
from ascendfirst.metric_track import metric_track, validate_track
from ascendfirst.objectives import assess


METRICS = [
    {"name": "large", "unit": "ms", "direction": "min"},
    {"name": "small", "unit": "us", "direction": "lower"},
    {"name": "memory", "unit": "MiB", "direction": "min"},
    {"name": "other_memory", "unit": "KiB", "direction": "min"},
    {"name": "score", "direction": "higher"},
    {"name": "window", "unit": "ms", "direction": "max"},
]
SPEED = {"view": "speedup", "metrics": ["large", "small"], "reduce": "sum", "label": "总耗时加速比"}


def ticket(track, *, baseline="base", **contract):
    return {"id": "ticket", "baseline_run_id": baseline, "champion_run_id": "best",
            "spec": {"contract": {"metrics": METRICS, **contract}, "track": track}}


def observation(metrics, environment="A"):
    return {"metrics": metrics, "comparison_context": {"environment": environment}}


def run(run_id, *, environment="A", status=VERIFIED, protocol="p1", metrics=None, **evidence):
    measures = {"large": 9, "small": 1000, "score": 0} if metrics is None else metrics
    return {"id": run_id, "ticket_id": "ticket", "source_hash": "source-" + run_id, "status": status,
            "manifest": {"contract_digest": "contract", "identity": {"environment_fingerprint": environment,
                         "measurement_protocol": protocol, "input_set_digest": "inputs"},
                         "measurement": frozen_header({"metrics": METRICS})},
            "evidence": {"verified": status == VERIFIED, **observation(measures, environment), **evidence}}


def pair(reference, measured, environment="A"):
    return {"a": observation({"large": reference - 1, "small": 1000}, environment),
            "b": observation({"large": measured - 1, "small": 1000}, environment)}


def paired_run(run_id, samples, reference="base", environment="A"):
    return {**run(run_id, environment=environment, paired={"reference_run_id": reference,
                 "samples": samples, "valid_pairs": len(samples), "median_improvement_percent": 11}),
            "ref_run_id": reference}


class MetricTrackTests(unittest.TestCase):
    def test_default_selects_the_same_primary_as_the_evaluator(self):
        record = ticket(None)
        del record["spec"]["track"]
        observed = run("base", metrics={"large": 12, "score": 0})
        result = metric_track(record, [observed], {})
        self.assertEqual((result["metrics"], result["direction"], result["unit"]), (["large"], "min", "ms"))
        self.assertEqual(result["points"], [{"run_id": "base", "value": 12, "ordinal": 1}])
        self.assertIsNone(metric_track(record, [run("score", metrics={"score": 4})], {}))

        contract = record["spec"]["contract"]
        contract["acceptance"] = {"primary_metric": "score"}
        result = metric_track(record, [observed], {})
        self.assertEqual((result["view"], result["metrics"], result["direction"]), ("value", ["score"], "max"))
        self.assertEqual(result["points"], [{"run_id": "base", "value": 0, "ordinal": 1}])

        contract.pop("acceptance")
        contract["metrics"] = METRICS[:1]
        result = metric_track(record, [observed], {})
        self.assertEqual((result["metrics"], result["direction"], result["unit"]), (["large"], "min", "ms"))
        record["spec"]["track"] = {"view": "none"}
        self.assertIsNone(metric_track(record, [observed], {}))

    def test_frozen_units_and_repeat_protocol_qualify_the_displayed_values(self):
        record = ticket({"view": "value", "metrics": ["large"]})
        first = run("01", metrics={"large": 10})
        converted = run("02", metrics={"large": 14000})
        converted["manifest"]["measurement"] = {"kind": "formal", "metric_units": {"large": "us"}}
        converted["manifest"]["identity"]["repeat_spec"] = {"approved": {"iterations": 3}, "repeat_id": "one"}
        repeated = run("03", metrics={"large": 13})
        repeated["manifest"]["identity"]["repeat_spec"] = {"approved": {"iterations": 3}, "repeat_id": "two"}
        wrong = run("04", metrics={"large": 60}, unit_overrides={"large": "MiB"})
        probe = run("05", metrics={"large": 20})
        probe["manifest"]["measurement"] = {"kind": "probe"}
        result = metric_track(record, [first, converted, repeated, wrong, probe], {})
        self.assertEqual(result["unit"], "ms")
        self.assertEqual(result["excluded"], 2)
        self.assertEqual(result["points"], [
            {"run_id": "01", "value": 10, "ordinal": 1},
            {"run_id": "02", "value": 14, "ordinal": 2, "break_before": True},
            {"run_id": "03", "value": 13, "ordinal": 3},
        ])

    def test_legacy_values_without_condition_proof_do_not_turn_into_speedups(self):
        baseline = run("base", metrics={"large": 9, "small": 1000})
        later = run("later", metrics={"large": 4, "small": 1000})
        rows = [baseline, later]
        for row in rows:
            row["manifest"].pop("identity")
        raw_result = metric_track(ticket({"view": "value", "metrics": ["large"]}), rows, {})
        self.assertEqual(raw_result["points"], [
            {"run_id": "base", "value": 9, "ordinal": 1},
            {"run_id": "later", "value": 4, "ordinal": 2, "break_before": True},
        ])
        record = ticket(SPEED)
        result = metric_track(record, rows, assess(record, [], rows))
        self.assertEqual(result["points"], [{"run_id": "base", "value": 1, "ordinal": 1}])

    def test_value_breaks_when_the_pair_count_changes_but_not_the_repeat_id(self):
        record = ticket({"view": "value", "metrics": ["large"]})
        rows = [run("single"), paired_run("first", [pair(10, 9)] * 3),
                paired_run("repeat", [pair(10, 8)] * 3),
                paired_run("more", [pair(10, 7)] * 5),
                paired_run("legacy", [pair(10, 6)] * 5),
                run("single-again")]
        for row, pairs in zip(rows[:4], (0, 3, 3, 5)):
            row["manifest"]["identity"]["repeat_spec"] = {"pairs": pairs, "repeat_id": row["id"]}
        rows[4]["evidence"]["paired"].pop("samples")
        result = metric_track(record, rows, {})
        self.assertEqual(result["points"], [
            {"run_id": "single", "value": 9, "ordinal": 1},
            {"run_id": "first", "value": 9, "ordinal": 2, "pairs": 3, "break_before": True},
            {"run_id": "repeat", "value": 9, "ordinal": 3, "pairs": 3},
            {"run_id": "more", "value": 9, "ordinal": 4, "pairs": 5, "break_before": True},
            {"run_id": "legacy", "value": 9, "ordinal": 5, "pairs": 5},
            {"run_id": "single-again", "value": 9, "ordinal": 6, "break_before": True},
        ])

    def test_unit_from_report_can_set_the_value_axis_when_declaration_has_no_unit(self):
        record = ticket({"view": "value", "metrics": ["score"]})
        rows = [run("unknown"), run("labelled", metrics={"score": 8}, unit_overrides={"score": "%"}),
                run("unitless", metrics={"score": 4})]
        rows[0]["manifest"].pop("measurement")
        result = metric_track(record, rows, {})
        self.assertEqual((result["unit"], result["excluded"]), ("%", 2))
        self.assertEqual(result["points"], [{"run_id": "labelled", "value": 8, "ordinal": 2}])

    def test_validation_checks_unit_dimension_direction_and_reducer(self):
        for selection in (None, {"view": "none"}, {"view": "none", "metrics": []}, SPEED,
                          {"view": "value", "metrics": ["score"]},
                          {"view": "value", "metrics": ["memory", "other_memory"], "reduce": "max"}):
            self.assertIsNone(validate_track(selection, METRICS))
        for selection, message in (
            ({"view": "speedup", "metrics": ["score"]}, "duration metrics"),
            ({"view": "speedup", "metrics": ["window"]}, "lower-is-better"),
            ({**SPEED, "metrics": ["large", "memory"]}, "compatible units"),
            ({**SPEED, "metrics": ["large", "window"]}, "same direction"),
            ({**SPEED, "reduce": None}, "reduce=sum"),
            ({**SPEED, "metrics": ["large", "large"]}, "only once"),
            ({**SPEED, "metrics": ["missing"]}, "not declared"),
            ({**SPEED, "label": "two\nlines"}, "short single line"),
            ({**SPEED, "view": "none"}, "leave metrics empty"),
        ):
            with self.subTest(selection=selection), self.assertRaisesRegex(ValueError, message):
                validate_track(selection, METRICS)

    def test_value_keeps_actuals_in_order_and_breaks_at_gaps_and_context_changes(self):
        config = {"view": "value", "metrics": ["score"], "label": " 评测分数 "}
        runs = [run("00", metrics={"score": -2}), run("01", status="running"),
                run("02", metrics={"score": 0}), run("03", metrics={"score": 9}),
                run("04", metrics={"score": 10}, promotion_issues=["The champion did not change"], protocol="p2"),
                run("05", metrics={"score": 11}, environment="B", protocol="p2"),
                run("06", metrics={"score": 16}, measurement_issues=["Bad timing"]),
                run("07", metrics={"score": float("nan")}),
                {**run("foreign", metrics={"score": 99}), "ticket_id": "other"},
                run("08", metrics={"score": 17}, probe={"through_stage": "verify"}),
                run("09", metrics={"score": 18})]
        output = metric_track(ticket(config), runs, {})
        self.assertEqual({key: output[key] for key in ("label", "direction", "unit", "excluded")},
                         {"label": "评测分数", "direction": "max", "unit": "", "excluded": 4})
        self.assertEqual(output["points"], [
            {"run_id": "00", "value": -2, "ordinal": 1},
            {"run_id": "02", "value": 0, "ordinal": 3, "break_before": True},
            {"run_id": "03", "value": 9, "ordinal": 4},
            {"run_id": "04", "value": 10, "ordinal": 5, "break_before": True},
            {"run_id": "05", "value": 11, "ordinal": 6, "break_before": True},
            {"run_id": "09", "value": 18, "ordinal": 10, "break_before": True},
        ])

    def test_raw_reducers_normalize_unit_and_require_every_metric(self):
        runs = [run("mixed", metrics={"memory": 2, "other_memory": 3072}),
                run("partial", metrics={"memory": 2})]
        for reducer, expected in (("sum", 5), ("max", 3), ("mean", 2.5)):
            config = {"view": "value", "metrics": ["memory", "other_memory"], "reduce": reducer}
            output = metric_track(ticket(config), runs, {})
            self.assertEqual((output["unit"], output["direction"], output["reduce"], output["excluded"]),
                             ("MiB", "min", reducer, 1))
            self.assertEqual(output["points"], [{"run_id": "mixed", "value": expected, "ordinal": 1}])

    def test_speedup_aggregates_paired_cases_before_ratios_and_keeps_true_reference(self):
        runs = [run("base", metrics={"large": 99, "small": 1000}),
                run("slow", metrics={"large": 199, "small": 1000}),
                paired_run("via-champion", [pair(10, 2)], reference="slow"),
                paired_run("best", [pair(10, 5), pair(10, 30), pair(90, 20)]),
                paired_run("new-device", [pair(40, 10, "B")], environment="B"),
                run("old-base-vs-new-device", environment="B")]
        record = ticket(SPEED)
        verdict = assess(record, [], runs)
        output = metric_track(record, runs, verdict)
        self.assertEqual((output["label"], output["direction"], output["unit"], output["baseline_basis"],
                          output["baseline_run_id"], output["excluded"]),
                         ("总耗时加速比", "max", "×", "initial_source", "base", 2))
        self.assertEqual(output["points"], [
            {"run_id": "base", "value": 1, "ordinal": 1},
            {"run_id": "slow", "value": .5, "ordinal": 2},
            {"run_id": "best", "value": 2, "ordinal": 4, "break_before": True, "pairs": 3},
            {"run_id": "new-device", "value": 4, "ordinal": 5, "break_before": True, "pairs": 1},
        ])

    def test_repaired_baseline_and_incomplete_pair_proofs_are_handled_without_guessing(self):
        initial = run("initial", status="failed", stages=[{"exit_code": 1}])
        repair = run("repair", performance_baseline={"basis": "first_qualified_repair", "initial_run_id": "initial"})
        for row, mode in ((initial, "baseline"), (repair, "single")):
            row["manifest"]["identity"].update(comparison_mode=mode, source_identity=row["source_hash"])
        no_samples = paired_run("no-samples", [], reference="repair")
        bad_sample = pair(10, 2)
        bad_sample["a"]["verified"] = False
        mismatch = pair(10, 2)
        mismatch["a"]["comparison_context"] = {"environment": "B"}
        nonpositive = pair(10, 2)
        nonpositive["b"]["metrics"]["small"] = 0
        runs = [initial, repair, no_samples, paired_run("failed-side", [bad_sample], reference="repair"),
                paired_run("mismatch", [mismatch], reference="repair"),
                paired_run("zero-time", [nonpositive], reference="repair"), run("best")]
        record = ticket(SPEED, baseline="repair")
        record["spec"]["execution_grant"] = {"baseline_source_hash": initial["source_hash"], "contract_digest": "contract"}
        verdict = assess(record, [], runs)
        output = metric_track(record, runs, verdict)
        self.assertEqual((output["baseline_basis"], output["baseline_run_id"], output["excluded"]),
                         ("first_qualified_repair", "repair", 5))
        self.assertEqual(output["points"], [{"run_id": "repair", "value": 1, "ordinal": 2},
                         {"run_id": "best", "value": 1, "ordinal": 7, "break_before": True}])

    def test_absent_invalid_or_unsupported_history_does_not_create_points(self):
        valid = run("base")
        for config in (None, {"view": "none"}, {"view": []}, {"view": "speedup", "metrics": ["score"]},
                       {"view": "value", "metrics": ["memory"]}):
            self.assertIsNone(metric_track(ticket(config), [valid], {}))
        self.assertIsNone(metric_track(ticket(SPEED), [valid], {}))
        self.assertIsNone(metric_track(ticket(SPEED), [valid], {
            "performance_baseline": {"basis": "initial_source", "run_id": "base", "source_hash": "wrong"}}))


if __name__ == "__main__":
    unittest.main()
