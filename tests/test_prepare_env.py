import base64
import hashlib
import io
import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
import venv
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from ascendfirst import prepare_env
from ascendfirst.prepare_env import validate_packages


SCRIPT = Path(__file__).resolve().parents[1] / "ascendfirst" / "prepare_env.py"
VENV_PYTHON = "venv/Scripts/python.exe" if os.name == "nt" else "venv/bin/python"
STAGED_PYTHON = "staged-" + VENV_PYTHON


def _wheel(path, name, version, code, requires=()):
    module = name.replace("-", "_")
    stem = f"{module}-{version}"
    dist_info = f"{stem}.dist-info"
    files = {
        f"{module}.py": code,
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
            + "".join(f"Requires-Dist: {requirement}\n" for requirement in requires)
        ),
        f"{dist_info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    records = []
    with ZipFile(path / f"{stem}-py3-none-any.whl", "w") as archive:
        for filename, content in files.items():
            data = content.encode()
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            records.append(f"{filename},sha256={digest},{len(data)}")
            archive.writestr(filename, data)
        archive.writestr(f"{dist_info}/RECORD", "\n".join([*records, f"{dist_info}/RECORD,,"]) + "\n")


class PrepareEnvironmentTest(unittest.TestCase):
    def setUp(self):
        cleanup = tempfile.TemporaryDirectory(prefix="ascendfirst wheel test ")
        self.addCleanup(cleanup.cleanup)
        self.root = Path(cleanup.name)
        self.wheels = self.root / "source" / "wheelhouse"
        self.wheels.mkdir(parents=True)

    def run_prepare(self, packages, *, python=sys.executable, env=None, staged=False):
        extra_args = ["--staged-wheels"] if staged else []
        result = subprocess.run(
            [str(python), "-I", "-B", str(SCRIPT), json.dumps(packages), *extra_args],
            cwd=self.root, env=env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(len(result.stdout.splitlines()), 1, result)
        self.assertEqual(result.stderr, "")
        self.assertNotIn(str(self.root), result.stdout)
        return result.returncode, json.loads(result.stdout), result.stdout

    def test_normalizes_names_and_accepts_only_exact_package_requirements(self):
        self.assertEqual(validate_packages([]), [])
        self.assertEqual(
            validate_packages(["Requests", "my_pkg.test==v1.0RC1", "My-pkg_test==1rc1", "requests"]),
            ["requests", "my-pkg-test==1rc1"],
        )
        for invalid in (
            "torch", {}, [None], ["-q"], ["../local"], ["C:\\temp\\foo"], ["pkg.whl"], ["requirements.txt"],
            ["https://example.test/pkg.whl"], ["pkg @ https://example.test/pkg.whl"], ["pkg[extra]"],
            ["pkg; python_version>'3.10'"], ["pkg>=1"], ["pkg==1.*"], ["pkg=="], ["pkg==1", "PKG==2"],
            ["pkg==1", "PKG"],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_packages(invalid)

    def test_empty_plan_uses_original_python_without_creating_a_venv(self):
        code, receipt, _ = self.run_prepare([])
        self.assertEqual(code, 0)
        self.assertEqual(receipt, {"status": "ready", "python": None, "packages": []})
        self.assertFalse((self.root / "venv").exists())

    def test_reuses_available_packages_and_installs_missing_wheels_with_dependencies(self):
        parent = self.root / "configured python"
        venv.EnvBuilder().create(parent)
        python = parent / Path(VENV_PYTHON).relative_to("venv")
        purelib = Path(subprocess.check_output(
            [str(python), "-I", "-B", "-X", "utf8", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            encoding="utf-8",
        ).strip())
        current = "ascendfirst-existing-demo"
        (purelib / "ascendfirst_existing_demo.py").write_text("VALUE = 40\n", encoding="utf-8")
        dist_info = purelib / "ascendfirst_existing_demo-1.0.0.dist-info"
        dist_info.mkdir()
        (dist_info / "METADATA").write_text(f"Name: {current}\nVersion: 1.0.0\n", encoding="utf-8")

        code, receipt, _ = self.run_prepare([f"{current}==1.0"], python=python)
        self.assertEqual(code, 0, receipt)
        existing = {"name": current, "version": "1.0.0", "source": "existing"}
        self.assertEqual(receipt, {"status": "ready", "python": None, "packages": [existing]})
        self.assertFalse((self.root / "venv").exists())

        tool = "ascendfirst-operator-tool-demo"
        _wheel(self.wheels, tool, "2.2", (
            "from ascendfirst_existing_demo import VALUE\n"
            "from ascendfirst_transitive_demo import EXTRA\n"
            "print(VALUE + EXTRA)\n"
        ), requires=(f"{current}==1", "ascendfirst-transitive-demo==1.0"))
        _wheel(self.wheels, "ascendfirst-transitive-demo", "1.0", "EXTRA = 2\n")
        code, receipt, _ = self.run_prepare([f"{current}==1.0", f"{tool}==2.2"], python=python)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt, {
            "status": "ready", "python": VENV_PYTHON,
            "packages": [existing, {"name": tool, "version": "2.2", "source": "wheelhouse"}],
        })
        output = subprocess.check_output(
            [str(self.root / VENV_PYTHON), "-I", "-B", "-c", "import ascendfirst_operator_tool_demo"], text=True
        )
        self.assertEqual(output.strip(), "42")
        self.assertFalse((purelib / "ascendfirst_operator_tool_demo.py").exists())
        self.assertFalse((self.root / "source" / "venv").exists())

    def test_reports_missing_offline_wheels_without_leaking_inherited_urls(self):
        marker = "PRIVATE_VALUE_NOT_FOR_RECEIPTS"
        env = dict(os.environ, PIP_INDEX_URL=f"https://{marker}@example.test/simple",
                   HTTPS_PROXY=f"https://{marker}@example.test", PIP_VERBOSE="3")
        missing = "ascendfirst-missing-demo==5"
        code, receipt, output = self.run_prepare([missing], env=env)
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["step"], "install")
        self.assertEqual(receipt["packages"], [missing])
        self.assertIn("wheelhouse", receipt["error"])
        self.assertEqual(receipt["category"], "no_compatible_wheel")
        self.assertNotIn("wheel_target", receipt)
        self.assertNotIn(marker, output)

    def test_network_failure_reports_pip_tags_and_staged_retry_uses_a_fresh_venv(self):
        self.wheels.rmdir()
        tool = "ascendfirst-staged-tool-demo"
        missing = [tool + "==2"]
        state = subprocess.CompletedProcess(
            args=[], returncode=1,
            stdout=b"Could not fetch URL https://SECRET_EXAMPLE@pypi.org/simple: connection refused.",
        )
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        log = io.StringIO()
        with patch.object(prepare_env, "_install_wheels", return_value=state) as pip, redirect_stdout(log):
            self.assertEqual(prepare_env.main([json.dumps(missing)]), 1)
        self.assertIsNone(pip.call_args.args[-1])
        report = json.loads(log.getvalue())
        self.assertEqual(report["category"], "network_unavailable")
        self.assertEqual(report["packages"], missing)
        self.assertNotIn("SECRET_EXAMPLE", log.getvalue())
        target = report["wheel_target"]
        self.assertEqual(target["python"], platform.python_version())
        self.assertRegex(target["implementation"], r"^[a-z]+$")
        self.assertRegex(target["abi"], r"^[a-z0-9_]+$")
        self.assertTrue(0 < len(target["platforms"]) <= 48)
        self.assertEqual(len(target["platforms"]), len(set(target["platforms"])))

        failed_env = self.root / "venv" / "previous-attempt"
        failed_env.write_text("keep", encoding="utf-8")
        incoming = self.root / "incoming-wheels"
        incoming.mkdir()
        _wheel(incoming, tool, "2", "from ascendfirst_staged_dep_demo import VALUE\nprint(VALUE)\n",
               requires=("ascendfirst-staged-dep-demo==1",))
        _wheel(incoming, "ascendfirst-staged-dep-demo", "1", "VALUE = 42\n")

        code, receipt, _ = self.run_prepare(missing, staged=True)
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt, {
            "status": "ready", "python": STAGED_PYTHON,
            "packages": [{"name": tool, "version": "2", "source": "staged_pypi"}],
        })
        output = subprocess.check_output(
            [str(self.root / STAGED_PYTHON), "-I", "-B", "-c", "import ascendfirst_staged_tool_demo"], text=True
        )
        self.assertEqual(output.strip(), "42")
        self.assertEqual(failed_env.read_text(encoding="utf-8"), "keep")
        code, receipt, _ = self.run_prepare(missing, staged=True)
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["step"], "create_venv")

    def test_a_project_wheelhouse_cannot_be_replaced_by_staged_wheels(self):
        (self.root / "incoming-wheels").mkdir()
        code, receipt, _ = self.run_prepare(["ascendfirst-staged-tool-demo"], staged=True)
        self.assertNotEqual(code, 0)
        self.assertIn("takes precedence", receipt["error"])
        self.assertFalse((self.root / "staged-venv").exists())

    def test_missing_tag_probe_does_not_block_the_normal_pypi_attempt(self):
        self.wheels.rmdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        process = subprocess.CompletedProcess(
            args=[], returncode=1,
            stdout=b"Could not fetch URL: 404 Client Error\nERROR: No matching distribution found",
        )
        with (
            patch.object(prepare_env, "_venv_paths", return_value=([], [])),
            patch.object(prepare_env, "_wheel_target", side_effect=subprocess.CalledProcessError(1, "python")),
            patch.object(prepare_env, "_install_wheels", return_value=process) as pip,
            redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(prepare_env.main(['["ascendfirst-not-found-demo"]']), 1)
        pip.assert_called_once()
        receipt = json.loads(log.getvalue())
        self.assertEqual(receipt["category"], "no_compatible_wheel")
        self.assertNotIn("wheel_target", receipt)

    def test_index_denial_and_tls_log_signals_win_over_generic_network_and_resolution_text(self):
        self.wheels.rmdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        denied = b'401 Client Error: Unauthorized for url: https://SECRET_EXAMPLE@private.invalid/simple/demo'
        forbidden = b'"GET /private/simple/demo/ HTTP/1.1" 403 13'
        tls = b'Max retries exceeded. SSLError([SSL: CERTIFICATE_VERIFY_FAILED] private-certificate-path)'
        for evidence, failure in ((denied, "index_access_denied"), (forbidden, "index_access_denied"),
                                  (tls, "tls_verification_failed")):
            proc = subprocess.CompletedProcess([], 1, evidence + b'\nNo matching distribution found. Max retries exceeded.')
            with (
                self.subTest(failure=failure, evidence=evidence),
                patch.object(prepare_env, "_venv_paths", return_value=([], [])),
                patch.object(prepare_env, "_wheel_target", return_value={"abi": "cp312"}),
                patch.object(prepare_env, "_install_wheels", return_value=proc),
                redirect_stdout(io.StringIO()) as log,
            ):
                self.assertEqual(prepare_env.main(['["ascendfirst-missing-demo"]']), 1)
            receipt = json.loads(log.getvalue())
            self.assertEqual(receipt["category"], failure)
            attempt, = receipt["attempts"]
            self.assertEqual((attempt["source"], attempt["step"], attempt["category"]), ("pypi", "install", failure))
            for value in ("SECRET_EXAMPLE", "private.invalid", "private-certificate-path", "/private/simple/"):
                self.assertNotIn(value, log.getvalue())

    def test_bare_subprocess_timeout_has_no_confirmed_network_cause(self):
        self.wheels.rmdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        timeout = subprocess.TimeoutExpired("mock installer", 10)
        with (
            patch.object(prepare_env, "_venv_paths", return_value=([], [])),
            patch.object(prepare_env, "_wheel_target", return_value={"abi": "cp312"}),
            patch.object(prepare_env, "_install_wheels", side_effect=timeout),
            redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(prepare_env.main(['["ascendfirst-missing-demo"]']), 1)
        self.assertEqual(json.loads(log.getvalue())["category"], "install_timeout")

    def test_staged_install_rejects_direct_url_dependencies_before_fetching(self):
        self.wheels.rmdir()
        incoming = self.root / "incoming-wheels"
        incoming.mkdir()
        tool = "ascendfirst-staged-url-demo"
        _wheel(incoming, tool, "1", "", requires=(
            "ascendfirst-staged-dep-demo @ https://SECRET_EXAMPLE@127.0.0.1:0/dep-1-py3-none-any.whl",
        ))
        code, receipt, output = self.run_prepare([tool], staged=True)
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["step"], "install")
        self.assertIn("direct URL dependency", receipt["error"])
        self.assertNotIn("SECRET_EXAMPLE", output)
        self.assertNotIn("wheel_target", receipt)
        self.assertFalse((self.root / "staged-venv").exists())

    def test_invalid_requirements_leave_no_environment_and_do_not_echo_input(self):
        code, receipt, output = self.run_prepare(["https://DO_NOT_ECHO@example.test/package.whl"])
        self.assertEqual(code, 2)
        self.assertEqual(receipt["step"], "validate")
        self.assertEqual(receipt["packages"], [])
        self.assertNotIn("DO_NOT_ECHO", output)
        self.assertFalse((self.root / "venv").exists())

    def test_existing_destination_is_not_overwritten(self):
        destination = self.root / "venv"
        destination.write_text("already here", encoding="utf-8")
        code, receipt, _ = self.run_prepare(["ascendfirst-missing-demo"])
        self.assertNotEqual(code, 0)
        self.assertEqual(receipt["step"], "create_venv")
        self.assertEqual(destination.read_text(encoding="utf-8"), "already here")


if __name__ == "__main__":
    unittest.main()
