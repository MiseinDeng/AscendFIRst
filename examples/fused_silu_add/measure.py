"""Trusted evaluation stage for the two-case native FusedSiLUAdd sample."""

import hashlib
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__:
    from .reference import ATOL, CASES, RTOL, unpack
else:
    from reference import ATOL, CASES, RTOL, unpack


ROOT = Path(__file__).resolve().parent
VERSION_FILES = ("share/info/runtime/version.info", "runtime/version.info",
                 "compiler/version.info", "opp/version.info", "version.info")
CLOCKS = {
    "e2e_us": {
        "timer": "time.perf_counter_ns",
        "boundary": "Python output allocation, pointer binding, direct launch and synchronization of the selected stream",
    },
    "device_kernel_us": {
        "timer": "acl.rt.event_elapsed_time",
        "boundary": "NPU stream interval bracketing direct launch; output already allocated",
    },
}
CHECKPOINTS = ("initial", "host", "device")


class StageFailure(RuntimeError):
    def __init__(self, message, status="failed"):
        super().__init__(message)
        self.status = status


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def integer(name, default, low, high):
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        value = -1
    if not low <= value <= high:
        raise StageFailure(f"{name} must be an integer from {low} to {high}", "environment_unavailable")
    return value


def installed_sdk():
    home = next((os.environ[key] for key in ("AF_CANN_HOME", "ASCEND_HOME_PATH", "ASCEND_TOOLKIT_HOME")
                 if os.environ.get(key)), None)
    if not home or not Path(home).is_dir():
        raise StageFailure("Set target.env.AF_CANN_SET_ENV or configure an installed AF_CANN_HOME",
                           "environment_unavailable")
    sdk = Path(home).resolve()
    for relative in VERSION_FILES:
        metadata = sdk / relative
        if not metadata.is_file():
            continue
        try:
            raw = metadata.read_bytes()
            text = raw.decode("utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise StageFailure(f"Cannot read installed CANN metadata {relative}", "environment_unavailable") from exc
        versions = re.findall(r"^\s*version\s*=\s*([0-9A-Za-z.+-]+)\s*$", text, re.I | re.M)
        if len(versions) != 1:
            raise StageFailure(f"Installed CANN metadata {relative} has no unambiguous Version",
                               "environment_unavailable")
        expected = os.environ.get("AF_CANN_VERSION", "")
        if expected and versions[0].removeprefix("v") != expected.removeprefix("v"):
            raise StageFailure(f"Installed CANN {versions[0]} differs from expected {expected}",
                               "environment_unavailable")
        return sdk, {"version": versions[0], "metadata": relative, "metadata_sha256": sha256(raw)}
    raise StageFailure("No version.info for the installed CANN toolkit", "environment_unavailable")


def configuration():
    if sys.platform != "linux" or sys.byteorder != "little":
        raise StageFailure("This native sample requires little-endian Linux with an installed CANN NPU runtime",
                           "environment_unavailable")
    sdk, sdk_identity = installed_sdk()
    arch = os.environ.get("AF_NPU_ARCH", "")
    # Platform configuration reports a numeric NpuArch. ASC expects its compiler spelling.
    if re.fullmatch(r"[0-9]+", arch):
        arch = f"dav-{arch}"
    soc = os.environ.get("AF_NPU_SOC", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", arch) or not soc:
        raise StageFailure("Set AF_NPU_ARCH and the exact ACL SoC name in AF_NPU_SOC for the selected target",
                           "environment_unavailable")
    device = {"ordinal": integer("AF_NPU_DEVICE", 0, 0, 65535), "soc": soc}
    build = {"architecture_flag": arch, "blocks": integer("AF_FUSED_BLOCK_DIM", 16, 1, 1024)}
    cache_bytes = integer("AF_FUSED_CACHE_BYTES", 0, 0, 2**31)
    protocol = {
        "id": "fused-silu-add/native-v2",
        "warmups": 32,
        "samples": 31,
        "calls_per_sample": 1,
        "warmup_scope": "each clock uses its full timed path, separately per input",
        "synchronization": "wait for the selected stream after each call",
        "aggregation": "median per case, sum of case medians",
        "clocks": CLOCKS,
        "cache": {
            "bytes": cache_bytes,
            "eviction": "requested_unconfirmed" if cache_bytes else "no",
            "procedure": ("acl.rt.memset a dedicated NPU buffer and synchronize before each warm-up and timed call"
                          if cache_bytes else "no buffer sweep; repeated calls on resident inputs"),
        },
        "excluded": ["compilation", "host/device input and output transfer", "cache preparation"],
    }
    return sdk, sdk_identity, device, build, protocol


def toolchain(sdk):
    path = os.pathsep.join(str(entry) for entry in (
        sdk / "bin", sdk / "compiler" / "ccec_compiler" / "bin",
        sdk / f"{os.uname().machine}-linux" / "ccec_compiler" / "bin", os.environ.get("PATH", "")) if entry)
    tools = {}
    for name in ("cmake", "bisheng"):
        executable = shutil.which(name, path=path)
        if not executable:
            raise StageFailure(f"Cannot find {name} for the installed native toolchain", "environment_unavailable")
        result = subprocess.run([executable, "--version"], capture_output=True, check=False)
        if result.returncode or not result.stdout.strip():
            raise StageFailure(f"Cannot read {name} version from the installed toolchain",
                               "environment_unavailable")
        tools[name] = (executable, sha256(result.stdout))
    env = {**os.environ, "PATH": path, "ASCEND_HOME_PATH": str(sdk)}
    return tools, env


def device_stage(work, mode, request, env):
    path = work / "request.json"
    write_json(path, request)
    result = subprocess.run([sys.executable, "-B", str(ROOT / "device.py"), mode, str(path)],
                            env=env, cwd=work, check=False)
    report_path = work / f"{mode}.json"
    if result.returncode or not report_path.is_file():
        status = "environment_unavailable" if mode == "probe" else "failed"
        raise StageFailure(f"Native {mode} process exited before writing its receipt", status)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report["status"] != {"probe": "ready", "measure": "measured"}[mode]:
        raise StageFailure(report["error"], report["status"])
    return report


def build_library(work, sdk, architecture, tools, env):
    if not (ROOT / "kernel.asc").stat().st_size:
        raise StageFailure("kernel.asc is empty. Implement the fused_silu_add entry declared by launch.asc")
    build = work / "build"
    cmake = tools["cmake"][0]
    configure = [cmake, "-S", str(ROOT), "-B", str(build), f"-DCMAKE_ASC_COMPILER={tools['bisheng'][0]}",
                 f"-DNPU_ARCH={architecture}", f"-DASCEND_HOME_PATH={sdk}"]
    if env.get("ASC_DIR"):
        configure.append(f"-DASC_DIR={env['ASC_DIR']}")
    if subprocess.run(configure, env=env, check=False).returncode:
        raise StageFailure("CMake could not configure the trusted Ascend C build; see the stage log",
                           "environment_unavailable")
    if subprocess.run([cmake, "--build", str(build), "--parallel", "1"], env=env, check=False).returncode:
        raise StageFailure("Ascend C build did not produce the candidate library; see the stage log")
    library = build / "libaf_fused_silu_add.so"
    if not library.is_file():
        raise StageFailure("The build did not produce libaf_fused_silu_add.so")
    return library


def reference_inputs(work):
    # Only the trusted CPU process receives this output directory. The host evaluator keeps the golden
    # bytes in memory and removes the directory before loading any candidate code.
    cases = []
    goldens = {}
    with tempfile.TemporaryDirectory(prefix="fused-silu-golden-") as temp:
        trusted = Path(temp)
        result = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "reference.py"), str(trusted)],
                                cwd=trusted, check=False)
        if result.returncode:
            raise StageFailure("The independent CPU reference did not complete", "environment_unavailable")
        for name, (elements, _) in CASES.items():
            inputs = []
            for axis in ("x", "y"):
                path = trusted / f"{name}.{axis}.f32"
                raw = path.read_bytes()
                (work / path.name).write_bytes(raw)
                inputs.append(sha256(raw))
            golden = (trusted / f"{name}.golden.f32").read_bytes()
            if len(golden) != elements * 4:
                raise StageFailure("Invalid FP32 byte length in independent CPU reference", "environment_unavailable")
            goldens[name] = golden
            cases.append({"name": name, "shape": [elements], "dtype": "float32",
                          "input_sha256": inputs, "golden_sha256": sha256(golden)})
    return cases, goldens


def compare_output(raw, golden):
    if len(raw) != len(golden):
        return {"passed": False, "error": "Wrong output byte length", "output_sha256": sha256(raw)}
    max_abs = 0.0
    max_rel = 0.0
    violations = 0
    first = None
    for index, (actual, expected) in enumerate(zip(unpack(raw), unpack(golden), strict=True)):
        diff = abs(actual - expected)
        if math.isfinite(diff):
            max_abs = max(max_abs, diff)
            if expected:
                max_rel = max(max_rel, diff / abs(expected))
        if not math.isfinite(diff) or diff > ATOL + RTOL * abs(expected):
            violations += 1
            if first is None:
                first = {"index": index, "actual": actual if math.isfinite(actual) else str(actual), "expected": expected}
    return {"passed": violations == 0, "mismatched": violations, "max_abs_error": max_abs,
            "max_relative_error_for_nonzero_reference": max_rel, "first_mismatch": first,
            "output_sha256": sha256(raw)}


def assess(work, cases, goldens, observed, protocol):
    if [row["name"] for row in observed] != [case["name"] for case in cases]:
        raise StageFailure("Device receipt does not contain the two frozen cases in order")
    metrics = {}
    rows = []
    for case, receipt in zip(cases, observed, strict=True):
        name = case["name"]
        if (receipt["output_shape"] != case["shape"] or receipt["output_dtype"] != case["dtype"]
                or receipt["input_sha256_after"] != case["input_sha256"]):
            raise StageFailure(f"{name} changed the input bytes or returned an incompatible shape or dtype")
        correctness = {key: compare_output((work / f"{name}.{key}.f32").read_bytes(), goldens[name])
                       for key in CHECKPOINTS}
        samples = receipt["samples_us"]
        for key in CLOCKS:
            warmups = receipt.get("warmup_us", {}).get(key, [])
            if len(warmups) != protocol["warmups"] or any(
                    type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in warmups):
                raise StageFailure(f"{name} has missing or invalid warm-up samples for {key}")
            values = samples.get(key, [])
            if len(values) != protocol["samples"] or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                                                          for v in values):
                raise StageFailure(f"{name} has missing or invalid raw samples for {key}")
            metrics[f"{name}_{key}"] = statistics.median(values)
        expected_cache = len(CLOCKS) * (protocol["warmups"] + protocol["samples"]) if protocol["cache"]["bytes"] else 0
        if receipt["cache_preparations"] != expected_cache:
            raise StageFailure(f"{name} has an inconsistent count of cache preparations")
        rows.append({**case, **receipt, "correctness": correctness})
    verified = all(check["passed"] for row in rows for check in row["correctness"].values())
    if not verified:
        return rows, {}
    for key in CLOCKS:
        metrics[key] = sum(metrics[f"{name}_{key}"] for name in CASES)
    return rows, metrics


def run(details):
    sdk, sdk_identity, device, build, protocol = configuration()
    tools, env = toolchain(sdk)
    details.update(sdk=sdk_identity, build_target=build, protocol=protocol)
    with tempfile.TemporaryDirectory(prefix="fused-silu-native-") as temp:
        work = Path(temp)
        selected = device_stage(work, "probe", {"device": device}, env)["device"]
        environment = {"device": selected, "sdk": sdk_identity,
                       "python": {"implementation": platform.python_implementation(),
                                  "version": platform.python_version()},
                       "toolchain": {name: version_hash for name, (_, version_hash) in tools.items()}}
        details["environment"] = environment
        kernel_hash = sha256((ROOT / "kernel.asc").read_bytes())
        details["kernel_sha256"] = kernel_hash
        library = build_library(work, sdk, build["architecture_flag"], tools, env)
        artifact = sha256(library.read_bytes())
        cases, goldens = reference_inputs(work)
        reference_hash = sha256((ROOT / "reference.py").read_bytes())
        details.update(reference_sha256=reference_hash, library_sha256=artifact, tolerance={"atol": ATOL, "rtol": RTOL})
        receipt = device_stage(work, "measure", {
            "device": device, "observed_device": selected, "protocol": protocol,
            "library": str(library), "cases": [{"name": row["name"], "shape": row["shape"]} for row in cases],
            "blocks": build["blocks"],
        }, env)
        if receipt["library_sha256"] != artifact or sha256(library.read_bytes()) != artifact:
            raise StageFailure("Device receipt does not match the compiled candidate library")
        if sha256((ROOT / "kernel.asc").read_bytes()) != kernel_hash:
            raise StageFailure("The candidate kernel changed during execution")
        rows, metrics = assess(work, cases, goldens, receipt["cases"], protocol)
        details["cases"] = rows
        if not metrics:
            raise StageFailure("Independent CPU comparison found output errors; see native-evidence.json")
    return {
        "verified": True,
        "metrics": metrics,
        "clocks": CLOCKS,
        "comparison_context": {"environment": environment, "build_target": build, "inputs": cases,
                               "reference_sha256": reference_hash, "protocol": protocol},
    }


def main(result_path):
    details = {"schema": "fused-silu-add/evidence-v1"}
    outcome = None
    setup = os.environ.get("AF_CANN_SET_ENV")
    if setup and sys.platform == "linux":
        # This path is part of the user's frozen target configuration, like the stage command itself.
        env = {key: value for key, value in os.environ.items() if key != "AF_CANN_SET_ENV"}
        command = ["bash", "--noprofile", "--norc", "-c",
                   'source "$1" >/dev/null 2>&1 || exit 125; shift; unset AF_CANN_SET_ENV; exec "$@"',
                   "cann-setup", setup, sys.executable, "-B", str(ROOT / "measure.py"), str(result_path)]
        try:
            process = subprocess.run(command, env=env, check=False)
            if process.returncode == 0 and result_path.is_file():
                return
        except OSError:
            pass
        outcome = {"status": "environment_unavailable", "verified": False,
                   "error": "Cannot load the specified AF_CANN_SET_ENV script"}
    if outcome is None:
        try:
            outcome = run(details)
        except StageFailure as exc:
            outcome = {"status": exc.status, "verified": False, "error": str(exc)}
        except (OSError, UnicodeError, ValueError, TypeError, KeyError) as exc:
            outcome = {"status": "failed", "verified": False, "error": str(exc)}
    details.update(outcome)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(result_path.with_name("native-evidence.json"), details)
    write_json(result_path, outcome)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
