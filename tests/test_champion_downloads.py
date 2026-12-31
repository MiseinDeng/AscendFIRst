"""Download promoted runs through the HTTP API after real local evaluation."""

import hashlib
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from ascendfirst.eval import VERIFIED
from ascendfirst.runtime import Runtime
from ascendfirst.server import TOKEN_HEADER, WorkspaceServer
from ascendfirst.store import new_id


class ChampionDownloads(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.source = self.home / "project"
        self.source.mkdir()
        self.private_marker = "fixture-only-password"
        (self.source / "variant").write_bytes(b"100\n")
        (self.source / "verify.py").write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "value = int(Path('variant').read_text())\n"
            "context = {'environment': {'runner_path': sys.argv[2], 'password': sys.argv[3]}}\n"
            "report = {'verified': value > 0, 'metrics': {'cost': value}, 'comparison_context': context}\n"
            "Path(sys.argv[1]).write_text(json.dumps(report))\n",
            encoding="utf-8",
        )

    @staticmethod
    def planner(messages, **kwargs):
        commands = []
        for value in (-1, 110, 90, 80):
            commands.extend([
                ("write_file", {"path": "variant", "content": f"{value}\n"}),
                ("run_eval", {}),
            ])
        commands.extend([
            ("run_eval", {"remeasure": True}),
            ("finish", {"summary": "Reviewed the measurements.", "wait_for": "New measurements"}),
        ])
        return {"content": "", "tool_calls": [
            {"id": new_id(), "name": name, "arguments": args} for name, args in commands
        ]}

    @contextmanager
    def workspace(self):
        with patch("ascendfirst.runtime.ProviderRegistry.complete", side_effect=self.planner):
            runtime = Runtime(self.home / "state", work_protocol=2)
        runtime.providers.complete = self.planner
        try:
            with WorkspaceServer(runtime, port=0) as server:
                worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
                worker.start()
                try:
                    yield runtime, server
                finally:
                    server.shutdown()
                    worker.join()
        finally:
            runtime.close()

    def get(self, server, url, *, status=200, authorized=True):
        headers = {TOKEN_HEADER: server.token} if authorized else {}
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            connection.request("GET", url, headers=headers)
            response = connection.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, (url, data))
            return data, response.headers
        finally:
            connection.close()

    def wait_for_evidence(self, runtime, ticket_id):
        deadline = time.monotonic() + 12
        while True:
            detail = runtime.tickets_service.detail(ticket_id)
            if detail["wait_reason"] == "no_new_evidence":
                return
            if time.monotonic() >= deadline or detail["status"] not in {"running", "queued"}:
                self.fail(f"Ticket finished unexpectedly: {detail['status']} {detail['summary']}")
            time.sleep(0.02)

    def assert_champion_zip(self, server, url, run, value, reference=None):
        payload, headers = self.get(server, url)
        self.assertEqual(headers["Content-Type"], "application/zip")
        self.assertEqual(headers["ETag"], f'"{hashlib.sha256(payload).hexdigest()}"')
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            self.assertEqual(archive.read("source/variant"), f"{value}\n".encode())
            diff = archive.read("champion.diff").decode()
            self.assertEqual(diff, run["diff"])
            if reference:
                self.assertIn(f"-100\n+{value}\n", diff)
            raw_report = archive.read("evaluation.json").decode()
        self.assertNotIn(self.private_marker, raw_report)
        self.assertNotIn(json.dumps(str(self.home))[1:-1], raw_report)
        self.assertNotIn(self.home.as_posix(), raw_report)
        report = json.loads(raw_report)
        self.assertEqual(report["kind"], "champion")
        champion = report["champion"]
        self.assertEqual(champion["id"], run["id"])
        self.assertEqual(champion["source_hash"], run["source_hash"])
        evidence = champion["evidence"]
        self.assertIs(evidence["verified"], True)
        self.assertIs(evidence["promoted"], True)
        self.assertEqual(evidence["metrics"], {"cost": value})
        context = run["evidence"]["comparison_context"]
        self.assertEqual(context["environment"], {"runner_path": str(self.home), "password": self.private_marker})
        frozen_context = json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(frozen_context.encode()).hexdigest()
        self.assertEqual(evidence["comparison_context_digest"], digest)
        if reference:
            self.assertEqual(champion["ref_run_id"], reference["id"])
            paired = evidence["paired"]
            self.assertEqual(paired["reference_run_id"], reference["id"])
            self.assertEqual(len(paired["samples"]), 1)
            for side, recorded in (("a", reference), ("b", run)):
                sample = paired["samples"][0][side]
                self.assertEqual(sample["metrics"], recorded["evidence"]["metrics"])
                self.assertEqual(sample["comparison_context_digest"], digest)
        else:
            self.assertIsNone(champion["ref_run_id"])
            self.assertNotIn("paired", evidence)
        return payload, headers["ETag"]

    def test_current_and_historical_champions_survive_settlement_and_restart(self):
        with self.workspace() as (runtime, server):
            command = ["{python}", "{source_dir}/verify.py", "{result_path}", str(self.home), self.private_marker]
            contract = runtime.save_contract(self.source, {
                "writable": ["variant"], "trusted_execution": ["verify.py"],
                "stages": {"test": {"command": command, "verify": True}},
                "metrics": [{"name": "cost", "unit": "points", "direction": "min"}],
                "acceptance": {"paired_pairs": 1, "comparison_anchor": "champion"},
            })
            project = contract["project"]["id"]
            ticket = runtime.create_ticket(project, "Reduce verified cost", {
                "continue_research": True, "distill": False,
                "criteria": {"cost": {"metric": "cost", "op": "improve_percent", "value": 5}},
                "budget_grant": {"max_model_calls": 8, "max_cycles": 4, "max_evals": 9},
            })
            ticket_id = ticket["id"]
            ticket_url = f"/api/tickets/{ticket_id}"
            self.wait_for_evidence(runtime, ticket_id)

            store = runtime.store
            runs = store.runs(ticket_id)
            promoted = [r for r in runs if r["evidence"].get("promoted")]
            self.assertEqual([r["evidence"]["metrics"]["cost"] for r in promoted], [100, 90, 80])
            baseline, historical, current = promoted
            detail = json.loads(self.get(server, ticket_url)[0])
            self.assertEqual(detail["baseline_run_id"], baseline["id"])
            self.assertEqual(detail["champion_run_id"], current["id"])
            self.assertEqual({run["id"] for run in detail["runs"] if run.get("was_champion")},
                             {run["id"] for run in promoted})
            # The same evidence is hashed by the planner without presentation metadata.
            internal = runtime.tickets_service.detail(ticket_id)
            self.assertTrue(all("was_champion" not in run for run in internal["runs"]))
            self.assertEqual({run["id"] for run in internal["runs"] if run.get("promoted")},
                             {run["id"] for run in promoted})
            self.assertEqual([delivery["run_id"] for delivery in detail["deliveries"]], [current["id"]])
            self.assertEqual(detail["last_delivery"]["run_id"], current["id"])

            other = store.create_ticket(project, "Another ticket", status="completed")
            historical_url = f"{ticket_url}/runs/{historical['id']}/champion.zip"
            self.get(server, historical_url, status=403, authorized=False)
            self.get(server, historical_url.replace(ticket_id, other["id"]), status=404)
            self.get(server, historical_url.replace(historical["id"], new_id()), status=404)
            rejected = next(r for r in runs if not r["evidence"]["verified"])
            slower = next(r for r in runs if r["evidence"].get("metrics", {}).get("cost") == 110)
            repeated = next(r for r in runs if r["source_hash"] == current["source_hash"]
                            and r["id"] != current["id"] and r["manifest"].get("work_id"))
            self.assertEqual((slower["status"], repeated["status"]), (VERIFIED, VERIFIED))
            for run in (rejected, slower, repeated):
                with self.subTest(run=run["id"]):
                    self.get(server, f"{ticket_url}/runs/{run['id']}/champion.zip", status=404)

            before = store.ticket(ticket_id)
            existing_objects = set(store.objects_dir.iterdir())
            downloads = {}
            for value, run, reference in ((100, baseline, None), (90, historical, baseline), (80, current, historical)):
                url = f"{ticket_url}/runs/{run['id']}/champion.zip"
                downloads[url] = self.assert_champion_zip(server, url, run, value, reference)
            self.assertEqual(set(store.objects_dir.iterdir()), existing_objects)
            self.assertEqual(store.ticket(ticket_id), before)
            self.assertEqual(json.loads(self.get(server, ticket_url)[0])["deliveries"], detail["deliveries"])

        with self.workspace() as (runtime, server):
            for url, (payload, etag) in downloads.items():
                with self.subTest(url=url):
                    reloaded, headers = self.get(server, url)
                    self.assertEqual((reloaded, headers["ETag"]), (payload, etag))
            source_object = runtime.store.object_path(historical["manifest"]["source"]["variant"]["hash"])
            source_object.write_bytes(b"wrong content\n")
            self.get(server, historical_url, status=409)
            source_object.unlink()
            self.get(server, historical_url, status=409)
            current_url = f"{ticket_url}/runs/{current['id']}/champion.zip"
            self.assertEqual(self.get(server, current_url)[0], downloads[current_url][0])
