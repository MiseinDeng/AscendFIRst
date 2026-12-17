import json
import unittest

from ascendfirst.profile_evidence import analyze_profile


# Real op_summary schema, with synthetic rows. See the CANN Community Edition
# 8.5.0 op_summary file reference (atlasprofiling_16_0067) and the CANNBot
# op_summary_header_guide.md at 41f52fae31d91010dab573a5a01e9d2811c0ef90.
# https://www.hiascend.com/doc_center/source/zh/CANNCommunityEdition/850/devaids/Profiling/atlasprofiling_16_0067.html
OP_SUMMARY = (
    "\ufeffDevice_id,Task ID,Stream ID,Op Name,OP Type,Task Type,Task Start Time(us),"
    "Task Duration(us),Task Wait Time(us),Block Dim,Input Shapes,aiv_time(us)\r\n"
    '0,41,3,"fusion, ""phase""",Fusion,MIX_AIC,1241.5,2.5,300,24,"2,3",1.5\r\n'
    '0,42,4,"fusion, ""phase""",Fusion,MIX_AIC,1242.0,4.5,200,24,"2,3",3.0\r\n'
    '0,44,3,copy,Copy,AI_CPU,1242.4,1.0,100,1,"4,7",N/A\r\n'
)


class ProfileEvidenceTests(unittest.TestCase):
    def test_op_summary_preserves_metric_and_counts_without_using_block_dim(self):
        result = analyze_profile(OP_SUMMARY)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["format"], "csv")
        self.assertEqual(result["name_column"], "Op Name")
        self.assertEqual(result["duration_column"], "Task Duration(us)")
        self.assertEqual((result["unit"], result["unit_source"]), ("us", "header"))
        self.assertEqual(result["coverage"]["rows"], 3)
        self.assertEqual(result["coverage"]["grouped_samples"], 3)
        self.assertEqual(result["groups"], [
            {"name": 'fusion, "phase"', "rows": 2, "samples": 2, "median": 3.5, "sum": 7.0},
            {"name": "copy", "rows": 1, "samples": 1, "median": 1.0, "sum": 1.0},
        ])
        self.assertIn("wall-clock", result["limitations"][-1])

    def test_missing_and_invalid_records_are_visible_and_limit_only_controls_display(self):
        result = analyze_profile(
            "# exported sample\n\nOp Name, Task Duration(us)\n"
            "A,0\n# comment,999\nA,4\nA,N/A\nB,NaN\nB,broken\nB,6\n"
            ",1\nBadWidth\nA,-5\nA,2e999\nC,--\nA,8,unexpected\n",
            limit=1,
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["coverage"], {
            "rows": 12, "valid_duration_rows": 4, "grouped_samples": 3, "missing_name_rows": 1,
            "missing_duration_rows": 3, "invalid_duration_rows": 3, "malformed_rows": 2,
        })
        self.assertEqual(result["label_count"], 3)
        self.assertEqual(result["group_count"], 2)
        self.assertEqual(result["omitted_groups"], 1)
        self.assertEqual(result["groups"], [{"name": "B", "rows": 3, "samples": 1, "median": 6.0, "sum": 6.0}])

    def test_markdown_can_be_retried_with_explicit_columns_and_unit(self):
        table = (
            "```markdown\n| Lane | Elapsed | Duration |\n| :--- | ---: | ---: |\n"
            "| left\\|0 | 2e-3 | 7 |\n| left\\|0 | 0.004 | 8 |\n```\n"
        )
        result = analyze_profile(table, name="Lane")
        self.assertEqual(result["error"], "ambiguous_duration_column")
        self.assertEqual(result["candidates"], ["Elapsed", "Duration"])
        result = analyze_profile(table, name="Lane", duration="Elapsed")
        self.assertEqual(result["error"], "missing_unit")
        result = analyze_profile(table, name="Lane", duration="Elapsed", unit="ms")
        self.assertEqual(result["format"], "pipe")
        self.assertEqual((result["unit"], result["unit_source"]), ("ms", "explicit"))
        self.assertEqual(result["groups"], [
            {"name": "left|0", "rows": 2, "samples": 2, "median": 0.003, "sum": 0.006},
        ])

    def test_core_metrics_stay_distinct(self):
        # Block IDs and separate Cube/Vector metrics follow msOpProf PipeUtilization.
        table = "block_id\tsub_block_id\taic_time(µs)\taiv_time(us)\n1\tvector0\tN/A\t2\n1\tvector1\tN/A\t3\n"
        self.assertEqual(analyze_profile(table, name="block_id")["error"], "ambiguous_duration_column")
        result = analyze_profile(table, name="sub_block_id", duration="aiv_time(us)")
        self.assertEqual(result["name_column"], "sub_block_id")
        self.assertEqual(result["duration_column"], "aiv_time(us)")
        self.assertEqual(result["format"], "tsv")
        self.assertEqual(result["groups"][0], {
            "name": "vector1", "rows": 1, "samples": 1, "median": 3.0, "sum": 3.0,
        })

    def test_unsupported_and_conflicting_units_do_not_relabel_rows(self):
        self.assertEqual(analyze_profile(OP_SUMMARY, unit="ms")["error"], "unit_conflict")
        self.assertEqual(analyze_profile(OP_SUMMARY, unit="µs")["unit"], "us")
        result = analyze_profile("Name;Duration [cycles]\nA;2\n", unit="us")
        self.assertEqual(result["error"], "unsupported_unit")
        self.assertEqual(result["format"], "semicolon")

    def test_duplicate_headers_malformed_csv_and_finite_json(self):
        duplicate = analyze_profile("Name,Duration (ms),Duration (ms)\nA,1,2\n", duration="Duration (ms)")
        self.assertEqual(duplicate["error"], "ambiguous_duration_column")
        result = analyze_profile('Name,Duration_ns\n"escaped\nname",1e308\n"escaped\nname",1e308\n"bad tail')
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["coverage"]["malformed_rows"], 1)
        self.assertEqual(result["groups"][0]["name"], "escaped\nname")
        self.assertEqual(result["groups"][0]["median"], 1e308)
        self.assertIsNone(result["groups"][0]["sum"])
        json.dumps(result, allow_nan=False)

    def test_unknown_header_and_concatenated_reports_do_not_create_results(self):
        unknown = analyze_profile("names and shapes without a table\n")
        self.assertEqual(unknown["error"], "unknown_format")
        missing = analyze_profile("Op Name,Task Start Time(us),Task Wait Time(us),Input Shapes\na,1,2,\"2,3\"\n")
        self.assertEqual(missing["error"], "missing_duration_column")
        self.assertEqual(missing["columns"], ["Op Name", "Task Start Time(us)", "Task Wait Time(us)", "Input Shapes"])
        repeated = analyze_profile("Name,Duration (s)\nA,1\nName,Duration (s)\nA,2\n")
        self.assertEqual(repeated["error"], "repeated_header")
        self.assertNotIn("groups", repeated)

    def test_header_only_is_partial_without_zero_samples_invented(self):
        result = analyze_profile("Task Name,Task Duration(us)\n")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["coverage"]["rows"], 0)
        self.assertEqual(result["groups"], [])


if __name__ == "__main__":
    unittest.main()
