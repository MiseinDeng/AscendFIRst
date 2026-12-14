"""Optional offline calculation with no guest host capabilities."""

import errno
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
import time


MAX_CODE_BYTES = 16 * 1024
MAX_FILES = 8
MAX_FILE_BYTES = 64 * 1024
MAX_FILES_BYTES = 128 * 1024
_NAME_BYTES = 240
_OUTPUT_BYTES = 8 * 1024
_MEMORY_BYTES = 64 * 1024 * 1024
_JOB_BYTES = 6 * (MAX_CODE_BYTES + MAX_FILES_BYTES + MAX_FILES * _NAME_BYTES) + 4096
_DIRECTORY = "ASCENDFIRST_WASI_PYTHON"
_UNAVAILABLE = f"Offline calculation requires an absolute trusted installation in {_DIRECTORY}"
_GUEST = """import io, json, sys
job = json.load(sys.stdin)
sys.stdin = sys.__stdin__ = io.StringIO('')
exec(compile(job['code'], '<calculation>', 'exec'), {'__name__': '__main__', 'files': job['files']})
"""


def _installation():
    root = Path(os.environ.get(_DIRECTORY, ""))
    if not root.is_absolute():
        return None
    try:
        root = root.resolve(strict=True)
        vendor = root / "vendor"
        package = vendor / "wasmtime" / "__init__.py"
        if package.resolve() != package or not package.is_file():
            return None
        for name in ("python.wasm", "python-3.12.0.wasm"):
            module = root / name
            if module.resolve() == module and module.is_file():
                return module, vendor
    except (OSError, RuntimeError, ValueError):
        return None


def available():
    return _installation() is not None


def draft_tools(root, *, cancel, deadline_at):
    """A calculation can inspect the same draft text as a read, with no write or evaluation authority."""
    if not available():
        return []
    from .agent import project_text, tool
    from .eval import safe_path

    def calculate_python(code, paths=None):
        if cancel and cancel():
            raise InterruptedError("Research has been interrupted")
        paths = [] if paths is None else paths
        if not isinstance(paths, list) or len(paths) > MAX_FILES:
            raise ValueError(f"Select at most {MAX_FILES} draft paths")
        files = {}
        for path in paths:
            if not isinstance(path, str) or Path(path).is_absolute() or ".." in Path(path).parts:
                raise ValueError("Calculations accept only relative draft paths")
            file = safe_path(root, path)
            if not file.is_file() or file.stat().st_size > MAX_FILE_BYTES:
                raise ValueError(f"Select a UTF-8 file up to {MAX_FILE_BYTES} bytes")
            files[path] = project_text(file)[0]
        timeout = min(20, deadline_at - time.time()) if deadline_at is not None else 20
        if timeout <= 0:
            raise InterruptedError("Ticket deadline reached")
        return calculate(code, files, cancel=cancel, timeout=timeout)

    return [tool(calculate_python, "Scratch Python. Print results. files maps selected UTF-8 draft paths to text. "
                 "No host files, network or draft edits. 64 MiB memory, 8 KiB output. Not an evaluation.",
                 ("code",), code="string", paths={"type": "array", "items": {"type": "string"}})]


def _result(exit_code=None, stdout="", stderr="", *, timed_out=False, cancelled=False,
            output_truncated=False, error=None):
    result = {"exit_code": exit_code, "stdout": stdout, "stderr": stderr, "timed_out": timed_out,
              "cancelled": cancelled, "output_truncated": output_truncated}
    if error:
        result["error"] = error
    return result


def calculate(code, files, *, cancel=None, timeout=20):
    """Run bounded Python with the supplied text files in the guest's `files` mapping."""
    from .eval import run_command

    installed = _installation()
    if installed is None:
        return _result(error=_UNAVAILABLE)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 30:
        raise ValueError("Calculation timeout must be positive and no greater than 30 seconds")
    if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > MAX_CODE_BYTES:
        raise ValueError(f"Calculation code must contain 1 to {MAX_CODE_BYTES} UTF-8 bytes")
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ValueError(f"Calculation accepts up to {MAX_FILES} named text inputs")
    size = 0
    for name, text in files.items():
        if not isinstance(name, str) or not name or "\0" in name or len(name.encode("utf-8")) > _NAME_BYTES:
            raise ValueError(f"Calculation input names must contain 1 to {_NAME_BYTES} UTF-8 bytes")
        if not isinstance(text, str) or (length := len(text.encode("utf-8"))) > MAX_FILE_BYTES:
            raise ValueError(f"Each calculation input must be text up to {MAX_FILE_BYTES} UTF-8 bytes")
        size += length
    if size > MAX_FILES_BYTES:
        raise ValueError(f"Calculation inputs exceed {MAX_FILES_BYTES} UTF-8 bytes in total")
    env = {_DIRECTORY: str(installed[0].parent)}
    if sys.platform == "win32":
        # The wheel detects the Windows architecture from the process environment.
        arch = {"win-amd64": "AMD64", "win-arm64": "ARM64"}.get(sysconfig.get_platform())
        if arch:
            env["PROCESSOR_ARCHITECTURE"] = arch
    worker = Path(__file__).resolve()
    try:
        with tempfile.TemporaryFile() as payload:
            payload.write(json.dumps({"code": code, "files": files}, ensure_ascii=False).encode("utf-8"))
            payload.seek(0)
            result = run_command([sys.executable, "-I", "-B", "-S", str(worker), "--worker"], worker.parent,
                                 timeout, cancel, stdin=payload, env=env)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        return _result(error=f"Could not start the WASI worker: {error}")
    if result["cancelled"] or result["timed_out"]:
        message = "Calculation was cancelled" if result["cancelled"] else "Calculation timed out"
        return _result(timed_out=result["timed_out"], cancelled=result["cancelled"], error=message)
    if result["exit_code"] == 0:
        try:
            decoded = json.loads(result["stdout"])
        except ValueError:
            pass
        else:
            if isinstance(decoded, dict):
                return decoded
    diagnostic = result["stderr"].strip()[:500]
    return _result(error=f"WASI worker failed before returning a result{': ' + diagnostic if diagnostic else ''}")


def _worker(payload):
    from ctypes import byref

    installation = _installation()
    if installation is None:
        return _result(error=_UNAVAILABLE)
    module, vendor = installation
    sys.path.insert(0, str(vendor))
    import wasmtime
    from wasmtime import _ffi

    config = wasmtime.Config()
    config.epoch_interruption = True
    engine = wasmtime.Engine(config)
    program = wasmtime.Module.from_file(engine, module)
    store = wasmtime.Store(engine)
    store.set_limits(memory_size=_MEMORY_BYTES, instances=1, memories=1)
    store.set_epoch_deadline(1)
    stdout, stderr = bytearray(), bytearray()
    truncated = False

    def collect(buffer, chunk):
        nonlocal truncated
        remaining = _OUTPUT_BYTES - len(stdout) - len(stderr)
        buffer.extend(chunk[:remaining])
        if len(chunk) > remaining:
            truncated = True
            engine.increment_epoch()
            return -errno.EFBIG
        return len(chunk)

    wasi = wasmtime.WasiConfig()
    wasi.argv = ["python", "-I", "-B", "-c", _GUEST]
    wasi.env = []
    # Wasmtime takes ownership of the in-memory vector. No guest path or host stdin is configured.
    data = _ffi.bytes_to_capi(payload)
    _ffi.wasi_config_set_stdin_bytes(wasi.ptr(), byref(data))
    wasi.stdout_custom = lambda chunk: collect(stdout, chunk)
    wasi.stderr_custom = lambda chunk: collect(stderr, chunk)
    store.set_wasi(wasi)
    linker = wasmtime.Linker(engine)
    linker.define_wasi()
    exit_code, error = 0, None
    try:
        linker.instantiate(store, program).exports(store)["_start"](store)
    except wasmtime.ExitTrap as exc:
        exit_code = exc.code
    except (wasmtime.Trap, wasmtime.WasmtimeError) as exc:
        exit_code, error = 125, f"WASI execution trapped: {str(exc).splitlines()[0]}"
    if truncated:
        exit_code, error = 125, f"Calculation output exceeded {_OUTPUT_BYTES} raw bytes"
    return _result(exit_code, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace"),
                   output_truncated=truncated, error=error)


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    try:
        payload = sys.stdin.buffer.read(_JOB_BYTES + 1)
        if len(payload) > _JOB_BYTES:
            raise ValueError("Calculation payload exceeds the worker input limit")
        response = _worker(payload)
    except Exception as error:
        response = _result(error=f"WASI worker unavailable: {str(error)[:500]}")
    print(json.dumps(response))
