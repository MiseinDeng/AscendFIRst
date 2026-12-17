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
__init__ actions agent briefing budget calculation chat_activity chat_edits chat_files chat_output chat_quotes chat_trace cli coder consult context continuation
codex_cli codex_work codex_draft codex_assist_draft
delivery environments environment_methods eval evidence feedback history inspect_host instructions knowledge launch
launcher_artifacts measurements memory metric_track objectives official_docs official_handoff prepare_env probe_status provider_accounts provider_sse providers question_review questions
runtime sdk_headers search server session_compact skill_drafts source_versions
ssh_lifecycle stages store terminal terminal_sessions tickets version_merge web_page web_search web_transport wheels
work work_activity work_agent work_execution work_environment work_progress workboard
workspace_targets workspace_tools
""".split()
OPTIONAL_MODULES = {"vscode", "profile_evidence", "precision_evidence", "knowledge_mcp", "devkit"}
FILES = [
    "workspace.py", "cli.py", "LICENSE", "NOTICE", "UPSTREAM.md", "docs/knowledge-mcp.md", "docs/work-versions.md",
    "frontend/THIRD-PARTY-NOTICES.txt", "web/index.html", "web/app.js", "web/style.css",
    *(f"ascendfirst/{name}.py" for name in MODULES),
    "examples/skills/remote-execution/SKILL.md",
    *(f"ascendfirst/operator_skills/ascendc-{area}/SKILL.md"
      for area in ("design", "correctness", "runtime-debug", "performance", "integration", "migration")),
    "ascendfirst/operator_skills/ascendc-design/references/tiling-and-dataflow.md",
    "ascendfirst/operator_skills/ascendc-performance/references/performance-evidence.md",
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
    unexpected = (actual ^ set(MODULES)) - OPTIONAL_MODULES
    if unexpected:
        raise ValueError(f"Review module list before packaging: {sorted(unexpected)}")
    content = {path: read(path) for path in FILES}
    for name in sorted(OPTIONAL_MODULES & actual):
        path = f"ascendfirst/{name}.py"
        content[path] = read(path)
    content["README.md"] = read("tools/posix/README.md")
    return content


def entries(common, launcher, script, *, manifest="SHA256SUMS"):
    files = {**common, launcher: script}
    files[manifest] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items())
    ).encode()
    for name, data in sorted(files.items()):
        yield f"AscendFIRst/{name}", data, 0o755 if name == launcher else 0o644


def write_zip(path, common, launcher, script, *, manifest="SHA256SUMS"):
    with zipfile.ZipFile(path, "x") as archive:
        for name, data, mode in entries(common, launcher, script, manifest=manifest):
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
    script = read("tools/posix/start.sh").replace(b"\r\n", b"\n")
    if windows:
        launcher = "AscendFIRst.exe"
        binary = ROOT / launcher
        if binary.is_symlink() or not binary.is_file():
            raise ValueError("Build the Windows launcher with tools/windows/build_launcher.py first")
        data = binary.read_bytes()
        if not data.startswith(b"MZ") or b"AscendFIRst.TrayBReverse" not in data:
            raise ValueError("Invalid AscendFIRst Windows launcher")
        resources = {f"resources/{name}": content for name, content in common.items() if name != "README.md"}
        resources["README.md"] = read("tools/windows/README.md")
        write_zip(win, resources, launcher, data, manifest="resources/SHA256SUMS")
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
