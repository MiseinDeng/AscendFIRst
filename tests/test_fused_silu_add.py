import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst.eval import ProjectContract, manifest, protected, run_snapshot
from examples.fused_silu_add import device, measure, prepare, reference


PROJECT = Path(__file__).resolve().parents[1] / "examples" / "fused_silu_add"


class FusedSiLUAddTests(unittest.TestCase):
    def test_new_project_and_existing_implementation_share_identical_trusted_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ready = prepare.prepare(root / "ready")
            empty = prepare.prepare(root / "empty", empty=True)
            self.assertTrue((ready / "kernel.asc").read_bytes())
            self.assertEqual((empty / "kernel.asc").read_bytes(), b"")
            for name in prepare.FILES:
                if name != "kernel.asc":
                    self.assertEqual((ready / name).read_bytes(), (empty / name).read_bytes(), name)
            contract = ProjectContract.load(ready)
            self.assertTrue(contract.allows("kernel.asc"))
            self.assertFalse(contract.allows("reference.py"))
            self.assertFalse(contract.allows("launch.asc"))
            self.assertEqual(contract.primary(), "e2e_us")
            self.assertEqual(contract.acceptance["paired_pairs"], 2)
            with self.assertRaises(FileExistsError):
                prepare.prepare(ready, empty=True)
            with patch.object(measure, "ROOT", empty):
                with self.assertRaisesRegex(measure.StageFailure, "kernel.asc is empty") as failure:
                    measure.build_library(root, root, "example-arch", {}, {})
                self.assertEqual(failure.exception.status, "failed")

    def test_reference_runs_in_separate_cpu_process_and_covers_declared_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            cases, golden = measure.reference_inputs(work)
            self.assertEqual(set(golden), {"small", "large"})
            self.assertFalse(list(work.glob("*.golden.f32")))
            contract = ProjectContract.load(PROJECT)
            self.assertEqual([row["shape"] for row in cases], [[4104], [262152]])
            for row in cases:
                name, count = row["name"], row["shape"][0]
                self.assertEqual(row["shape"], contract.protocol["input_set"][name]["shape"])
                self.assertEqual(count % 8, 0)
                self.assertEqual(len(golden[name]), count * 4)
                x = reference.unpack((work / f"{name}.x.f32").read_bytes())
                y = reference.unpack((work / f"{name}.y.f32").read_bytes())
                expected = reference.unpack(golden[name])
                for index in (0, 1, 2, 4, count - 1):
                    value = x[index] / (1 + math.exp(-x[index])) + y[index]
                    self.assertAlmostEqual(expected[index], value, delta=1e-6)
                self.assertEqual(row["golden_sha256"], measure.sha256(golden[name]))
            self.assertNotEqual(cases[0]["input_sha256"], cases[1]["input_sha256"])

    def test_missing_native_environment_has_no_performance_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = prepare.prepare(root / "sample")
            directory = root / "run"
            directory.mkdir()
            contract = ProjectContract.load(source)
            contract.target["env"]["AF_CANN_HOME"] = str(root / "missing-cann")
            evidence = run_snapshot(contract, source, protected(contract, manifest(source)), directory, None)
            result = directory / "stages" / "native" / "result.json"
            receipt = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "environment_unavailable")
            self.assertFalse(receipt["verified"])
            self.assertNotIn("metrics", receipt)
            self.assertNotIn("comparison_context", receipt)
            detail = json.loads(result.with_name("native-evidence.json").read_text(encoding="utf-8"))
            self.assertEqual(evidence["status"], "environment_unavailable")
            self.assertEqual(evidence["error"], receipt["error"])
            self.assertEqual(detail["error"], receipt["error"])
            self.assertEqual(evidence["metrics"], {})

    def test_toolkit_version_expectation_uses_installed_metadata_and_accepts_other_versions(self):
        with tempfile.TemporaryDirectory() as temp:
            sdk = Path(temp)
            metadata = sdk / measure.VERSION_FILES[0]
            metadata.parent.mkdir(parents=True)
            metadata.write_bytes(b"Version=10.2.1\n")
            with patch.dict(os.environ, {"AF_CANN_HOME": temp, "AF_CANN_VERSION": "10.2.1"}):
                installed, identity = measure.installed_sdk()
                self.assertEqual(installed, sdk.resolve())
                self.assertEqual(identity["version"], "10.2.1")
                self.assertEqual(identity["metadata_sha256"], measure.sha256(metadata.read_bytes()))
            with patch.dict(os.environ, {"AF_CANN_HOME": temp, "AF_CANN_VERSION": "9.0.0"}):
                with self.assertRaisesRegex(measure.StageFailure, "Installed CANN 10.2.1 differs") as failure:
                    measure.installed_sdk()
                self.assertEqual(failure.exception.status, "environment_unavailable")

    def test_each_clock_warms_the_timed_path_and_finishes_cache_preparation_before_timing(self):
        # Observe boundaries through an instrumented runtime, without a physical accelerator.
        from unittest.mock import Mock

        trace = []
        addresses = iter(range(32, 1024, 32))
        rt = Mock()
        rt.malloc.side_effect = lambda n, _: (next(addresses), 0)
        rt.free.return_value = rt.memcpy.return_value = 0
        rt.memset.side_effect = lambda ptr, n, v, count: trace.append("prepare" if count == 64 else "init") or 0
        rt.synchronize_stream.side_effect = lambda s: trace.append("wait") or 0
        rt.record_event.side_effect = lambda e, s: trace.append(e) or 0
        rt.event_elapsed_time.side_effect = [(v / 1000, 0) for v in (11, 12, 13, 14, 15)]

        def launch(stream, x, y, out, count, blocks):
            trace.append("reuse" if out == 96 else "fresh")

        ticks = iter([0, 11000, 20000, 32000, 40000, 53000, 60000, 74000, 80000, 95000])

        def now():
            trace.append("clock")
            return next(ticks)

        with tempfile.TemporaryDirectory() as folder, patch.object(device, "read_device", return_value=bytes(32)), \
                patch.object(device.time, "perf_counter_ns", now):
            work = Path(folder)
            for name in ("x", "y"):
                (work / f"input.{name}.f32").write_bytes(bytes(32))
            row = device._measure_case(rt, 1, ("start", "stop"), launch, work,
                                       {"name": "input", "shape": [8]},
                                       {"warmups": 2, "samples": 3, "cache": {"bytes": 64}}, 1)
        host = ["prepare", "wait", "clock", "fresh", "wait", "clock"]
        events = ["prepare", "wait", "start", "reuse", "stop", "wait"]
        self.assertEqual(trace, ["init", "wait", "reuse", "wait"] + host * 5 + events * 5)
        self.assertEqual(row["cache_preparations"], 10)
        for key in measure.CLOCKS:
            self.assertEqual(row["warmup_us"][key], [11, 12])
            self.assertEqual(row["samples_us"][key], [13, 14, 15])

    def test_cpu_fixture_checks_both_clocks_and_rejects_incorrect_candidate(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            goldens = {"small": reference.pack([0, 1]), "large": reference.pack([10, -20])}
            protocol = {"samples": 3, "warmups": 2, "cache": {"bytes": 64}}
            cases = [{"name": name, "shape": [2], "dtype": "float32",
                      "input_sha256": [f"{name}-x", f"{name}-y"]} for name in goldens]
            receipts = []
            for index, case in enumerate(cases, 1):
                name = case["name"]
                for checkpoint in measure.CHECKPOINTS:
                    (work / f"{name}.{checkpoint}.f32").write_bytes(goldens[name])
                receipts.append({
                    "name": name, "output_shape": case["shape"], "output_dtype": case["dtype"],
                    "input_sha256_after": case["input_sha256"], "cache_preparations": 10,
                    "warmup_us": {"e2e_us": [200, 200], "device_kernel_us": [300, 300]},
                    "samples_us": {"e2e_us": [1, 10 * index, 999], "device_kernel_us": [1, 5 * index, 99]},
                })

            rows, metrics = measure.assess(work, cases, goldens, receipts, protocol)
            self.assertTrue(all(row["correctness"]["initial"]["passed"] for row in rows))
            self.assertEqual(metrics, {"small_e2e_us": 10, "large_e2e_us": 20, "e2e_us": 30,
                                       "small_device_kernel_us": 5, "large_device_kernel_us": 10,
                                       "device_kernel_us": 15})

            with self.subTest("correct in e2e, bad at last device checkpoint"):
                bad_output = work / "large.device.f32"
                bad_output.write_bytes(reference.pack([float("nan"), -20]))
                rows, metrics = measure.assess(work, cases, goldens, receipts, protocol)
                self.assertEqual(metrics, {})
                self.assertEqual(rows[1]["correctness"]["device"]["first_mismatch"]["index"], 0)
                self.assertTrue(rows[1]["correctness"]["host"]["passed"])
                bad_output.write_bytes(goldens["large"])

            with self.subTest("changes frozen input"):
                receipts[1]["input_sha256_after"] = ["different-x", "different-y"]
                with self.assertRaisesRegex(measure.StageFailure, "changed the input bytes"):
                    measure.assess(work, cases, goldens, receipts, protocol)
                receipts[1]["input_sha256_after"] = cases[1]["input_sha256"]

            with self.subTest("missing sample"):
                receipts[1]["samples_us"]["device_kernel_us"].pop()
                with self.assertRaisesRegex(measure.StageFailure, "invalid raw samples"):
                    measure.assess(work, cases, goldens, receipts, protocol)
                receipts[1]["samples_us"]["device_kernel_us"].append(99)

            with self.subTest("omitted cache preparation"):
                receipts[1]["cache_preparations"] -= 1
                with self.assertRaisesRegex(measure.StageFailure, "inconsistent count of cache preparations"):
                    measure.assess(work, cases, goldens, receipts, protocol)

    def test_cpu_mock_receipt_binds_actual_artifact_without_affecting_comparison_identity(self):
        values = reference.pack([0, 1])
        cases = [{"name": name, "shape": [2], "dtype": "float32",
                  "input_sha256": [f"{name}-x", f"{name}-y"], "golden_sha256": measure.sha256(values)}
                 for name in ("small", "large")]
        device = {"ordinal": 0, "soc": "CPU mock"}
        observed = {"name": "CPU mock"}
        build = {"blocks": 2, "architecture_flag": "mock"}
        protocol = {"samples": 1, "warmups": 1, "cache": {"bytes": 0}}

        def device_fixture(work, mode, request, _env):
            if mode == "probe":
                return {"device": observed}
            self.assertEqual(request["observed_device"], observed)
            self.assertFalse(list(work.rglob("*.golden.f32")))
            self.assertTrue(all("golden_sha256" not in case for case in request["cases"]))
            for case in cases:
                for checkpoint in measure.CHECKPOINTS:
                    (work / f"{case['name']}.{checkpoint}.f32").write_bytes(values)
            rows = [{"name": case["name"], "output_shape": [2], "output_dtype": "float32",
                     "input_sha256_after": case["input_sha256"], "cache_preparations": 0,
                     "warmup_us": {"e2e_us": [4], "device_kernel_us": [3]},
                     "samples_us": {"e2e_us": [2], "device_kernel_us": [1]}} for case in cases]
            receipt_hash = measure.sha256(Path(request["library"]).read_bytes()) if correct_receipt else "wrong"
            return {"library_sha256": receipt_hash, "cases": rows}

        def build_fixture(work, *_):
            library = work / "cpu-fixture"
            library.write_bytes(library_bytes)
            return library

        goldens = {name: values for name in ("small", "large")}
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(measure, "configuration",
                         return_value=(Path(temp), {"version": "fixture"}, device, build, protocol)),
            patch.object(measure, "toolchain", return_value=({"cmake": ("mock", "mock-hash")}, {})),
            patch.object(measure, "build_library", side_effect=build_fixture),
            patch.object(measure, "reference_inputs", return_value=(cases, goldens)),
            patch.object(measure, "device_stage", side_effect=device_fixture),
            patch.dict(os.environ, {"AF_CANN_SET_ENV": ""}),
        ):
            results = []
            for library_bytes, correct_receipt in ((b"A", True), (b"B", True), (b"B", False)):
                path = Path(temp) / "result.json"
                measure.main(path)
                actual = json.loads(path.read_text(encoding="utf-8"))
                detail = json.loads(path.with_name("native-evidence.json").read_text(encoding="utf-8"))
                self.assertEqual(detail["library_sha256"], measure.sha256(library_bytes))
                results.append(actual)
        first, second, rejected = results
        self.assertTrue(first["verified"] and second["verified"])
        self.assertEqual(first["comparison_context"], second["comparison_context"])
        self.assertNotIn("library_sha256", first["comparison_context"])
        self.assertFalse(rejected["verified"])
        self.assertIn("compiled candidate library", rejected["error"])
        self.assertNotIn("metrics", rejected)


if __name__ == "__main__":
    unittest.main()
