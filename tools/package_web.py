"""Build portable loopback Web packages from a clean allowlist."""

import argparse
import gzip
import hashlib
import io
import re
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = """
__init__ actions agent briefing budget calculation cli coder context continuation
delivery environments eval evidence feedback history inspect_host knowledge memory
objectives official_docs prepare_env providers runtime sdk_headers search server
stages store tickets vscode wheels workspace_targets workspace_tools
""".split()
FILES = [
    "workspace.py", "cli.py", "LICENSE", "NOTICE", "UPSTREAM.md",
    "frontend/THIRD-PARTY-NOTICES.txt", "web/index.html", "web/app.js", "web/style.css",
    *(f"ascendfirst/{name}.py" for name in MODULES),
    *(f"examples/vector_add/{name}" for name in ("ascendfirst.json", "vector_add.py", "measure.py")),
]


def read(relative):
    path = ROOT / relative
    if path.is_symlink() or not path.resolve(strict=True).is_relative_to(ROOT):
        raise ValueError(f"Invalid source: {relative}")
    data = path.read_bytes()
    if re.search(r"(?i)(?:[a-z]:[\\/]Users[\\/]|/Users/[^/\s]+/|sk-[\w-]{24,}|"
                 r"-----BEGIN (?:\w+ )?PRIVATE KEY-----|[\w.-]+\.atomgit\.\d+)", data.decode("utf-8")):
        raise ValueError(f"Check possible private content in {relative}")
    return data


def payload():
    actual = {path.stem for path in (ROOT / "ascendfirst").glob("*.py")}
    if actual != set(MODULES):
        raise ValueError(f"Review module list before packaging: {sorted(actual ^ set(MODULES))}")
    content = {path: read(path) for path in FILES}
    content["README.md"] = read("tools/posix/README.md")
    return content


def entries(common, launcher, script):
    files = {**common, launcher: script}
    files["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items())
    ).encode()
    for name, data in sorted(files.items()):
        yield f"AscendFIRst/{name}", data, 0o755 if name == launcher else 0o644


def write_zip(path, common, launcher, script):
    with zipfile.ZipFile(path, "x") as archive:
        for name, data, mode in entries(common, launcher, script):
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = (0o100000 | mode) << 16
            archive.writestr(info, data, zipfile.ZIP_DEFLATED)


def build(output, label, *, windows=False):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", label):
        raise ValueError("Invalid release label")
    output.mkdir(parents=True, exist_ok=True)
    mac = output / f"AscendFIRst-Web-macOS-{label}.zip"
    linux = output / f"AscendFIRst-Web-Linux-{label}.tar.gz"
    win = output / f"AscendFIRst-Web-Windows-{label}.zip"
    packages = (mac, linux, win) if windows else (mac, linux)
    if any(path.exists() for path in packages):
        raise FileExistsError("Choose a new label or output directory")
    common = payload()
    script = read("start.sh").replace(b"\r\n", b"\n")
    if windows:
        launcher = "打开AscendFIRst.cmd"
        batch = read(launcher).replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        write_zip(win, common, launcher, batch)
    write_zip(mac, common, "AscendFIRst.command", script)
    with linux.open("xb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as stream:
        with tarfile.open(fileobj=stream, mode="w") as archive:
            for name, data, mode in entries(common, "start.sh", script):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = mode
                archive.addfile(info, io.BytesIO(data))
    for path in packages:
        print(hashlib.sha256(path.read_bytes()).hexdigest(), path.name)
    return packages


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--label", default="local")
    args = parser.parse_args()
    build(args.output, args.label, windows=True)
