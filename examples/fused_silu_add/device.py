"""The device process gets inputs and the built library, with no CPU golden."""

import ctypes
import hashlib
import json
import os
import socket
import sys
import time
from contextlib import ExitStack
from pathlib import Path


def write_json(path, value):
    path.write_text(json.dumps(value, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def _host_fingerprint():
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        boot = ""
    return hashlib.sha256(f"{socket.gethostname()}:{boot}".encode()).hexdigest()


def checked(function, *args):
    """CANN Python returns a status, or a (value, status) pair."""
    result = function(*args)
    value, status = result if isinstance(result, tuple) else (None, result)
    if status:
        raise RuntimeError(f"ACL {function.__name__} returned {status}")
    return value


def allocate(stack, rt, size):
    ptr = checked(rt.malloc, size, 2)  # ACL_MEM_MALLOC_NORMAL_ONLY
    stack.callback(checked, rt.free, ptr)
    if ptr % 32:
        raise RuntimeError("Direct launch requires a 32-byte-aligned device buffer")
    return ptr


def read_device(rt, ptr, size):
    data = ctypes.create_string_buffer(size)
    checked(rt.memcpy, ctypes.addressof(data), size, ptr, size, 2)  # ACL_MEMCPY_DEVICE_TO_HOST
    return data.raw


def _selected_device(stack, spec):
    import acl

    rt = acl.rt
    checked(acl.init)
    stack.callback(checked, acl.finalize)
    ordinal = spec["ordinal"]
    if ordinal >= checked(rt.get_device_count):
        raise RuntimeError(f"No NPU at visible ordinal {ordinal}")
    checked(rt.set_device, ordinal)
    stack.callback(checked, rt.reset_device, ordinal)
    if checked(rt.get_device) != ordinal:
        raise RuntimeError(f"NPU runtime did not select ordinal {ordinal}")
    name = acl.get_soc_name()
    if not name or name != spec["soc"]:
        raise RuntimeError(f"Observed NPU {name!r} does not match AF_NPU_SOC")
    stream = checked(rt.create_stream)
    stack.callback(checked, rt.destroy_stream, stream)
    start, end = (checked(rt.create_event) for _ in range(2))
    for event in (start, end):
        stack.callback(checked, rt.destroy_event, event)
    # Check allocation, transfer and event timing before loading candidate code.
    with ExitStack() as probe:
        ptr = allocate(probe, rt, 32)
        checked(rt.record_event, start, stream)
        checked(rt.memset, ptr, 32, 255, 32)
        checked(rt.record_event, end, stream)
        checked(rt.synchronize_stream, stream)
        checked(rt.event_elapsed_time, start, end)
        if read_device(rt, ptr, 32) != b"\xff" * 32:
            raise RuntimeError("NPU transfer probe failed")
    identity = {
        "host_fingerprint": _host_fingerprint(),
        "name": name,
        "logical_ordinal": ordinal,
        "visibility": {key: os.environ[key] for key in ("ASCEND_RT_VISIBLE_DEVICES", "ASCEND_VISIBLE_DEVICES")
                       if key in os.environ},
        "runtime": "acl.rt",
    }
    return rt, stream, (start, end), identity


def _measure_case(rt, stream, events, launch, work, case, protocol, blocks):
    name, elements = case["name"], case["shape"][0]
    size = elements * ctypes.sizeof(ctypes.c_float)
    cache_size = protocol["cache"]["bytes"]
    preparations = 0
    with ExitStack() as buffers:
        x, y, output = (allocate(buffers, rt, size) for _ in range(3))
        for axis, ptr in (("x", x), ("y", y)):
            data = (work / f"{name}.{axis}.f32").read_bytes()
            if len(data) != size:
                raise RuntimeError("Invalid FP32 input byte count")
            src = ctypes.create_string_buffer(data, size)
            checked(rt.memcpy, ptr, size, ctypes.addressof(src), size, 1)  # ACL_MEMCPY_HOST_TO_DEVICE
        eviction = allocate(buffers, rt, cache_size) if cache_size else None

        def before_call():
            nonlocal preparations
            if eviction is not None:
                checked(rt.memset, eviction, cache_size, preparations % 256, cache_size)
                checked(rt.synchronize_stream, stream)
                preparations += 1

        def checkpoint(label, ptr):
            (work / f"{name}.{label}.f32").write_bytes(read_device(rt, ptr, size))

        checked(rt.memset, output, size, 255, size)  # NaNs expose unwritten output lanes.
        checked(rt.synchronize_stream, stream)
        launch(stream, x, y, output, elements, blocks)
        checked(rt.synchronize_stream, stream)
        checkpoint("initial", output)
        # Warm the complete path for each clock, including allocation or event handling.
        warmups, samples = protocol["warmups"], protocol["samples"]
        host_samples = []
        for i in range(warmups + samples):
            before_call()
            with ExitStack() as result:
                start_ns = time.perf_counter_ns()
                host_output = allocate(result, rt, size)
                launch(stream, x, y, host_output, elements, blocks)
                checked(rt.synchronize_stream, stream)
                host_samples.append((time.perf_counter_ns() - start_ns) / 1000)
                if i + 1 == warmups + samples:
                    checkpoint("host", host_output)

        start, end = events
        device_samples = []
        for _ in range(warmups + samples):
            before_call()
            checked(rt.record_event, start, stream)
            launch(stream, x, y, output, elements, blocks)
            checked(rt.record_event, end, stream)
            checked(rt.synchronize_stream, stream)
            device_samples.append(checked(rt.event_elapsed_time, start, end) * 1000)
        checkpoint("device", output)
        return {
            "name": name,
            "output_shape": [elements],
            "output_dtype": "float32",
            "input_sha256_after": [hashlib.sha256(read_device(rt, ptr, size)).hexdigest() for ptr in (x, y)],
            "warmup_us": {"e2e_us": host_samples[:warmups], "device_kernel_us": device_samples[:warmups]},
            "samples_us": {"e2e_us": host_samples[warmups:], "device_kernel_us": device_samples[warmups:]},
            "cache_preparations": preparations,
        }


def main(mode, request_path):
    request = json.loads(request_path.read_text(encoding="utf-8"))
    work = request_path.parent
    report = work / f"{mode}.json"
    status = "environment_unavailable"
    try:
        with ExitStack() as stack:
            rt, stream, events, identity = _selected_device(stack, request["device"])
            result = {"status": "ready", "device": identity}
            if mode == "measure":
                if identity != request["observed_device"]:
                    raise RuntimeError("Selected NPU changed after the probe")
                status = "failed"
                library_path = Path(request["library"])
                library_sha256 = hashlib.sha256(library_path.read_bytes()).hexdigest()
                library = ctypes.CDLL(str(library_path))
                launch = library.af_launch_fused_silu_add
                launch.argtypes = (ctypes.c_void_p,) * 4 + (ctypes.c_uint32,) * 2
                launch.restype = None
                rows = [_measure_case(rt, stream, events, launch, work, case, request["protocol"], request["blocks"])
                        for case in request["cases"]]
                result.update(status="measured", library_sha256=library_sha256, cases=rows)
    except (ImportError, AttributeError, OSError, RuntimeError, ValueError) as exc:
        result = {"status": status, "error": str(exc)}
    write_json(report, result)


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
