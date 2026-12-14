"""Bounded host facts. This file also runs as the standalone inspect script."""

import importlib.machinery
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
from itertools import islice
from pathlib import Path


_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.+\-]{0,63}")
_MODULE = re.compile(r"[a-zA-Z_]\w{0,63}", re.ASCII)
_VERSION = re.compile(r"(?im)^\s*version\s*=\s*([0-9][a-zA-Z0-9.+-]{0,39})\s*$")
_SDK_RELEASE = re.compile(r"(?:cann-)?[0-9][a-zA-Z0-9.+_-]{0,39}", re.I)
_SOC = re.compile(r"Ascend[A-Za-z0-9_-]{1,47}", re.I)
_ARCH = re.compile(r"[a-zA-Z0-9_.-]{1,24}")
_HEALTH = re.compile(r"(?im)^\|\s*\d+\s+([a-zA-Z0-9][a-zA-Z0-9 _.\-]{0,47}?)\s*\|\s*"
                     r"(OK|normal|healthy|warning|alarm|critical|fault|abnormal|unhealthy|unknown|n/a)\s*\|")
_SDK_BASES = ("/usr/local/Ascend", "/opt/Ascend", "/usr/local/ascend", "/opt/ascend")
_VERSION_FILES = ("share/info/runtime/version.info", "runtime/version.info", "compiler/version.info", "opp/version.info", "version.info")
_MAX_JSON_BYTES = 8192


def probe_script():
    """Return the text to pass to a trusted Python interpreter's -c option."""
    return f"_STANDALONE_CHILD = {_child_script()!r}\n" + Path(__file__).read_text(encoding="utf-8")


def _child_script():
    from inspect import getsource

    # Copy only the fixed functions needed by the child. Including the whole
    # probe twice could exceed the Windows process command-line limit.
    return (
        "import importlib.machinery, json, os, platform, re, sys, sysconfig\nfrom pathlib import Path\n"
        f"_SOC = re.compile({_SOC.pattern!r}, {int(_SOC.flags)})\n_SDK_BASES = {_SDK_BASES!r}\n"
        + "\n".join(getsource(func) for func in (_inside, _module_available, _python_facts, _acl_facts, _child_main))
        + "\nprint(json.dumps(_child_main(sys.argv[1:])))\n"
    )


def parse_request(raw):
    if len(raw) > 4096:
        raise ValueError("Request is too long")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) - {"executables", "modules"}:
        raise ValueError("Expected executables and modules")
    fields = []
    for key, limit, pattern in (("executables", 16, _NAME), ("modules", 12, _MODULE)):
        names = value.get(key, [])
        if (not isinstance(names, list) or len(names) > limit
                or not all(isinstance(name, str) and pattern.fullmatch(name) for name in names)):
            raise ValueError(f"Invalid {key} names or count")
        fields.append(tuple(dict.fromkeys(names)))
    return tuple(fields)


def _inside(path, roots):
    """Check the resolved file before reading or launching it."""
    try:
        actual = Path(path).resolve(strict=True)
        return actual if actual.is_file() and any(actual.is_relative_to(root) for root in roots) else None
    except (OSError, RuntimeError, ValueError):
        return None


def _read(path, roots, limit):
    file = _inside(path, roots)
    if file:
        try:
            with file.open("rb") as stream:
                return stream.read(limit)
        except OSError:
            pass
    return b""


def _public_path(path):
    """Avoid exposing home paths or arbitrary user identifiers in the output."""
    # Only callers with known installation locations use this helper.
    path = Path(path)
    try:
        if path.is_relative_to(Path.home().resolve()) or len(str(path)) > 200:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return str(path) if str(path).isprintable() else None


def _system_dirs():
    if os.name == "nt":
        windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        drive = Path(windows.anchor)
        return tuple(Path(item).resolve() for item in (
            windows / "System32", drive / "Program Files", drive / "Program Files (x86)",
            *(item for item in drive.glob("Python*") if re.fullmatch(r"Python[0-9]+", item.name, re.I)),
        ) if Path(item).is_dir())
    return tuple(Path(path).resolve() for path in ("/usr/bin", "/bin", "/usr/local/bin", "/opt/conda/bin") if Path(path).is_dir())


def _python_dirs():
    roots = list(_system_dirs())
    if os.name != "nt":
        for base in (Path("/usr/local"), Path("/opt")):
            for directory in sorted(base.glob("python*"), reverse=True)[:8]:
                location = directory / "bin"
                if re.fullmatch(r"python[._-]?\d[\d.]*", directory.name) and location.is_dir() and location.resolve() == location:
                    roots.append(location)
    return tuple(dict.fromkeys(roots))


def _binary(path, roots):
    actual = _inside(path, roots)
    if not actual:
        return None
    try:
        with actual.open("rb") as handle:
            signature = handle.read(4)
    except OSError:
        return None
    return actual if (signature.startswith(b"MZ") if os.name == "nt" else signature == b"\x7fELF") else None


def _module_available(name):
    paths = sysconfig.get_paths()
    search = [str(value) for key, value in paths.items() if key in {"stdlib", "platstdlib", "purelib", "platlib"}]
    search += [os.path.join(paths["platstdlib"], "lib-dynload"), os.path.join(sys.base_exec_prefix, "DLLs")]
    for finder, args in ((importlib.machinery.BuiltinImporter, (name,)),
                         (importlib.machinery.FrozenImporter, (name,)),
                         (importlib.machinery.PathFinder, (name, search))):
        try:
            if finder.find_spec(*args) is not None:
                return True
        except (ImportError, OSError, ValueError):
            continue
    return False


def _python_facts(modules):
    return {"version": platform.python_version(), **{name: _module_available(name) for name in ("pip", "venv", "ensurepip")},
            "modules": {name: _module_available(name) for name in modules}}


def _safe_env():
    base = {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"}
    if os.name == "nt":
        base.update({key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ})
    return base


def _run(argv, *, timeout=3, env=None):
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=timeout, check=False, env=env or _safe_env())
        if result.returncode == 0 and len(result.stdout) <= 64 * 1024:
            return result.stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return ""


def _python_rows(modules, script):
    roots = _python_dirs()
    paths = []
    current = _binary(sys.executable, roots) if sys.executable else None
    if current and _public_path(current):
        paths.append(current)
    names = ("python.exe", "python3.exe") if os.name == "nt" else ("python3", "python")
    candidates = [*(shutil.which(name) for name in names), *(root / name for root in roots for name in names)]
    for candidate in candidates:
        if candidate and (path := _binary(candidate, roots)) and _public_path(path) and path not in paths:
            paths.append(path)
    rows = []
    for path in paths[:5]:
        if path == current:
            facts = _python_facts(modules)
        else:
            result = _run([str(path), "-I", "-S", "-B", "-c", script, "--interpreter", json.dumps(modules)])
            try:
                facts = json.loads(result)
            except ValueError:
                continue
            if not isinstance(facts, dict) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", str(facts.get("version", ""))):
                continue
            available = facts.get("modules")
            facts = {"version": facts["version"], **{key: facts.get(key) is True for key in ("pip", "venv", "ensurepip")},
                     "modules": {key: isinstance(available, dict) and available.get(key) is True for key in modules}}
        rows.append({"path": _public_path(path), **facts})
    return rows


def _installations(bases, machine):
    seen = set()
    setups = set()
    for base in bases:
        for family in ("ascend-toolkit", "cann"):
            home = base / family
            try:
                if not home.is_dir() or not home.resolve().is_relative_to(base):
                    continue
                releases = [path for path in sorted(home.iterdir(), reverse=True) if _SDK_RELEASE.fullmatch(path.name)]
            except (OSError, RuntimeError, ValueError):
                continue
            for candidate in (home / "latest", home, *releases[:4]):
                try:
                    sdk = candidate.resolve(strict=True)
                except (OSError, RuntimeError, ValueError):
                    continue
                if sdk in seen or not sdk.is_relative_to(base):
                    continue
                setup = _inside(candidate / "set_env.sh", (base,))
                if not setup and candidate.name == "latest":
                    setup = _inside(home / "set_env.sh", (base,))
                install_path = _public_path(setup) if setup else None
                if not install_path or install_path in setups:
                    continue
                roots = (sdk,)
                names = (*_VERSION_FILES, f"{machine}-linux/ascend_toolkit_install.info")
                version = next((match[1] for name in names if (match := _VERSION.search(
                               _read(sdk / name, roots, 16 * 1024).decode("utf-8-sig", errors="replace")))), None)
                seen.add(sdk)
                setups.add(install_path)
                yield sdk, {"set_env": install_path, "version": version, "python_acl": _sdk_has_pyacl(sdk, machine)}


def _sdk_has_pyacl(sdk, machine):
    """Look for installed files inside this SDK without importing pyACL."""
    for root in (sdk, sdk / f"{machine}-linux"):
        for relative in ("pyACL/python/site-packages", "python/site-packages", "python/dist-packages", "lib64"):
            directory = root / relative
            try:
                if not directory.resolve().is_relative_to(sdk):
                    continue
                candidates = (directory / "acl.so", directory / "acl/__init__.py", *directory.glob("acl.*.so"))
            except (OSError, RuntimeError, ValueError):
                continue
            if any(_inside(candidate, (sdk,)) for candidate in candidates):
                return True
    return False


def _driver_dirs(bases):
    return tuple(base / directory for base in bases for directory in
                 ("driver/lib64", "driver/lib64/common", "driver/lib64/driver") if (base / directory).is_dir())


def _acl_facts(lib):
    """Fixed queries in an isolated child. No device selection or computation."""
    import ctypes

    result = {"device_count": None, "soc": None}
    try:
        acl = ctypes.CDLL(lib)
    except OSError:
        return result
    count = ctypes.c_uint32()
    if function := getattr(acl, "aclrtGetDeviceCount", None):
        function.argtypes, function.restype = [ctypes.POINTER(ctypes.c_uint32)], ctypes.c_int
        if function(ctypes.byref(count)) == 0:
            result["device_count"] = count.value
    if function := getattr(acl, "aclrtGetSocName", None):
        function.argtypes, function.restype = [], ctypes.c_char_p
        name = (function() or b"").decode("ascii", errors="replace")
        if _SOC.fullmatch(name):
            result["soc"] = name
    return result


def _ini_arch(sdk, soc, machine):
    if not soc or not _SOC.fullmatch(soc):
        return None
    for directory in (sdk / f"{machine}-linux/data/platform_config", sdk / "data/platform_config",
                      sdk / "compiler/data/platform_config"):
        try:
            if not directory.resolve().is_relative_to(sdk):
                continue
            paths = [entry for entry in directory.iterdir() if entry.suffix.lower() == ".ini"]
        except (OSError, RuntimeError, ValueError):
            continue
        paths.sort(key=lambda item: item.stem.casefold() != soc.casefold())
        for path in paths[:128]:
            raw = _read(path, (sdk,), 48 * 1024).decode("utf-8-sig", errors="replace")
            if not re.search(r"(?m)^\s*SoC_version\s*=\s*" + re.escape(soc) + r"\s*$", raw):
                continue
            found = re.search(r"(?m)^\s*NpuArch\s*=\s*(\S+)\s*$", raw)
            if found and _ARCH.fullmatch(found[1]):
                return found[1]
    return None


def _npu_smi(bases):
    roots = (*_system_dirs(), *(base / "driver/tools" for base in bases))
    command = next((item for candidate in (shutil.which("npu-smi"), *(root / "npu-smi" for root in roots))
                    if candidate and (item := _binary(candidate, roots))), None)
    if not command:
        return None
    pairs = _HEALTH.findall(_run([str(command), "info"], timeout=3))[:16]
    if pairs:
        return {"names": sorted({name for name, _ in pairs}), "health": sorted({health.upper() for _, health in pairs})}
    return None


def _cann(machine, python, script):
    result = {"installations": [], "device_count": None, "soc": None, "npu_arch": None,
              "tools": {name: bool(shutil.which(name)) for name in ("cmake", "bisheng", "ccec", "npu-smi")}, "npu_smi": None}
    if sys.platform != "linux" or not re.fullmatch(r"[A-Za-z0-9_]{1,24}", machine):
        return result
    bases = tuple(Path(base) for base in _SDK_BASES if Path(base).is_dir() and Path(base).resolve() == Path(base))
    installations = list(islice(_installations(bases, machine), 4))
    result["installations"] = [item for _, item in installations]
    for sdk, _ in installations:
        for name in ("bisheng", "ccec"):
            result["tools"][name] |= any(_inside(sdk / relative / name, (sdk,)) is not None for relative in
                                         ("bin", "compiler/bin", "compiler/ccec_compiler/bin", f"{machine}-linux/bin"))
        libdirs = (sdk / "lib64", sdk / "runtime/lib64", sdk / f"{machine}-linux/lib64", *_driver_dirs(bases))
        library = next((path for directory in libdirs if (path := _inside(directory / "libascendcl.so", (sdk,)))), None)
        if not library or not python or (result["soc"] and result["device_count"] is not None):
            continue
        env = _safe_env()
        env["LD_LIBRARY_PATH"] = os.pathsep.join(str(path) for path in libdirs
                                                 if path.is_dir() and any(path.resolve().is_relative_to(root) for root in bases))
        for key in ("ASCEND_RT_VISIBLE_DEVICES", "ASCEND_VISIBLE_DEVICES"):
            if key in os.environ:
                env[key] = os.environ[key]
        try:
            raw = _run([python, "-I", "-S", "-B", "-c", script, "--acl", str(library)], env=env)
            # The runtime may write diagnostic lines. Use only the fixture JSON result at the end.
            identity = json.loads(raw.splitlines()[-1])
        except (IndexError, ValueError):
            continue
        if not isinstance(identity, dict):
            continue
        count, soc = identity.get("device_count"), identity.get("soc")
        count = count if type(count) is int and 0 <= count <= 4096 else None
        soc = soc if isinstance(soc, str) and _SOC.fullmatch(soc) else None
        if ((count is not None) + bool(soc)) > ((result["device_count"] is not None) + bool(result["soc"])):
            result.update(device_count=count, soc=soc)
    if result["soc"]:
        for sdk, entry in installations:
            entry["npu_arch"] = _ini_arch(sdk, result["soc"], machine)
        architectures = {entry["npu_arch"] for _, entry in installations}
        if len(architectures) == 1:
            result["npu_arch"] = architectures.pop()
    result["npu_smi"] = _npu_smi(bases)
    return result


def inspect_host(executables, modules, script):
    machine = platform.machine()
    if not machine and os.name == "nt":
        machine = (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE")
                   or sysconfig.get_platform().partition("-")[2] or "x86")
    if not re.fullmatch(r"[a-zA-Z0-9_.\-]{1,24}", machine):
        machine = ""
    interpreters = _python_rows(modules, script)
    return {"platform": platform.system(), "machine": machine, "executables": {name: bool(shutil.which(name)) for name in executables},
            "interpreters": interpreters, "cann": _cann(machine, interpreters[0]["path"] if interpreters else None, script)}


def _child_main(args):
    if len(args) == 2 and args[0] == "--interpreter":
        return _python_facts(json.loads(args[1]))
    if len(args) == 2 and args[0] == "--acl":
        # The parent passes only a fixed, checked library path. Recheck the boundary in the child.
        lib = _inside(args[1], tuple(Path(path) for path in _SDK_BASES))
        return _acl_facts(str(lib)) if lib and lib.name.startswith("libascendcl.so") else {}
    return {}


def _main(args):
    if len(args) != 1:
        raise ValueError("Supply one JSON object")
    executables, modules = parse_request(args[0])
    script = globals().get("_STANDALONE_CHILD") or _child_script()
    return inspect_host(executables, modules, script)


if __name__ == "__main__":
    try:
        result = _main(sys.argv[1:])
        wire = json.dumps(result, ensure_ascii=True, separators=(",", ":"))
        print(wire if len(wire) <= _MAX_JSON_BYTES else '{"error":"output_limit"}')
    except (OSError, RuntimeError, TypeError, ValueError):
        print('{"error":"inspection_unavailable"}')
