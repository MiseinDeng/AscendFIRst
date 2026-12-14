"""Prepare an approved, isolated Python environment beside a project snapshot."""

import json
import os
import re
import subprocess
import sys
import sysconfig
import venv
from email.parser import BytesHeaderParser
from importlib import metadata
from pathlib import Path
from zipfile import BadZipFile, ZipFile


_NAME = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?", re.IGNORECASE | re.ASCII)
_FILE_SUFFIXES = (".whl", ".zip", ".tar", ".tgz", ".gz", ".bz2", ".xz", ".py", ".exe", ".txt")
_VERSION = re.compile(
    r"v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre>a|b|rc|alpha|beta|c|pre|preview)[-_.]?(?P<pre_n>[0-9]+)?)?"
    r"(?:(?:-(?P<post_num>[0-9]+))|"
    r"(?:[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_n>[0-9]+)?))?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?",
    re.IGNORECASE | re.ASCII,
)
_PRE = {"alpha": "a", "beta": "b", "c": "rc", "pre": "rc", "preview": "rc"}
_PYTHON = "Scripts/python.exe" if os.name == "nt" else "bin/python"
_WHEEL_TARGET = """
import json
import platform
from pip._vendor.packaging.tags import interpreter_name, sys_tags

tags = list(sys_tags())
platforms = list(dict.fromkeys(tag.platform for tag in tags if tag.platform != "any"))
print(json.dumps({
    "python": platform.python_version(),
    "implementation": interpreter_name(),
    "abi": tags[0].abi,
    "platforms": platforms[:48] or ["any"],
}))
"""
_OFFLINE_PIP = """
import runpy
import sys

def deny_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
        raise OSError("Network access is disabled for offline wheel installs.")

sys.addaudithook(deny_network)
runpy.run_module("pip", run_name="__main__", alter_sys=True)
"""
_INSTALL_TIMEOUT = 35
_ACCESS_DENIED = re.compile(
    r'\b(?:401|403|407)\s+(?:client error|error|unauthorized|forbidden|proxy authentication required)\b'
    r'|\bhttp/\d(?:\.\d)?["\']?\s+(?:401|403|407)\b'
    r'|\b(?:http error|status code:)\s*(?:401|403|407)\b'
)
_ATTEMPT_ERRORS = {
    "index_access_denied": "The package index or proxy denied access.",
    "tls_verification_failed": "The secure connection to the package index failed verification or negotiation.",
    "network_unavailable": "Could not reach the package index.",
    "no_compatible_wheel": "The source did not offer a compatible wheel.",
    "dependency_conflict": "The approved dependencies could not be resolved together.",
    "invalid_requirements": "The package requirements failed validation.",
    "venv_unavailable": "Could not prepare an isolated environment with venv and ensurepip.",
    "verification_failed": "Packages could not be verified after environment preparation.",
    "install_failed": "Could not install the approved wheels.",
    "install_timeout": "The installation exceeded its time limit without a confirmed connectivity error.",
    "download_failed": "Could not download compatible wheels on the client.",
    "download_timeout": "The client wheel download exceeded its time limit.",
    "cancelled": "The client wheel download was cancelled.",
    "cleanup_unknown": "The client wheel download process could not be confirmed stopped.",
}


def _name(value):
    return re.sub(r"[-_.]+", "-", value).lower()


def _version(value):
    match = _VERSION.fullmatch(value)
    if not match:
        return None
    epoch, release, pre, pre_n, post_num, post, post_n, dev, dev_n, local = match.groups()
    parts = [str(int(part)) for part in release.split(".")]
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    public = (f"{int(epoch)}!" if epoch and int(epoch) else "") + ".".join(parts)
    if pre:
        public += _PRE.get(pre.lower(), pre.lower()) + str(int(pre_n or 0))
    if post or post_num:
        public += f".post{int(post_num or post_n or 0)}"
    if dev:
        public += f".dev{int(dev_n or 0)}"
    if local:
        local = ".".join(
            str(int(part)) if part.isdecimal() else part.lower() for part in re.split(r"[-_.]", local)
        )
    return public + ("+" + local if local else "")


def validate_packages(items):
    """Normalize distribution names and deduplicate identical supported requirements."""
    if not isinstance(items, list):
        raise ValueError("Packages must be a JSON list of distribution names or exact versions.")
    requirements = {}
    for index, item in enumerate(items, 1):
        if not isinstance(item, str) or len(item) > 256:
            raise ValueError(f"Invalid package requirement at position {index}.")
        name, separator, pin = item.partition("==")
        if not _NAME.fullmatch(name) or name.lower().endswith(_FILE_SUFFIXES):
            raise ValueError(f"Invalid distribution name at position {index}.")
        normalized = _name(name)
        version = _version(pin) if separator else ""
        if version is None:
            raise ValueError(f"Invalid exact version at position {index}.")
        if normalized in requirements and requirements[normalized] != version:
            raise ValueError(f"Conflicting requirements for {normalized}.")
        requirements[normalized] = version
    return [f"{name}=={pin}" if pin else name for name, pin in requirements.items()]


def _installed(paths, names):
    versions = {}
    for distribution in metadata.distributions(path=paths):
        raw_name = distribution.metadata.get("Name")
        if raw_name and _name(raw_name) in names:
            name = _name(raw_name)
            version = distribution.version
            if name not in versions and version and len(version) <= 256 and _version(version):
                versions[name] = version
    return versions


def _satisfies(version, pin):
    if version is None:
        return False
    if not pin:
        return True
    observed = _version(version)
    return (observed if "+" in pin else observed.partition("+")[0]) == pin


def _venv_paths(destination, python, env):
    venv.EnvBuilder(system_site_packages=True, with_pip=True).create(destination)
    command = (
        "import json, sys, sysconfig; "
        "print(json.dumps([sysconfig.get_path('purelib'), sysconfig.get_path('platlib'), sys.path]))"
    )
    output = subprocess.check_output(
        [python, "-I", "-B", "-c", command], env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    purelib, platlib, paths = json.loads(output)
    local = list(dict.fromkeys((purelib, platlib)))
    inherited = []
    if sys.prefix != sys.base_prefix:
        inherited = list(dict.fromkeys(sysconfig.get_path(key) for key in ("purelib", "platlib")))
        inherited = [
            entry for entry in inherited
            if Path(entry).is_dir() and "\r" not in entry and "\n" not in entry
        ]
        if inherited:
            # A nested venv normally sees the base installation's packages only.
            (Path(purelib) / "_ascendfirst_base.pth").write_text(
                "\n".join(inherited) + "\n", encoding="locale" if sys.version_info < (3, 13) else "utf-8",
            )
    return local, inherited + [entry for entry in paths if entry not in local]


def _pip_environment():
    # Keep OS process settings, but drop inherited pip, proxy, and credential variables.
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    return dict(env, PIP_CONFIG_FILE=os.devnull, NETRC=os.devnull)


def _wheel_target(python, env):
    output = subprocess.check_output(
        [python, "-I", "-B", "-c", _WHEEL_TARGET], env=env,
        stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
    )
    return json.loads(output)


def _install_wheels(python, env, packages, wheelhouse):
    index = ["--no-index", "--find-links", str(wheelhouse)] if wheelhouse is not None else [
        "--index-url", "https://pypi.org/simple",
    ]
    # --no-index alone does not block direct URLs in a wheel's dependencies.
    entry = ["-m", "pip"] if wheelhouse is None else ["-c", _OFFLINE_PIP]
    # pip reports index connection failures at debug level, even when no candidate is found.
    verbosity = ["-vv"] if wheelhouse is None else []
    command = [
        python, "-I", "-B", *entry,
        "--isolated", "--no-input", "--disable-pip-version-check", "--no-cache-dir",
        "--retries", "0", "--timeout", "5", *verbosity,
        "install", "--only-binary=:all:", "--progress-bar", "off", *index, *packages,
    ]
    return subprocess.run(
        command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=_INSTALL_TIMEOUT, check=False,
    )


def _install_category(output):
    output = (output.decode("utf-8", errors="replace") if isinstance(output, bytes) else (output or "")).lower()
    if any(signal in output for signal in (
        "certificate verify failed", "certificate_verify_failed", "sslerror", "[ssl:",
        "ssl handshake", "tls handshake", "certificateverificationerror", "tlsv1_alert",
        "certificate verification failed", "certificate has expired", "self-signed certificate",
    )):
        return "tls_verification_failed"
    if _ACCESS_DENIED.search(output):
        return "index_access_denied"
    if any(signal in output for signal in (
        "failed to establish a new connection", "connection refused", "connection reset by peer",
        "network is unreachable", "temporary failure in name resolution", "name or service not known",
        "getaddrinfo failed", "nameresolutionerror", "no route to host", "connection timed out", "connecttimeout",
        "read timed out", "readtimeout",
    )):
        return "network_unavailable"
    if "resolutionimpossible" in output or "conflicting dependencies" in output:
        return "dependency_conflict"
    if "no matching distribution" in output or "could not find a version" in output:
        return "no_compatible_wheel"
    return "install_failed"


def dependency_attempt(source, step, status, category=None):
    """Use only fixed diagnostics, never subprocess text, in attempt summaries."""
    attempt = {"source": source, "step": step, "status": status}
    if status == "failed":
        category = category if isinstance(category, str) and category in _ATTEMPT_ERRORS else "install_failed"
        attempt.update(category=category, error=_ATTEMPT_ERRORS[category])
    return attempt


def _has_direct_dependency(wheelhouse):
    for path in wheelhouse.glob("*.whl"):
        try:
            with ZipFile(path) as wheel:
                for name in wheel.namelist():
                    if name.endswith(".dist-info/METADATA"):
                        with wheel.open(name) as record:
                            headers = BytesHeaderParser().parse(record)
                        if any("@" in item.partition(";")[0] for item in headers.get_all("Requires-Dist", [])):
                            return True
        except BadZipFile:
            # pip will report unusable distributions if it selects this archive.
            continue
    return False


def _install_failure(packages, source, category, wheel_target, detail=None):
    receipt = _failed("install", packages, detail or f"{_ATTEMPT_ERRORS[category]} Attempted source {source}.",
                      source=source, category=category)
    if wheel_target is not None:
        receipt["wheel_target"] = wheel_target
    return receipt


def _ready(python, versions, local, source):
    return {
        "status": "ready",
        "python": python,
        "packages": [
            {"name": name, "version": version, "source": source if name in local else "existing"}
            for name, version in versions.items()
        ],
    }


def _failed(step, packages, error, *, source="input", category=None):
    category = category or {"validate": "invalid_requirements", "create_venv": "venv_unavailable",
                            "verify": "verification_failed"}.get(step, "install_failed")
    return {"status": "failed", "step": step, "packages": packages, "error": error, "category": category,
            "attempts": [dependency_attempt(source, step, "failed", category)]}


def _unsatisfied(requested, versions):
    return [
        item for name, item in requested.items()
        if not _satisfies(versions.get(name), item.partition("==")[2])
    ]


def _prepare(packages, *, staged=False):
    requested = {item.partition("==")[0]: item for item in packages}
    versions = _installed(sys.path, requested) if requested else {}
    missing = _unsatisfied(requested, versions)
    snapshot = Path("source")
    project_wheels = snapshot / "wheelhouse"
    has_project_wheels = os.path.lexists(project_wheels)
    source = "staged_pypi" if staged else "wheelhouse" if has_project_wheels else "pypi"
    if staged and has_project_wheels:
        return _failed("install", missing, "The source snapshot's wheelhouse takes precedence over staged wheels.", source=source)
    if not missing:
        return _ready(None, {name: versions[name] for name in requested}, {}, "existing")

    destination = "staged-venv" if staged else "venv"
    if not snapshot.is_dir() or os.path.lexists(destination):
        return _failed("create_venv", missing, "Expected a source snapshot beside a fresh venv destination.", source=source)
    wheelhouse = Path("incoming-wheels") if staged else project_wheels if has_project_wheels else None
    if wheelhouse is not None and (
        not wheelhouse.is_dir() or wheelhouse.resolve().parent != wheelhouse.parent.resolve()
    ):
        return _failed("install", missing, f"Expected a local wheel directory for {source}.", source=source)
    if wheelhouse is not None and _has_direct_dependency(wheelhouse):
        return _install_failure(missing, source, "install_failed", None, "An offline wheel requested a direct URL dependency.")

    python = f"{destination}/{_PYTHON}"
    env = _pip_environment()
    try:
        local, inherited = _venv_paths(destination, python, env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return _failed("create_venv", missing, "Could not create a new venv with offline ensurepip.", source=source)
    wheel_target = None
    if wheelhouse is None:
        try:
            wheel_target = _wheel_target(python, env)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    try:
        installation = _install_wheels(python, env, packages, wheelhouse)
    except subprocess.TimeoutExpired as error:
        category = _install_category(error.output)
        return _install_failure(missing, source, "install_timeout" if category == "install_failed" else category, wheel_target)
    except OSError:
        return _install_failure(missing, source, "install_failed", wheel_target, "Could not start pip in the venv.")
    if installation.returncode:
        detail = None
        if b"network access is disabled for offline wheel installs" in installation.stdout.lower():
            detail = "A dependency requested a network resource during offline installation."
        return _install_failure(missing, source, _install_category(installation.stdout), wheel_target, detail)

    local_versions = _installed(local, requested)
    inherited_versions = _installed(inherited, requested)
    versions = {name: local_versions.get(name, inherited_versions.get(name)) for name in requested}
    unresolved = _unsatisfied(requested, versions)
    if unresolved:
        return _failed("verify", unresolved, "Requested distributions were missing or had unexpected versions after install.", source=source)
    return _ready(python, versions, local_versions, source)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if len(argv) not in (1, 2) or (len(argv) == 2 and argv[1] != "--staged-wheels"):
            raise ValueError("Pass one JSON list of approved package requirements, optionally followed by --staged-wheels.")
        try:
            items = json.loads(argv[0])
        except (ValueError, RecursionError):
            raise ValueError("Could not read the JSON package list.") from None
        packages = validate_packages(items)
    except ValueError as exc:
        print(json.dumps(_failed("validate", [], str(exc))))
        return 2
    try:
        result = _prepare(packages, staged=len(argv) == 2)
    except (OSError, ValueError):
        result = _failed("verify", packages, "Could not read installed distribution metadata.")
    print(json.dumps(result))
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
