"""Bind a performance comparison to observations from its measuring stage."""

import json
import unittest

if __package__:
    from . import test_comparison_context as comparison
else:
    import test_comparison_context as comparison


class OperatorCycleTests(unittest.TestCase):
    def compare(self, *, candidate_reports_context):
        fixture = comparison.ComparisonContextTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        expected = {"inputs": "large", "protocol": "full-call", "environment": {"device": "CPU fixture"}}
        (fixture.project / "verify.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            f"report = {{'verified': True, 'comparison_context': {expected!r}}}\n"
            "Path(sys.argv[1]).write_text(json.dumps(report), encoding='utf-8')\n",
            encoding="utf-8",
        )
        (fixture.project / "benchmark.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "latency = int(Path('kernel.txt').read_text(encoding='utf-8'))\n"
            f"observations_available = latency == 100 or {candidate_reports_context!r}\n"
            f"expected = {expected!r}\n"
            "actual = expected if observations_available else {**expected, 'inputs': 'small', 'protocol': 'kernel-only'}\n"
            "report = {'metrics': {'latency': latency}, 'actual_conditions': actual}\n"
            "if observations_available:\n"
            "    report['comparison_context'] = actual\n"
            "Path(sys.argv[1]).write_text(json.dumps(report), encoding='utf-8')\n",
            encoding="utf-8",
        )
        fixture.data.update(trusted_execution=["verify.py", "benchmark.py"], measurement_protocol="full-call",
                            stages={
                                "verify": {"command": ["{python}", "{source_dir}/verify.py", "{result_path}"], "verify": True},
                                "benchmark": {"command": ["{python}", "{source_dir}/benchmark.py", "{result_path}"]},
                            })
        fixture.data["acceptance"]["paired_pairs"] = 1
        ticket = fixture.ticket([])
        draft = fixture.evaluator.prepare(ticket)
        starting_champion = fixture.store.ticket(ticket)["champion_run_id"]
        self.assertIsNotNone(starting_champion)
        fixture.edit(draft, 40)
        candidate = fixture.evaluator.evaluate(ticket, "baseline")
        saved_reports = [
            json.loads(fixture.store.read_object(item["hash"]))
            for item in candidate["manifest"]["artifacts"]
            if item["stage"] == "benchmark" and item["name"] == "files/result.json"
        ]
        champion = fixture.store.ticket(ticket)["champion_run_id"]
        return starting_champion, champion, candidate, saved_reports

    def test_matched_benchmark_observation_allows_selection(self):
        baseline, champion, candidate, reports = self.compare(candidate_reports_context=True)
        self.assertEqual([report["comparison_context"]["protocol"] for report in reports], ["full-call", "full-call"])
        self.assertEqual(candidate["evidence"]["paired"]["valid_pairs"], 1)
        self.assertEqual(champion, candidate["id"])
        self.assertNotEqual(champion, baseline)

    def test_verification_observation_cannot_fill_missing_benchmark_observation(self):
        baseline, champion, candidate, reports = self.compare(candidate_reports_context=False)
        self.assertEqual([report["actual_conditions"]["protocol"] for report in reports], ["full-call", "kernel-only"])
        self.assertNotIn("comparison_context", reports[1])
        self.assertEqual(champion, baseline)
        self.assertFalse(candidate["evidence"].get("promoted"))
        self.assertEqual(candidate["evidence"]["paired"]["valid_pairs"], 0)
        self.assertTrue(candidate["evidence"]["verified"])
        self.assertTrue(any("benchmark reported latency without its own comparison_context" in issue
                            for issue in candidate["evidence"]["measurement_issues"]))


if __name__ == "__main__":
    unittest.main()
