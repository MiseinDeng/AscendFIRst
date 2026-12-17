"""Run user-supplied stage commands against frozen source snapshots."""

import codecs
import difflib
import errno
import fnmatch
import hashlib
import json
import math
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .budget import DEFAULT_PAIRS, evaluation_shortfall
from .prepare_env import validate_packages
from .feedback import ToolProblem, brief, run_diagnostic
from .history import log_text
from .launch import ExecutionTrace, render, stage_command, validate_launcher
from .launcher_artifacts import stage_launcher_artifact, validate_launcher_artifact
from .measurements import frozen_header, record_units
from .stages import PROTOCOL_FIELDS, contract_stages, read_report, read_stdout, validate_stdout_fields
from . import wheels
from .store import encode, new_id, now


EVALUATOR_VERSION = "stage1/v2"
VERIFIED = "independent_reference_verified"
RETRYABLE = {"cancelled", "timed_out", "cleanup_unknown", "environment_unavailable", "snapshot_changed", "stale"}
ENV_KEYS = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TMP", "TEMP", "TMPDIR",
            "LANG", "LC_ALL", "HOME", "USERPROFILE"}
BUILD_PATHS = {"GCC_EXEC_PREFIX", "COMPILER_PATH", "LIBRARY_PATH", "CPATH", "CPLUS_INCLUDE_PATH", "C_INCLUDE_PATH"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def contract_document_digest(contract):
    data = contract.as_dict()
    data["stages"] = list(data["stages"].items())
    return digest(data)


def safe_path(root, path):
    root = Path(root).resolve()
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Path leaves workspace: {path}")
    return resolved


def matches(parts, pattern):
    if not pattern:
        return not parts
    head, *tail = pattern
    if head == "**":
        return matches(parts, tail) or bool(parts and matches(parts[1:], pattern))
    return bool(parts and fnmatch.fnmatchcase(parts[0], head) and matches(parts[1:], tail))


class ProjectContract:
    def __init__(self, data, root=None):
        self.root = Path(root if root is not None else data["root"]).expanduser().resolve()
        self.name = data.get("name") or self.root.name
        writable = data.get("writable", [])
        if not isinstance(writable, list) or any(not isinstance(glob, str) or not glob for glob in writable):
            raise ValueError("Writable must be a list of relative glob patterns")
        self.writable = list(writable)
        self.stages = contract_stages(data)
        metrics = data.get("metrics", [])
        if not isinstance(metrics, list) or any(not isinstance(m, dict) or not isinstance(m.get("name"), str)
                                                or not m["name"].strip() for m in metrics):
            raise ValueError("contract.metrics must be an array of {name, direction, unit}")
        self.metrics = list(metrics)
        target = data.get("target", "local")
        if not isinstance(target, (str, dict)):
            raise ToolProblem("invalid_target", "contract.target must be a target name or an object.",
                              "Use a supported target or omit target for local execution.", execution_state="not_run")
        self.target = {"type": target} if isinstance(target, str) else dict(target)
        if not isinstance(data.get("acceptance", {}), dict):
            raise ToolProblem("invalid_acceptance", "contract.acceptance must be an object of comparison rules.",
                              "Supply an object or omit acceptance. Keep the verification logic in the check.",
                              execution_state="not_run")
        self.acceptance = dict(data.get("acceptance", {}))
        self.protocol = {key: data[key] for key in PROTOCOL_FIELDS if key in data}
        self.bindings = self.protocol.get("environment_bindings", {})
        if not isinstance(self.bindings, dict) or any(
                not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                or field not in ("soc", "npu_arch", "set_env", "cann_version")
                for key, field in self.bindings.items()):
            raise ValueError("environment_bindings maps variable names to soc, npu_arch, set_env or cann_version")
        self.trusted = []
        for key in ("trusted_execution", "trusted_execution_paths"):
            trusted = self.protocol.get(key, [])
            if not isinstance(trusted, list) or any(not relative_path(path) for path in trusted):
                raise ValueError(f"{key} must list relative paths")
            self.trusted.extend(Path(os.path.normcase(path)).parts for path in trusted)
        if self.target.get("type") not in {"local", "ssh", "custom"}:
            raise ValueError("Target type must be local, ssh or custom")
        if "packages" in self.target:
            self.target["packages"] = validate_packages(self.target["packages"])
            if self.target["packages"] and self.target["type"] == "custom":
                raise ValueError("Custom launchers must provide their own dependencies")
        launcher = self.target.get("stage_launcher")
        if self.target["type"] == "custom":
            if "stage_launcher" in self.target:
                raise ValueError("A custom target already has a launcher. Use target.command only.")
            launcher = self.target.get("command")
            validate_launcher(launcher, custom=True)
        elif "stage_launcher" in self.target:
            validate_launcher(launcher)
        validate_launcher_artifact(self.target)
        if self.target["type"] == "ssh" and (not self.target.get("host") or self.target["host"].startswith("-")):
            raise ValueError("SSH target requires an OpenSSH destination")
        if not self.stages or any(not isinstance(name, str) or not name or PurePosixPath(name).name != name or name in {"..", "."}
                                  or "\\" in name or ":" in name for name in self.stages):
            raise ValueError("Stages require simple non-empty names")
        for name, stage in self.stages.items():
            command = stage.get("command") if isinstance(stage, dict) else stage
            if not (isinstance(command, str) and command.strip() or isinstance(command, list) and
                    command and all(isinstance(argument, str) for argument in command)):
                raise ValueError(f"Stage {name} requires a command string or argument array")
            if isinstance(launcher, list) and "{argv}" in launcher and not isinstance(command, list):
                raise ToolProblem("stage_requires_argv", f"Stage {name} requires an argument array with this launcher.",
                                  "Use an array for the stage. For a shell program pass its interpreter and script explicitly.")
            if isinstance(stage, dict):
                if "script" in stage:
                    if (not isinstance(stage["script"], str) or not stage["script"].strip()
                            or not isinstance(command, list) or "{script}" not in command):
                        raise ToolProblem("invalid_script", f"Stage {name} has an unused or invalid script.",
                                          "Pass the script as text and use {script} as a separate command argument.")
                elif isinstance(command, list) and "{script}" in command:
                    raise ToolProblem("missing_script", f"Stage {name} has no script.",
                                      "Add script text to this stage or point the command at an existing project file.")
                if "verify" in stage and type(stage["verify"]) is not bool:
                    raise ValueError(f"Stage {name} verify must be a boolean")
                timeout = stage.get("timeout", self.target.get("timeout", 300))
                if type(timeout) not in {int, float} or not math.isfinite(timeout) or timeout <= 0:
                    raise ValueError(f"Stage {name} timeout must be positive")
                artifacts = stage.get("artifacts", [])
                if not isinstance(artifacts, list) or any(not relative_path(path) for path in artifacts):
                    raise ValueError(f"Stage {name} artifacts must be relative paths under stage_dir")
        names = {metric["name"] for metric in self.metrics}
        if len(names) != len(self.metrics) or any(m.get("direction") not in {"min", "max", "lower", "higher"} for m in self.metrics):
            raise ValueError("Metrics require unique names and a min or max direction")
        for index, (name, stage) in enumerate(self.stages.items()):
            if isinstance(stage, dict) and "stdout_json" in stage:
                path = f"[{index}]" if isinstance(data.get("stages"), list) else f".{name}"
                validate_stdout_fields(stage, names, stage.get("verify", name == "verify"),
                                       field=f"arguments.contract.stages{path}.stdout_json")
        if "primary_metric" in self.acceptance and (not isinstance(self.acceptance["primary_metric"], str)
                                                     or self.acceptance["primary_metric"] not in names):
            raise ToolProblem("unknown_primary_metric", "Primary metric must be declared in metrics.",
                              "Use a declared metric name for contract.acceptance.primary_metric or omit the field.",
                              available_metrics=sorted(names), execution_state="not_run")
        pairs = self.acceptance.get("paired_pairs", 0)
        if type(pairs) is not int or pairs < 0:
            raise ToolProblem("invalid_pair_count", "contract.acceptance.paired_pairs must be a nonnegative integer.",
                              "Give the number of reference/candidate pairs as an integer or omit paired_pairs.",
                              argument_issues=[{"field": "arguments.contract.acceptance.paired_pairs", "kind": "type",
                                                "expected_types": ["integer"], "limits": {"minimum": 0}}],
                              execution_state="not_run")
        if self.acceptance.get("comparison_anchor", "champion") not in {"champion", "baseline"}:
            raise ValueError("comparison_anchor must be champion or baseline")
        if type(self.acceptance.get("require_comparison_context", False)) is not bool:
            raise ValueError("require_comparison_context must be a boolean")
        if "resource_id" in self.target and (not isinstance(self.target["resource_id"], str)
                                               or not self.target["resource_id"].strip()):
            raise ValueError("resource_id must identify the actual evaluation resource")
        target_env = self.target.get("env", {})
        if not isinstance(target_env, dict) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                                                  or not isinstance(value, str) or "\0" in value
                                                  for key, value in target_env.items()):
            raise ValueError("Target env must map environment variable names to strings")

    @classmethod
    def from_dict(cls, data, root=None):
        return cls(data, root)

    @classmethod
    def load(cls, root):
        root = Path(root)
        path = safe_path(root, "ascendfirst.json")
        return cls(json.loads(path.read_text(encoding="utf-8")), root)

    def as_dict(self):
        return {"name": self.name, "root": str(self.root), "writable": self.writable, "stages": self.stages,
                "metrics": self.metrics, "target": self.target, "acceptance": self.acceptance, **self.protocol}

    def save(self):
        path = safe_path(self.root, "ascendfirst.json")
        temp = path.with_name(f".{new_id()}.json")
        try:
            temp.write_text(encode(self.as_dict()) + "\n", encoding="utf-8", newline="\n")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        return path

    def allows(self, relative):
        parts = PurePosixPath(Path(relative).as_posix()).parts
        scoped = tuple(os.path.normcase(part) for part in parts)
        return bool(relative_path(relative) and scoped and ".git" not in scoped and scoped[0] != "ascendfirst.json"
                    and not any(scoped[:len(path)] == path for path in self.trusted)
                    and any(matches(parts, PurePosixPath(pattern).parts) for pattern in self.writable))

    def primary(self):
        return self.acceptance.get("primary_metric") or (self.metrics[0]["name"] if self.metrics else None)

    def maximize(self, name):
        return any(m["name"] == name and m["direction"] in {"max", "higher"} for m in self.metrics)


def relative_path(path):
    if not isinstance(path, (str, Path)):
        return False
    path = Path(path).as_posix()
    parts = PurePosixPath(path).parts
    return bool(parts and not PurePosixPath(path).is_absolute() and ".." not in parts and
                not any(":" in part or "\\" in part or "\0" in part for part in parts))


@contextmanager
def device_lock(path, cancel=None, *, inspect=False):
    if not inspect:
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("r+b" if inspect else "a+b") as lock:
        while True:
            if cancel and cancel():
                raise InterruptedError("Evaluation cancelled")
            try:
                if os.name == "nt":
                    import msvcrt
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if inspect:
                    raise BlockingIOError from None
                time.sleep(0.05)
        # An observer can lock byte zero as soon as an empty file is
        # visible. On Windows even initialization must own that range.
        if not inspect and not os.fstat(lock.fileno()).st_size:
            lock.write(b"\0")
            lock.flush()
        yield


def terminate(process):
    if os.name == "nt":
        try:
            result = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                    capture_output=True, timeout=10, check=False)
            if result.returncode:
                return result.stderr.decode("utf-8", "replace").strip() or "taskkill could not terminate the process tree"
        except (OSError, subprocess.TimeoutExpired) as exc:
            return str(exc)
        finally:
            if process.poll() is None:
                process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class WindowsJob:
    """Assign a Python bootstrap before releasing it to run the user command."""

    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w

        class BasicLimits(c.Structure):
            _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
                        ("minimum_working_set", c.c_size_t), ("maximum_working_set", c.c_size_t),
                        ("active_processes", w.DWORD), ("affinity", c.c_size_t),
                        ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class ExtendedLimits(c.Structure):
            _fields_ = [("basic", BasicLimits), ("io_counters", c.c_uint64 * 6),
                        ("process_memory", c.c_size_t), ("job_memory", c.c_size_t),
                        ("peak_process_memory", c.c_size_t), ("peak_job_memory", c.c_size_t)]

        dll = c.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": (w.HANDLE, [c.c_void_p, w.LPCWSTR]),
            "SetInformationJobObject": (w.BOOL, [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]),
            "AssignProcessToJobObject": (w.BOOL, [w.HANDLE, w.HANDLE]),
            "TerminateJobObject": (w.BOOL, [w.HANDLE, w.UINT]),
            "CloseHandle": (w.BOOL, [w.HANDLE]),
        }
        for name, (result, args) in signatures.items():
            function = getattr(dll, name)
            function.restype, function.argtypes = result, args
        self._dll, self._ctypes = dll, c
        self.handle = dll.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not dll.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error

    def assign(self, process):
        if not self._dll.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise self._ctypes.WinError(self._ctypes.get_last_error())

    def terminate(self):
        if not self._dll.TerminateJobObject(self.handle, 1):
            raise self._ctypes.WinError(self._ctypes.get_last_error())

    def close(self):
        self._dll.CloseHandle(self.handle)


WINDOWS_BOOTSTRAP = """
import json, os, subprocess, sys, time
gate, spec, *receipt = sys.argv[1:]
while not os.path.isfile(gate):
    time.sleep(.01)
command = json.loads(spec)
if not receipt:
    raise SystemExit(subprocess.call(command, shell=isinstance(command, str)))
try:
    process = subprocess.Popen(command, shell=isinstance(command, str))
except (OSError, ValueError):
    with open(receipt[0], 'x'):
        pass
    raise
raise SystemExit(process.wait())
"""


COMMAND_OUTPUT_LIMIT_BYTES = 1024 * 1024


# Head/tail allocation adapted from iCode's BoundedCapture (Apache-2.0).
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# https://gitcode.com/openJiuwen/iCode/blob/02690fea48a155a5767450d125416eb376ca7a67/
# src/chrys/foundation/platform/output_capture.py
# Read from the existing seekable spool files in place of live output buffers.
def _bounded_command_output(stream, limit):
    size = stream.seek(0, os.SEEK_END)
    stream.seek(0)
    if size <= limit:
        return log_text(stream.read(size)), 0

    head_size = limit // 3
    tail_size = limit - head_size
    head = stream.read(head_size)
    stream.seek(size - tail_size)
    tail = stream.read(tail_size)
    omitted = size - len(head) - len(tail)

    # A truncation boundary can cut both sides of a UTF-8 character.
    decoder = codecs.getincrementaldecoder("utf-8")()
    tail_start = 0
    while tail_start < min(3, len(tail)) and tail[tail_start] & 0xC0 == 0x80:
        tail_start += 1
    try:
        before = decoder.decode(head, final=False)
        after = tail[tail_start:].decode("utf-8")
    except UnicodeDecodeError:
        before, after = log_text(head), log_text(tail)
    else:
        omitted += len(decoder.getstate()[0]) + tail_start
    return f"{before}\n[... {omitted} bytes omitted ...]\n{after}", omitted


def run_command(command, cwd, timeout=None, cancel=None, *, stdin=None, stdout=None, env=None, log_dir=None,
                 launcher_state=None, output_limit=None):
    """Run a command, optionally bounding each returned stream while keeping requested log files complete."""
    if output_limit is not None and (type(output_limit) is not int or output_limit <= 0):
        raise ValueError("Command output limit must be a positive byte count")
    if cancel and cancel():
        return {"exit_code": None, "stdout": "", "stderr": "", "timed_out": False, "cancelled": True, "started": False}
    windows = os.name == "nt"
    env = {**(os.environ if env is None else env), "PYTHONDONTWRITEBYTECODE": "1"}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    timed_out = cancelled = False
    cleanup_error = None
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors, tempfile.TemporaryDirectory() as release:
        gate = Path(release) / "ready"
        start_failed = Path(release) / "not-started"
        job = WindowsJob() if windows else None
        launch = [sys.executable, "-I", "-S", "-c", WINDOWS_BOOTSTRAP, str(gate), encode(command)] if job else command
        if job and launcher_state is not None:
            launch.append(str(start_failed))
        kwargs = {} if windows else {"start_new_session": True}
        try:
            if timeout is not None and timeout <= 0 and launcher_state is not None:
                return {"exit_code": None, "stdout": "", "stderr": "", "timed_out": True, "cancelled": False, "started": False}
            if launcher_state is not None:
                launcher_state("unknown", "launcher_completion_unconfirmed")
                if cancel and cancel():
                    launcher_state("not_started", "launcher_cancelled_before_start")
                    return {"exit_code": None, "stdout": "", "stderr": "", "timed_out": False, "cancelled": True, "started": False}
            try:
                process = subprocess.Popen(launch, cwd=cwd, env=env, shell=isinstance(launch, str),
                                           stdin=stdin if stdin is not None else subprocess.DEVNULL,
                                           stdout=stdout if stdout is not None else output, stderr=errors, **kwargs)
            except (OSError, ValueError):
                if launcher_state is not None:
                    launcher_state("not_started", "launcher_could_not_start")
                raise
            deadline = time.monotonic() + float(timeout) if timeout is not None else math.inf
            try:
                if job:
                    job.assign(process)
                    gate.touch()
                while process.poll() is None:
                    cancelled = bool(cancel and cancel())
                    timed_out = time.monotonic() >= deadline
                    if cancelled or timed_out:
                        break
                    time.sleep(0.025)
                # Reap surviving descendants even if the command already exited.
                if job:
                    try:
                        job.terminate()
                    except OSError as exc:
                        cleanup_error = terminate(process) or str(exc)
                else:
                    cleanup_error = terminate(process)
            except BaseException:
                cleanup_error = terminate(process)
                if launcher_state is not None and job and not gate.exists():
                    launcher_state("not_started", "launcher_could_not_start")
                raise
            finally:
                try:
                    process.wait(timeout=10)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    if launcher_state is None:
                        raise
                    cleanup_error = str(exc)
            if launcher_state is not None:
                code = process.returncode
                if start_failed.exists():
                    launcher_state("not_started", "launcher_could_not_start")
                elif cleanup_error or code is None:
                    launcher_state("unknown", "process_cleanup_unconfirmed")
                elif timed_out or cancelled:
                    launcher_state("unknown", "launcher_cancelled" if cancelled else "launcher_timed_out")
                elif code < 0 or (windows and code >= 0xC0000000):
                    launcher_state("unknown", "launcher_terminated")
                else:
                    launcher_state("confirmed", "launcher_exited")
        finally:
            if job:
                job.close()
        if output_limit is None:
            output.seek(0)
            errors.seek(0)
            raw_out, raw_err = output.read(), errors.read()
            if log_dir is not None:
                log_dir.mkdir(parents=True, exist_ok=True)
                (log_dir / "stdout").write_bytes(raw_out)
                (log_dir / "stderr").write_bytes(raw_err)
            captured = {"stdout": log_text(raw_out), "stderr": log_text(raw_err)}
        else:
            captured = {}
            if log_dir is not None:
                log_dir.mkdir(parents=True, exist_ok=True)
            for name, stream in (("stdout", output), ("stderr", errors)):
                if log_dir is not None:
                    stream.seek(0)
                    with (log_dir / name).open("wb") as logfile:
                        shutil.copyfileobj(stream, logfile)
                captured[name], omitted = _bounded_command_output(stream, output_limit)
                if omitted:
                    captured[f"{name}_omitted_bytes"] = omitted
        result = {"exit_code": process.returncode, **captured, "timed_out": timed_out, "cancelled": cancelled,
                  "cleanup_mode": "windows_job" if windows else "posix_process_group"}
        if cleanup_error:
            result["cleanup_error"] = cleanup_error
        return result


def research_contract(contract):
    """Expose the reproducible problem to the model without local routes or launcher credentials."""
    public = {key: contract[key] for key in ("name", "writable", "metrics", "acceptance", "input_set",
              "measurement_protocol", "trusted_execution", "trusted_execution_paths", "repeat_spec",
              "environment_bindings") if key in contract}
    target = contract.get("target", {})
    public["target"] = {key: target[key] for key in ("type", "product", "arch", "cann_version") if key in target}
    if target.get("env"):
        public["target"]["env_keys"] = sorted(target["env"])
    public["stages"] = list(contract.get("stages", {}))
    public["verification_stages"] = [name for name, step in contract.get("stages", {}).items()
                                     if (step.get("verify", name == "verify") if isinstance(step, dict)
                                         else name == "verify")]
    target_type = target.get("type")
    if target_type in ("ssh", "custom"):
        public["draft_location"] = "local_ticket_draft"
        public["evaluation_location"] = "approved_ssh_target" if target_type == "ssh" else "configured_wrapper"
    if target.get("stage_launcher"):
        public["target"]["stage_launcher"] = "per_stage_argv"
    return public


def _omit_snapshot_entry(path, exclude, project):
    # Repository internals are not user source. Inside a private draft,
    # unexpected files must remain visible to the grant and integrity checks.
    return path == exclude or (project and os.path.normcase(path.name) == ".git")


def files(root, exclude=None, *, checkpoint=None, project=False):
    for directory, dirs, names in os.walk(root):
        if checkpoint is not None:
            checkpoint()
        folder = Path(directory)
        for name in dirs[:]:
            if checkpoint is not None:
                checkpoint()
            path = folder / name
            if _omit_snapshot_entry(path, exclude, project):
                dirs.remove(name)
            elif path.is_symlink() or path.resolve() != path:
                raise ValueError(f"Directory links are unsupported in snapshots: {path}")
        for name in names:
            if checkpoint is not None:
                checkpoint()
            path = folder / name
            if _omit_snapshot_entry(path, exclude, project):
                continue
            safe_path(root, path)
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Snapshot requires a regular file: {path}")
            yield path.relative_to(root).as_posix(), path


def manifest(root, exclude=None, *, project=False):
    entries = {}
    for name, path in files(root, exclude, project=project):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        entries[name] = {"hash": digest.hexdigest(), "mode": 0 if os.name == "nt" else path.stat().st_mode & 0o111}
    return entries


def source_identity(entries):
    return digest(entries)


class WorkspacePreparationCancelled(RuntimeError):
    """A cancellation before a command could run in its workspace."""


def copy_snapshot(root, destination, exclude=None, *, cancel=None, project=False):
    def checkpoint():
        if cancel and cancel():
            # shutil.copytree collects OSError and continues with siblings.
            raise WorkspacePreparationCancelled("Working copy cancelled before launch.")

    checkpoint()
    for _ in files(root, exclude, checkpoint=checkpoint if cancel else None, project=project):
        pass

    def ignore(directory, names):
        checkpoint()
        folder = Path(directory)
        return [name for name in names if _omit_snapshot_entry(folder / name, exclude, project)]

    def copy_file(source, target):
        checkpoint()
        return shutil.copy2(source, target)

    shutil.copytree(root, destination, ignore=ignore, copy_function=copy_file if cancel else shutil.copy2)
    checkpoint()


def publish_snapshot(source, destination, *, cancel=None):
    """Publish a prepared directory at a fresh path, allowing short Windows sharing delays."""
    for retry_after in (0.025, 0.05, 0.1, None):
        if cancel and cancel():
            raise InterruptedError("Snapshot publication cancelled")
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, "Snapshot destination already exists", destination)
        try:
            source.rename(destination)
            return
        except OSError as error:
            if retry_after is None or getattr(error, "winerror", None) not in (5, 32, 33) or os.path.lexists(destination):
                raise
        time.sleep(retry_after)


def protected(contract, entries):
    return {name: digest for name, digest in entries.items() if not contract.allows(name)}


def text_diff(name, before, after):
    """Match the exported diff, including files with no trailing newline."""
    lines = difflib.unified_diff((before or "").splitlines(True), (after or "").splitlines(True),
                                 f"a/{name}" if before is not None else "/dev/null",
                                 f"b/{name}" if after is not None else "/dev/null")
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


def source_diff(before, after, old, new):
    result = []
    for name in sorted(old.keys() | new.keys()):
        if old.get(name) == new.get(name):
            continue
        try:
            left = (before / name).read_bytes().decode("utf-8") if name in old else None
            right = (after / name).read_bytes().decode("utf-8") if name in new else None
        except UnicodeDecodeError:
            result.append(f"Binary file changed: {name}\n")
        else:
            result.append(text_diff(name, left, right))
    return "".join(result)


def unpack(archive, destination):
    with tarfile.open(archive) as tar:
        for member in tar:
            if not relative_path(member.name):
                raise ValueError(f"Unsupported path in evaluation archive: {member.name}")
            path = safe_path(destination, member.name)
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                path.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as source, path.open("wb") as output:
                    shutil.copyfileobj(source, output)
                if os.name != "nt":
                    path.chmod(0o600 | (member.mode & 0o111))
            else:
                raise ValueError(f"Unsupported entry in evaluation archive: {member.name}")


def evaluation_env(contract, *, target_env=None):
    inherited = {key: value for key, value in os.environ.items() if key.upper() in ENV_KEYS | BUILD_PATHS}
    configured = contract.target.get("env", {}) if target_env is None else target_env
    return {**inherited, **configured, "PYTHONDONTWRITEBYTECODE": "1"}


class EvaluationBlocked(RuntimeError):
    pass


class ProtectedChange(ValueError):
    pass


class BaselineUnavailable(EvaluationBlocked):
    def __init__(self, run):
        self.run = run
        self.diagnostic = run_diagnostic(run, include_stderr=True)
        detail = self.diagnostic
        stage = detail.get("stage") or detail.get("preparation", {}).get("step")
        names = detail.get("preparation", {}).get("packages") or []
        location = (f" at {stage}" if stage else "") + (f" ({', '.join(map(str, names))[:160]})" if names else "")
        super().__init__(f"Baseline unavailable: {run['status']}{location}. {detail['error']}")
        cleanup = run["evidence"].get("cleanup", {})
        details = {"run_id": run["id"], "baseline_status": run["status"]}
        if cleanup.get("kind") == "launcher" and cleanup.get("status") == "unknown":
            details["cleanup"] = cleanup
        self.tool_problem = ToolProblem("baseline_unavailable", "A baseline failure is already recorded.",
                                        "Inspect the recorded run with read_run before deciding how to continue.",
                                        **details)


class CleanupUnknown(EvaluationBlocked):
    pass


def _local_launcher(target):
    return target["type"] == "custom" or (target["type"] == "local" and bool(target.get("stage_launcher")))


def ssh_client(host):
    # Windows OpenSSH exits 255 without diagnostics when PROGRAMDATA is absent.
    keys = ENV_KEYS | {"SSH_AUTH_SOCK", "PROGRAMDATA"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keys}
    return ["ssh", "-a", "-x", "-o", "ClearAllForwardings=yes", "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=15", host], env


class SshRoute(str):
    def __new__(cls, identity, resource):
        value = super().__new__(cls, identity)
        value.resource = resource
        return value


def ssh_route(host):
    """Bind the effective OpenSSH route, including aliases resolved through Include."""
    ssh, env = ssh_client(host)
    result = subprocess.run([*ssh[:-1], "-G", host], stdin=subprocess.DEVNULL, env=env, capture_output=True,
                            timeout=10, check=False)
    if result.returncode:
        raise OSError("OpenSSH could not resolve the selected destination")
    fields = {"host", "hostname", "port", "user", "identityfile", "proxyjump", "proxycommand", "hostkeyalias"}
    routes = [line for line in result.stdout.decode("utf-8", "replace").splitlines()
              if line.partition(" ")[0] in fields]
    if not any(line.startswith("hostname ") for line in routes):
        raise OSError("OpenSSH returned no destination")
    effective = dict(line.split(" ", 1) for line in routes)
    # Route pins cover transport and account details. Resource locks follow the destination.
    endpoint = {"hostname": effective["hostname"].strip().casefold().rstrip("."),
                "port": effective.get("port", "22").strip()}
    if not endpoint["hostname"]:
        raise OSError("OpenSSH returned no destination")
    return SshRoute(digest(routes), "ssh:" + digest(endpoint))


def _prepare_packages(packages, paths, env, run, *, stage=None):
    """Prepare outside the frozen source tree. Only stage processes see the overlay."""
    from .prepare_env import dependency_attempt

    if not packages:
        return
    remote = stage is not None
    folder = PurePosixPath(paths["work_dir"]) if remote else Path(paths["work_dir"])
    script = folder / "prepare_env.py" if remote else Path(__file__).with_name("prepare_env.py")
    command = [paths["python"], "-I", "-B", str(script), encode(packages)]

    def prepare(*extra):
        result = run([*command, *extra])
        if any(result.get(k) for k in ("cancelled", "timed_out", "cleanup_error")) or result["exit_code"] == 255:
            raise OSError("Dependency preparation was interrupted")
        try:
            receipt = json.loads(result["stdout"])
            if not isinstance(receipt, dict) or receipt.get("status") not in {"ready", "failed"}:
                raise ValueError()
        except ValueError:
            raise OSError("Dependency preparation returned no receipt. Check Python and venv availability.") from None
        if result["exit_code"] and receipt["status"] == "ready":
            raise OSError("Dependency preparation exited unsuccessfully")
        for key in ("recovery", "wheels"):
            receipt.pop(key, None)
        previous = receipt.pop("attempts", None)
        source = "staged_pypi" if extra else "pypi"
        if not extra and isinstance(previous, list) and previous and isinstance(previous[0], dict):
            reported = previous[0].get("source")
            if reported in ("pypi", "wheelhouse", "input"):
                source = reported
        failed = receipt["status"] == "failed"
        if not failed and not receipt.get("python"):
            source = "existing"
        step = receipt.get("step", "install") if failed else "verify"
        step = step if step in ("validate", "create_venv", "install", "verify") else "install"
        attempt = dependency_attempt(source, step, receipt["status"], receipt.get("category"))
        if previous is not None and failed:
            receipt["attempts"] = [attempt]
        return receipt, attempt

    receipt, initial = prepare()
    staged = False
    if (remote and initial["source"] == "pypi" and receipt.get("category") == "network_unavailable" and receipt.get("wheel_target")
            and receipt["status"] == "failed"):
        transfer = stage(receipt["wheel_target"])
        if transfer and transfer["wheels"]:
            staged = True
            receipt, offline = prepare("--staged-wheels")
            receipt.update(recovery="remote_index_unreachable", wheels=transfer["wheels"],
                           attempts=[initial, transfer["attempt"], offline])
        elif transfer:
            client = transfer["attempt"]
            receipt.update(step=client["step"], category=client["category"], error=client["error"], attempts=[initial, client])
    paths["preparation"] = receipt
    if receipt["status"] == "failed":
        return
    if receipt.get("python"):
        allowed = "staged-venv" if staged else "venv"
        if receipt["python"] not in (allowed + "/bin/python", allowed + "/Scripts/python.exe"):
            raise OSError("Unexpected Python path in preparation receipt")
        python = folder / receipt["python"]
        paths["python"] = str(python)
        separator = ":" if remote else os.pathsep
        env["PATH"] = str(python.parent) + separator + env.get("PATH", "")
        env["VIRTUAL_ENV"] = str(python.parent.parent)


@contextmanager
def execution(contract, directory, cancel, deadline=math.inf, trace=None, *, diagnostic_id=None):
    from .ssh_lifecycle import observe_group, supervised_command

    source = directory / "source"
    target = contract.target
    trace = trace or ExecutionTrace(target["type"])
    packages = target.get("packages", []) if diagnostic_id is None else []
    target_env = target.get("env", {})
    if diagnostic_id is not None:
        if not re.fullmatch(r"[0-9a-f]{32}", diagnostic_id):
            raise ValueError("Invalid diagnostic receipt.")
        # Do not give evaluation-only variables to an ad hoc diagnostic.
        paths_allowed = BUILD_PATHS | {"PATH", "LD_LIBRARY_PATH", "PYTHONPATH", "ASCEND_HOME_PATH",
                                       "ASCEND_OPP_PATH", "ASCEND_AICPU_PATH", "ASCEND_TOOLKIT_HOME",
                                       "ASCEND_RT_VISIBLE_DEVICES", "ASCEND_VISIBLE_DEVICES", "LANG", "LC_ALL"}
        target_env = {key: value for key, value in target_env.items() if key in paths_allowed}

    def remaining(timeout):
        return max(0, min(timeout, deadline - time.time()))

    if target["type"] != "ssh":
        def invoke(command, timeout, extra=None, log_dir=None, **options):
            return run_command(command, source, remaining(timeout), cancel, env=env, log_dir=log_dir, **options)

        trace.begin("prepare")
        env = evaluation_env(contract, target_env=target_env)
        paths = {"source_dir": str(source), "work_dir": str(directory), "python": target.get("python") or sys.executable}
        _prepare_packages(packages, paths, env, lambda cmd: trace.observe(run_command(
            cmd, directory, remaining(180), cancel, env=env)))
        yield paths, invoke, lambda: None
        return

    # No remote workspace exists before the first transport attempt. Failure of
    # the local route check must not leave the approved resource quarantined.
    trace.cleanup = {"status": "not_started"}
    if cancel and cancel():
        raise OSError("SSH execution was cancelled before connecting.")
    if deadline <= time.time():
        trace.observe({"timed_out": True})
        raise TimeoutError("SSH execution deadline passed before connecting.")
    if target.get("route_digest"):
        try:
            route = ssh_route(target["host"])
        except subprocess.TimeoutExpired:
            raise OSError("OpenSSH timed out while resolving the approved destination.") from None
        if route != target["route_digest"]:
            raise OSError("The SSH destination changed since approval. Select and inspect it again.")
    ssh, ssh_env = ssh_client(target["host"])
    unknown = False
    receipt_data = {"status": "unknown"}
    # The remote lock name follows the configured physical identity, even when SSH aliases differ.
    resource = target.get("resource_id") or target.get("observed_resource_id") or target["host"]
    lock = f'"$HOME"/.ascendfirst-eval-{digest(resource)[:24]}.lock'

    def attempt(command, timeout, *, payload=False, **kwargs):
        nonlocal unknown
        cancelled = bool(cancel and cancel())
        budget = remaining(timeout)
        if payload and math.isinf(budget):
            budget = 300
        if cancelled or budget <= 0:
            return trace.observe({"exit_code": None, "stdout": "", "stderr": "", "cancelled": cancelled,
                                  "timed_out": not cancelled, "started": False})
        if unknown:
            raise CleanupUnknown("SSH resource cleanup could not be verified")
        token = f"ascendfirst-group:{new_id()}" if payload else None
        if payload:
            command = supervised_command(lock, remote, command, budget, token)
        trace.cleanup = receipt_data
        try:
            result = run_command([*ssh, command], directory, budget, cancel, env=ssh_env, **kwargs)
        except OSError:
            unknown = True
            raise
        if result.get("started") is False:
            if remote is None:
                trace.cleanup = {"status": "not_started"}
            return trace.observe(result)
        if result.get("timed_out") or result.get("cancelled") or result.get("cleanup_error") or result.get("exit_code") == 255:
            unknown = True
        if payload and not unknown:
            observe_group(result, token)
            unknown = bool(result.get("cleanup_error"))
        return trace.observe(result)

    def transport(command, **kwargs):
        result = attempt(command, 60, **kwargs)
        if result["exit_code"] != 0:
            reason = result["stderr"].replace(target["host"], "[target]") or "SSH transport failed"
            raise OSError(brief(reason))
        return result["stdout"]

    remote = None
    archive = directory / "transfer.tar"
    try:
        trace.begin("create_workspace")
        prefix = f"/tmp/ascendfirst-{diagnostic_id or new_id()}."
        remote = transport(f"mktemp -d {prefix}XXXXXXXX").strip()
        if not re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9]{8}", remote):
            remote = None
            unknown = True
            raise OSError("SSH target did not return an absolute temporary path")
        quoted = shlex.quote(remote)
        trace.begin("upload")
        programs = directory / "programs"
        scripts = manifest(programs)
        with tarfile.open(archive, "w") as tar:
            tar.add(source, arcname="source")
            if scripts:
                tar.add(programs, arcname="programs")
            if packages:
                tar.add(Path(__file__).with_name("prepare_env.py"), arcname="prepare_env.py")
        with archive.open("rb") as stream:
            transport(f"tar -xmf - -C {quoted}", stdin=stream)

        env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", **target_env}

        def invoke(command, timeout, extra=None, log_dir=None, *, cwd="source", output_limit=None):
            shell = command if isinstance(command, str) else shlex.join(command)
            values = shlex.join([f"{name}={value}" for name, value in env.items()])
            script = f"cd {quoted}/{cwd} && exec env -i {values} sh -c {shlex.quote(shell)}"
            options = {} if output_limit is None else {"output_limit": output_limit}
            result = attempt(script, timeout, payload=True, log_dir=log_dir, **options)
            # Jump hosts can print their address on stderr even with LogLevel=ERROR.
            result["stderr"] = re.sub(r"(?m)^Warning: Permanently added .*? to the list of known hosts\.\s*",
                                      "", result["stderr"])
            if output_limit is None and log_dir is not None and (log_dir / "stderr").exists():
                (log_dir / "stderr").write_bytes(result["stderr"].encode("utf-8"))
            return result

        def retrieve():
            with archive.open("wb") as stream:
                transport(f"tar -cf - -C {quoted} source stages" + (" programs" if scripts else ""), stdout=stream)
            # The local snapshot remains authoritative even if the remote directory
            # vanishes, a download is incomplete, or a stage modified a writable file.
            with tempfile.TemporaryDirectory(dir=directory) as temporary:
                received = Path(temporary)
                unpack(archive, received)
                if not (received / "source").is_dir() or not (received / "stages").is_dir():
                    raise OSError("Remote evaluation returned an incomplete archive")
                returned = manifest(received / "source")
                if scripts and manifest(received / "programs") != scripts:
                    raise ProtectedChange("An approved stage script changed during remote execution")
                (received / "stages").rename(directory / "stages")
                return returned

        paths = {"source_dir": f"{remote}/source", "work_dir": remote, "python": target.get("python") or "python3",
                 "cleanup": receipt_data}
        def stage_wheels(tags):
            if os.path.lexists(source / "wheelhouse"):
                return []
            return wheels.stage(packages, tags,
                lambda cmd, cwd, clean_env: run_command(cmd, cwd, remaining(180), cancel, env=clean_env),
                lambda stream: transport(f"tar -xmf - -C {quoted}", stdin=stream))

        trace.begin("prepare")
        _prepare_packages(packages, paths, env, lambda cmd: invoke(cmd, 180, cwd="."), stage=stage_wheels)
        yield paths, invoke, retrieve
    except (OSError, ValueError, TypeError, OverflowError, tarfile.TarError) as exc:
        trace.fail(exc)
        raise
    finally:
        trace.begin("cleanup")
        if remote is not None:
            receipt = f"ascendfirst-cleanup:{new_id()}"
            # A live supervisor retains its marker until its group is gone.
            # A later cleanup receipt cannot establish a disconnected stage exited.
            command = shlex.quote(f'for marker in {quoted}/.ssh-run.*; do [ ! -d "$marker" ] || exit 1; done; '
                                  f"rm -rf -- {quoted} && printf '%s\\n' {receipt}")
            removal = f"sh -c {command}"
            if unknown:
                removal = f"flock -n {lock} {removal}"
            try:
                cleanup = run_command([*ssh, removal], directory, 10, env=ssh_env)
                trace.observe(cleanup)
                unknown = (unknown or cleanup["exit_code"] != 0 or cleanup.get("cleanup_error") or
                           cleanup["stdout"].strip() != receipt)
                if not unknown:
                    receipt_data.update(status="confirmed", receipt=receipt)
            except OSError:
                unknown = True
        if unknown:
            trace.fail("SSH resource cleanup could not be verified")
            raise CleanupUnknown("SSH resource cleanup could not be verified")


def improvement(base, candidate, maximize):
    if base == 0:
        return 0.0 if candidate == 0 else None
    if candidate == base:
        return 0.0
    same_sign = (candidate > 0) == (base > 0)
    # Subtract first on nearby values. Scale before subtracting across signs.
    delta = ((candidate - base) / abs(base) if same_sign else
             candidate / abs(base) - math.copysign(1, base))
    delta = delta if maximize else -delta
    limit = sys.float_info.max / 100
    return math.copysign(sys.float_info.max, delta) if abs(delta) >= limit else delta * 100


def log_ratio(base, candidate):
    if base <= 0 or candidate <= 0:
        return None
    change = (candidate - base) / base
    return math.log1p(change) if abs(change) <= 0.5 else math.log(candidate) - math.log(base)


def _paired_observations(samples):
    return [(f"Pair {index} {role}", sample[side]) for index, sample in enumerate(samples, 1)
            for side, role in (("a", "reference"), ("b", "candidate"))]


def _context_issues(observations, required=False):
    issues = []
    units = None
    for label, result in observations:
        issues.extend(f"{label}: {error}" for error in result.get("unit_issues", ()))
        reported = result.get("unit_overrides", {})
        if units is None:
            units = reported
        elif units != reported:
            issues.append(f"{label} has different reported metric units")
    if not required and not any("comparison_context" in result or result.get("comparison_context_errors")
                                for _, result in observations):
        return issues
    expected = None
    for label, result in observations:
        issues.extend(f"{label}: {error}" for error in result.get("comparison_context_errors", ()))
        context = result.get("comparison_context")
        if not isinstance(context, dict) or not context:
            issues.append(f"{label} has no observed comparison context")
            continue
        # A verification stage cannot attest to a separate timing run. The last
        # report of each metric supplies its value in run_snapshot, so check the
        # same producer here, including when re-checking an archived sample.
        pending = set(result.get("metrics", {}))
        for step in reversed(result.get("stages") or ()):
            report = step.get("report") if isinstance(step, dict) else None
            if not isinstance(report, dict) or not isinstance(report.get("metrics"), dict):
                continue
            supplied = pending.intersection(report["metrics"])
            if not supplied:
                continue
            if not report.get("comparison_context"):
                names = ", ".join(sorted(supplied))
                issues.append(f"{label}: {step.get('name', 'stage')} reported {names} without its own comparison_context")
            pending.difference_update(supplied)
        actual = digest(context)
        if expected is None:
            expected = actual
        elif actual != expected:
            issues.append(f"{label} has different observed comparison conditions")
    return issues


def _protocol_issue(contract, evidence):
    """An agreed measurement protocol constrains actual observations, not just the cache key."""
    expected = contract.protocol.get("measurement_protocol")
    if not expected or not contract.primary():
        return None
    observed = evidence.get("comparison_context", {}).get("protocol")
    if observed is None and not observed_context_required(contract):
        # A local legacy project can label its runner without reporting device observations.
        return None
    if isinstance(expected, str) and isinstance(observed, dict):
        observed = observed.get("id")
    if observed is None:
        return "Missing observed measurement protocol"
    if digest(observed) != digest(expected):
        return "Observed measurement protocol differs from the project contract"
    return None


def median_interval_95(effects):
    """Distribution-free interval for independent pairs. Small samples may have no finite endpoints."""
    ordered = sorted(effects)
    cumulative, interval = 0, [None, None]
    for k in range(len(ordered) // 2):
        cumulative += math.comb(len(ordered), k)
        if cumulative * 40 > (1 << len(ordered)):
            break
        interval = [ordered[k], ordered[-k - 1]]
    return interval


def compare_paired(run_a, run_b, pairs, metric, maximize=False, *, require_context=False):
    """Exact sign-test probability and 95% distribution-free median interval."""
    samples, effects = [], []
    for index in range(pairs):
        order = "AB" if index % 2 == 0 else "BA"
        results = {}
        for side in order:
            results[side] = (run_a if side == "A" else run_b)()
            if results[side]["status"] in RETRYABLE:
                break
        if len(results) != 2:
            results.setdefault("A", {"status": "not_executed", "verified": False, "metrics": {}, "stages": []})
            results.setdefault("B", {"status": "not_executed", "verified": False, "metrics": {}, "stages": []})
        a, b = results["A"], results["B"]
        samples.append({"order": order, "a": a, "b": b, "improvement_percent": None, "log_ratio": None})
        if a["status"] in RETRYABLE or b["status"] in RETRYABLE:
            break
    issues = _context_issues(_paired_observations(samples), require_context)
    if issues:
        return {"metric": metric, "samples": samples, "median_improvement_percent": None,
                "confidence_interval_95": [None, None], "sign_p_value": None, "valid_pairs": 0,
                "comparison_context_issues": issues}
    for sample in samples:
        a, b = sample["a"], sample["b"]
        if a["verified"] and b["verified"] and metric in a["metrics"] and metric in b["metrics"]:
            base, candidate = a["metrics"][metric], b["metrics"][metric]
            effect = improvement(base, candidate, maximize)
            sample.update(improvement_percent=effect, log_ratio=log_ratio(base, candidate))
            if effect is not None:
                effects.append(effect)
    signs = [effect for effect in effects if effect != 0]
    positives = sum(effect > 0 for effect in signs)
    tail = sum(math.comb(len(signs), k) for k in range(min(positives, len(signs) - positives) + 1))
    p_value = min(1.0, 2 * tail / (1 << len(signs)))
    center = median(effects) if effects else None
    return {"metric": metric, "samples": samples, "median_improvement_percent": center,
            "paired_improvements": effects, "mixed_directions": bool(effects and min(effects) < 0 < max(effects)),
            "confidence_interval_95": median_interval_95(effects), "sign_p_value": p_value, "valid_pairs": len(effects)}


def _source_change(expected, observed):
    changes = []
    for name in sorted(expected.keys() | observed.keys()):
        if expected.get(name) != observed.get(name):
            kind = "added" if name not in expected else "removed" if name not in observed else "modified"
            changes.append(f"{kind} {name[:120]}")
            if len(changes) == 5:
                break
    return {"source_changes": changes, "error": "Source copy changed during execution: " + ", ".join(changes)}


def validate_draft_files(contract, files):
    if not isinstance(files, dict):
        raise ToolProblem("invalid_files", "files must be an object.", "Map writable file paths to source text.",
                          execution_state="not_run")
    for name, content in files.items():
        if not isinstance(name, str) or not contract.allows(name):
            raise ToolProblem("protected_file", f"Cannot override {name!r}.",
                              "Use only approved writable paths.", writable=contract.writable, execution_state="not_run")
        if not isinstance(content, str):
            raise ToolProblem("invalid_files", f"Expecting text for {name}.", "Supply the entire file as a string.",
                              execution_state="not_run")


def apply_draft_files(contract, snapshot, grant, files):
    validate_draft_files(contract, files)
    for name, content in files.items():
        file = safe_path(snapshot, name)
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_bytes(content.encode("utf-8"))
    entries = manifest(snapshot)
    grant.validate_overlay(entries, contract)
    return entries


@dataclass(frozen=True)
class Probe:
    """A one-off diagnostic using only approved stages and writable source paths."""

    through: str
    files: dict

    def prepare(self, contract, snapshot, grant):
        steps = list(contract.stages)
        if self.through not in steps:
            raise ToolProblem("unknown_stage", "No such diagnostic stop stage.",
                              "Use a stage name from this contract or omit through_stage.", stages=steps,
                              execution_state="not_run")
        entries = apply_draft_files(contract, snapshot, grant, self.files)
        prefix = steps[:steps.index(self.through) + 1]
        reduced = {key: contract.stages[key] for key in prefix}
        return ProjectContract({**contract.as_dict(), "stages": reduced}), entries


def run_snapshot(contract, snapshot, sealed, directory, cancel, deadline=math.inf, preserve=None, on_start=None,
                 on_launcher=None):
    evidence = {"status": "failed", "verified": False, "metrics": {}, "stages": []}
    launcher = _local_launcher(contract.target)
    if launcher:
        evidence["cleanup"] = {"kind": "launcher", "target": contract.target["type"], "status": "not_started"}
    if cancel and cancel():
        return {**evidence, "status": "cancelled"}
    source = directory / "source"
    shutil.copytree(snapshot, source)
    frozen = manifest(source)
    remote = contract.target["type"] == "ssh"
    trace = ExecutionTrace(contract.target["type"])
    checks = []
    try:
        if on_start is not None and not on_start():
            return {**evidence, "status": "cancelled"}
        programs = directory / "programs"
        for name, stage in contract.stages.items():
            if isinstance(stage, dict) and "script" in stage:
                programs.mkdir(exist_ok=True)
                payload = stage["script"].encode("utf-8")
                with (programs / name).open("xb") as handle:
                    handle.write(payload)
                if preserve is not None:
                    preserve(name, "script", payload)
        scripts = manifest(programs)
        with execution(contract, directory, cancel, deadline, trace) as (paths, invoke, retrieve):
            if remote:
                evidence["cleanup"] = paths.pop("cleanup")
            if preparation := paths.pop("preparation", None):
                evidence["preparation"] = preparation
                if preparation.get("status") != "ready":
                    trace.fail(preparation.get("error"))
                    evidence.update(status="environment_unavailable", error=preparation.get("error"))
                    return evidence
            for name, stage in contract.stages.items():
                trace.begin("create_stage", name)
                if cancel and cancel():
                    evidence["status"] = "cancelled"
                    break
                if time.time() >= deadline:
                    trace.fail("Run deadline reached before starting the stage")
                    evidence["status"] = "timed_out"
                    break
                stage = stage if isinstance(stage, dict) else {"command": stage}
                stage_path = f"{paths['work_dir']}/stages/{name}"
                stage_vars = {"stage_dir": stage_path, "result_path": f"{stage_path}/result.json"}
                if "script" in stage:
                    stage_vars["script"] = f"{paths['work_dir']}/programs/{name}"
                timeout = stage.get("timeout", contract.target.get("timeout", 300))
                if remote:
                    created = invoke(["mkdir", "-p", stage_path], 30)
                    if created["exit_code"] != 0:
                        raise OSError(brief(created["stderr"]) or "Could not create remote stage directory")
                else:
                    Path(stage_path).mkdir(parents=True)
                trace.begin("run_stage", name)
                command = stage_command(contract.target, stage["command"], {**paths, **stage_vars})
                options = {}
                if launcher:
                    receipt_id = new_id()

                    def record_launch(status, reason):
                        receipt = {"kind": "launcher", "target": contract.target["type"], "status": status, "stage": name,
                                   "receipt_id": receipt_id, "reason": reason}
                        if on_launcher is not None:
                            receipt = on_launcher(receipt)
                        trace.cleanup = receipt

                    options["launcher_state"] = record_launch
                with stage_launcher_artifact(contract.target, command, directory) as reproduced:
                    result = invoke(reproduced, timeout, stage_vars, log_dir=directory / "logs" / name, **options)
                trace.observe(result)
                step = {"name": name, **result}
                evidence["stages"].append(step)
                if result["exit_code"] != 0 or result["timed_out"] or result["cancelled"] or result.get("cleanup_error"):
                    # Keep process output behind explicit diagnostic and artifact reads.
                    trace.fail()
                if launcher and trace.cleanup and trace.cleanup["status"] == "unknown":
                    evidence["status"] = "cleanup_unknown"
                    break
                if launcher and trace.cleanup and trace.cleanup["reason"] == "launcher_could_not_start":
                    evidence.update(status="environment_unavailable", error="The launcher executable could not start.")
                    break
                if result.get("cleanup_error"):
                    evidence["status"] = "cleanup_unknown"
                    break
                if result["cancelled"] or (cancel and cancel()):
                    evidence["status"] = "cancelled"
                    break
                if result["timed_out"]:
                    evidence["status"] = "timed_out"
                    break
                if not remote:
                    if scripts and manifest(programs) != scripts:
                        raise ProtectedChange("An approved stage script changed during execution")
                    actual = manifest(source)
                    if actual != frozen:
                        evidence["status"] = "protected_changed" if protected(contract, actual) != sealed else "snapshot_changed"
                        evidence.update(_source_change(frozen, actual))
                        trace.fail()
                        break
                if result["exit_code"] != 0:
                    break
                trace.begin("read_report", name)
                try:
                    if "stdout_json" in stage:
                        report = read_stdout(stage, result["stdout"])
                    elif remote:
                        report = invoke(["cat", stage_vars["result_path"]], 30)
                        if report["exit_code"] == 255 or any(report.get(k) for k in ("timed_out", "cancelled", "cleanup_error")):
                            trace.fail("Reading the remote stage report was interrupted.")
                            raise OSError("Reading the remote stage report was interrupted.")
                        report = read_report(report["stdout"]) if report["exit_code"] == 0 else {}
                    else:
                        path = safe_path(directory, stage_vars["result_path"])
                        report = read_report(path.read_text(encoding="utf-8")) if path.exists() else {}
                    if not isinstance(report, dict):
                        raise ValueError(f"{name} must report a JSON object")
                    encode(report)
                except ValueError as exc:
                    trace.fail(exc)
                    evidence.update(error=str(exc), report_error=True)
                    break
                step["report"] = {key: report[key] for key in
                                  ("verified", "status", "metrics", "metric_units", "clocks", "comparison_context")
                                  if key in report}
                if report.get("status") == "environment_unavailable":
                    if report.get("verified") is True:
                        raise ValueError(f"{name} cannot verify a result with an unavailable environment")
                    error = report.get("error")
                    evidence.update(status="environment_unavailable", verified=False, metrics={},
                                    error=error if isinstance(error, str) else f"{name} reported an unavailable environment")
                    trace.begin("run_stage", name)
                    trace.observe(result)
                    trace.fail(evidence["error"])
                    break
                if "comparison_context" in report:
                    context = report["comparison_context"]
                    previous = evidence.get("comparison_context")
                    if not isinstance(context, dict) or not context:
                        evidence.setdefault("comparison_context_errors", []).append(
                            f"{name} must report a non-empty JSON object for comparison_context")
                    elif previous is not None and digest(previous) != digest(context):
                        evidence.setdefault("comparison_context_errors", []).append(
                            f"{name} reported comparison conditions different from an earlier stage")
                    else:
                        evidence["comparison_context"] = context
                metrics = report.get("metrics", {})
                if not isinstance(metrics, dict):
                    raise ValueError(f"{name} must report metrics as a JSON object")
                for metric in contract.metrics:
                    key = metric["name"]
                    if key in metrics:
                        value = metrics[key]
                        if type(value) not in {int, float} or not math.isfinite(value):
                            raise ValueError(f"Non-finite or non-numeric metric: {key}")
                        evidence["metrics"][key] = float(value)
                if stage.get("verify", name == "verify"):
                    checks.append(report.get("verified") is True)
                    if type(report.get("verified")) is not bool:
                        evidence.update(report_error=True, error=f"{name} did not report a boolean verified field "
                                        "in its result file. Exit code zero only confirms process completion.")
                        trace.fail(evidence["error"])
                if report.get("verified") is False:
                    # Keep project-specific observations, including keys unknown to this evaluator.
                    raw = result["stdout"] if "stdout_json" in stage else json.dumps(report, ensure_ascii=False)
                    step["report_excerpt"] = brief(raw)
                    if isinstance(report.get("error"), str):
                        evidence["error"] = report["error"]
                    trace.begin("run_stage", name)
                    trace.observe(result)
                    trace.fail(evidence.get("error"))
                    break
            else:
                evidence["verified"] = bool(checks) and all(checks)
                evidence["status"] = "unverified" if contract.acceptance.get("require_verify") else "stages_passed"
                if evidence["verified"]:
                    evidence["status"] = "independent_reference_verified"
            if evidence["status"] not in {"cancelled", "timed_out", "cleanup_unknown"}:
                trace.begin("retrieve")
                returned = retrieve()
                if remote and returned != frozen:
                    trace.begin("validate")
                    trace.fail()
                    evidence.update(status="snapshot_changed", verified=False, **_source_change(frozen, returned))
        trace.begin("validate")
        record_units(evidence, contract.metrics)
        if "preparation" in evidence and evidence.get("comparison_context"):
            evidence["comparison_context"] = {**evidence["comparison_context"],
                                              "packages": evidence["preparation"]["packages"]}
        if evidence["verified"] and (issue := _protocol_issue(contract, evidence)):
            evidence.setdefault("comparison_context_errors", []).append(issue)
        if protected(contract, manifest(source)) != sealed:
            trace.fail()
            evidence.update(status="protected_changed", verified=False)
    except ProtectedChange as exc:
        trace.fail(exc)
        evidence.update(status="protected_changed", verified=False, error=str(exc))
    except CleanupUnknown as exc:
        trace.fail(exc)
        evidence.update(status="cleanup_unknown", verified=False, error=str(exc))
    except (OSError, ValueError, TypeError, OverflowError, tarfile.TarError) as exc:
        trace.fail(exc)
        status = "cancelled" if cancel and cancel() else "environment_unavailable" if isinstance(exc, OSError) else "failed"
        evidence.update(status=status, verified=False, error=str(exc))
    finally:
        if trace.failure:
            evidence["execution"] = trace.failure
        if trace.cleanup is not None:
            evidence["cleanup"] = trace.cleanup
        if preserve is not None:
            for step in evidence["stages"]:
                name = step["name"]
                stage = contract.stages[name]
                for stream in ("stdout", "stderr"):
                    path = directory / "logs" / name / stream
                    preserve(name, stream, path.read_bytes() if path.is_file() else step[stream].encode("utf-8"))
                stage_dir = directory / "stages" / name
                expected = stage.get("artifacts", []) if isinstance(stage, dict) else []
                for filename in dict.fromkeys(["result.json", *expected]):
                    try:
                        path = safe_path(stage_dir, filename)
                        if path.is_file():
                            preserve(name, f"files/{filename}", path)
                        elif filename in expected and evidence["verified"]:
                            evidence.update(status="failed", verified=False, error=f"Missing artifact: {name}/{filename}")
                    except (OSError, ValueError) as exc:
                        evidence.update(status="protected_changed", verified=False, error=str(exc))
        if launcher and trace.cleanup and trace.cleanup["status"] == "unknown":
            trace.fail()
            evidence.update(status="cleanup_unknown", verified=False,
                            error="The launcher ended without confirming whether the submitted work has stopped.")
    return evidence


def measurement_issues(contract, evidence, pairs, *, missing=None):
    """Check evidence completeness independently of the promotion thresholds."""
    if evidence.get("status") != VERIFIED or evidence.get("verified") is not True:
        return ["Independent correctness verification did not pass"]

    names = [metric["name"] for metric in contract.metrics]

    def metric_issues(result, label):
        metrics = result["metrics"]
        mixed = result.get("mixed_metric_units", ())
        absent = [name for name in names
                  if name not in mixed and (type(metrics.get(name)) not in {int, float} or not math.isfinite(metrics[name]))]
        if missing is not None:
            missing.update(absent)
        return ([f"{label} is missing finite metric {name}" for name in absent]
                + [f"{label} cannot aggregate {name} across different units" for name in mixed])

    issues = metric_issues(evidence, "Run")
    required = (observed_context_required(contract) if pairs else
                contract.acceptance.get("require_comparison_context", False))
    paired = evidence.get("paired")
    if not pairs:
        if paired is not None:
            issues.append("The paired sampling plan is missing")
        issues.extend(_context_issues([("Run", evidence)], required))
        return issues
    if not paired or len(paired["samples"]) != pairs:
        return [*issues, f"Expected {pairs} complete comparison pairs"]

    primary = contract.primary()
    if primary is None or paired.get("metric") != primary:
        return [*issues, "The comparison does not report the declared primary metric"]
    issues.extend(_context_issues([*_paired_observations(paired["samples"]), ("Run", evidence)], required))
    maximize = contract.maximize(primary)
    for index, sample in enumerate(paired["samples"], 1):
        sides_complete = True
        for side, role in (("a", "reference"), ("b", "candidate")):
            label = f"Pair {index} {role}"
            result = sample[side]
            if result.get("status") != VERIFIED or result.get("verified") is not True:
                side_issues = [f"{label} did not pass independent correctness verification"]
            else:
                side_issues = metric_issues(result, label)
            issues.extend(side_issues)
            sides_complete &= not side_issues
        if sides_complete and improvement(sample["a"]["metrics"][primary],
                                          sample["b"]["metrics"][primary], maximize) is None:
            issues.append(f"Pair {index} has no comparable change for {primary}")
    return issues


def comparison_role(ticket, contract):
    # Until a first winner exists, a correct baseline is the performance control.
    # It may miss the delivery target itself or be awaiting a measurement.
    if not ticket["champion_run_id"]:
        return "baseline"
    return contract.acceptance.get("comparison_anchor", "champion")


def failed_initial(run):
    """Only an actual stage failure can establish that the original source needed repair."""
    return (run["status"] == "failed" and run["evidence"].get("verified") is False
            and any(step.get("exit_code") not in (None, 0) or step.get("report", {}).get("verified") is False
                    for step in run["evidence"].get("stages", ())))


def observed_context_required(contract):
    """A remote route or resource label alone does not identify a measured device."""
    data = contract.as_dict() if isinstance(contract, ProjectContract) else contract
    target = data.get("target", {})
    if isinstance(target, str):
        target = {"type": target}
    return bool(data.get("acceptance", {}).get("require_comparison_context")
                or target.get("type", "local") != "local" or target.get("resource_id"))


def _historical_context_issues(contract, current, candidate, baseline, control, anchor_id):
    if baseline or not control:
        return []
    observations = [("Candidate", candidate)]
    if not candidate.get("paired"):
        observations.append(("Recorded reference", control["evidence"]))
    if current is not None and anchor_id != current["id"] and contract.primary():
        observations.append(("Recorded champion", current["evidence"]))
    return _context_issues(observations, bool(contract.primary()) and observed_context_required(contract))


def promotable(contract, current, candidate, baseline, control, anchor_id):
    """Apply selection thresholds to a candidate with complete measurement evidence."""
    rules, metrics = contract.acceptance, candidate["metrics"]
    primary = contract.primary()
    maximums = rules.get("max_metric", {})
    if not isinstance(maximums, dict):
        maximums = {primary: maximums}
    paired = candidate.get("paired")
    observations = [pair["b"]["metrics"] for pair in paired["samples"]] if paired else [metrics]
    if any(key not in values or values[key] > limit for key, limit in maximums.items() for values in observations):
        return False
    if baseline:
        return True
    # Without a valid reference, a verified unpaired repair can establish the initial champion.
    if control is None:
        return current is None and paired is None
    if control["id"] != anchor_id or (rules.get("paired_pairs") and not paired):
        return False
    if _historical_context_issues(contract, current, candidate, baseline, control, anchor_id):
        return False
    regressions = rules.get("max_regression_percent", {})
    if not isinstance(regressions, dict):
        regressions = {primary: regressions}
    reference = control["evidence"]["metrics"]
    if paired:
        if paired["reference_run_id"] != control["id"]:
            return False
        samples = [pair["a"]["metrics"] for pair in paired["samples"]]
        reference = {metric["name"]: median(sample[metric["name"]] for sample in samples)
                     for metric in contract.metrics}
    for key, limit in regressions.items():
        if key not in metrics or key not in reference:
            return False
        change = improvement(reference[key], metrics[key], contract.maximize(key))
        if change is None or change < -limit:
            return False
    minimum = rules.get("min_improvement_percent")
    if primary:
        if primary not in reference:
            return False
        effect = (paired["median_improvement_percent"] if paired else
                  improvement(reference[primary], metrics[primary], contract.maximize(primary)))
        if effect is None or effect <= 0 or (minimum is not None and effect < minimum):
            return False
        if current is not None and anchor_id != current["id"]:
            prior = current["evidence"]["metrics"].get(primary)
            latest = improvement(prior, metrics[primary], contract.maximize(primary)) if prior is not None else None
            return latest is not None and latest > 0
    return True


def median(values):
    values = sorted(values)
    middle = len(values) // 2
    if len(values) % 2:
        return values[middle]
    return values[middle - 1] / 2 + values[middle] / 2



def evaluation_identity(contract, grant, source_hash, mode, reference=None, pairs=0, repeat_id=None):
    target = contract.target
    environment = target.get("environment_fingerprint")
    if target["type"] == "local":
        environment = digest({"platform": platform.uname(), "python": sys.version,
                              "executable": sys.executable, "env": evaluation_env(contract),
                              "declared": environment})
    data = contract.as_dict()
    fields = {
        "source_identity": source_hash,
        "contract_digest": grant.contract_digest,
        "trusted_runner_digest": digest(grant.trusted_execution_manifest),
        "target_identity": digest({"target": target, "resource": target.get("resource_id")}),
        "environment_fingerprint": environment,
        "input_set_digest": data.get("input_set_digest") or digest(data.get("input_set")),
        "measurement_protocol": data.get("measurement_protocol"),
        "comparison_mode": mode,
        "reference_run_id": reference["id"] if reference else None,
        "reference_source_hash": reference["source_hash"] if reference else None,
        "repeat_spec": {"approved": data.get("repeat_spec"), "pairs": pairs, "repeat_id": repeat_id},
        "evaluator_version": EVALUATOR_VERSION,
    }
    return fields, digest(fields)


class Evaluator:
    def __init__(self, store, state_dir, redact=None, *, lock_dir=None):
        self.store = store
        self.state_dir = Path(state_dir).resolve()
        self.redact = redact
        self.lock_dir = Path(lock_dir or os.environ.get("ASCENDFIRST_RESOURCE_LOCK_DIR")
                             or Path.home() / ".ascendfirst" / "resource-locks")

    def _ticket(self, ticket_id):
        ticket = self.store.ticket(ticket_id)
        if ticket is None:
            raise KeyError(ticket_id)
        return ticket

    def _grant(self, ticket):
        from .actions import ExecutionGrant

        raw = ticket["spec"].get("execution_grant")
        if not isinstance(raw, dict):
            raise ValueError("Ticket has no frozen execution grant")
        return ExecutionGrant.from_dict(raw)

    def contract(self, ticket_id):
        grant = self._grant(self._ticket(ticket_id))
        contract = ProjectContract.from_dict(grant.contract)
        if contract_document_digest(contract) != grant.contract_digest:
            raise ValueError("Frozen execution contract digest does not match")
        return contract

    def _directory(self, ticket_id):
        return safe_path(self.state_dir / "tickets", ticket_id)

    def _draft(self, ticket):
        return self._directory(ticket["id"]) / "attempts" / str(ticket["attempt_no"]) / "draft"

    def _active(self, ticket):
        current = self.store.ticket(ticket["id"])
        return (current is not None and current["status"] == "running" and
                all(current[key] == ticket[key] for key in ("attempt_no", "version", "champion_run_id")))

    def _deadline(self, ticket):
        deadline = self.store.ticket_deadline(ticket)
        return math.inf if deadline is None else deadline

    def _resource_paths(self, target):
        physical = target.get("resource_id") or target.get("observed_resource_id")
        root = self.lock_dir if physical else self.state_dir / "locks"
        fallback = {"type": target["type"], "host": target.get("host")}
        identity = digest(physical or fallback)
        return physical, root / f"{identity}.lock", root / f"{identity}.unknown"

    def resource_status(self, target):
        _, lock, marker = self._resource_paths(target)
        if not _local_launcher(target) and marker.is_file():
            return "cleanup_unknown"
        try:
            with device_lock(lock, inspect=True):
                return "cleanup_unknown" if marker.is_file() else "no_workspace_run"
        except FileNotFoundError:
            return "cleanup_unknown" if marker.is_file() else "no_workspace_run"
        except BlockingIOError:
            return "in_use"
        except OSError:
            return "unknown"

    @contextmanager
    def _resource(self, contract, cancel):
        physical, lock, marker = self._resource_paths(contract.target)
        with device_lock(lock, cancel):
            if marker.is_file():
                try:
                    receipt = self._launcher_record(marker)
                except (OSError, ValueError):
                    receipt = None
                if receipt and receipt.get("kind") == "launcher":
                    owner = self.store.run(receipt.get("run_id"))
                    cleanup = {"kind": "launcher", "status": "unknown", "resource_id": physical}
                    if owner and owner["ticket_id"] == receipt.get("ticket_id"):
                        for key in ("ticket_id", "run_id", "receipt_id", "reason"):
                            if key in receipt:
                                cleanup[key] = receipt[key]
                    raise ToolProblem("cleanup_unknown", "Evaluation resource is quarantined pending confirmed cleanup.",
                                      "Have the workspace operator verify the previous launcher job has ended before retrying.",
                                      execution_state="not_run", cleanup=cleanup).as_exception(CleanupUnknown)
                raise CleanupUnknown("Evaluation resource is quarantined pending confirmed cleanup")
            yield physical, marker

    @staticmethod
    def _launcher_record(path):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(record, dict):
            raise ValueError("Invalid launcher cleanup receipt")
        return record

    @staticmethod
    def _write_launcher_record(path, record):
        handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
        temporary = Path(handle.name)
        try:
            with handle:
                handle.write(encode(record) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def launcher_cleanup(self, ticket_id, run_id, resolution=None):
        """Allow an operator to attest terminal external work for the originating run."""
        run = self.store.run(run_id)
        if run is None or run["ticket_id"] != ticket_id:
            raise FileNotFoundError("Run not found for this ticket")
        location = run["evidence"].get("launcher_resource", {})
        owner = {"kind": "launcher", "ticket_id": ticket_id, "run_id": run_id}
        audit_path = self._directory(ticket_id) / "runs" / run_id / "launcher-cleanup.json"
        return self._resolve_cleanup(location, owner, audit_path, resolution)

    def command_cleanup(self, ticket_id, command_id, resolution=None):
        """Only the operator can resolve an unconfirmed environment command."""
        row = self.store.one("""SELECT bindings,status,receipt FROM actions WHERE id=? AND kind='run_command'
                             AND json_extract(bindings,'$.work.ticket_id')=?
                             AND json_type(bindings,'$.environment_resource')='object'""", (command_id, ticket_id))
        if not row or not re.fullmatch(r"[0-9a-f]{32}", command_id):
            raise FileNotFoundError("No environment command in this ticket")
        if resolution is not None and row["status"] not in ("failed", "unknown"):
            raise ValueError("Only a settled, unconfirmed command can be resolved.")
        binding = json.loads(row["bindings"])
        location = binding["environment_resource"]
        owner = {"kind": "environment_command", "ticket_id": ticket_id, "command_id": command_id}
        audit_path = self._directory(ticket_id) / "commands" / f"{command_id}-cleanup.json"
        receipt = json.loads(row["receipt"] or "{}")
        interrupted = None
        if row["status"] == "unknown" and receipt.get("code") == "dispatch_interrupted":
            # A crash between cleanup and saving the outcome can leave no
            # quarantine file. Only this action's durable dispatch can be attested.
            token = receipt["cleanup"]["receipt_id"]
            interrupted = {**owner, "receipt_id": token, "status": "unknown"}
            if binding["execution_target"]["type"] == "ssh":
                interrupted["workspace_prefix"] = f"/tmp/ascendfirst-{token}."
        audit = self._resolve_cleanup(location, owner, audit_path, resolution, interrupted=interrupted)
        if resolution is not None and audit["status"] == "released":
            cleanup = {key: audit[key] for key in ("status", "receipt_id", "resolution_source", "terminal_status")}
            # Preserve the original outcome and keep the operator's free text private.
            next_step = ("The operator confirmed completion. The original output remains unavailable. Do not replay."
                         if cleanup["terminal_status"] == "completed" else
                         "The operator verified the terminal state. A new request is possible if needed.")
            self.store.write("""UPDATE actions SET receipt=json_set(receipt,'$.cleanup',json(?),'$.next_step',?),
                             updated_at=? WHERE id=? AND status IN ('failed','unknown')
                             AND json_extract(receipt,'$.cleanup.receipt_id')=?""",
                             (encode(cleanup), next_step, now(), command_id, cleanup["receipt_id"]))
        return audit

    def _resolve_cleanup(self, location, owner, audit_path, resolution, *, interrupted=None):
        if not re.fullmatch(r"[0-9a-f]{64}", location.get("key", "")):
            raise FileNotFoundError("No launcher cleanup record for this run")
        if resolution is not None:
            receipt_id = resolution.get("receipt_id")
            terminal_status = resolution.get("terminal_status")
            evidence = resolution.get("evidence")
            if (not isinstance(receipt_id, str) or not receipt_id or
                    terminal_status not in ("completed", "failed", "cancelled", "not_submitted") or
                    not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 2000):
                raise ValueError("Provide receipt_id, terminal_status (completed, failed, cancelled or not_submitted), "
                                 "and evidence (1 to 2000 characters) from the launcher's job system.")
            evidence = evidence.strip()
            if self.redact:
                evidence = self.redact(evidence)
            resolution = {"receipt_id": receipt_id, "terminal_status": terminal_status, "evidence": evidence}
        root = self.lock_dir if location["shared"] else self.state_dir / "locks"
        lock = root / f"{location['key']}.lock"
        marker = lock.with_suffix(".unknown")
        if resolution is None and not lock.is_file() and not marker.exists():
            return self._launcher_record(audit_path) or interrupted or {"status": "not_quarantined"}
        try:
            with device_lock(lock, inspect=True):
                active = self._launcher_record(marker)
                if not active or any(active.get(key) != value for key, value in owner.items()):
                    active = None
                record = active or interrupted
                audit = self._launcher_record(audit_path)
                if resolution is None:
                    return audit or record or {"status": "not_quarantined"}
                if audit:
                    if any(audit.get(key) != value for key, value in resolution.items()):
                        raise ValueError("This launcher receipt already has a different recorded resolution.")
                elif not record or record["receipt_id"] != resolution["receipt_id"]:
                    raise ValueError("The supplied launcher receipt does not match this run's quarantine.")
                else:
                    audit = {**record, **resolution, "status": "released", "released_at": now(),
                             "resolution_source": "operator"}
                    audit_path.parent.mkdir(parents=True, exist_ok=True)
                    self._write_launcher_record(audit_path, audit)
                if active and active["receipt_id"] == resolution["receipt_id"]:
                    marker.unlink()
                return audit
        except BlockingIOError:
            if resolution is None:
                return {"status": "in_use"}
            raise EvaluationBlocked("Wait for the evaluation to release the resource lock.") from None

    def _initial(self, ticket, contract, grant):
        baseline = self._directory(ticket["id"]) / "baseline"
        if not baseline.is_dir():
            grant.revalidate(contract, exclude=self.state_dir)
            if contract.root.is_relative_to(self.state_dir):
                raise ValueError("Project root cannot be inside application state")
            baseline.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=baseline.parent) as temp:
                source = Path(temp) / "source"
                copy_snapshot(contract.root, source, self.state_dir, project=True)
                if source_identity(manifest(source)) != grant.baseline_source_hash:
                    raise ValueError("Project changed while its approved baseline was copied")
                source.rename(baseline)
        else:
            grant.revalidate(contract, exclude=self.state_dir, check_baseline=False)
        if source_identity(manifest(baseline)) != grant.baseline_source_hash:
            raise ValueError("Baseline source does not match its approved identity")
        return baseline

    def _draft_origin(self, ticket):
        return self.store.one("""SELECT base_run_id,json_extract(progress,'$.draft_parent_run_id') AS draft_parent,
                                        json_extract(progress,'$.resumed_from_attempt') AS previous
                                 FROM cycles WHERE ticket_id=? AND attempt_no=?""",
                              (ticket["id"], ticket["attempt_no"]))

    def _verified_source(self, run):
        path = Path(run["source_dir"])
        if source_identity(manifest(path)) != run["source_hash"]:
            raise ValueError("Run no longer matches its recorded source hash")
        return path

    def validate_recovery(self, ticket):
        draft = self._draft(ticket)
        if not draft.is_dir() or draft.resolve() != draft:
            raise EvaluationBlocked("Interrupted working copy is unavailable")
        self._grant(ticket).validate_overlay(manifest(draft), self.contract(ticket["id"]))

    def _checkout(self, ticket, baseline, grant, contract, *, cancel=None):
        draft = self._draft(ticket)
        if draft.is_dir():
            return draft
        row = self._draft_origin(ticket)
        previous = row["previous"]
        if previous is not None:
            source = self._draft({**ticket, "attempt_no": previous})
            if (type(previous) is not int or not 0 < previous < ticket["attempt_no"]
                    or not source.is_dir() or source.resolve() != source):
                raise EvaluationBlocked("Previous draft unavailable. Restart from the champion to discard the draft.")
        else:
            parent = row["base_run_id"]
            source = self._verified_source(self.store.run(parent)) if parent else baseline
        draft.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=draft.parent) as temp:
            copy = Path(temp) / "checkout"
            if previous is None:
                copy_snapshot(source, copy)
                if ticket["attempt_no"] == 1 and (initial := ticket["spec"].get("initial_draft")):
                    apply_draft_files(contract, copy, grant, initial)
            else:
                try:
                    entries = manifest(source)
                    grant.validate_overlay(entries, contract)
                    copy_snapshot(source, copy)
                    if manifest(copy) != entries:
                        raise ValueError("Draft changed during recovery")
                except (ValueError, OSError) as error:
                    raise EvaluationBlocked(f"Cannot recover the paused draft: {error}") from error
            publish_snapshot(copy, draft, cancel=lambda: (cancel and cancel()) or not self._active(ticket))
        return draft

    def prepare(self, ticket_id, cancel=None):
        ticket = self._ticket(ticket_id)
        grant, contract = self._grant(ticket), self.contract(ticket_id)
        # Recovering a local draft never needs the device. Actual runs still
        # acquire the resource lock and check any outstanding cleanup marker.
        if ticket["baseline_run_id"]:
            baseline = self._initial(ticket, contract, grant)
            if (cancel and cancel()) or not self._active(ticket):
                raise InterruptedError("Evaluation attempt changed")
            return self._checkout(ticket, baseline, grant, contract, cancel=cancel)
        deadline = self._deadline(ticket)
        stopped = lambda: (cancel and cancel()) or not self._active(ticket) or time.time() >= deadline
        with self._resource(contract, stopped) as resource:
            baseline = self._initial(ticket, contract, grant)
            if not ticket["baseline_run_id"]:
                result = self._evaluate(ticket, grant, contract, baseline, baseline, resource, cancel,
                                        deadline, baseline_run=True)
                if not self._ticket(ticket_id)["baseline_run_id"]:
                    raise BaselineUnavailable(result)
            current = self._ticket(ticket_id)
            if current["attempt_no"] != ticket["attempt_no"] or current["status"] != "running":
                raise InterruptedError("Evaluation attempt changed")
            return self._checkout(current, baseline, grant, contract, cancel=cancel)

    def inspect_baseline(self, ticket, cancel=None):
        """Reuse the approved checkout for diagnosis without issuing another run."""
        contract, grant = self.contract(ticket["id"]), self._grant(ticket)
        baseline = self._initial(ticket, contract, grant)
        if (cancel and cancel()) or not self._active(ticket):
            raise InterruptedError("Baseline investigation interrupted")
        return self._checkout(ticket, baseline, grant, contract, cancel=cancel)

    def _work_source(self, ticket, claim):
        """Only a live owner can evaluate a private draft. Never accept a model-supplied directory."""
        work_id, generation = claim
        row = self.store.one("""SELECT w.read_only,w.context FROM work_items w JOIN cycles c
            ON w.ticket_id=c.ticket_id AND w.attempt_no=c.attempt_no AND w.input_cut=c.cut
            WHERE w.ticket_id=? AND w.id=? AND w.generation=? AND w.attempt_no=?
              AND w.status='running' AND c.status='running'""",
            (ticket["id"], work_id, generation, ticket["attempt_no"]))
        if not row or row["read_only"] or not self._active(ticket):
            raise InterruptedError("Work no longer owns evaluation access")
        directory = self._directory(ticket["id"]) / "work" / work_id / "draft"
        if directory.resolve() != directory or not directory.is_dir():
            raise EvaluationBlocked("The assigned draft is unavailable")
        return directory, json.loads(row["context"]).get("parent_run_id")

    def evaluate(self, ticket_id, paired_with=None, cancel=None, *, remeasure=False, repeat_id=None, probe=None,
                 work_claim=None):
        if type(remeasure) is not bool:
            raise ToolProblem(
                "invalid_evaluation_arguments", "remeasure must be a boolean.",
                "Use true to request a fresh run, or omit remeasure to allow reuse.", execution_state="not_run",
                argument_issues=[{"kind": "type", "field": "arguments.remeasure", "expected_types": ["boolean"]}],
            )
        if paired_with not in (None, "baseline", "champion"):
            raise ToolProblem(
                "invalid_evaluation_arguments", "paired_with must be baseline or champion.",
                "Use a verified comparison source, or omit paired_with to follow the contract.", execution_state="not_run",
                argument_issues=[{"kind": "enum", "field": "arguments.paired_with", "allowed_values": ["baseline", "champion"]}],
            )
        if probe is not None and (not isinstance(probe, Probe) or paired_with or remeasure or repeat_id):
            raise ToolProblem("invalid_evaluation_arguments", "A diagnostic is a single run, separate from measurements and comparisons.",
                              "Use run_probe with through_stage or files. Use run_eval for measurements or comparisons.",
                              execution_state="not_run")
        author = self.prepare(ticket_id, cancel) if work_claim is None else None
        ticket = self._ticket(ticket_id)
        parent = None
        if work_claim is not None:
            author, parent = self._work_source(ticket, work_claim)
            if not ticket["baseline_run_id"] and probe is None:
                raise ToolProblem("baseline_required", "The approved original has no recorded baseline.",
                                  "Inspect recorded attempts with read_run. Use remeasure_baseline on the original when ready.",
                                  execution_state="not_run").as_exception(EvaluationBlocked)
        elif author != self._draft(ticket):
            raise InterruptedError("Evaluation attempt changed")
        grant, contract = self._grant(ticket), self.contract(ticket_id)
        deadline = self._deadline(ticket)
        stopped = lambda: (cancel and cancel()) or not self._active(ticket) or time.time() >= deadline
        with self._resource(contract, stopped) as resource:
            baseline = self._initial(ticket, contract, grant)
            return self._evaluate(ticket, grant, contract, baseline, author, resource, cancel, deadline,
                                  paired_with, repeat_id or (new_id() if remeasure or probe else None), probe=probe,
                                  work_parent=parent, work_claim=work_claim)

    def compare_champion_to_baseline(self, ticket, cancel=None):
        """Close a missing direct comparison without testing or changing the working draft."""
        grant, contract = self._grant(ticket), self.contract(ticket["id"])
        deadline = self._deadline(ticket)
        stopped = lambda: (cancel and cancel()) or not self._active(ticket) or time.time() >= deadline
        with self._resource(contract, stopped) as resource:
            if stopped():
                raise InterruptedError("The original comparison is no longer active")
            baseline = self._initial(ticket, contract, grant)
            winner = self.store.run(ticket["champion_run_id"])
            return self._evaluate(ticket, grant, contract, baseline, self._verified_source(winner),
                                  resource, cancel, deadline, "baseline", comparison_only=True)

    def remeasure_baseline(self, ticket_id, cancel=None, *, use_draft=False, reserve_repair=None, work_claim=None):
        if type(use_draft) is not bool:
            raise ToolProblem(
                "invalid_evaluation_arguments", "use_draft must be boolean.",
                "Omit use_draft to remeasure the original, or use true for an approved repair.", execution_state="not_run",
                argument_issues=[{"kind": "type", "field": "arguments.use_draft", "expected_types": ["boolean"]}],
            )
        ticket = self._ticket(ticket_id)
        previous = self.store.run(ticket["baseline_run_id"])
        grant, contract = self._grant(ticket), self.contract(ticket_id)
        if not previous or not measurement_issues(contract, previous["evidence"], 0):
            raise ToolProblem("baseline_remeasurement_unavailable",
                              "Remeasuring a baseline requires a recorded baseline with incomplete evidence.",
                              "Inspect existing baseline evidence with read_run and use run_eval for candidates.",
                              execution_state="not_run", baseline_run_id=ticket["baseline_run_id"])
        deadline = self._deadline(ticket)
        stopped = lambda: (cancel and cancel()) or not self._active(ticket) or time.time() >= deadline
        with self._resource(contract, stopped) as resource:
            baseline = self._initial(ticket, contract, grant)
            parent = None
            if work_claim is not None:
                draft, parent = self._work_source(ticket, work_claim)
                source = draft if use_draft else baseline
            else:
                source = self._checkout(ticket, baseline, grant, contract, cancel=cancel) if use_draft else baseline
            if reserve_repair is not None and reserve_repair() is False:
                raise ToolProblem("repair_budget_exhausted", "No repair budget remains for this cycle.",
                                  "Review existing runs with read_run. Request further repair budget only if needed.",
                                  execution_state="not_run")
            return self._evaluate(ticket, grant, contract, baseline, source, resource, cancel, deadline,
                                  repeat_id=new_id(), rebaseline=True, work_parent=parent, work_claim=work_claim)

    def _reference(self, ticket, contract, paired_with, baseline_run):
        if baseline_run:
            return None, None
        explicit = paired_with is not None
        anchor = comparison_role(ticket, contract)
        paired_with = paired_with or (anchor if contract.acceptance.get("paired_pairs") else None)
        role = paired_with or anchor
        selected = self.store.run(ticket[f"{role}_run_id"])
        if selected and selected["status"] == VERIFIED:
            pairs = selected["manifest"].get("identity", {}).get("repeat_spec", {}).get("pairs", 0)
            issues = measurement_issues(contract, selected["evidence"], pairs)
            if issues:
                problem = run_diagnostic(selected, redact=self.redact or str) or {}
                hint = problem.get("next_step") or "Use read_run to inspect the reference and missing measurements."
                remedy = (" remeasure_baseline reruns the same frozen checks only. Retry when they can produce the missing evidence."
                          if role == "baseline" else "")
                raise ToolProblem("reference_incomplete", f"Incomplete {role} evidence: {'; '.join(issues)}.{remedy}",
                                  hint, execution_state="not_run", run_id=selected["id"],
                                  **{k: problem[k] for k in ("missing_metrics",) if k in problem})
            return paired_with, selected
        if paired_with and (explicit or ticket["champion_run_id"]):
            raise ToolProblem("reference_unavailable", f"No verified {paired_with} run exists for a paired evaluation",
                              "Omit paired_with for the first verification. Use a verified reference for comparisons.",
                              execution_state="not_run")
        return None, None

    def _reserve(self, ticket, grant, run_id, parent, reference, key, source_hash, planned, *, header, probe):
        budget = grant.budget_grant
        with self.store.transaction() as db:
            if not self._active(ticket):
                raise InterruptedError("Evaluation attempt changed")
            used, units = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(units),0) FROM runs WHERE ticket_id=?", (ticket["id"],)
            ).fetchone()
            if missing := evaluation_shortfall(budget, used, units, planned):
                details = ", ".join(f"{key} +{amount}" for key, amount in missing.items())
                raise ToolProblem(
                    "evaluation_budget_exhausted", f"Evaluation budget exhausted ({details}).",
                    "Use read_run to review existing evidence. Another evaluation needs enough authorized budget.",
                    execution_state="not_run", shortfall=missing, planned_physical_runs=planned,
                ).as_exception(EvaluationBlocked)
            db.execute("""INSERT INTO runs
                (id,ticket_id,attempt_no,parent_run_id,ref_run_id,source_hash,eval_key,status,units,manifest,result,created_at)
                VALUES (?,?,?,?,?,?,?,'running',0,?,?,?)""",
                       (run_id, ticket["id"], ticket["attempt_no"], parent, reference, source_hash, key,
                        encode({"measurement": header, "contract_digest": grant.contract_digest}),
                        encode({"probe": probe} if probe else {}), now()))

    def _source_objects(self, source, entries):
        objects = {}
        for name, metadata in entries.items():
            obj = self.store.put_object(safe_path(source, name), expected_hash=metadata["hash"])
            objects[name] = {**metadata, **obj}
        return objects

    def _evaluate(self, ticket, grant, contract, baseline, source, resource, cancel, deadline,
                  paired_with=None, repeat_id=None, baseline_run=False, rebaseline=False, comparison_only=False,
                  probe=None, work_parent=None, work_claim=None):
        ticket_id, run_id = ticket["id"], new_id()
        from_draft = source != baseline and not comparison_only
        versioned = ticket["spec"].get("work_protocol") == 2 and probe is None
        origin = None
        if versioned and baseline_run:
            from .source_versions import git_origin
            origin = git_origin(contract.root)
        parent = None if baseline_run else ticket["baseline_run_id"]
        if comparison_only:
            parent = ticket["champion_run_id"]
        if from_draft:
            draft_origin = self._draft_origin(ticket)
            parent = (work_parent if work_claim else
                      draft_origin["draft_parent"] or draft_origin["base_run_id"] or parent)
        directory = self._directory(ticket_id) / "runs" / run_id
        snapshot = directory / "source"
        directory.mkdir(parents=True)
        reserved = False
        artifact_rows = []
        evidence = {"status": "failed", "verified": False, "metrics": {}, "stages": []}
        try:
            old = manifest(baseline)
            author = manifest(source)
            sealed = protected(contract, old)
            try:
                grant.validate_overlay(author, contract)
                valid_overlay = True
            except ValueError:
                valid_overlay = False
            copy_snapshot(baseline, snapshot)
            if valid_overlay and not baseline_run:
                # Remove retired paths first. A branch can replace a file
                # with a directory or replace a directory with a file.
                for name in old.keys() - author.keys():
                    safe_path(snapshot, name).unlink()
                for name, entry in author.items():
                    if old.get(name) == entry:
                        continue
                    target = safe_path(snapshot, name)
                    if target.is_dir():
                        for folder, _, _ in os.walk(target, topdown=False):
                            Path(folder).rmdir()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(safe_path(source, name), target)
            entries = manifest(snapshot)
            valid_overlay = valid_overlay and entries == author and protected(contract, entries) == grant.trusted_execution_manifest
            execution_contract = contract
            if probe and valid_overlay:
                execution_contract, entries = probe.prepare(contract, snapshot, grant)
            source_hash = source_identity(entries) if valid_overlay else source_identity(author)
            initial = self.store.run(ticket["baseline_run_id"]) if not baseline_run else None
            repair = (initial and not ticket["champion_run_id"] and failed_initial(initial)
                      and initial["source_hash"] == grant.baseline_source_hash
                      and initial["manifest"]["identity"]["comparison_mode"] == "baseline"
                      and source_hash != grant.baseline_source_hash)
            if rebaseline and source_hash != grant.baseline_source_hash and not repair:
                raise ValueError("Repeat the original source to recover missing measurements")
            paired_with, reference = self._reference(ticket, contract, paired_with,
                                                     baseline_run or rebaseline or probe is not None)
            reference_path = self._verified_source(reference) if reference else None
            pairs = int(contract.acceptance.get("paired_pairs") or DEFAULT_PAIRS) if paired_with else 0
            mode = (f"probe:{probe.through}" if probe else "baseline_remeasurement" if rebaseline else "baseline" if baseline_run else
                    f"paired:{paired_with}" if paired_with else "single")
            identity, key = evaluation_identity(contract, grant, source_hash, mode, reference, pairs, repeat_id)
            header = frozen_header(contract.as_dict(), probe=probe is not None)
            if probe:
                evidence["probe"] = {"through_stage": probe.through, "temporary_files": sorted(probe.files)}
            resource_id, quarantine = resource
            launcher = _local_launcher(execution_contract.target)
            evidence["resource_identity"] = resource_id or "unknown"
            complete = self.store.one("""SELECT id FROM runs WHERE ticket_id=? AND eval_key=?
                                         AND status=? ORDER BY created_at DESC LIMIT 1""",
                                      (ticket_id, key, VERIFIED))
            require_context = observed_context_required(contract)
            # A declared fingerprint cannot qualify a native or externally managed run for reuse.
            if complete and valid_overlay and not require_context:
                cached = self.store.run(complete["id"])
                prior = cached["evidence"]
                if "comparison_context" not in prior and not measurement_issues(contract, prior, pairs):
                    self._verified_source(cached)
                    reuse = {}
                    if versioned and from_draft and work_claim:
                        from .source_versions import record_evaluation
                        recorded = {"source": self._source_objects(snapshot, entries), "source_hash": source_hash}
                        with self.store.transaction() as db:
                            if not self._active(ticket) or (cancel and cancel()):
                                raise InterruptedError("Evaluation attempt changed")
                            reuse["requested_version_id"] = record_evaluation(
                                db, ticket, contract, run_id, recorded, work_claim, reused_run=cached)
                    shutil.rmtree(directory)
                    # This is a fact about the request, not part of the original measurement.
                    return {**cached, **reuse, "reused": True}
            self._reserve(ticket, grant, run_id, parent, reference["id"] if reference else None, key, source_hash,
                          (pairs * 2 if pairs else 1) if valid_overlay else 0, header=header, probe=evidence.get("probe"))
            reserved = True
            if launcher:
                # Keep the original lock location even if the ticket or environment changes before recovery.
                evidence["launcher_resource"] = {"key": quarantine.stem, "shared": bool(resource_id)}
                self.store.write("UPDATE runs SET result=? WHERE id=?", (encode(evidence), run_id))
            sample_no = 0

            def sample(path):
                nonlocal sample_no
                empty = {"verified": False, "metrics": {}, "stages": []}
                if time.time() >= deadline:
                    return {**empty, "status": "timed_out"}
                stopped = lambda: (cancel and cancel()) or not self._active(ticket)
                if stopped():
                    return {**empty, "status": "cancelled"}
                remote = contract.target["type"] == "ssh"

                def on_start():
                    nonlocal sample_no
                    if stopped():
                        return False
                    if remote:
                        self._mark_unknown(quarantine, resource_id, run_id)
                    sample_no += 1
                    self.store.write("UPDATE runs SET units=units+1 WHERE id=?", (run_id,))
                    return True

                def preserve(stage, name, value):
                    if self.redact and name in {"stdout", "stderr"}:
                        text = log_text(value)
                        redacted = self.redact(text)
                        if redacted != text:
                            value = redacted.encode("utf-8")
                    artifact_rows.append({"sample": sample_no, "stage": stage, "name": name,
                                          **self.store.put_object(value)})

                def record_launch(receipt):
                    receipt.update(resource_id=resource_id, ticket_id=ticket_id, run_id=run_id, at=now())
                    if receipt["status"] == "unknown":
                        self._write_launcher_record(quarantine, receipt)
                    else:
                        quarantine.unlink(missing_ok=True)
                    return receipt

                # Some build tools still impose limits on resolved source and output paths.
                # The durable snapshot lives under the run ID. The execution copy is disposable.
                options = {"on_launcher": record_launch} if launcher else {}
                with tempfile.TemporaryDirectory(prefix="run-", dir=self.state_dir) as temp:
                    result = run_snapshot(execution_contract, path, sealed, Path(temp), stopped, deadline, preserve,
                                          on_start=on_start, **options)
                if self.redact:
                    for fields in (result, result.get("execution", {}), *result["stages"]):
                        for field in ("stdout", "stderr", "error", "cleanup_error", "report_excerpt"):
                            if fields.get(field):
                                fields[field] = self.redact(fields[field])
                if launcher:
                    if quarantine.is_file():
                        result.update(status="cleanup_unknown", verified=False)
                elif result["status"] == "cleanup_unknown":
                    self._mark_unknown(quarantine, resource_id, run_id)
                elif remote and result.get("cleanup", {}).get("status") in {"confirmed", "not_started"}:
                    quarantine.unlink(missing_ok=True)
                elif remote and quarantine.is_file():
                    result.update(status="cleanup_unknown", verified=False)
                return result

            if not valid_overlay:
                evidence["status"] = "protected_changed"
            elif paired_with:
                metric = contract.primary()
                if not metric:
                    raise ValueError("Paired evaluation requires a declared primary metric")
                paired = compare_paired(lambda: sample(reference_path), lambda: sample(snapshot), pairs,
                                        metric, contract.maximize(metric), require_context=require_context)
                paired.update(reference_run_id=reference["id"], reference=paired_with)
                observed = [(side, pair[side]) for pair in paired["samples"] for side in pair["order"].lower()
                            if pair[side]["status"] != "not_executed"]
                supports = [item for _, item in observed]
                results = [pair["b"] for pair in paired["samples"]]
                failed = next((i for i, item in enumerate(supports) if item["status"] in RETRYABLE),
                              next((i for i, item in enumerate(supports) if not item["verified"]), None))
                if failed is None:
                    evidence.update(results[-1])
                else:
                    side, failure = observed[failed]
                    evidence.update(failure, failed_sample=failed + 1,
                                    failed_side="reference" if side == "a" else "candidate")
                    if side == "a":
                        evidence["metrics"] = {}
                if all(result["verified"] for result in supports):
                    common = set.intersection(*(set(r["metrics"]) for r in results))
                    mixed = {key for key in common
                             if len({r.get("unit_overrides", {}).get(key) for r in results}) > 1}
                    if mixed:
                        evidence["mixed_metric_units"] = sorted(mixed)
                    evidence["metrics"] = {key: median(result["metrics"][key] for result in results)
                                           for key in sorted(common - mixed)}
                else:
                    evidence["verified"] = False
                    if evidence["status"] == VERIFIED:
                        evidence["status"] = "unverified"
                evidence["paired"] = paired
            else:
                evidence.update(sample(snapshot))
            launcher_unknown = launcher and evidence["status"] == "cleanup_unknown"
            if not launcher_unknown and (manifest(snapshot) != entries or (reference and
                    source_identity(manifest(reference_path)) != reference["source_hash"])):
                evidence.update(status="snapshot_changed", verified=False)
            if cancel and cancel() and evidence["status"] != "cleanup_unknown":
                evidence.update(status="cancelled", verified=False)
            try:
                grant.revalidate(contract, exclude=self.state_dir, check_baseline=False)
            except (ValueError, RuntimeError) as exc:
                if not launcher_unknown:
                    evidence.update(status="protected_changed", verified=False, error=str(exc))
            if probe:
                if evidence["status"] in {VERIFIED, "unverified", "stages_passed"} and not evidence.get("report_error"):
                    evidence["status"] = "stages_passed"
                evidence["verified"] = False
            missing = set()
            issues = measurement_issues(contract, evidence, pairs, missing=missing)
            first_repair = bool(repair and not probe and not comparison_only and not pairs and not issues)
            if first_repair:
                evidence["performance_baseline"] = {"basis": "first_qualified_repair",
                                                    "initial_run_id": initial["id"]}
            if issues and evidence["verified"]:
                evidence["measurement_issues"] = issues
                if missing:
                    evidence["missing_metrics"] = [m["name"] for m in contract.metrics if m["name"] in missing]
            current = self.store.run(ticket["champion_run_id"])
            same_source = current is not None and current["source_hash"] == source_hash
            anchor = comparison_role(ticket, contract)
            if evidence["verified"] and not issues:
                historical_issues = _historical_context_issues(
                    contract, current, evidence, baseline_run or rebaseline, reference, ticket[f"{anchor}_run_id"])
                if historical_issues:
                    evidence["promotion_issues"] = historical_issues
                if same_source and not comparison_only and not rebaseline:
                    evidence.setdefault("promotion_issues", []).append(
                        "Repeated measurement of the same source. The existing implementation remains selected.")
            source_saved = valid_overlay and evidence["status"] != "snapshot_changed"
            recorded = self._source_objects(snapshot, entries) if source_saved else {}
            diff = source_diff(baseline, snapshot, old, entries) if source_saved else ""
            header["metric_units"].update(evidence.get("unit_overrides", {}))
            run_manifest = {"source_dir": str(snapshot), "source": recorded, "diff": diff,
                            "source_hash": source_hash, "contract_digest": grant.contract_digest,
                            "eval_key": key, "identity": identity, "artifacts": artifact_rows, "measurement": header,
                            "observation": evidence.copy()}
            if source_saved and not recorded:
                run_manifest["source_saved"] = True
            if work_claim is not None:
                run_manifest["work_id"] = work_claim[0]
            manifest_path = directory / "manifest.json"
            with self.store.transaction() as db:
                binding = self._active(ticket) and not (cancel and cancel())
                if binding and work_claim is not None:
                    binding = bool(db.execute("""SELECT 1 FROM work_items WHERE ticket_id=? AND id=?
                        AND generation=? AND attempt_no=? AND status='running' AND read_only=0""",
                        (ticket_id, *work_claim, ticket["attempt_no"])).fetchone())
                original_status = evidence["status"]
                if not binding and not launcher_unknown:
                    evidence.update(status="stale", verified=False, original_status=original_status)
                promoted = binding and not (probe or comparison_only or same_source or issues) and promotable(
                    contract, current, evidence, baseline_run or rebaseline, reference, ticket[f"{anchor}_run_id"])
                establishes = binding and (first_repair or
                        baseline_run and evidence["status"] not in RETRYABLE | {"protected_changed"})
                if rebaseline:
                    establishes = binding and not issues
                    promoted = promoted and current is None
                if establishes or promoted:
                    changed = db.execute("""UPDATE tickets SET champion_run_id=?, baseline_run_id=?, version=version+1
                          WHERE id=? AND status='running' AND attempt_no=? AND version=? AND champion_run_id IS ?""",
                                         (run_id if promoted else ticket["champion_run_id"],
                                          run_id if establishes else ticket["baseline_run_id"], ticket_id,
                                          ticket["attempt_no"], ticket["version"], ticket["champion_run_id"])).rowcount
                    if changed != 1:
                        evidence.update(status="stale", verified=False, original_status=original_status)
                        promoted = False
                evidence["promoted"] = promoted
                if binding and versioned and source_saved and evidence["status"] != "stale":
                    from .source_versions import record_evaluation
                    run_manifest["version_id"] = record_evaluation(
                        db, ticket, contract, run_id, run_manifest, work_claim if from_draft else None,
                        baseline=baseline_run, comparison_only=comparison_only, origin=origin)
                manifest_json = encode(run_manifest)
                manifest_path.write_text(manifest_json + "\n", encoding="utf-8", newline="\n")
                db.execute("UPDATE runs SET status=?,manifest=?,result=? WHERE id=?",
                           (evidence["status"], manifest_json, encode(evidence), run_id))
                if binding and from_draft and not probe and source_saved and evidence["status"] not in RETRYABLE:
                    if work_claim is None:
                        db.execute("""UPDATE cycles SET progress=json_set(progress,'$.draft_parent_run_id',?)
                                      WHERE ticket_id=? AND attempt_no=?""", (run_id, ticket_id, ticket["attempt_no"]))
                    else:
                        db.execute("""UPDATE work_items SET context=json_set(context,'$.parent_run_id',?)
                                      WHERE id=? AND generation=?""", (run_id, *work_claim))
                for item in artifact_rows:
                    db.execute("INSERT INTO artifacts (run_id,sample,stage,name,hash,size) VALUES (?,?,?,?,?,?)",
                               (run_id, item["sample"], item["stage"], item["name"], item["hash"], item["size"]))
        except BaseException:
            if reserved:
                status = "failed"
                if launcher and quarantine.is_file():
                    status = "cleanup_unknown"
                    evidence["cleanup"] = self._launcher_record(quarantine)
                self.store.write("UPDATE runs SET status=?,result=? WHERE id=? AND status='running'",
                                 (status, encode({**evidence, "status": status, "verified": False}), run_id))
            else:
                shutil.rmtree(directory)
            raise
        return self.store.run(run_id)

    @staticmethod
    def _mark_unknown(path, resource_id, run_id):
        with path.open("w", encoding="utf-8") as handle:
            handle.write(encode({"resource": resource_id, "run_id": run_id, "at": now()}))
            handle.flush()
            os.fsync(handle.fileno())

    def _delivery(self, ticket_id, delivery_id=None):
        query = "SELECT * FROM deliveries WHERE ticket_id=?"
        if delivery_id is not None:
            row = self.store.one(query + " AND id=?", (ticket_id, delivery_id))
            if row is None:
                raise KeyError(delivery_id)
        else:
            row = self.store.one(query + " ORDER BY attempt_no DESC, rowid DESC LIMIT 1", (ticket_id,))
        if row is not None:
            row["manifest"] = json.loads(row["manifest"])
        return row


    def delivery_diff(self, ticket_id, delivery_id=None):
        delivery = self._delivery(ticket_id, delivery_id)
        run_id = delivery["run_id"] if delivery else self._ticket(ticket_id)["champion_run_id"]
        run = self.store.run(run_id)
        return run["diff"] if run else ""

    def export_delivery_zip(self, ticket_id, delivery_id=None):
        from .delivery import read_archive

        delivery = self._delivery(ticket_id, delivery_id)
        if delivery is None:
            raise KeyError("No published delivery")
        return read_archive(self.store, delivery)

