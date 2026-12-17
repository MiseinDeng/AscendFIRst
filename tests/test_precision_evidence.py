import json
import struct
import unittest

from ascendfirst.precision_evidence import MAX_TENSOR_BYTES, MAX_TENSOR_ELEMENTS, compare_outputs


def npy(values, *, shape, descriptor="<f4", spec="<f", fortran=False, version=1):
    """Make numeric files for the test without depending on NumPy."""
    header = repr({"descr": descriptor, "fortran_order": fortran, "shape": shape}).encode("ascii")
    prefix = b"\x93NUMPY" + bytes([version, 0])
    length_width = 2 if version == 1 else 4
    padding = 64 - (len(prefix) + length_width + len(header) + 1) % 64
    header += b" " * padding + b"\n"
    return (prefix + len(header).to_bytes(length_width, "little") + header
            + b"".join(struct.pack(spec, value) for value in values))


class PrecisionEvidenceTests(unittest.TestCase):
    def test_exact_comparison_detects_dropped_tails_that_a_ratio_hides(self):
        for width in (512, 513):
            with self.subTest(width=width):
                reference = list(range(1, 2 * width + 1))
                observed = reference.copy()
                if width == 513:
                    observed[width - 1] = observed[-1] = 0
                expected = npy(reference, shape=(2, width))
                actual = npy(observed, shape=(2, width))
                report = compare_outputs(expected, actual, atol=0)
                self.assertEqual(report["scope"], "diagnostic_only")
                self.assertEqual(report["status"], "ok")
                self.assertEqual(report["tolerance"]["rtol"], 0)
                self.assertEqual(report["coverage"]["outside_tolerance"], 2 if width == 513 else 0)
                self.assertEqual(report["actual"]["shape"], [2, width])
                self.assertTrue(report["dtype_matches"])
                if width == 513:
                    self.assertNotEqual(report["expected"]["sha256"], report["actual"]["sha256"])
                    differences = report["differences"]
                    self.assertEqual([row["coordinate"] for row in differences["examples"]], [[0, 512], [1, 512]])
                    self.assertEqual(differences["first"]["expected"], 513)
                    self.assertEqual(differences["worst_finite_pair"]["coordinate"], [1, 512])
                    self.assertEqual(differences["max_absolute_error"], 1026)
                self.assertNotIn("verified", report)

    def test_no_tolerance_describes_differences_and_special_values_separately(self):
        expected = b"[[NaN, Infinity, -Infinity, Infinity, 1, 3]]"
        actual = [[float("nan"), float("inf"), float("inf"), 10, 2, 3]]
        result = compare_outputs(expected, actual, max_examples=2)
        self.assertIsNone(result["tolerance"])
        self.assertIsNone(result["coverage"]["outside_tolerance"])
        self.assertEqual(result["coverage"]["matching_nan_pairs"], 1)
        self.assertEqual(result["coverage"]["matching_inf_pairs"], 1)
        self.assertEqual(result["coverage"]["nonfinite_mismatches"], 2)
        self.assertEqual(result["coverage"]["differing_elements"], 3)
        self.assertEqual(result["differences"]["first"]["coordinate"], [0, 2])
        self.assertEqual(result["differences"]["first"]["expected"], "-Inf")
        self.assertEqual(result["differences"]["worst_finite_pair"]["coordinate"], [0, 4])
        self.assertEqual(len(result["differences"]["examples"]), 2)
        json.dumps(result, allow_nan=False)

    def test_tolerance_uses_a_sum_and_includes_the_boundary(self):
        result = compare_outputs([8.0, 8.0, 8.0], [8.5, 9.0, 9.125], atol=0.5, rtol=0.0625)
        self.assertEqual(result["coverage"]["differing_elements"], 3)
        self.assertEqual(result["coverage"]["outside_tolerance"], 1)
        self.assertFalse(result["differences"]["first"]["outside_tolerance"])
        self.assertEqual(result["differences"]["first_outside_tolerance"]["coordinate"], [2])
        self.assertEqual(result["differences"]["examples"][0]["coordinate"], [2])

    def test_npy_layout_byte_order_and_dtype_are_independent(self):
        expected = npy(range(1, 7), shape=(2, 3))
        actual = npy([1, 4, 2, 5, 3, 6], shape=(2, 3), descriptor=">i2", spec=">h", fortran=True, version=2)
        result = compare_outputs(expected, actual)
        self.assertEqual(result["coverage"]["differing_elements"], 0)
        self.assertFalse(result["dtype_matches"])
        self.assertEqual(result["actual"]["order"], "F")
        self.assertEqual(result["actual"]["byte_order"], "big")
        self.assertEqual(result["actual"]["dtype"], "int16")

    def test_raw_requires_and_checks_layout_alongside_other_readable_sources(self):
        raw = struct.pack(">3h", 1, 2, 3)
        missing = compare_outputs([[1, 2, 3]], raw, dtype=">i2")
        self.assertEqual((missing["status"], missing["side"], missing["code"]), ("invalid", "actual", "invalid_shape"))
        self.assertEqual(missing["expected"]["shape"], [1, 3])
        bad = compare_outputs([[1, 2, 3]], raw, dtype=">i2", shape=[3, 1, 1, 1, 1, 1, 1, 2])
        self.assertEqual(bad["code"], "payload_length_mismatch")
        result = compare_outputs([[1, 2, 3]], raw, dtype=">i2", shape=[1, 3])
        self.assertEqual(result["coverage"]["differing_elements"], 0)
        self.assertIsNone(result["dtype_matches"])
        self.assertEqual(result["actual"]["format"], "raw")

    def test_unsupported_or_incomplete_data_never_runs_a_comparison(self):
        object_file = npy([], shape=(1,), descriptor="|O")
        result = compare_outputs([0], object_file)
        self.assertEqual(result["code"], "unsupported_dtype")
        self.assertEqual(result["status"], "unsupported")
        valid = npy([0], shape=(1,))
        for corrupted in (valid[:-1], valid + b"\0"):
            with self.subTest(length=len(corrupted)):
                self.assertEqual(compare_outputs([0], corrupted)["code"], "payload_length_mismatch")
        malformed = b"\x93NUMPY\x01\x00\xff\xff"
        self.assertEqual(compare_outputs([0], malformed)["code"], "invalid_npy_header")
        self.assertEqual(compare_outputs([0], b"x" * (MAX_TENSOR_BYTES + 1))["code"], "tensor_too_large")
        large_shape = npy([], shape=(MAX_TENSOR_ELEMENTS + 1,))
        self.assertEqual(compare_outputs([0], large_shape)["code"], "tensor_too_large")
        self.assertEqual(compare_outputs([], [[0], [0, 1]])["code"], "ragged_array")

    def test_shape_and_empty_arrays_do_not_broadcast_or_imply_correctness(self):
        result = compare_outputs([[0], [0]], [0, 0])
        self.assertEqual(result["status"], "shape_mismatch")
        self.assertIsNone(result["coverage"])
        zero = compare_outputs([[], []], npy([], shape=(2, 0), version=3))
        self.assertEqual(zero["coverage"]["elements"], 0)
        self.assertIsNone(zero["differences"]["max_absolute_error"])

    def test_numeric_differences_are_reportable_at_float64_and_uint64_extremes(self):
        expected = [2**53 + 1, -1.7e308]
        actual = [float(2**53), 1.7e308]
        report = compare_outputs(expected, actual, atol=0.5, rtol=0)
        self.assertEqual(report["coverage"]["outside_tolerance"], 2)
        self.assertEqual(report["differences"]["first"]["absolute_error"], 1)
        self.assertEqual(report["coverage"]["overflowed_differences"], 1)
        self.assertIsNone(report["differences"]["max_absolute_error"])
        json.dumps(report, allow_nan=False)
        relative = compare_outputs([2**53 + 3], [-1], rtol=1)
        self.assertEqual(relative["coverage"]["outside_tolerance"], 1)

    def test_bad_tolerance_or_example_limit_is_actionable(self):
        for value in (False, -1, float("inf"), 1 << 4096):
            with self.subTest(value_type=type(value)):
                self.assertEqual(compare_outputs([1], [1], atol=value)["code"], "invalid_tolerance")
        self.assertEqual(compare_outputs([1], [1], max_examples=0)["code"], "invalid_example_limit")


if __name__ == "__main__":
    unittest.main()
