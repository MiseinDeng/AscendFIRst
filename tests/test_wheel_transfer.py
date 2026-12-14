import hashlib
import json
import os
import sys
import tarfile
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ascendfirst import eval as evaluation, wheels


APPROVED = ["ninja==1.13", "numpy"]
TAGS = {
    "python": "3.12.16",
    "implementation": "cp",
    "abi": "cp312",
    "platforms": ["manylinux_2_34_aarch64", "linux_aarch64"],
}
WHEEL_NAME = "ninja-1.13-py3-none-manylinux_2_34_aarch64.whl"
WHEEL_BYTES = b"downloaded wheel test data"
ROOT = "/tmp/ascendfirst-work"


def _result(receipt, **overrides):
    return {
        "exit_code": 0 if receipt["status"] == "ready" else 1,
        "stdout": json.dumps(receipt),
        **overrides,
    }


def _network_failure(**extra):
    return {
        "status": "failed",
        "step": "install",
        "category": "network_unavailable",
        "error": "Remote index could not be reached.",
        "wheel_target": TAGS,
        **extra,
    }


def _state():
    return {"work_dir": ROOT, "python": "python3"}, {"PATH": "/usr/bin:/bin"}


class WheelTransferTest(unittest.TestCase):
    def test_only_supported_tag_values_from_worker_are_used_in_download(self):
        target = {
            **TAGS,
            "packages": ["unapproved-package"],
            "index_url": "https://other.invalid/simple",
            "executable": "unapproved-binary",
            "options": ["--trusted-host", "--no-binary=:all:"],
        }
        command = wheels.download_command(APPROVED, target)
        self.assertEqual(command[:5], [sys.executable, "-I", "-B", "-m", "pip"])
        self.assertEqual(command[-2:], APPROVED)
        self.assertIn("download", command)
        self.assertIn("--only-binary=:all:", command)
        self.assertIn("--isolated", command)
        for flag, value in (
            ("--index-url", "https://pypi.org/simple"),
            ("--python-version", TAGS["python"]),
            ("--implementation", TAGS["implementation"]),
            ("--abi", TAGS["abi"]),
        ):
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertEqual([command[i + 1] for i, arg in enumerate(command) if arg == "--platform"], TAGS["platforms"])
        for item in ("unapproved-package", target["index_url"], target["executable"], *target["options"]):
            self.assertNotIn(item, command)

    def test_invalid_tag_shapes_and_option_tokens_never_start_the_client(self):
        for change in (
            {"python": "3.12 --index-url"},
            {"implementation": "--no-deps"},
            {"abi": "cp312;unapproved"},
            {"platforms": ["--trusted-host"]},
            {"platforms": ["../../wheelhouse"]},
            {"platforms": "linux_aarch64"},
            {"platforms": ["linux_aarch64"] * 49},
        ):
            download, send = Mock(), Mock()
            with self.subTest(change=change), self.assertRaises(ValueError):
                wheels.stage(APPROVED, {**TAGS, **change}, download, send)
            download.assert_not_called()
            send.assert_not_called()

    def test_download_cleans_environment_and_sends_only_sorted_wheels_with_hashes(self):
        expected = {"a-1-py3-none-any.whl": b"first", WHEEL_NAME: WHEEL_BYTES}
        received = {}
        secret_env = {
            "PATH": "test-path",
            "PIP_CONFIG_FILE": "private-config",
            "PIP_INDEX_URL": "private-index",
            "HTTPS_PROXY": "private-proxy",
            "NETRC": "private-netrc",
            "SSH_AUTH_SOCK": "private-socket",
            "PROJECT_API_TOKEN": "private-token",
            "HOME": "private-home",
        }

        def download(command, directory, env):
            self.assertEqual(env, {"PATH": "test-path", "PIP_CONFIG_FILE": os.devnull, "NETRC": os.devnull})
            self.assertEqual(command[-2:], APPROVED)
            for name, data in reversed(list(expected.items())):
                (Path(directory) / name).write_bytes(data)
            return {"exit_code": 0}

        def send(stream):
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                self.assertEqual(archive.getnames(), ["incoming-wheels/" + name for name in sorted(expected)])
                for member in archive:
                    self.assertTrue(member.isfile())
                    received[Path(member.name).name] = archive.extractfile(member).read()

        with patch.dict(os.environ, secret_env, clear=True):
            result = wheels.stage(APPROVED, TAGS, download, send)
        self.assertEqual(received, expected)
        self.assertEqual(result["wheels"], [
            {"name": name, "sha256": hashlib.sha256(expected[name]).hexdigest()} for name in sorted(expected)
        ])
        self.assertEqual(result["attempt"], {"source": "client_pypi", "step": "download", "status": "ready"})

    def test_unexpected_output_is_discarded_without_transferring_anything(self):
        directories = []

        def download(command, directory, env):
            directories.append(Path(directory))
            (Path(directory) / WHEEL_NAME).write_bytes(WHEEL_BYTES)
            (Path(directory) / "resolver-output.txt").write_text("unexpected", encoding="utf-8")
            return {"exit_code": 0}

        send = Mock()
        with self.assertRaisesRegex(ValueError, "only ordinary wheel files"):
            wheels.stage(APPROVED, TAGS, download, send)
        self.assertEqual(len(directories), 1)
        self.assertFalse(directories[0].exists())
        send.assert_not_called()

    def test_download_failure_discards_partial_wheels(self):
        for result, category in (
            ({"exit_code": 1}, "download_failed"), ({"exit_code": 0, "cancelled": True}, "cancelled"),
            ({"exit_code": 0, "timed_out": True}, "download_timeout"),
            ({"exit_code": 0, "cleanup_error": True}, "cleanup_unknown"),
        ):
            def download(command, directory, env):
                (Path(directory) / WHEEL_NAME).write_bytes(WHEEL_BYTES)
                return result

            send = Mock()
            with self.subTest(result=result):
                report = wheels.stage(APPROVED, TAGS, download, send)
                self.assertEqual(report["wheels"], [])
                self.assertEqual(report["attempt"]["category"], category)
                send.assert_not_called()

    def test_ssh_network_failure_stages_approved_packages_then_sets_overlay_and_receipt(self):
        paths, env = _state()
        run = Mock(side_effect=[
            _result(_network_failure(packages=["unapproved-package"])),
            _result({"status": "ready", "python": "staged-venv/bin/python", "packages": [
                {"name": "ninja", "version": "1.13", "source": "staged_pypi"},
            ]}),
        ])

        def download(command, directory, clean_env):
            self.assertEqual(command[-2:], APPROVED)
            self.assertNotIn("unapproved-package", command)
            (Path(directory) / WHEEL_NAME).write_bytes(WHEEL_BYTES)
            return {"exit_code": 0}

        send = Mock()
        stage = Mock(side_effect=lambda tags: wheels.stage(APPROVED, tags, download, send))
        evaluation._prepare_packages(APPROVED, paths, env, run, stage=stage)
        stage.assert_called_once_with(TAGS)
        send.assert_called_once()
        first, second = [call.args[0] for call in run.call_args_list]
        self.assertEqual(first[:4], ["python3", "-I", "-B", ROOT + "/prepare_env.py"])
        self.assertEqual(json.loads(first[-1]), APPROVED)
        self.assertEqual(second, first + ["--staged-wheels"])
        self.assertEqual(paths["python"], ROOT + "/staged-venv/bin/python")
        self.assertEqual(env, {
            "PATH": ROOT + "/staged-venv/bin:/usr/bin:/bin",
            "VIRTUAL_ENV": ROOT + "/staged-venv",
        })
        self.assertEqual(paths["preparation"], {
            "status": "ready", "python": "staged-venv/bin/python",
            "packages": [{"name": "ninja", "version": "1.13", "source": "staged_pypi"}],
            "recovery": "remote_index_unreachable",
            "wheels": [{"name": WHEEL_NAME, "sha256": hashlib.sha256(WHEEL_BYTES).hexdigest()}],
            "attempts": [
                {"source": "pypi", "step": "install", "status": "failed", "category": "network_unavailable",
                 "error": "Could not reach the package index."},
                {"source": "client_pypi", "step": "download", "status": "ready"},
                {"source": "staged_pypi", "step": "verify", "status": "ready"},
            ],
        })

    def test_staging_requires_ssh_a_network_failure_and_worker_tags(self):
        for remote, receipt in (
            (False, _network_failure()),
            (True, _network_failure(wheel_target=None)),
            (True, _network_failure(category="no_compatible_wheel")),
            (True, _network_failure(category="index_access_denied")),
            (True, _network_failure(category="tls_verification_failed")),
            (True, _network_failure(category="install_timeout")),
            (True, _network_failure(status="ready", python=None)),
        ):
            with self.subTest(remote=remote, receipt=receipt):
                paths, env = _state()
                run, stage = Mock(return_value=_result(receipt)), Mock()
                evaluation._prepare_packages(APPROVED, paths, env, run, stage=stage if remote else None)
                stage.assert_not_called()
                run.assert_called_once()
                self.assertEqual(paths["preparation"], receipt)
                self.assertEqual(paths["python"], "python3")
                self.assertEqual(env, {"PATH": "/usr/bin:/bin"})

    def test_stale_network_receipt_from_interrupted_worker_cannot_start_download(self):
        for marker in ("cancelled", "timed_out", "cleanup_error"):
            with self.subTest(marker=marker):
                paths, env = _state()
                run, stage = Mock(return_value=_result(_network_failure(), **{marker: True})), Mock()
                with self.assertRaises(OSError):
                    evaluation._prepare_packages(APPROVED, paths, env, run, stage=stage)
                stage.assert_not_called()
                run.assert_called_once()
                self.assertEqual(paths["python"], "python3")
                self.assertEqual(env, {"PATH": "/usr/bin:/bin"})

    def test_client_denial_is_reported_separately_without_copying_private_logs(self):
        paths, env = _state()
        run = Mock(return_value=_result(_network_failure(attempts=[
            {"source": "pypi", "error": "/another/private/item"},
        ])))
        download = Mock(return_value={"exit_code": 1, "stderr":
                        "Could not fetch URL https://DO_NOT_ECHO@private.invalid/simple: 403 Client Error: Forbidden"})
        send = Mock()
        evaluation._prepare_packages(APPROVED, paths, env, run, stage=lambda tags: wheels.stage(APPROVED, tags, download, send))
        report = paths["preparation"]
        self.assertEqual((report["status"], report["step"], report["category"]), ("failed", "download", "index_access_denied"))
        self.assertEqual([(entry["source"], entry["category"]) for entry in report["attempts"]],
                         [("pypi", "network_unavailable"), ("client_pypi", "index_access_denied")])
        encoded = json.dumps(report)
        for value in ("DO_NOT_ECHO", "private.invalid", "/another/private/item"):
            self.assertNotIn(value, encoded)
        send.assert_not_called()
        run.assert_called_once()

    def test_worker_cannot_attest_recovery_or_select_staged_python_on_first_attempt(self):
        forged = {
            "status": "ready", "recovery": "remote_index_unreachable",
            "wheels": [{"name": "unapproved.whl", "sha256": "forged-hash"}],
        }
        paths, env = _state()
        stage = Mock()
        run = Mock(return_value=_result({**forged, "python": "staged-venv/bin/python"}))
        with self.assertRaisesRegex(OSError, "Unexpected Python path"):
            evaluation._prepare_packages(APPROVED, paths, env, run, stage=stage)
        stage.assert_not_called()
        self.assertEqual(paths["python"], "python3")
        self.assertEqual(env, {"PATH": "/usr/bin:/bin"})

        paths, env = _state()
        run.return_value = _result({**forged, "python": "venv/bin/python"})
        evaluation._prepare_packages(APPROVED, paths, env, run, stage=stage)
        stage.assert_not_called()
        self.assertEqual(paths["preparation"], {"status": "ready", "python": "venv/bin/python"})
        self.assertEqual(paths["python"], ROOT + "/venv/bin/python")

    def test_failed_staged_install_keeps_the_receipt_without_repeating_recovery(self):
        paths, env = _state()
        hashes = [{"name": WHEEL_NAME, "sha256": hashlib.sha256(WHEEL_BYTES).hexdigest()}]
        run = Mock(side_effect=[_result(_network_failure()), _result(_network_failure())])
        stage = Mock(return_value={"wheels": hashes, "attempt": {"source": "client_pypi", "step": "download", "status": "ready"}})
        evaluation._prepare_packages(APPROVED, paths, env, run, stage=stage)
        stage.assert_called_once_with(TAGS)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(paths["preparation"]["status"], "failed")
        self.assertEqual(paths["preparation"]["wheels"], hashes)
        self.assertEqual([(a["source"], a.get("category")) for a in paths["preparation"]["attempts"]],
                         [("pypi", "network_unavailable"), ("client_pypi", None), ("staged_pypi", "network_unavailable")])
        self.assertEqual(paths["python"], "python3")
        self.assertEqual(env, {"PATH": "/usr/bin:/bin"})

    def test_failed_client_download_keeps_build_and_verify_from_running(self):
        prepare = Mock(return_value=_result(_network_failure()))
        download = Mock(return_value={"exit_code": 1})
        send, invoke, retrieve = Mock(), Mock(), Mock()
        contract = SimpleNamespace(target={"type": "ssh"}, stages={"build": "build", "verify": "verify"})

        @contextmanager
        def use_controlled_execution(*args):
            paths, env = _state()
            paths["cleanup"] = {"status": "confirmed"}
            evaluation._prepare_packages(
                APPROVED, paths, env, prepare, stage=lambda tags: wheels.stage(APPROVED, tags, download, send)
            )
            self.assertEqual(paths["python"], "python3")
            self.assertEqual(env, {"PATH": "/usr/bin:/bin"})
            yield paths, invoke, retrieve

        with tempfile.TemporaryDirectory() as directory, patch.object(evaluation, "execution", use_controlled_execution):
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            evidence = evaluation.run_snapshot(contract, project, {}, root / "work", None)

        prepare.assert_called_once()
        download.assert_called_once()
        send.assert_not_called()
        invoke.assert_not_called()
        retrieve.assert_not_called()
        self.assertEqual(evidence["status"], "environment_unavailable")
        self.assertEqual(evidence["stages"], [])
        self.assertFalse(evidence["verified"])
        self.assertIn("Could not download compatible wheels", evidence["preparation"]["error"])
        self.assertEqual(evidence["preparation"]["category"], "download_failed")
        self.assertEqual([entry["category"] for entry in evidence["preparation"]["attempts"]],
                         ["network_unavailable", "download_failed"])


if __name__ == "__main__":
    unittest.main()
