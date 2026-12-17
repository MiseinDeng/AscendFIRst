"""Check the execution location facts shared by the two ticket roles."""

import unittest

from ascendfirst.eval import research_contract


class ResearchContractLocationTests(unittest.TestCase):
    def test_ssh_exposes_the_approved_location_without_route_details(self):
        contract = {
            "name": "Fixture",
            "root": "fixture-project-root",
            "stages": {"build": {"command": ["fixture-build"]}, "verify": "fixture-check"},
            "target": {"type": "ssh", "product": "fixture-npu", "arch": "fixture-arch", "cann_version": "fixture-sdk",
                       "host": "fixture-host.invalid", "user": "fixture-login", "route_digest": "fixture-route-digest",
                       "resource_id": "fixture-resource", "python": "fixture-remote-python",
                       "env": {"SDK_ROOT": "fixture-environment-value"}},
        }
        result = research_contract(contract)
        self.assertEqual(result, {
            "name": "Fixture",
            "target": {"type": "ssh", "product": "fixture-npu", "arch": "fixture-arch", "cann_version": "fixture-sdk",
                       "env_keys": ["SDK_ROOT"]},
            "stages": ["build", "verify"],
            "verification_stages": ["verify"],
            "draft_location": "local_ticket_draft",
            "evaluation_location": "approved_ssh_target",
        })

    def test_custom_identifies_the_wrapper_without_exposing_its_command(self):
        result = research_contract({"target": {"type": "custom", "command": ["fixture-wrapper", "fixture-auth"]}})
        self.assertEqual(result, {"target": {"type": "custom"}, "stages": [], "verification_stages": [],
                                  "draft_location": "local_ticket_draft", "evaluation_location": "configured_wrapper"})

    def test_local_and_unspecified_targets_have_no_additional_location_fields(self):
        for contract, target in (({"target": {"type": "local"}}, {"type": "local"}), ({}, {})):
            with self.subTest(contract=contract):
                self.assertEqual(research_contract(contract), {"target": target, "stages": [], "verification_stages": []})


if __name__ == "__main__":
    unittest.main()
