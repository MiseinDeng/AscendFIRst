import unittest

from ascendfirst.actions import _validate_params
from ascendfirst.agent import edit_content
from ascendfirst.feedback import ToolProblem, tool_failure


class EditRangeTests(unittest.TestCase):
    def test_inclusive_boundaries_and_single_line_shorthand_preserve_neighbors(self):
        original = "first\r\nsecond\r\nthird\r\nlast"
        self.assertEqual(edit_content(original, "START", start_line=1), "START\r\nsecond\r\nthird\r\nlast")
        self.assertEqual(edit_content(original, "MIDDLE", start_line=2, end_line=3), "first\r\nMIDDLE\r\nlast")
        self.assertEqual(edit_content(original, "END", start_line=4), "first\r\nsecond\r\nthird\r\nEND")
        self.assertEqual(edit_content(original, "", start_line=2, end_line=3), "first\r\nlast")

    def test_end_beyond_eof_is_rejected_with_actual_range_and_no_clamp(self):
        original = "first\nsecond\nthird\nlast\n"
        with self.assertRaises(ToolProblem) as raised:
            edit_content(original, "replacement", start_line=2, end_line=5)
        failure = tool_failure(raised.exception, check_effect=True)
        self.assertEqual(failure["code"], "invalid_range")
        self.assertEqual(failure["total_lines"], 4)
        self.assertEqual(failure["valid_range"], {"start_line": 1, "end_line": 4})
        self.assertEqual(failure["requested_range"], {"start_line": 2, "end_line": 5})
        self.assertEqual(failure["execution_state"], "not_run")
        self.assertNotIn("retry", failure)

    def test_anchor_still_requires_one_exact_occurrence_and_does_not_add_a_separator(self):
        original = "repeat\nkeep\nrepeat\nlast"
        with self.assertRaises(ToolProblem) as raised:
            edit_content(original, "replacement", anchor="repeat")
        self.assertEqual(raised.exception.code, "anchor_mismatch")
        self.assertEqual(edit_content(original, "replacement", anchor="keep"), "repeat\nreplacement\nrepeat\nlast")

    def test_action_schema_accepts_start_line_alone(self):
        arguments = {"path": "kernel.py", "replacement": "return value", "start_line": 4}
        self.assertEqual(_validate_params("edit_file", arguments), arguments)
