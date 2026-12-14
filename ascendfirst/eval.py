"""Run user-supplied stage commands against frozen source snapshots."""

import difflib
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
from .stages import contract_stages, read_report, read_stdout, validate_stdout_fields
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
        self.target = {"type": target} if isinstance(target, str) else dict(target)
        self.acceptance = dict(data.get("acceptance", {}))
        self.protocol = {key: data[key] for key in
                         ("input_set", "input_set_digest", "measurement_protocol", "repeat_spec", "environment_bindings",
                          "trusted_execution", "trusted_execution_paths", "budget") if key in data}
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
        if self.target["type"] == "custom" and "{command}" not in str(self.target.get("command", "")):
            raise ValueError("Custom target requires a command containing {command}")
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
        for name, stage in self.stages.items():
            if isinstance(stage, dict) and "stdout_json" in stage:
                validate_stdout_fields(stage, names, stage.get("verify", name == "verify"))
        if "primary_metric" in self.acceptance and self.acceptance["primary_metric"] not in names:
            raise ValueError("Primary metric must be declared in metrics")
        pairs = self.acceptance.get("paired_pairs", 0)
        if type(pairs) is not int or pairs < 0:
            raise ValueError("paired_pairs must be a nonnegative integer")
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
        return bool(relative_path(relative) and scoped and scoped[0] not in {".git", "ascendfirst.json"}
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
def device_lock(path, cancel=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if not lock.tell():
            lock.write(b"\0")
            lock.flush()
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
                time.sleep(0.05)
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
gate, spec = sys.argv[1:]
while not os.path.isfile(gate):
    time.sleep(.01)
command = json.loads(spec)
raise SystemExit(subprocess.call(command, shell=isinstance(command, str)))
"""


def run_command(command, cwd, timeout=None, cancel=None, *, stdin=None, stdout=None, env=None, log_dir=None):
    if cancel and cancel():
        return {"exit_code": None, "stdout": "", "stderr": "", "timed_out": False, "cancelled": True}
    windows = os.name == "nt"
    env = {**(os.environ if env is None else env), "PYTHONDONTWRITEBYTECODE": "1"}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    timed_out = cancelled = False
    cleanup_error = None
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors, tempfile.TemporaryDirectory() as release:
        gate = Path(release) / "ready"
        job = WindowsJob() if windows else None
        launch = [sys.executable, "-I", "-S", "-c", WINDOWS_BOOTSTRAP, str(gate), encode(command)] if job else command
        kwargs = {} if windows else {"start_new_session": True}
        try:
            process = subprocess.Popen(launch, cwd=cwd, env=env, shell=isinstance(launch, str),
                                       stdin=stdin if stdin is not None else subprocess.DEVNULL,
                                       stdout=stdout if stdout is not None else output, stderr=errors, **kwargs)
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
                raise
            finally:
                process.wait(timeout=10)
        finally:
            if job:
                job.close()
        output.seek(0)
        errors.seek(0)
        raw_out, raw_err = output.read(), errors.read()
        if log_dir is not None:
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "stdout").write_bytes(raw_out)
            (log_dir / "stderr").write_bytes(raw_err)
        result = {"exit_code": process.returncode, "stdout": log_text(raw_out),
                  "stderr": log_text(raw_err), "timed_out": timed_out, "cancelled": cancelled,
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
    return public


def files(root, exclude=None):
    for directory, dirs, names in os.walk(root):
        folder = Path(directory)
        for name in dirs[:]:
            path = folder / name
            if path == exclude or (folder == root and name == ".git" and exclude is not None):
                dirs.remove(name)
            elif path.is_symlink() or path.resolve() != path:
                raise ValueError(f"Directory links are unsupported in snapshots: {path}")
        for name in names:
            path = folder / name
            if folder == root and name == ".git" and exclude is not None:
                continue
            safe_path(root, path)
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Snapshot requires a regular file: {path}")
            yield path.relative_to(root).as_posix(), path


def manifest(root, exclude=None):
    entries = {}
    for name, path in files(root, exclude):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        entries[name] = {"hash": digest.hexdigest(), "mode": 0 if os.name == "nt" else path.stat().st_mode & 0o111}
    return entries


def source_identity(entries):
    return digest(entries)


def copy_snapshot(root, destination, exclude=None):
    for _ in files(root, exclude):
        pass

    def ignore(directory, names):
        folder = Path(directory)
        return [name for name in names if folder / name == exclude or
                (exclude is not None and folder == root and name == ".git")]

    shutil.copytree(root, destination, ignore=ignore)


def protected(contract, entries):
    return {name: digest for name, digest in entries.items() if not contract.allows(name)}


def source_diff(before, after, old, new):
    result = []
    for name in sorted(old.keys() | new.keys()):
        if old.get(name) == new.get(name):
            continue
        try:
            left = (before / name).read_bytes().decode("utf-8") if name in old else ""
            right = (after / name).read_bytes().decode("utf-8") if name in new else ""
        except UnicodeDecodeError:
            result.append(f"Binary file changed: {name}\n")
        else:
            lines = difflib.unified_diff(left.splitlines(True), right.splitlines(True),
                                         f"a/{name}" if name in old else "/dev/null",
                                         f"b/{name}" if name in new else "/dev/null")
            result.extend(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)
    return "".join(result)


def render(template, values):
    def substitute(text):
        return re.sub(r"\{(\w+)\}", lambda match: str(values.get(match[1], match[0])), text)
    return substitute(template) if isinstance(template, str) else [substitute(arg) for arg in template]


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


def evaluation_env(contract):
    inherited = {key: value for key, value in os.environ.items() if key.upper() in ENV_KEYS | BUILD_PATHS}
    return {**inherited, **contract.target.get("env", {}), "PYTHONDONTWRITEBYTECODE": "1"}


class EvaluationBlocked(RuntimeError):
    pass


class ProtectedChange(ValueError):
    pass


class BaselineUnavailable(EvaluationBlocked):
    def __init__(self, run):
        self.run = run
        self.diagnostic = run_diagnostic(run)
        detail = self.diagnostic
        stage = detail.get("stage") or detail.get("preparation", {}).get("step")
        names = detail.get("preparation", {}).get("packages") or []
        location = (f" at {stage}" if stage else "") + (f" ({', '.join(map(str, names))[:160]})" if names else "")
        super().__init__(f"Baseline unavailable: {run['status']}{location}. {detail['error']}")


class CleanupUnknown(EvaluationBlocked):
    pass


def ssh_client(host):
    # Windows OpenSSH exits 255 without diagnostics when PROGRAMDATA is absent.
    keys = ENV_KEYS | {"SSH_AUTH_SOCK", "PROGRAMDATA"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keys}
    return ["ssh", "-o", "BatchMode=yes", "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=15", host], env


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
    return digest(routes)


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
def execution(contract, directory, cancel, deadline=math.inf):
    source = directory / "source"
    target = contract.target
    packages = target.get("packages", [])

    def remaining(timeout):
        return max(0, min(timeout, deadline - time.time()))

    if target["type"] != "ssh":
        def invoke(command, timeout, extra=None, log_dir=None):
            if target["type"] == "custom":
                wrapper = target["command"]
                if not isinstance(command, str):
                    join = subprocess.list2cmdline if os.name == "nt" else shlex.join
                    command = join(command)
                command = render(wrapper, {**paths, **(extra or {}), "command": command})
            return run_command(command, source, remaining(timeout), cancel, env=env, log_dir=log_dir)

        env = evaluation_env(contract)
        paths = {"source_dir": str(source), "work_dir": str(directory), "python": target.get("python") or sys.executable}
        _prepare_packages(packages, paths, env, lambda cmd: run_command(
            cmd, directory, remaining(180), cancel, env=env))
        yield paths, invoke, lambda: None
        return

    if target.get("route_digest") and ssh_route(target["host"]) != target["route_digest"]:
        raise OSError("The SSH destination changed since approval. Select and inspect it again.")
    ssh, ssh_env = ssh_client(target["host"])
    unknown = False
    receipt_data = {"status": "unknown"}
    # The remote lock name follows the configured physical identity, even when SSH aliases differ.
    resource = target.get("resource_id", target["host"])
    lock = f'"$HOME"/.ascendfirst-eval-{digest(resource)[:24]}.lock'

    def attempt(command, timeout, **kwargs):
        nonlocal unknown
        try:
            result = run_command([*ssh, command], directory, remaining(timeout), cancel, env=ssh_env, **kwargs)
        except OSError:
            unknown = True
            raise
        if result.get("timed_out") or result.get("cancelled") or result.get("cleanup_error") or result.get("exit_code") == 255:
            unknown = True
        return result

    def transport(command, **kwargs):
        result = attempt(command, 60, **kwargs)
        if result["exit_code"] != 0:
            raise OSError(result["stderr"] or "SSH transport failed")
        return result["stdout"]

    remote = None
    archive = directory / "transfer.tar"
    try:
        prefix = f"/tmp/ascendfirst-{new_id()}."
        remote = transport(f"mktemp -d {prefix}XXXXXXXX").strip()
        if not re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9]{8}", remote):
            remote = None
            unknown = True
            raise OSError("SSH target did not return an absolute temporary path")
        quoted = shlex.quote(remote)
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

        env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", **target.get("env", {})}

        def invoke(command, timeout, extra=None, log_dir=None, *, cwd="source"):
            shell = command if isinstance(command, str) else shlex.join(command)
            values = shlex.join([f"{name}={value}" for name, value in env.items()])
            script = shlex.quote(f"cd {quoted}/{cwd} && exec env -i {values} sh -c {shlex.quote(shell)}")
            result = attempt(f"flock -n {lock} sh -c {script}", timeout, log_dir=log_dir)
            # Jump hosts can print their address on stderr even with LogLevel=ERROR.
            result["stderr"] = re.sub(r"(?m)^Warning: Permanently added .*? to the list of known hosts\.\s*",
                                      "", result["stderr"])
            if log_dir is not None and (log_dir / "stderr").exists():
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

        _prepare_packages(packages, paths, env, lambda cmd: invoke(cmd, 180, cwd="."), stage=stage_wheels)
        yield paths, invoke, retrieve
    finally:
        if remote is not None:
            receipt = f"ascendfirst-cleanup:{new_id()}"
            # A receipt alone cannot establish that a disconnected stage exited.
            command = shlex.quote(f"rm -rf -- {shlex.quote(remote)} && printf '%s\\n' {receipt}")
            try:
                cleanup = run_command([*ssh, f"flock -n {lock} sh -c {command}"], directory, 10, env=ssh_env)
                unknown = (unknown or cleanup["exit_code"] != 0 or cleanup.get("cleanup_error") or
                           cleanup["stdout"].strip() != receipt)
                if not unknown:
                    receipt_data.update(status="confirmed", receipt=receipt)
            except OSError:
                unknown = True
        if unknown:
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
    if not required and not any("comparison_context" in result or result.get("comparison_context_errors")
                                for _, result in observations):
        return []
    issues = []
    expected = None
    for label, result in observations:
        issues.extend(f"{label}: {error}" for error in result.get("comparison_context_errors", ()))
        context = result.get("comparison_context")
        if not isinstance(context, dict) or not context:
            issues.append(f"{label} has no observed comparison context")
            continue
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
        raise ToolProblem("invalid_files", "files must be an object.", "Map writable file paths to source text.")
    for name, content in files.items():
        if not isinstance(name, str) or not contract.allows(name):
            raise ToolProblem("protected_file", f"Cannot override {name!r}.",
                              "Use only approved writable paths.", writable=contract.writable)
        if not isinstance(content, str):
            raise ToolProblem("invalid_files", f"Expecting text for {name}.", "Supply the entire file as a string.")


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
                              "Use a stage name from this contract or omit through_stage.", stages=steps)
        entries = apply_draft_files(contract, snapshot, grant, self.files)
        prefix = steps[:steps.index(self.through) + 1]
        reduced = {key: contract.stages[key] for key in prefix}
        return ProjectContract({**contract.as_dict(), "stages": reduced}), entries


def run_snapshot(contract, snapshot, sealed, directory, cancel, deadline=math.inf, preserve=None, on_start=None):
    evidence = {"status": "failed", "verified": False, "metrics": {}, "stages": []}
    if cancel and cancel():
        return {**evidence, "status": "cancelled"}
    source = directory / "source"
    shutil.copytree(snapshot, source)
    frozen = manifest(source)
    remote = contract.target["type"] == "ssh"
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
        with execution(contract, directory, cancel, deadline) as (paths, invoke, retrieve):
            if remote:
                evidence["cleanup"] = paths.pop("cleanup")
            if preparation := paths.pop("preparation", None):
                evidence["preparation"] = preparation
                if preparation.get("status") != "ready":
                    evidence.update(status="environment_unavailable", error=preparation.get("error"))
                    return evidence
            for name, stage in contract.stages.items():
                if cancel and cancel():
                    evidence["status"] = "cancelled"
                    break
                if time.time() >= deadline:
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
                        raise OSError(created["stderr"] or "Could not create remote stage directory")
                else:
                    Path(stage_path).mkdir(parents=True)
                result = invoke(render(stage["command"], {**paths, **stage_vars}), timeout, stage_vars,
                                log_dir=directory / "logs" / name)
                step = {"name": name, **result}
                evidence["stages"].append(step)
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
                        break
                if result["exit_code"] != 0:
                    break
                try:
                    if "stdout_json" in stage:
                        report = read_stdout(stage, result["stdout"])
                    elif remote:
                        report = invoke(["cat", stage_vars["result_path"]], 30)
                        report = read_report(report["stdout"]) if report["exit_code"] == 0 else {}
                    else:
                        path = safe_path(directory, stage_vars["result_path"])
                        report = read_report(path.read_text(encoding="utf-8")) if path.exists() else {}
                    if not isinstance(report, dict):
                        raise ValueError(f"{name} must report a JSON object")
                    encode(report)
                except ValueError as exc:
                    evidence.update(error=str(exc), report_error=True)
                    break
                step["report"] = {key: report[key] for key in
                                  ("verified", "status", "metrics", "clocks", "comparison_context") if key in report}
                if report.get("status") == "environment_unavailable":
                    if report.get("verified") is True:
                        raise ValueError(f"{name} cannot verify a result with an unavailable environment")
                    error = report.get("error")
                    evidence.update(status="environment_unavailable", verified=False, metrics={},
                                    error=error if isinstance(error, str) else f"{name} reported an unavailable environment")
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
                if report.get("verified") is False:
                    # Keep project-specific observations, including keys unknown to this evaluator.
                    raw = result["stdout"] if "stdout_json" in stage else json.dumps(report, ensure_ascii=False)
                    step["report_excerpt"] = brief(raw)
                    if isinstance(report.get("error"), str):
                        evidence["error"] = report["error"]
                    break
            else:
                evidence["verified"] = bool(checks) and all(checks)
                evidence["status"] = "unverified" if contract.acceptance.get("require_verify") else "stages_passed"
                if evidence["verified"]:
                    evidence["status"] = "independent_reference_verified"
            if evidence["status"] not in {"cancelled", "timed_out", "cleanup_unknown"}:
                returned = retrieve()
                if remote and returned != frozen:
                    evidence.update(status="snapshot_changed", verified=False, **_source_change(frozen, returned))
        if "preparation" in evidence and evidence.get("comparison_context"):
            evidence["comparison_context"] = {**evidence["comparison_context"],
                                              "packages": evidence["preparation"]["packages"]}
        if evidence["verified"] and (issue := _protocol_issue(contract, evidence)):
            evidence.setdefault("comparison_context_errors", []).append(issue)
        if protected(contract, manifest(source)) != sealed:
            return {**evidence, "status": "protected_changed", "verified": False}
    except ProtectedChange as exc:
        evidence.update(status="protected_changed", verified=False, error=str(exc))
    except CleanupUnknown as exc:
        evidence.update(status="cleanup_unknown", verified=False, error=str(exc))
    except (OSError, ValueError, TypeError, OverflowError, tarfile.TarError) as exc:
        status = "cancelled" if cancel and cancel() else "environment_unavailable" if isinstance(exc, OSError) else "failed"
        evidence.update(status=status, verified=False, error=str(exc))
    finally:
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
    return evidence


def measurement_issues(contract, evidence, pairs):
    """Check evidence completeness independently of the promotion thresholds."""
    if evidence.get("status") != VERIFIED or evidence.get("verified") is not True:
        return ["Independent correctness verification did not pass"]

    names = [metric["name"] for metric in contract.metrics]

    def metric_issues(result, label):
        metrics = result["metrics"]
        return [f"{label} is missing finite metric {name}" for name in names
                if type(metrics.get(name)) not in {int, float} or not math.isfinite(metrics[name])]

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

    @contextmanager
    def _resource(self, contract, cancel):
        target = contract.target
        physical = target.get("resource_id")
        root = self.lock_dir if physical else self.state_dir / "locks"
        fallback = {"type": target["type"], "host": target.get("host")}
        identity = digest(physical or fallback)
        marker = root / f"{identity}.unknown"
        with device_lock(root / f"{identity}.lock", cancel):
            if marker.is_file():
                raise CleanupUnknown("Evaluation resource is quarantined pending confirmed cleanup")
            yield physical, marker

    def _initial(self, ticket, contract, grant):
        baseline = self._directory(ticket["id"]) / "baseline"
        if not baseline.is_dir():
            grant.revalidate(contract, exclude=self.state_dir)
            if contract.root.is_relative_to(self.state_dir):
                raise ValueError("Project root cannot be inside application state")
            baseline.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=baseline.parent) as temp:
                source = Path(temp) / "source"
                copy_snapshot(contract.root, source, self.state_dir)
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

    def _checkout(self, ticket, baseline, grant, contract):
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
            copy.rename(draft)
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
            return self._checkout(ticket, baseline, grant, contract)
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
            return self._checkout(current, baseline, grant, contract)

    def evaluate(self, ticket_id, paired_with=None, cancel=None, *, remeasure=False, repeat_id=None, probe=None):
        if type(remeasure) is not bool:
            raise ValueError("remeasure must be a boolean")
        if paired_with not in {None, "baseline", "champion"}:
            raise ValueError("paired_with must be baseline or champion")
        if probe is not None and (not isinstance(probe, Probe) or paired_with or remeasure or repeat_id):
            raise ValueError("A diagnostic is a single run, separate from measurements and comparisons")
        author = self.prepare(ticket_id, cancel)
        ticket = self._ticket(ticket_id)
        if author != self._draft(ticket):
            raise InterruptedError("Evaluation attempt changed")
        grant, contract = self._grant(ticket), self.contract(ticket_id)
        deadline = self._deadline(ticket)
        stopped = lambda: (cancel and cancel()) or not self._active(ticket) or time.time() >= deadline
        with self._resource(contract, stopped) as resource:
            baseline = self._initial(ticket, contract, grant)
            return self._evaluate(ticket, grant, contract, baseline, author, resource, cancel, deadline,
                                  paired_with, repeat_id or (new_id() if remeasure or probe else None), probe=probe)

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

    def remeasure_baseline(self, ticket_id, cancel=None, *, use_draft=False, reserve_repair=None):
        if type(use_draft) is not bool:
            raise ValueError("use_draft must be boolean")
        ticket = self._ticket(ticket_id)
        previous = self.store.run(ticket["baseline_run_id"])
        grant, contract = self._grant(ticket), self.contract(ticket_id)
        if not previous or not measurement_issues(contract, previous["evidence"], 0):
            raise ValueError("Remeasuring a baseline requires a recorded baseline with incomplete evidence")
        deadline = self._deadline(ticket)
        stopped = lambda: (cancel and cancel()) or not self._active(ticket) or time.time() >= deadline
        with self._resource(contract, stopped) as resource:
            baseline = self._initial(ticket, contract, grant)
            source = self._checkout(ticket, baseline, grant, contract) if use_draft else baseline
            if reserve_repair is not None and reserve_repair() is False:
                raise ValueError("No repair budget remains for this cycle")
            return self._evaluate(ticket, grant, contract, baseline, source, resource, cancel, deadline,
                                  repeat_id=new_id(), rebaseline=True)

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
                remedy = " Use remeasure_baseline to complete the measurements." if role == "baseline" else ""
                raise ValueError(f"Incomplete {role} evidence: {'; '.join(issues)}.{remedy}")
            return paired_with, selected
        if paired_with and (explicit or ticket["champion_run_id"]):
            raise ToolProblem("reference_unavailable", f"No verified {paired_with} run exists for a paired evaluation",
                              "Omit paired_with for the first verification. Use a verified reference for comparisons.")
        return None, None

    def _reserve(self, ticket, grant, run_id, parent, reference, key, source_hash, planned):
        budget = grant.budget_grant
        with self.store.transaction() as db:
            if not self._active(ticket):
                raise InterruptedError("Evaluation attempt changed")
            used, units = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(units),0) FROM runs WHERE ticket_id=?", (ticket["id"],)
            ).fetchone()
            if missing := evaluation_shortfall(budget, used, units, planned):
                details = ", ".join(f"{key} +{amount}" for key, amount in missing.items())
                raise EvaluationBlocked(f"Evaluation budget exhausted ({details})")
            db.execute("""INSERT INTO runs
                (id,ticket_id,attempt_no,parent_run_id,ref_run_id,source_hash,eval_key,status,units,manifest,result,created_at)
                VALUES (?,?,?,?,?,?,?,'running',0,?,?,?)""",
                       (run_id, ticket["id"], ticket["attempt_no"], parent, reference, source_hash, key,
                        encode({}), encode({}), now()))

    def _source_objects(self, source, entries):
        objects = {}
        for name, metadata in entries.items():
            obj = self.store.put_object(safe_path(source, name), expected_hash=metadata["hash"])
            objects[name] = {**metadata, **obj}
        return objects

    def _evaluate(self, ticket, grant, contract, baseline, source, resource, cancel, deadline,
                  paired_with=None, repeat_id=None, baseline_run=False, rebaseline=False, comparison_only=False,
                  probe=None):
        ticket_id, run_id = ticket["id"], new_id()
        from_draft = source != baseline and not comparison_only
        parent = None if baseline_run else ticket["baseline_run_id"]
        if comparison_only:
            parent = ticket["champion_run_id"]
        if from_draft:
            origin = self._draft_origin(ticket)
            parent = origin["draft_parent"] or origin["base_run_id"] or parent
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
                for name in set(old) | set(author):
                    if old.get(name) == author.get(name):
                        continue
                    target = safe_path(snapshot, name)
                    if name in author:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(safe_path(source, name), target)
                    else:
                        target.unlink()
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
            resource_id, quarantine = resource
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
                    shutil.rmtree(directory)
                    # This is a fact about the request, not part of the original measurement.
                    return {**cached, "reused": True}
            self._reserve(ticket, grant, run_id, parent, reference["id"] if reference else None, key, source_hash,
                          (pairs * 2 if pairs else 1) if valid_overlay else 0)
            reserved = True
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

                # Some build tools still impose limits on resolved source and output paths.
                # The durable snapshot lives under the run ID. The execution copy is disposable.
                with tempfile.TemporaryDirectory(prefix="run-", dir=self.state_dir) as temp:
                    result = run_snapshot(execution_contract, path, sealed, Path(temp), stopped, deadline, preserve,
                                          on_start=on_start)
                if self.redact:
                    for fields in (result, *result["stages"]):
                        for field in ("stdout", "stderr", "error", "cleanup_error", "report_excerpt"):
                            if fields.get(field):
                                fields[field] = self.redact(fields[field])
                if result["status"] == "cleanup_unknown":
                    self._mark_unknown(quarantine, resource_id, run_id)
                elif remote and result.get("cleanup", {}).get("status") == "confirmed":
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
                    evidence["metrics"] = {key: median(result["metrics"][key] for result in results)
                                           for key in set.intersection(*(set(r["metrics"]) for r in results))}
                else:
                    evidence["verified"] = False
                    if evidence["status"] == VERIFIED:
                        evidence["status"] = "unverified"
                evidence["paired"] = paired
            else:
                evidence.update(sample(snapshot))
            if manifest(snapshot) != entries or (reference and
                    source_identity(manifest(reference_path)) != reference["source_hash"]):
                evidence.update(status="snapshot_changed", verified=False)
            if cancel and cancel() and evidence["status"] != "cleanup_unknown":
                evidence.update(status="cancelled", verified=False)
            try:
                grant.revalidate(contract, exclude=self.state_dir, check_baseline=False)
            except (ValueError, RuntimeError) as exc:
                evidence.update(status="protected_changed", verified=False, error=str(exc))
            if probe:
                evidence["probe"] = {"through_stage": probe.through, "temporary_files": sorted(probe.files)}
                if evidence["status"] in {VERIFIED, "unverified", "stages_passed"} and not evidence.get("report_error"):
                    evidence["status"] = "stages_passed"
                evidence["verified"] = False
            issues = measurement_issues(contract, evidence, pairs)
            first_repair = bool(repair and not probe and not comparison_only and not pairs and not issues)
            if first_repair:
                evidence["performance_baseline"] = {"basis": "first_qualified_repair",
                                                    "initial_run_id": initial["id"]}
            if issues and evidence["verified"]:
                evidence["measurement_issues"] = issues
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
            recorded = self._source_objects(snapshot, entries) if valid_overlay and evidence["status"] != "snapshot_changed" else {}
            diff = source_diff(baseline, snapshot, old, entries) if recorded else ""
            run_manifest = {"source_dir": str(snapshot), "source": recorded, "diff": diff,
                            "source_hash": source_hash, "contract_digest": grant.contract_digest,
                            "eval_key": key, "identity": identity, "artifacts": artifact_rows,
                            "observation": evidence.copy()}
            manifest_path = directory / "manifest.json"
            manifest_path.write_text(encode(run_manifest) + "\n", encoding="utf-8", newline="\n")
            with self.store.transaction() as db:
                binding = self._active(ticket)
                original_status = evidence["status"]
                if not binding:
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
                db.execute("UPDATE runs SET status=?,manifest=?,result=? WHERE id=?",
                           (evidence["status"], encode(run_manifest), encode(evidence), run_id))
                if binding and from_draft and not probe and recorded and evidence["status"] not in RETRYABLE:
                    db.execute("""UPDATE cycles SET progress=json_set(progress,'$.draft_parent_run_id',?)
                                  WHERE ticket_id=? AND attempt_no=?""", (run_id, ticket_id, ticket["attempt_no"]))
                for item in artifact_rows:
                    db.execute("INSERT INTO artifacts (run_id,sample,stage,name,hash,size) VALUES (?,?,?,?,?,?)",
                               (run_id, item["sample"], item["stage"], item["name"], item["hash"], item["size"]))
        except BaseException:
            if reserved:
                self.store.write("UPDATE runs SET status='failed',result=? WHERE id=? AND status='running'",
                                 (encode({**evidence, "status": "failed", "verified": False}), run_id))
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

