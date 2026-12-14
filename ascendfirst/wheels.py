"""Stage wheels for an offline SSH worker without installing anything on the client."""

import hashlib
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path

from .prepare_env import _install_category, dependency_attempt, validate_packages


def download_command(packages, target):
    # The target supplies interpreter compatibility tags only. Never use it to
    # select requirements, an index, executable, download path or pip options.
    if not isinstance(target, dict):
        raise ValueError("Missing wheel compatibility information")
    version, impl, abi, platforms = (target.get(k) for k in ("python", "implementation", "abi", "platforms"))
    if (not isinstance(platforms, list) or not 1 <= len(platforms) <= 48
            or not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,3}){1,2}", version)
            or not all(isinstance(token, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.]{0,95}", token)
                       for token in (impl, abi, *platforms))):
        raise ValueError("Invalid wheel compatibility information")
    return [sys.executable, "-I", "-B", "-m", "pip", "--isolated", "--no-input", "--no-cache-dir",
            "--disable-pip-version-check", "--retries", "1", "--timeout", "15", "-vv",
            "download", "--only-binary=:all:", "--index-url", "https://pypi.org/simple",
            "--python-version", version, "--implementation", impl, "--abi", abi,
            *[arg for tag in platforms for arg in ("--platform", tag)], *validate_packages(packages)]


def stage(packages, target, download, send):
    """Resolve the approved set locally. The worker must resolve and verify it again offline."""
    command = download_command(packages, target)
    keep = {"PATH", "SYSTEMROOT", "COMSPEC", "WINDIR", "TMP", "TEMP", "TMPDIR", "LC_ALL", "LANG"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keep}
    env.update(PIP_CONFIG_FILE=os.devnull, NETRC=os.devnull)
    with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryFile() as stream:
        def failed(category):
            return {"wheels": [], "attempt": dependency_attempt("client_pypi", "download", "failed", category)}

        try:
            result = download(command, directory, env)
        except OSError:
            return failed("download_failed")
        for field, category in (("cleanup_error", "cleanup_unknown"), ("cancelled", "cancelled"), ("timed_out", "download_timeout")):
            if result.get(field):
                return failed(category)
        if result["exit_code"] != 0:
            output = "\n".join(value for field in ("stdout", "stderr") if isinstance(value := result.get(field), str))
            category = _install_category(output)
            return failed("download_failed" if category == "install_failed" else category)
        hashes = []
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for path in sorted(Path(directory).iterdir()):
                if (not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1
                        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.+!-]*\.whl", path.name)):
                    raise ValueError("Expected only ordinary wheel files in the download directory")
                with path.open("rb") as handle:
                    h = hashlib.sha256()
                    for block in iter(lambda: handle.read(1024 * 1024), b""):
                        h.update(block)
                    hashes.append({"name": path.name, "sha256": h.hexdigest()})
                    handle.seek(0)
                    entry = tarfile.TarInfo("incoming-wheels/" + path.name)
                    entry.size = path.stat().st_size
                    archive.addfile(entry, handle)
        if not hashes:
            return failed("download_failed")
        stream.seek(0)
        send(stream)
        return {"wheels": hashes, "attempt": dependency_attempt("client_pypi", "download", "ready")}
