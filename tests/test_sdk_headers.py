import json
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst import sdk_headers
from ascendfirst.actions import ActionService, ExecutionGrant
from ascendfirst.eval import ProjectContract
from ascendfirst.knowledge import Knowledge
from ascendfirst.store import Store


class RemoteSdkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.base = self.root / "Ascend"
        self.sdk = self.base / "cann-9.2.2"
        self.setup = self.sdk / "set_env.sh"
        self.sdk.mkdir(parents=True)
        self.setup.write_text("exit 42\n", encoding="utf-8")
        (self.sdk / "version.info").write_text("version=9.2.2\n", encoding="utf-8")
        self.relative = f"{platform.machine()}-linux/asc/include/basic_api/queue.h"
        header = self.sdk / self.relative
        header.parent.mkdir(parents=True)
        header.write_text("// Bad AllocTensor();\n"
                          "/* More\nBad AllocTensor();\n*/\n"
                          "return AllocTensor();\n"
                          "queue.AllocTensor();\n"
                          "static LocalTensor AllocTensor() { return internal_secret(); }\n", encoding="utf-8")
        private = self.sdk / "private" / "sources.h"
        private.parent.mkdir()
        private.write_text("Secret AllocTensor();\n", encoding="utf-8")
        self.target = {"host": "secret-alias", "type": "ssh", "route_digest": "a" * 64, "cann_version": "9.2.2",
                       "sdk_observations": [{"set_env": str(self.setup), "version": "9.2.2"}]}
        self.project = self.root / "project"
        self.project.mkdir()
        self.state = self.root / "state"
        self.store = Store(self.state)
        self.addCleanup(self.store.close)
        self.knowledge = Knowledge(self.state, self.store)
        self.project_id = self.store.save_project({"root": str(self.project)})["id"]

    def ticket(self, *, target=None, selection=True, grant_id="approved-action", mismatch=False):
        target = self.target if target is None else target
        contract = ProjectContract({"root": str(self.project), "target": target, "stages": {"test": ["true"]}})
        grant = ExecutionGrant.freeze(contract, {"max_evals": 1}).as_dict()
        if mismatch:
            grant["target_digest"] = "b" * 64
        spec = {"contract": contract.as_dict(), "execution_grant": grant}
        if selection:
            spec["environment"] = {"target_id": "saved:test"}
        if grant_id:
            actions = ActionService(self.store)
            actions.register("create_ticket", lambda args: {"execution_grant": grant}, lambda args, action: {})
            approval = actions.propose_trusted("create_ticket", {"project_id": self.project_id, "goal": "Find the SDK header",
                                                "options": {"environment": spec.get("environment")}})
            self.assertEqual(approval["status"], "succeeded")
            grant_id = approval["id"]
        return self.store.create_ticket(self.project_id, "Find the SDK header", spec, grant_id=grant_id)["id"]

    def test_checks_verified_ticket_through_stdin_using_fixed_remote_python(self):
        calls = []

        def run(command, cwd, timeout, *, env, stdin):
            calls.append("run")
            self.assertEqual(command[:-1], ["ssh", "secret-alias"])
            self.assertEqual(env, {"fixture": "transport"})
            remote = shlex.split(command[-1])
            self.assertEqual(remote[:-1], ["python3", "-I", "-S", "-B", "-"])
            self.assertEqual(json.loads(remote[-1]), {"symbol": "TQue::AllocTensor", "version": "9.2.2",
                                                    "observations": self.target["sdk_observations"]})
            source = re.sub(rb"(?m)^BASES = .*", lambda _: f"BASES = {str(self.base),!r}".encode(), stdin.read())
            child = subprocess.run([sys.executable, *remote[1:]], input=source, capture_output=True, check=True, timeout=8)
            return {"exit_code": child.returncode, "stdout": "unrelated banner 192.0.2.23\n" + child.stdout.decode()}

        def route(host):
            self.assertEqual(host, self.target["host"])
            calls.append("route")
            return self.target["route_digest"]

        with patch("ascendfirst.knowledge.ssh_route", side_effect=route), \
                patch("ascendfirst.knowledge.ssh_client", return_value=(["ssh", "secret-alias"], {"fixture": "transport"})), \
                patch("ascendfirst.knowledge.run_command", side_effect=run):
            result = self.knowledge.check_sdk_declaration("TQue::AllocTensor", ticket_id=self.ticket())
        self.assertEqual(calls, ["route", "run"])
        self.assertEqual(result["status"], "remote_header_matches")
        self.assertEqual(result["remote_sdk"]["version"], "9.2.2")
        self.assertTrue(result["version_matches_target"])
        self.assertFalse(result["target_build_verified"])
        hit, = result["matches"]
        self.assertEqual((hit["header"], hit["line"], hit["text"]), (self.relative, 7, "static LocalTensor AllocTensor()"))
        encoded = json.dumps(result)
        for private in (str(self.root), "secret-alias", "internal_secret", "192.0.2.23"):
            self.assertNotIn(private, encoded)

    def test_no_remote_lookup_for_unbound_or_changed_approvals(self):
        ids = [self.ticket(selection=False), self.ticket(grant_id=None), self.ticket(mismatch=True),
               self.ticket(target={**self.target, "route_digest": ""})]
        with patch("ascendfirst.knowledge.ssh_route") as route, patch("ascendfirst.knowledge.run_command") as run:
            for ticket in ids:
                with self.subTest(ticket=ticket):
                    result = self.knowledge.check_sdk_declaration("AllocTensor", ticket_id=ticket)
                    self.assertEqual(result["status"], "not_local_target")
            route.assert_not_called()
            run.assert_not_called()
        with patch("ascendfirst.knowledge.ssh_route", return_value="b" * 64), \
                patch("ascendfirst.knowledge.ssh_client") as ssh, patch("ascendfirst.knowledge.run_command") as run:
            result = self.knowledge.check_sdk_declaration("AllocTensor", ticket_id=self.ticket())
            self.assertEqual(result["status"], "remote_sdk_route_changed")
            ssh.assert_not_called()
            run.assert_not_called()

    def test_observed_location_and_version_must_still_agree(self):
        observed = self.target["sdk_observations"]
        outside = self.root / "cann" / "9.2.2" / "set_env.sh"
        outside.parent.mkdir(parents=True)
        outside.write_text("exit 42\n", encoding="utf-8")
        legacy = self.base / "ascend-toolkit" / "9.2.3"
        legacy.mkdir(parents=True)
        (legacy / "set_env.sh").write_text("exit 42\n", encoding="utf-8")
        with patch.object(sdk_headers, "BASES", (str(self.base),)):
            self.assertEqual(list(sdk_headers._observed_roots(str(legacy / "set_env.sh"))), [legacy])
            self.assertEqual(sdk_headers.remote_search("AbsentSymbol", "9.2.2", observed)["status"], "no_remote_header_match")
            self.assertEqual(sdk_headers.remote_search("AllocTensor", "9.2.3", observed)["status"], "remote_sdk_version_unconfirmed")
            self.assertEqual(sdk_headers.remote_search("AllocTensor", "9.2.2", [{"set_env": str(outside), "version": "9.2.2"}])["status"],
                             "remote_sdk_version_unconfirmed")
            (self.sdk / "version.info").write_text("version=9.2.3\n", encoding="utf-8")
            self.assertEqual(sdk_headers.remote_search("AllocTensor", "9.2.2", observed)["status"], "remote_sdk_version_unconfirmed")

    def test_official_aliases_are_canonicalized_and_confined(self):
        family = self.base / "cann"
        family.mkdir()
        family_setup = family / "set_env.sh"
        family_setup.write_text("exit 42\n", encoding="utf-8")
        version = self.sdk / "version.info"
        real_metadata = self.sdk / "share/info/asc-devkit/version.info"
        real_metadata.parent.mkdir(parents=True)
        version.rename(real_metadata)
        data_relative = self.relative.replace("queue.h", "kernel_operator_data_copy_intf.h")
        (self.sdk / data_relative).write_text("__aicore__ inline void DataCopy(const LocalTensor<T>& dst,\n"
                                               "    const LocalTensor<T>& src);\n", encoding="utf-8")
        block_relative = self.relative.replace("queue.h", "kernel_operator_sys_var_intf.h")
        (self.sdk / block_relative).write_text("__aicore__ inline int64_t GetBlockIdx();\n", encoding="utf-8")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secrets.h").write_text("void DataCopy(PrivateSymbol x);\n", encoding="utf-8")
        alternate_metadata = self.sdk / "private" / "version.info"
        alternate_metadata.parent.mkdir(exist_ok=True)
        alternate_metadata.write_text("version=9.2.3\n", encoding="utf-8")
        aliases = {
            family / "latest": self.sdk,
            self.sdk / "asc": (self.sdk / self.relative).parents[2],
            self.sdk / "include/ascendc": outside,
            self.sdk / "compiler/version.info": real_metadata,
            self.sdk / "runtime/version.info": alternate_metadata,
        }
        original_resolve = Path.resolve

        # The Windows test sandbox blocks symlink creation. Exercise alias resolution with the same physical fixture paths.
        def resolve(path, strict=False):
            for alias, physical in aliases.items():
                if path.is_relative_to(alias):
                    path = physical / path.relative_to(alias)
                    break
            return original_resolve(path, strict=strict)

        original_is_dir = Path.is_dir
        with patch.object(sdk_headers, "BASES", (str(self.base),)), patch.object(Path, "resolve", resolve), \
                patch.object(Path, "is_dir", lambda path: path == family / "latest" or original_is_dir(path)):
            observation = [{"set_env": str(family_setup), "version": "9.2.2"}]
            result = sdk_headers.remote_search("DataCopy", "9.2.2", observation)
            block = sdk_headers.remote_search("GetBlockIdx", "9.2.2", observation)
        self.assertEqual(result["status"], "remote_header_matches")
        self.assertEqual(result["remote_sdk"]["metadata"], "compiler/version.info")
        self.assertEqual([hit["header"] for hit in result["matches"]], [data_relative])
        self.assertNotIn("PrivateSymbol", json.dumps(result))
        self.assertEqual([hit["header"] for hit in block["matches"]], [block_relative])

    def test_transport_failure_does_not_echo_diagnostics(self):
        with patch("ascendfirst.knowledge.ssh_route", return_value=self.target["route_digest"]), \
                patch("ascendfirst.knowledge.ssh_client", return_value=(["ssh", "secret-alias"], {})), \
                patch("ascendfirst.knowledge.run_command", return_value={"exit_code": 255, "stderr": "secret@192.0.2.23"}):
            result = self.knowledge.check_sdk_declaration("AllocTensor", ticket_id=self.ticket())
        self.assertEqual(result["status"], "remote_sdk_unavailable")
        self.assertNotIn("192.0.2.23", json.dumps(result))
        with patch("ascendfirst.knowledge.ssh_route") as route:
            with self.assertRaises(ValueError):
                self.knowledge.check_sdk_declaration("../../secrets", ticket_id=self.ticket())
            route.assert_not_called()

    def test_non_sdk_paths_are_not_read_via_links(self):
        outside = self.root / "private.txt"
        outside.write_text("Secret AllocTensor();\n", encoding="utf-8")
        location = self.sdk / "include/ascendc"
        location.mkdir(parents=True)
        hardlink = location / "hardlinked.h"
        if os.name == "nt":
            # The Windows app sandbox blocks link creation. Emulate the hardlink's stat result.
            hardlink.write_bytes(outside.read_bytes())
            original = Path.lstat

            def lstat(path):
                original_stat = original(path)
                if path == hardlink:
                    result = list(original_stat)
                    result[3] = 2
                    return os.stat_result(result)
                return original_stat

            with patch.object(Path, "lstat", lstat):
                hits, _ = sdk_headers.search(self.sdk, "AllocTensor", public=True)
        else:
            (location / "linked.h").symlink_to(outside)
            hardlink.hardlink_to(outside)
            hits, _ = sdk_headers.search(self.sdk, "AllocTensor", public=True)
        self.assertEqual([hit["header"] for hit in hits], [self.relative])
