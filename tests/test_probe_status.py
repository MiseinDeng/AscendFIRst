import json
import unittest

from ascendfirst.probe_status import execution_checks, inspection_checks


class InspectionChecks(unittest.TestCase):
    def test_remote_command_response_survives_missing_python(self):
        for exit_code in (126, 127):
            with self.subTest(exit_code=exit_code):
                checks = inspection_checks("ssh", result={"exit_code": exit_code, "stderr": "private path"},
                                           reason="interpreter_unavailable")
                self.assertEqual(checks["connection"]["state"], "verified")
                self.assertEqual(checks["command"]["state"], "verified")
                self.assertEqual(checks["python"]["state"], "failed")
                for key in ("file_transfer", "toolchain", "device", "workload"):
                    self.assertEqual(checks[key]["state"], "unknown")
                self.assertNotIn("private path", json.dumps(checks))

    def test_alias_resolution_and_interrupted_ssh_contact_do_not_prove_connection(self):
        samples = ((None, "ssh_route_changed"), ({"exit_code": 255}, "ssh_probe_incomplete"),
                   ({"exit_code": 0, "timed_out": True}, "probe_timed_out"),
                   ({"exit_code": 0, "cancelled": True}, None))
        for result, reason in samples:
            with self.subTest(reason=reason):
                checks = inspection_checks("ssh", result=result, reason=reason)
                self.assertEqual({row["state"] for row in checks.values()}, {"unknown"})

    def test_bad_python_reply_preserves_transport_response(self):
        for result in ({"exit_code": 0}, {"exit_code": 1}):
            checks = inspection_checks("ssh", result=result, reason="invalid_probe_response")
            self.assertEqual((checks["connection"]["state"], checks["command"]["state"]), ("verified", "verified"))
            self.assertEqual(checks["python"]["state"], "unknown")
        local = inspection_checks("local", result={"exit_code": 255}, reason="probe_failed")
        self.assertEqual(local["command"]["state"], "verified")
        self.assertEqual(local["connection"]["state"], "not_applicable")
        self.assertEqual(local["file_transfer"]["state"], "not_applicable")

    def test_valid_report_with_no_selectable_path_retains_independent_facts(self):
        facts = {"interpreters": [], "cann": {"tools": {"ccec": True}, "device_count": None,
                                            "npu_smi": {"names": ["AscendEstimate"], "health": ["OK"]}}}
        checks = inspection_checks("ssh", result={"exit_code": 0}, facts=facts, reason="interpreter_unavailable")
        self.assertEqual(checks["python"], {"state": "verified",
                                           "evidence": "isolated_python_report_without_selectable_interpreter"})
        self.assertEqual(checks["toolchain"]["evidence"], "toolchain_inventory_only")
        self.assertEqual(checks["device"], {"state": "unknown", "evidence": "device_management_inventory_only"})
        self.assertEqual(checks["workload"]["state"], "unknown")
        facts["cann"]["device_count"] = 0
        self.assertEqual(inspection_checks("ssh", facts=facts)["device"]["evidence"],
                         "runtime_reported_no_visible_devices")
        facts["cann"]["device_count"] = 2
        self.assertEqual(inspection_checks("ssh", facts=facts)["device"]["evidence"],
                         "runtime_reported_visible_devices")


class ExecutionChecks(unittest.TestCase):
    def test_failed_download_preserves_upload_and_recorded_stage(self):
        receipt = {"status": "environment_unavailable", "verified": False,
                   "execution": {"target": "ssh", "phase": "retrieve", "exit_code": 2},
                   "cleanup": {"status": "confirmed"},
                   "stages": [{"name": "verify", "exit_code": 0, "report": {"verified": True}}]}
        checks = execution_checks("ssh", receipt)
        self.assertEqual(checks["file_transfer"]["upload"]["state"], "verified")
        self.assertEqual(checks["file_transfer"]["download"]["state"], "failed")
        self.assertEqual(checks["connection"]["state"], "verified")
        self.assertEqual(checks["cleanup"]["state"], "verified")
        self.assertEqual(checks["workload"], {"state": "unknown",
                                             "evidence": "stage_report_present_without_verified_evaluation"})

    def test_disconnected_upload_preserves_earlier_response_without_assuming_transfer(self):
        receipt = {"status": "cleanup_unknown", "execution": {"phase": "upload", "exit_code": 255},
                   "cleanup": {"status": "unknown"}}
        checks = execution_checks("ssh", receipt)
        self.assertEqual(checks["connection"], {"state": "verified", "evidence": "evaluation_workspace_response"})
        self.assertEqual(checks["file_transfer"]["state"], "unknown")
        self.assertEqual(checks["cleanup"]["state"], "unknown")
        self.assertEqual(checks["workload"]["state"], "unknown")

    def test_only_verified_evaluation_confirms_workload(self):
        evidence = {"status": "stages_passed", "stages": [{"exit_code": 0}]}
        checks = execution_checks("ssh", evidence)
        self.assertEqual(checks["file_transfer"]["state"], "verified")
        self.assertEqual(checks["workload"]["state"], "unknown")
        evidence["verified"] = True
        checks = execution_checks("ssh", evidence, status="independent_reference_verified")
        self.assertEqual(checks["workload"]["state"], "verified")
        custom = execution_checks("custom", evidence, status="independent_reference_verified")
        self.assertEqual(custom["connection"]["state"], "unknown")
        self.assertEqual(custom["workload"]["state"], "verified")


if __name__ == "__main__":
    unittest.main()
