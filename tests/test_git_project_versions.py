"""Exercise workspace versioning against real repositories and ordinary folders."""

import io
import json
import os
import subprocess
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ascendfirst.delivery import candidate_zip
from ascendfirst.version_merge import find_git

if __package__:
    from . import test_autonomous_work as jobs
else:
    import test_autonomous_work as jobs


class GitProjectVersions(unittest.TestCase):
    # Share the Runtime and scripted model fixture without inheriting its test cases.
    setUp = jobs.AutonomousWork.setUp
    open = jobs.AutonomousWork.open
    respond = jobs.AutonomousWork.respond
    submit = jobs.AutonomousWork.submit
    wait = jobs.AutonomousWork.wait

    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        result = subprocess.run(
            [self.git_executable, "--no-optional-locks", "-c", "user.name=Version Test", "-c",
             "user.email=versions@example.invalid", "-c", "core.autocrlf=false", "-c",
             "init.defaultBranch=fixture", *args],
            cwd=self.root, env=env, check=True, capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout

    def init_git(self, *, separate=False, commit=True):
        self.git_executable = find_git()
        if self.git_executable is None:
            self.skipTest("Git executable is unavailable")
        gitdir = self.home / "git-metadata" if separate else self.root / ".git"
        flags = [f"--separate-git-dir={gitdir}"] if separate else []
        self.git("init", "-q", "--template=", *flags)
        self.git("add", "--", "ascendfirst.json", "variant", "verify.py")
        if commit:
            self.git("commit", "-qm", "Archived version")
        return gitdir

    @staticmethod
    def files(root, *, exclude_git=False):
        contents = {}
        for path in root.rglob("*"):
            relative = path.relative_to(root)
            if path.is_file() and (not exclude_git or ".git" not in relative.parts):
                contents[relative.as_posix()] = path.read_bytes()
        return contents

    def assert_no_git(self, paths):
        self.assertTrue(all(".git" not in Path(name).parts for name in paths), paths)

    def recorded_project(self, *, metadata, gitdir=None, improve=False, extra=None):
        project_files = self.files(self.root, exclude_git=True)
        repository = self.files(gitdir) if gitdir else {}
        marker = self.root / ".git"
        marker_content = marker.read_bytes() if marker.is_file() else None

        def script(facts, messages, role, scope):
            if role == "ticket_coder":
                return jobs.tools(jobs.write(70), ("run_eval", {}), jobs.finish("Measured"))
            if improve and "returns" not in facts:
                return jobs.tools(jobs.delegate("Improve variant"), jobs.finish("Dispatched"))
            return jobs.tools(jobs.finish("Reviewed", wait_for="Additional evidence"))

        self.submit(script)
        detail = self.wait()
        baseline = self.app.store.run(detail["baseline_run_id"])
        saved = self.app.store.one(
            "SELECT * FROM source_versions WHERE ticket_id=? AND id=?",
            (self.ticket, baseline["manifest"]["version_id"]),
        )
        self.assertEqual(saved["kind"], "baseline")
        self.assertEqual(json.loads(saved["metadata"]), metadata)
        approved = {"variant": project_files["variant"], **(extra or {})}
        self.assertEqual(self.version_files(saved), approved)
        self.assert_no_git(baseline["manifest"]["source"])
        self.assertEqual(self.files(Path(baseline["source_dir"])), project_files)
        frozen = self.home / "state" / "tickets" / self.ticket / "baseline"
        self.assertEqual(self.files(frozen), project_files)
        with zipfile.ZipFile(io.BytesIO(candidate_zip(self.app.store, baseline))) as archive:
            self.assert_no_git(archive.namelist())
            for name, content in project_files.items():
                self.assertEqual(archive.read(f"source/{name}"), content)

        if improve:
            winner = self.app.store.run(detail["champion_run_id"])
            self.assertNotEqual(winner["id"], baseline["id"])
            shortlisted = self.app.store.one(
                "SELECT * FROM source_versions WHERE ticket_id=? AND id=?",
                (self.ticket, winner["manifest"]["version_id"]),
            )
            self.assertEqual(self.version_files(shortlisted), {**approved, "variant": b"70"})
            work_id = shortlisted["work_id"]
            draft = frozen.parent / "work" / work_id / "draft"
            self.assertEqual(self.files(draft), {**project_files, "variant": b"70"})
            self.assertEqual(self.files(Path(winner["source_dir"])), {**project_files, "variant": b"70"})
            receipt = detail["last_delivery"]
            self.assertEqual(receipt["run_id"], winner["id"])
            payload = self.app.evaluator.export_delivery_zip(self.ticket, receipt["id"])
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                self.assert_no_git(archive.namelist())
                for name, content in {**project_files, "variant": b"70"}.items():
                    self.assertEqual(archive.read(f"source/{name}"), content)

        self.assertEqual(self.files(self.root, exclude_git=True), project_files)
        if gitdir:
            self.assertEqual(self.files(gitdir), repository)
        if marker_content is not None:
            self.assertEqual(marker.read_bytes(), marker_content)
        elif gitdir is None:
            self.assertFalse(marker.exists())

    def version_files(self, row):
        return {path: self.app.store.read_object(obj["hash"]) for path, obj in json.loads(row["files"]).items()}

    def test_ordinary_project_needs_no_git(self):
        with patch("ascendfirst.source_versions.find_git") as lookup:
            self.recorded_project(metadata={})
        lookup.assert_not_called()

    def test_committed_git_directory(self):
        gitdir = self.init_git()
        self.assertTrue((self.root / ".git").is_dir())
        head = self.git("rev-parse", "HEAD").strip().decode("ascii")
        self.recorded_project(metadata={"git": {"head": head}}, gitdir=gitdir)
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_separate_git_directory_with_git_file(self):
        gitdir = self.init_git(separate=True)
        self.assertTrue((self.root / ".git").is_file())
        head = self.git("rev-parse", "HEAD").strip().decode("ascii")
        self.recorded_project(metadata={"git": {"head": head}}, gitdir=gitdir)
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_repository_before_first_commit(self):
        gitdir = self.init_git(commit=False)
        self.recorded_project(metadata={"git": {"head": None}}, gitdir=gitdir)

    def test_git_unavailable_still_records_current_files(self):
        gitdir = self.root / ".git"
        gitdir.mkdir()
        (gitdir / "HEAD").write_bytes(b"ref: refs/heads/fixture\n")
        (gitdir / "index").write_bytes(b"mock index")
        with patch("ascendfirst.source_versions.find_git", return_value=None) as lookup:
            self.recorded_project(metadata={"git": {"head": None}}, gitdir=gitdir)
        lookup.assert_called_once()

    def test_dirty_git_project_uses_authorized_working_files(self):
        config = json.loads((self.root / "ascendfirst.json").read_text(encoding="utf-8"))
        config["writable"].append("untracked.c")
        self.project = self.app.save_contract(self.root, config)["project"]["id"]
        gitdir = self.init_git()
        (self.root / "variant").write_bytes(b"95")
        self.git("add", "--", "variant")
        (self.root / "variant").write_bytes(b"90")
        untracked = b"Authorized file absent from the index.\n"
        (self.root / "untracked.c").write_bytes(untracked)
        head = self.git("rev-parse", "HEAD").strip().decode("ascii")
        self.assertEqual(self.git("show", "HEAD:variant"), b"100")
        self.assertEqual(self.git("show", ":variant"), b"95")
        status = self.git("status", "--porcelain", "-z")
        self.assertEqual(status, b"MM variant\0?? untracked.c\0")
        self.recorded_project(metadata={"git": {"head": head}}, gitdir=gitdir, improve=True,
                              extra={"untracked.c": untracked})
        self.assertEqual(self.git("status", "--porcelain", "-z"), status)


if __name__ == "__main__":
    unittest.main()
