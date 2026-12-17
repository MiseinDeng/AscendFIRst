import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ascendfirst.store import Store

try:
    from ascendfirst.vscode import discover_ssh_targets
except ModuleNotFoundError as error:
    if error.name != "ascendfirst.vscode":
        raise
    discover_ssh_targets = None


@unittest.skipIf(discover_ssh_targets is None, "Optional editor discovery is not installed.")
class VSCodeSSHTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve() / "Code"
        self.now = datetime(2026, 12, 13, 21, 26, tzinfo=timezone(timedelta(hours=8)))

    def write_log(self, session, window, folder, *lines):
        path = self.root / "logs" / session / window / "exthost" / folder / "1-Remote - SSH.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def discover(self, **options):
        return discover_ssh_targets(data_roots=[self.root], now=self.now, **options)

    def test_recent_success_and_later_failure_of_another_window(self):
        started = "20261213T210319"
        self.write_log(started, "window1", "output_logging_20261213T210321",
                       '[21:03:21.379] SSH Resolver called for "ssh-remote+test-lowercase", attempt 1',
                       '[21:08:03.934] Failed to parse remote port from server output',
                       '[21:08:03.935] Resolver error: server rejected authorization')
        self.write_log(started, "window2", "output_logging_20261213T210828",
                       '[21:08:28.668] SSH Resolver called for "ssh-remote+Test-Remote", attempt 1',
                       '[21:08:34.900] Resolved "ssh-remote+Test-Remote" to "port 1234"',
                       '[21:09:10.038] > Synthetic private directory /home/a/secret')
        target, = self.discover()
        self.assertEqual(set(target), {"id", "host", "source", "observed_at"})
        self.assertRegex(target["id"], r"^[a-f0-9]{32}$")
        self.assertEqual(target["host"], "Test-Remote")
        self.assertEqual(target["source"], "remote_ssh_resolved")
        self.assertEqual(target["observed_at"], "2026-12-13T13:08:34Z")

    def test_switch_and_alias_case_keep_only_current_results(self):
        started = "20261213T210000"
        older = "output_logging_20261213T210000"
        self.write_log(started, "window1", older, '[21:01:00] Resolved "ssh-remote+alpha" to local')
        self.write_log(started, "window2", older, '[21:02:00] Resolved "ssh-remote+Beta" to local')
        initial = {item["host"]: item["id"] for item in self.discover()}
        self.assertEqual(set(initial), {"alpha", "Beta"})
        self.write_log(started, "window1", "output_logging_20261213T211000",
                       '[21:11:00] SSH Resolver called for "ssh-remote+beta", attempt 1',
                       '[21:11:01] Resolved "ssh-remote+beta" to local')
        current, = self.discover()
        self.assertEqual((current["host"], current["id"]), ("beta", initial["Beta"]))
        self.write_log(started, "window1", "output_logging_20261213T211000",
                       '[21:11:00] Resolved "ssh-remote+beta" to local',
                       '[21:11:00] Resolver error: disconnected')
        independent, = self.discover()
        self.assertEqual(independent["host"], "Beta")

    def test_recent_history_or_rewritten_old_logs_do_not_count(self):
        older = self.write_log("20261212T201000", "window1", "output_logging_20261212T201000",
                               '[20:11:01] Resolved "ssh-remote+archived" to local')
        os.utime(older, (self.now.timestamp(), self.now.timestamp()))
        self.assertEqual(self.discover(), [])
        self.write_log("20261213T210000", "window1", "output_logging_20261213T210000",
                       '[21:11:01] Resolved "ssh-remote+another-old-session" to local')
        self.write_log("20261213T212300", "window1", "output_logging_20261213T212300",
                       '[21:24:01] SSH Resolver called for "ssh-remote+unconfirmed", attempt 1',
                       '[21:24:02] > Resolved "ssh-remote+spoofed-output" to local',
                       '[21:24:03] Resolver error: connection refused')
        storage = self.root / "User" / "globalStorage" / "storage.json"
        storage.parent.mkdir(parents=True)
        storage.write_text('{"windowsState":{"lastActiveWindow":{"folder":"vscode-remote://ssh-remote+archive/home/test"}}}', encoding="utf-8")
        self.assertEqual(self.discover(), [])

    def test_success_remains_a_hint_for_several_hours(self):
        self.write_log("20261213T150000", "window1", "output_logging_20261213T150000",
                       '[15:04:01] Resolved "ssh-remote+long-running" to local')
        target, = self.discover()
        self.assertEqual(target["host"], "long-running")
        self.assertEqual(target["observed_at"], "2026-12-13T07:04:01Z")

    def test_window_uri_decoding_accepts_aliases_not_shell_or_login_arguments(self):
        descriptor = json.dumps({"hostName": "Hex-Alias"}).encode().hex()
        altered_identity = json.dumps({"hostName": "Other", "user": "unexpected"}).encode().hex()
        found = self.discover(window_uris=[
            "vscode-remote://ssh-remote%2BTest%2DRemote/folder",
            "vscode-remote://ssh-remote+test-remote/another-folder",
            f"vscode-remote://ssh-remote+{descriptor}/folder",
            f"vscode-remote://ssh-remote+{altered_identity}/folder",
            "vscode-remote://ssh-remote+-oProxyCommand/folder",
            "vscode-remote://ssh-remote+safe%0Aunsafe/folder",
            "vscode-remote://ssh-remote+saf\te/folder",
            "vscode-remote://ssh-remote+safe%2540bad/folder",
            "vscode-remote://ssh-remote+safe@elsewhere/folder",
            "vscode-remote://dev-container+test/folder",
            "ssh-remote+not-a-window",
        ])
        self.assertEqual({target["host"] for target in found}, {"Hex-Alias", "Test-Remote"})
        self.assertTrue(all(item["source"] == "vscode_window" and re.fullmatch(r"[a-f0-9]{32}", item["id"]) for item in found))

    def test_log_clock_crosses_midnight(self):
        self.now = datetime(2026, 12, 14, 0, 5, tzinfo=self.now.tzinfo)
        self.write_log("20261213T235900", "window1", "output_logging_20261213T235907",
                       '[23:59:59.990] SSH Resolver called for "ssh-remote+Test-Remote", attempt 1',
                       '[00:00:01.100] Resolved "ssh-remote+Test-Remote" to local')
        target, = self.discover()
        self.assertEqual(target["observed_at"], "2026-12-13T16:00:01Z")

    def test_visible_editor_hint_must_match_a_literal_host_and_is_refreshed_per_query(self):
        from ascendfirst.environments import Environments

        home = self.root.parent
        (home / ".ssh").mkdir()
        (home / ".ssh" / "config").write_text(
            "Host sample-node unused\n  HostName internal.example\n  User private\n"
            "  IdentityFile /private/key\nHost lab-*\nHost *\n", encoding="utf-8")
        with patch("ascendfirst.vscode._roots", return_value=[self.root]), \
                patch("ascendfirst.vscode.Path.home", return_value=home), \
                patch("ascendfirst.vscode._editor_titles", return_value=[]) as titles, \
                patch("ascendfirst.environments.ssh_route") as route, \
                patch("ascendfirst.environments._inspect") as inspect:
            store = Store(home / "state")
            self.addCleanup(store.close)
            env = Environments(store)
            first = env.probe()
            self.assertEqual([t["type"] for t in first["targets"]], ["local"])
            self.assertFalse(first["discovery"]["exhaustive"])
            titles.return_value = [
                "private-folder [SSH: Sample-Node] - Visual Studio Code",
                "test [SSH: sample-node] - Visual Studio Code", "other [SSH: lab-two]",
                "private [SSH: user@internal.example]", "other [SSH: -oProxyCommand]",
                "different [SSH: unlisted]", "other [SSH: internal.example]",
            ]
            current = env.probe()
            self.assertFalse(current["discovery"]["remote_contacted"])
            candidate, = [t for t in current["targets"] if t["type"] == "ssh"]
            self.assertEqual(candidate["source"], "vscode_window")
            self.assertEqual((candidate["authorization"], candidate["connection"]), ("unconfirmed", "unconfirmed"))
            self.assertTrue(candidate["discovered_at"])
            for value in ("sample-node", "private", "unused", "internal.example"):
                self.assertNotIn(value, json.dumps(current))
            titles.return_value = []
            with self.assertRaisesRegex(ValueError, "unavailable"):
                env.probe(candidate["id"])
            route.assert_not_called()
            inspect.assert_not_called()

    def test_live_and_recent_sources_deduplicate_and_window_lookup_failure_preserves_log_hint(self):
        self.write_log("20261213T210000", "window1", "output_logging_20261213T210000",
                       '[21:01:00] Resolved "ssh-remote+sample-node" to local')
        with patch("ascendfirst.vscode._roots", return_value=[self.root]), \
                patch("ascendfirst.vscode._editor_titles", side_effect=OSError("no desktop")):
            fallback, = discover_ssh_targets(now=self.now)
        self.assertEqual(fallback["source"], "remote_ssh_resolved")
        target, = self.discover(window_uris=["vscode-remote://ssh-remote+Sample-Node/path"])
        self.assertEqual((target["id"], target["source"]), (fallback["id"], "vscode_window"))
