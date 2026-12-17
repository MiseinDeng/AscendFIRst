"""Inspect real provider payloads across workbench operations that preserve or change context."""

import hashlib
import io
import json
import os
import re
import shutil
import threading
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import takewhile
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_server import WorkspaceCase
else:
    from test_server import WorkspaceCase


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def common_items(before, after):
    return sum(1 for _ in takewhile(lambda pair: encoded(pair[0]) == encoded(pair[1]), zip(before, after)))


def observation(before, after):
    old_messages, new_messages = before["messages"], after["messages"]
    old_tools, new_tools = before.get("tools", []), after.get("tools", [])
    messages, tools = common_items(old_messages, new_messages), common_items(old_tools, new_tools)
    return {"same_model": before["model"] == after["model"], "old_messages": len(old_messages),
            "new_messages": len(new_messages), "common_messages": messages,
            "common_message_bytes": sum(len(encoded(message)) for message in old_messages[:messages]),
            "first_changed_old_role": old_messages[messages]["role"] if messages < len(old_messages) else None,
            "old_tools": len(old_tools), "common_tools": tools,
            "same_tool_schema": encoded(old_tools) == encoded(new_tools),
            "tool_schema_bytes": len(encoded(new_tools)), "tool_schema_sha256": hashlib.sha256(encoded(new_tools)).hexdigest()}


def record(name, entries):
    report = os.environ.get("ASCENDFIRST_PREFIX_REPORT")
    if report:
        path = Path(report)
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        data.setdefault("http_journeys", {})[name] = entries
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def reply(content):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}


def tool_reply(name, identifier, **arguments):
    return tool_group((name, identifier, arguments))


def tool_group(*requested):
    calls = [{"type": "function", "id": identifier,
              "function": {"name": name, "arguments": json.dumps(arguments)}}
             for name, identifier, arguments in requested]
    return {"choices": [{"message": {"content": "", "tool_calls": calls}, "finish_reason": "tool_calls"}]}


SUMMARY_PREFIX = "Earlier work summary (context only):\n"


def work_summary(request):
    return next((row["content"] for row in request["messages"]
                 if row["role"] == "user" and (row.get("content") or "").startswith(SUMMARY_PREFIX)), None)


def compact_source(request):
    return json.loads(request["messages"][-1]["content"])["source"]


class ModelPeer(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        wire = self.rfile.read(int(self.headers["Content-Length"]))
        payload = json.loads(wire)
        with self.server.guard:
            dispatch = self.server.dispatches.get(hashlib.sha256(wire).digest())
            entry = None
            if dispatch is not None:
                role, conversation = dispatch
                self.server.captures[role].append(payload)
                self.server.calls.append((role, conversation, payload))
                queue = self.server.scripts[role]
                entry = queue.popleft() if queue else self.server.responders.get(role)
        if entry is None:
            status, body = 400, {"error": {"code": "unexpected_request"}}
        else:
            body, gate = entry
            status = 200
            if gate:
                self.server.coder_waiting.set()
                if not self.server.coder_release.wait(8):
                    status, body = 400, {"error": {"code": "fixture_wait_timed_out"}}
            if status == 200 and callable(body):
                body = body(payload)
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class HTTPPrefixCase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.peer = peer = ThreadingHTTPServer(("127.0.0.1", 0), ModelPeer)
        peer.scripts = {role: deque() for role in ("main_chat", "ticket_coder", "ticket_planner", "compact")}
        peer.captures = {role: [] for role in peer.scripts}
        peer.calls = []
        peer.dispatches = {}
        peer.responders = {}
        peer.guard = threading.Lock()
        peer.coder_waiting = threading.Event()
        peer.coder_release = threading.Event()
        worker = threading.Thread(target=peer.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(peer.server_close)
        self.addCleanup(peer.shutdown)
        self.addCleanup(peer.coder_release.set)
        self.profile = {"id": "fixture", "model": "fixture", "protocol": "openai_compatible",
                        "base_url": f"http://127.0.0.1:{peer.server_port}", "context_window": 65536}
        self.runtime.providers.save(self.profile)
        send = self.runtime.providers.send

        def capture_purpose(validated, **kwargs):
            # Associate the unchanged HTTP request with its real gateway call in the test process.
            prepared = validated.prepared
            identity = hashlib.sha256(prepared.wire_bytes).digest()
            with peer.guard:
                self.assertNotIn(identity, peer.dispatches)
                peer.dispatches[identity] = prepared.purpose, prepared.conversation
            try:
                return send(validated, **kwargs)
            finally:
                with peer.guard:
                    del peer.dispatches[identity]

        patcher = patch.object(self.runtime.providers, "send", new=capture_purpose)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user_index = 0

    def queue(self, role, body, *, hold=False):
        with self.peer.guard:
            self.peer.scripts[role].append((body, hold))

    def chat(self, text, *calls, model_id=None, project_id=...):
        for call in calls:
            self.queue("main_chat", call)
        self.queue("main_chat", reply("Acknowledged current evidence."))
        self.user_index += 1
        with self.peer.guard:
            start = len(self.peer.captures["main_chat"])
        body = {"message": text, "client_turn_id": f"prefix-fixture-{self.user_index}"}
        if project_id is not ...:
            body["project_id"] = project_id
        if model_id is not None:
            body["model_id"] = model_id
        job = self.request("POST", "/api/chat/messages", body, status=202)
        page = self.wait_until(lambda: self.request("GET", "/api/chat/messages"),
                               lambda row: (row.get("turn") or {}).get("id") == job["turn_id"]
                               and row["turn"]["status"] not in {"pending", "running"})
        self.assertEqual(page["turn"]["status"], "completed", page["messages"][-1]["content"])
        with self.peer.guard:
            return self.peer.captures["main_chat"][start:]

    def append_only(self, before, after):
        stats = observation(before, after)
        self.assertTrue(stats["same_model"], stats)
        self.assertTrue(stats["same_tool_schema"], stats)
        self.assertEqual(stats["common_messages"], stats["old_messages"], stats)
        self.assertGreater(stats["new_messages"], stats["old_messages"])
        return stats

    def vector_project(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "vector_add"
        shutil.copytree(example, self.project_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        return self.request("POST", "/api/projects", {"root": str(self.project_dir)})

    def settled_ticket(self, route, status="completed"):
        ticket = self.wait_until(lambda: self.request("GET", route),
                                 lambda item: item["status"] not in {"queued", "running"})
        self.assertEqual(ticket["status"], status, ticket.get("summary"))
        return ticket

    def reduction_project(self):
        (self.project_dir / "plan.json").write_text('{"block": 1}', encoding="utf-8")
        (self.project_dir / "check.py").write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "block = json.loads(Path('plan.json').read_bytes())['block']\n"
            "samples = [5, -2, -7, 8, 9, 0, 2, -3]\n"
            "partials = [sum(samples[start:start+block]) for start in range(0, len(samples), block)]\n"
            "observed = sum(partials)\n"
            "result = Path(sys.argv[1])\n"
            "result.with_name('check-detail.json').write_text(json.dumps({'sum': observed, 'partials': partials}))\n"
            "result.write_text(json.dumps({'verified': observed == 12, 'metrics': {'blocks': len(partials)}}))\n",
            encoding="utf-8",
        )
        contract = {"writable": ["plan.json"], "trusted_execution": ["check.py"], "target": "local",
                    "stages": {"check": {"command": ["{python}", "-B", "check.py", "{result_path}"],
                                          "verify": True, "artifacts": ["check-detail.json"]}},
                    "metrics": [{"name": "blocks", "direction": "min", "unit": "blocks"}],
                    "acceptance": {"primary_metric": "blocks"}}
        (self.project_dir / "ascendfirst.json").write_text(json.dumps(contract), encoding="utf-8")
        return self.request("POST", "/api/projects", {"root": str(self.project_dir)})


class PrefixJourneys(HTTPPrefixCase):
    work_protocol = 1

    def single_compaction(self, role):
        compact, = self.peer.captures["compact"]
        self.assertEqual([row["role"] for row in compact["messages"]], ["system", "user"])
        self.assertFalse(compact.get("tools"))
        self.assertIsNone(json.loads(compact["messages"][-1]["content"])["previous_summary"])
        index = next(i for i, (purpose, _, _) in enumerate(self.peer.calls) if purpose == "compact")
        self.assertIsNone(self.peer.calls[index][1])
        before, after = self.peer.calls[index - 1], self.peer.calls[index + 1]
        self.assertEqual((before[0], after[0]), (role, role))
        self.assertEqual(before[1], after[1])
        self.assertIsNotNone(before[1])
        self.assertIsNotNone(work_summary(after[2]))
        self.assertNotIn(b"Older context is outside this page.", encoded(after[2]))
        self.assertTrue(observation(before[2], after[2])["same_tool_schema"])
        source = compact_source(compact)
        self.assertTrue(source)
        self.assertTrue(all(row["role"] in {"assistant", "tool"} and row.get("locator") for row in source))
        return source, after[2]

    def test_main_chat_and_same_cycle_coder_append_around_cpu_evaluation(self):
        project = self.vector_project()
        self.chat("MAIN-ONLY-SENTINEL. Keep the numerical interface stable.")
        self.chat("Add the observation that the CPU reference is authoritative.")
        self.queue("ticket_coder", tool_reply("edit_file", "edit", path="vector_add.py",
            anchor="[a + b for a, b in zip(left, right)]", replacement="list(map(int.__add__, left, right))"))
        self.queue("ticket_coder", tool_reply("run_eval", "evaluate"), hold=True)
        self.queue("ticket_coder", tool_reply("finish", "finish", summary="A CPU candidate was measured."))
        ticket = self.request("POST", "/api/tickets", {"project_id": project["id"],
            "goal": "Assess one implementation in a separate research ticket.",
            "options": {"budget_grant": {"max_cycles": 1, "max_evals": 2}}})
        self.assertTrue(self.peer.coder_waiting.wait(5))
        for label, expected in (("during", "running"), ("after", "completed")):
            route = "/api/tickets/" + ticket["id"]
            if label == "after":
                self.peer.coder_release.set()
                detail = self.wait_until(lambda: self.request("GET", route),
                                         lambda item: item["status"] not in {"queued", "running"})
                self.assertEqual(detail["status"], "completed", detail.get("summary"))
                self.assertEqual(detail["consumed"]["evals"], 2)
                self.assertTrue(all(row["verified"] for row in detail["runs"]))
            else:
                self.assertEqual(len(self.request("GET", route)["runs"]), 1)
            trace = self.chat("What is the current ticket progress? " + label,
                              tool_reply("read_ticket", "progress-" + label, ticket_id=ticket["id"]))
            result = trace[-1]["messages"][-1]
            self.assertEqual(result["role"], "tool")
            # Projection may present a recoverable excerpt instead of a complete JSON document.
            self.assertRegex(result["content"], rf'"status"\s*:\s*"{re.escape(expected)}"')
        main = self.peer.captures["main_chat"]
        coder = self.peer.captures["ticket_coder"]
        self.assertEqual((len(main), len(coder)), (6, 3))
        self.assertNotIn(b"MAIN-ONLY-SENTINEL", encoded(coder))
        self.assertEqual(self.peer.captures["ticket_planner"], [])
        entries = {"main_chat": [self.append_only(a, b) for a, b in zip(main, main[1:])],
                   "ticket_coder": [self.append_only(a, b) for a, b in zip(coder, coder[1:])]}
        record("background_cpu_evaluation", entries)

    def test_continuing_the_same_experiment_keeps_the_write_and_measurement_on_the_wire(self):
        project = self.vector_project()
        goal = "Keep working on this vector operator and carry the measured experiment into the next round."
        implementation = "list(map(int.__add__, left, right))"
        write = {"path": "vector_add.py", "anchor": "[a + b for a, b in zip(left, right)]",
                 "replacement": implementation}
        self.queue("ticket_coder", tool_group(("edit_file", "edit-first", write),
                                             ("run_eval", "eval-first", {"remeasure": True})))
        self.queue("ticket_coder", tool_reply("continue_cycle", "keep-working",
                                            summary="Compare the measured version with its source in the next round."))
        self.queue("ticket_coder", tool_reply("read_file", "read-carried-draft", path="vector_add.py"))
        self.queue("ticket_coder", tool_reply("finish", "finish-second", summary="The measured draft carried over."))
        ticket = self.request("POST", "/api/tickets", {
            "project_id": project["id"], "goal": goal,
            "options": {"budget_grant": {"max_cycles": 2, "max_evals": 4}},
        })
        detail = self.settled_ticket("/api/tickets/" + ticket["id"])
        self.assertEqual(detail["attempt_no"], 2)
        self.assertEqual(detail["cycles"][0]["progress"]["outcome"], "continue")
        self.assertEqual(detail["consumed"]["evals"], 2)
        self.assertEqual(detail["consumed"]["physical_runs"], 2)
        baseline, candidate = detail["runs"]
        self.assertTrue(baseline["verified"] and candidate["verified"])
        self.assertNotEqual(candidate["source_hash"], baseline["source_hash"])
        self.assertEqual(self.peer.captures["ticket_planner"], [])
        initial, measured, continued, read_draft = self.peer.captures["ticket_coder"]

        group = measured["messages"][-3:]
        self.assertEqual([call["id"] for call in group[0]["tool_calls"]], ["edit-first", "eval-first"])
        self.assertEqual([message["tool_call_id"] for message in group[1:]], ["edit-first", "eval-first"])
        self.assertNotIn("error", json.loads(group[1]["content"]))
        measurement = json.loads(group[2]["content"])
        self.assertEqual(measurement["id"], candidate["id"])
        self.assertEqual(measurement["source_hash"], candidate["source_hash"])
        self.assertEqual(continued["messages"][-3]["tool_calls"][0]["id"], "keep-working")
        self.assertEqual(continued["messages"][-2]["tool_call_id"], "keep-working")
        self.assertEqual(continued["messages"][-1]["role"], "user")
        self.assertEqual(read_draft["messages"][-1]["tool_call_id"], "read-carried-draft")
        self.assertIn(implementation, json.loads(read_draft["messages"][-1]["content"])["content"])
        self.assertIn(goal, [row["content"] for row in continued["messages"] if row["role"] == "user"])
        record("same_experiment_across_cycles", [self.append_only(a, b) for a, b in
               zip((initial, measured, continued), (measured, continued, read_draft))])

    def test_download_stage_while_coder_keeps_working_in_the_same_exchange(self):
        project = self.reduction_project()
        chat_before = self.request("GET", "/api/chat/messages")["messages"]
        goal = "请持续减少分块归约的中间结果个数，保留通过校验的阶段版，让我中途也能下载。"
        for block, hold in ((3, False), (4, True)):
            change = {"path": "plan.json", "content": json.dumps({"block": block})}
            self.queue("ticket_coder", tool_group(("write_file", f"write-{block}", change),
                                                 ("run_eval", f"measure-{block}", {})), hold=hold)
            self.queue("ticket_coder", tool_reply("deliver", f"save-stage-{block}",
                                                summary=f"已验证每块 {block} 个数的中间成果。"))
        conclusion = "已保留验证通过的阶段成果，等有新输入再继续。"
        self.queue("ticket_coder", tool_reply("finish", "conclude", summary=conclusion))
        ticket = self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": goal,
            "options": {"continue_research": True, "budget_grant": {"max_cycles": 3, "max_evals": 5},
                        "criteria": {"blocks": {"metric": "blocks", "op": "at_most", "value": 3}}}})
        route = f"/api/tickets/{ticket['id']}"

        def stage_zip(stage, block, partials):
            raw, headers = self.request("GET", f"{route}/deliveries/{stage['id']}", raw=True, with_headers=True)
            self.assertEqual(headers["ETag"], f'"{stage["digest"]}"')
            self.assertEqual(hashlib.sha256(raw).hexdigest(), stage["digest"])
            with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
                self.assertEqual(json.loads(bundle.read("source/plan.json")), {"block": block})
                report = json.loads(bundle.read("evaluation.json"))
                self.assertEqual(report["champion"]["id"], stage["run_id"])
                self.assertIs(report["champion"]["evidence"]["verified"], True)
                self.assertEqual(report["assessment"]["status"], "met")
                evidence = json.loads(bundle.read("artifacts/1/check/files/check-detail.json"))
                self.assertEqual(evidence, {"sum": 12, "partials": partials})
            return raw

        try:
            self.assertTrue(self.peer.coder_waiting.wait(5))
            working = self.request("GET", route)
            self.assertEqual(working["status"], "running", working.get("summary"))
            self.assertEqual(working["attempt_no"], 1)
            first = working["last_delivery"]
            first_zip = stage_zip(first, 3, [-4, 17, -1])
            after_first_stage = self.peer.captures["ticket_coder"][-1]["messages"][-1]
            self.assertEqual(after_first_stage["tool_call_id"], "save-stage-3")
            receipt = json.loads(after_first_stage["content"])
            self.assertEqual((receipt["status"], receipt["delivery_id"], receipt["run_id"]),
                             ("stage_available", first["id"], first["run_id"]))
        finally:
            self.peer.coder_release.set()

        waiting = self.wait_until(lambda: self.request("GET", route),
                                  lambda row: row["wait_reason"] or row["status"] not in {"queued", "running"})
        self.assertEqual(waiting["wait_reason"], "no_new_evidence", waiting.get("summary"))
        self.assertEqual(waiting["summary"], conclusion)
        self.assertEqual(waiting["consumed"]["cycles"], 1)
        self.assertEqual(waiting["consumed"]["evals"], 3)
        second, original = waiting["deliveries"]
        self.assertEqual(original["id"], first["id"])
        self.assertNotEqual(second["run_id"], first["run_id"])
        self.assertEqual(self.request("GET", f"{route}/deliveries/{first['id']}", raw=True), first_zip)
        stage_zip(second, 4, [4, 8])
        self.assertEqual(self.request("GET", "/api/chat/messages")["messages"], chat_before)
        self.assertEqual(self.peer.captures["main_chat"], [])
        self.assertEqual(self.peer.captures["ticket_planner"], [])
        coder = self.peer.captures["ticket_coder"]
        after_second_stage = coder[-1]["messages"][-1]
        self.assertEqual(after_second_stage["tool_call_id"], "save-stage-4")
        self.assertEqual(json.loads(after_second_stage["content"])["delivery_id"], second["id"])
        record("stage_delivery_keeps_coder_exchange", [self.append_only(a, b) for a, b in zip(coder, coder[1:])])

    def test_coder_reads_an_earlier_consumed_tool_group_after_same_cycle_compaction(self):
        project = self.vector_project()
        notes = {}
        for index in range(20):
            path = f"notes-{index:02d}.txt"
            count = 35 if index < 2 else 165
            notes[path] = f"Recorded input check for fixture {index:02d}.\n" + (f"Sample {index:02d} retained. " * count)
            (self.project_dir / path).write_text(notes[path], encoding="utf-8", newline="\n")
        self.runtime.providers.save({**self.profile, "context_window": 56000})
        pending = iter(zip(tuple(notes)[::2], tuple(notes)[1::2]))
        history = {}
        goal = "Read the input checks and refer back to earlier observations as needed."

        def summarize(request):
            old = next(row for row in compact_source(request) if row.get("tool_call_id") in notes)
            history["locator"] = old["locator"]
            return reply("Earlier input checks are available at " + old["locator"])

        def respond(request):
            messages = request["messages"]
            if messages[-1].get("tool_call_id") == "reopen-consumed":
                return tool_reply("finish", "end-compacted-cycle", summary="The original check was recovered.")
            if work_summary(request):
                history["resumed"] = request
                return tool_reply("history_read", "reopen-consumed", locator=history["locator"], radius=0)
            paths = next(pending, None)
            if paths is None:
                return tool_reply("finish", "end-without-compaction", summary="The fixture did not compact its history.")
            return tool_group(*[("read_file", path, {"path": path}) for path in paths])

        self.queue("compact", summarize)
        self.peer.responders["ticket_coder"] = (respond, False)
        ticket = self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": goal})
        final = self.settled_ticket(f"/api/tickets/{ticket['id']}")
        self.assertEqual(final["consumed"]["cycles"], 1)
        self.assertEqual(self.peer.captures["ticket_planner"], [])
        coder = self.peer.captures["ticket_coder"]
        source, resumed = self.single_compaction("ticket_coder")
        self.assertEqual(final["consumed"]["model_calls"], len(coder) + 1)
        self.assertEqual(coder[-2], resumed)
        self.assertEqual(history["resumed"], resumed)
        locator = history["locator"]
        self.assertIn(locator, work_summary(resumed))
        self.assertIn(goal, [row["content"] for row in resumed["messages"] if row["role"] == "user"])
        response = coder[-1]["messages"][-1]
        self.assertEqual(response["tool_call_id"], "reopen-consumed")
        result = json.loads(response["content"])
        self.assertEqual(result.get("locator"), locator, result.get("error"))
        original = next(row for row in result["messages"] if row["locator"] == locator)
        self.assertEqual(original["role"], "tool")
        old_id = original["tool_call_id"]
        self.assertIn(old_id, [row.get("tool_call_id") for row in source if row.get("locator") == locator])
        self.assertEqual(json.loads(original["content"])["content"], notes[old_id])
        original_payload = next(request["messages"] for request in coder[:-2]
                                if any(row.get("tool_call_id") == old_id for row in request["messages"]))
        group = next(row["tool_calls"] for row in original_payload
                     if any(call["id"] == old_id for call in row.get("tool_calls", ())))
        ids = [call["id"] for call in group]
        self.assertEqual(len(ids), 2)
        recovered = {row["tool_call_id"]: row["content"] for row in result["messages"]
                     if row.get("tool_call_id") in ids}
        self.assertEqual(recovered, {row["tool_call_id"]: row["content"] for row in original_payload
                                     if row.get("tool_call_id") in ids})
        self.assertFalse(any(row.get("tool_call_id") in ids for row in resumed["messages"]))
        self.assertFalse(any(row.get("tool_call_id") in ids for row in coder[-1]["messages"]))
        assistant, *receipts = resumed["messages"][-3:]
        self.assertEqual(len(assistant["tool_calls"]), 2)
        self.assertEqual([call["id"] for call in assistant["tool_calls"]],
                         [row["tool_call_id"] for row in receipts])
        self.append_only(resumed, coder[-1])

    def test_planner_compacts_its_own_evidence_and_hands_only_advice_back_to_coder(self):
        project = self.vector_project()
        notes = self.project_dir / "review-notes"
        notes.mkdir()
        private_marker = "PLANNER-READ-CHECKS-65"
        for index in range(24):
            count = 35 if index == 0 else 120
            (notes / f"case-{index:02d}.txt").write_text(
                f"{private_marker}: reference check for input group {index}.\n" + ("Independent sample matched. " * count),
                encoding="utf-8", newline="\n",
            )
        self.runtime.providers.save({**self.profile, "context_window": 56000})
        goal = "Check the vector operator and preserve its numerical interface."
        first_advice = "The archived checks agree. Keep the vector interface and validate empty input."
        second_advice = "Check the current empty-input behavior against the recorded baseline."
        explicit_request = "Review the reference checks under review-notes/ and advise on the next test."
        reopen_label = "Previous receipt locator: "
        findings = {}
        pending = None

        def summarize(request):
            old = next(row for row in compact_source(request)
                       if row.get("tool_call_id", "").startswith("planner-read-"))
            findings["locator"] = old["locator"]
            return reply("Archived reference checks are available at " + old["locator"])

        def first_consultation(request):
            nonlocal pending
            messages = request["messages"]
            last = messages[-1]
            if last.get("tool_call_id") == "planner-reopen":
                findings["recovered"] = json.loads(last["content"])
                return reply(first_advice)
            if work_summary(request):
                findings["resumed"] = request
                return tool_reply("history_read", "planner-reopen", locator=findings["locator"], radius=0)
            if pending is None:
                if last.get("tool_call_id") != "planner-list-notes":
                    return tool_reply("list_files", "planner-list-notes", path="review-notes")
                pending = iter(entry["path"] for entry in json.loads(last["content"]) if not entry["directory"])
            path = next(pending, None)
            if path is None:
                return reply("All notes were read before history was compacted.")
            return tool_reply("read_file", f"planner-read-{Path(path).stem}", path=path)

        def independent_consultation(request):
            last = request["messages"][-1]
            if last.get("tool_call_id") == "planner-open-prior-consultation":
                findings["outside"] = json.loads(last["content"])
                return reply(second_advice)
            for row in request["messages"]:
                if row["role"] == "user" and reopen_label in (row.get("content") or ""):
                    reason = json.loads(row["content"])["reason"]
                    locator = reason.split(reopen_label, 1)[1]
                    return tool_reply("history_read", "planner-open-prior-consultation", locator=locator, radius=0)
            return reply("No locator was visible for the requested access check.")

        self.queue("ticket_coder", tool_reply("read_file", "initial-coder-read", path="vector_add.py"))
        self.queue("ticket_coder", tool_reply("finish", "initial-coder-finish", summary="The original source is known."))
        ticket = self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": goal,
            "options": {"budget_grant": {"max_cycles": 18, "max_evals": 2, "max_model_calls_per_cycle": 2}}})
        route = f"/api/tickets/{ticket['id']}"
        first = self.settled_ticket(route)
        self.assertEqual(self.peer.captures["ticket_planner"], [])

        with self.peer.guard:
            self.peer.responders["ticket_planner"] = (first_consultation, False)
        self.queue("compact", summarize)
        first_coder = len(self.peer.captures["ticket_coder"])
        self.queue("ticket_coder", tool_reply("finish", "use-first-advice", summary="Ready to use the test advice."))
        self.request("POST", route + "/replan", {"reason": explicit_request})
        advised = self.settled_ticket(route)
        source, resumed = self.single_compaction("ticket_planner")
        self.assertEqual(findings["resumed"], resumed)
        planner = self.peer.captures["ticket_planner"]
        self.assertEqual(advised["consumed"]["model_calls"], len(planner) + len(self.peer.captures["ticket_coder"]) + 1)
        self.assertTrue(any(c["plan"].get("status") == "sliced" for c in advised["cycles"]))
        self.assertTrue(all(c["progress"]["model_calls"] <= 2 for c in advised["cycles"]))
        compact_index = planner.index(resumed)
        self.assertGreater(compact_index, 2)
        stats = [self.append_only(before, after) for i, (before, after) in enumerate(zip(planner, planner[1:]), 1)
                 if i != compact_index]
        change = observation(planner[compact_index - 1], resumed)
        self.assertTrue(change["same_tool_schema"])
        self.assertGreaterEqual(change["common_messages"], 1)
        retained_task = next(row for row in planner[0]["messages"]
                             if row["role"] == "user" and explicit_request in (row.get("content") or ""))
        self.assertIn(retained_task, resumed["messages"])
        record("planner_across_slices", {"within_live_context": stats, "compact_change": change})
        recovered = findings.get("recovered", {})
        locator = findings["locator"]
        self.assertEqual(recovered.get("locator"), locator, recovered.get("error"))
        original = next(row for row in recovered["messages"] if row["locator"] == locator)
        self.assertEqual(original["role"], "tool")
        prior_id = original["tool_call_id"]
        self.assertIn(prior_id, [row.get("tool_call_id") for row in source if row.get("locator") == locator])
        first_receipt = next(row for request in planner for row in request["messages"]
                             if row.get("tool_call_id") == prior_id)
        self.assertEqual(original["content"], first_receipt["content"])
        self.assertIn(private_marker, original["content"])
        self.assertFalse(any(row.get("tool_call_id") == prior_id for row in resumed["messages"]))

        continued = self.peer.captures["ticket_coder"][first_coder:]
        self.assertTrue(continued)
        self.assertIn(first_advice.encode(), encoded(continued[0]))
        self.assertIn(goal, [row["content"] for row in continued[0]["messages"] if row["role"] == "user"])
        self.assertIn("initial-coder-read", [row.get("tool_call_id") for row in continued[0]["messages"]])
        self.assertEqual(advised["baseline_run_id"], first["baseline_run_id"])
        self.assertNotIn(private_marker.encode(), encoded(continued))
        self.assertNotIn(locator.encode(), encoded(continued))

        next_planner = len(planner)
        next_coder = len(self.peer.captures["ticket_coder"])
        with self.peer.guard:
            self.peer.responders["ticket_planner"] = (independent_consultation, False)
        self.queue("ticket_coder", tool_reply("finish", "use-second-advice", summary="Use the current baseline."))
        self.request("POST", route + "/replan",
                     {"reason": "Independently review empty input. " + reopen_label + locator})
        final = self.settled_ticket(route)
        rejected = findings.get("outside", {})
        self.assertRegex(rejected.get("error", ""), r"(?i)scope|authori[sz]|unavailable|unknown|not found|permission")
        self.assertNotIn(private_marker.encode(), encoded(planner[next_planner:]))
        further = self.peer.captures["ticket_coder"][next_coder:]
        self.assertTrue(further)
        self.assertIn(second_advice.encode(), encoded(further[0]))
        self.assertNotIn(private_marker.encode(), encoded(further))
        self.assertEqual(final["baseline_run_id"], first["baseline_run_id"])
        self.assertEqual(len(self.peer.captures["compact"]), 1)
        self.assertEqual(self.runtime.tickets_service._planning, {})
        self.assertFalse(any(key[0] == "ticket_planner" for key in self.runtime.providers._contexts))

    def test_coder_keeps_a_compacted_prefix_when_continuing_in_a_new_cycle(self):
        project = self.vector_project()
        notes = self.project_dir / "recorded-checks"
        notes.mkdir()
        for index in range(20):
            (notes / f"validation-{index:02d}.txt").write_text(
                f"Validation notes for dataset {index}.\n" + ("Inspected and matched. " * 145),
                encoding="utf-8", newline="\n",
            )
        self.runtime.providers.save({**self.profile, "context_window": 56000})
        transitions = {}
        pending = None
        goal = "Check the recorded input validations for this vector operator and carry the usable notes forward."
        summary = "Recorded validations matched. Keep the approved scope when starting the next cycle."

        def continue_after_compaction(request):
            nonlocal pending
            last = request["messages"][-1]
            if "before" in transitions:
                transitions["after"] = request
                return tool_reply("finish", "finish-carried-summary", summary="The approved checks carried into this cycle.")
            if work_summary(request):
                transitions["before"] = request
                return tool_reply("continue_cycle", "carry-summary", summary="Carry these checks into the next cycle.")
            if pending is None:
                if last.get("tool_call_id") != "list-recorded-checks":
                    return tool_reply("list_files", "list-recorded-checks", path="recorded-checks")
                pending = iter(entry["path"] for entry in json.loads(last["content"]) if not entry["directory"])
            paths = [path for path in (next(pending, None), next(pending, None)) if path is not None]
            if not paths:
                return tool_reply("finish", "finish-without-compaction", summary="History did not compact.")
            return tool_group(*[("read_file", Path(path).stem, {"path": path}) for path in paths])

        with self.peer.guard:
            self.peer.responders["ticket_coder"] = (continue_after_compaction, False)
        self.queue("compact", reply(summary))
        ticket = self.request("POST", "/api/tickets", {"project_id": project["id"],
            "goal": goal,
            "options": {"budget_grant": {"max_cycles": 2, "max_evals": 2}}})
        final = self.settled_ticket(f"/api/tickets/{ticket['id']}")
        source, resumed = self.single_compaction("ticket_coder")
        self.assertIn("after", transitions, "Coder did not resume its next cycle with a compacted history")
        self.assertEqual(final["consumed"]["cycles"], 2)
        self.assertEqual(final["consumed"]["model_calls"], len(self.peer.captures["ticket_coder"]) + 1)
        self.assertEqual(final["cycles"][0]["progress"]["outcome"], "continue")
        self.assertEqual(self.peer.captures["ticket_planner"], [])
        before, after = transitions["before"], transitions["after"]
        self.assertEqual(before, resumed)
        stats = self.append_only(before, after)
        self.assertEqual(work_summary(after), SUMMARY_PREFIX + summary)
        self.assertIn(goal, [row["content"] for row in after["messages"] if row["role"] == "user"])
        compacted_ids = {row["tool_call_id"] for row in source if row["role"] == "tool"}
        self.assertTrue(compacted_ids)
        self.assertFalse(any(row.get("tool_call_id") in compacted_ids for row in after["messages"]))
        self.assertEqual(after["messages"][-1]["role"], "user")
        orientation, new_facts = after["messages"][-1]["content"].split("\n", 1)
        self.assertEqual(orientation, "Recorded inputs for this cycle:")
        self.assertEqual(json.loads(new_facts)["attempt_no"], 2)
        continue_call, carried = after["messages"][-3:-1]
        self.assertEqual(continue_call["tool_calls"][0]["id"], "carry-summary")
        self.assertEqual(carried["tool_call_id"], "carry-summary")
        record("coder_compacted_prefix_across_cycles", stats)

    def test_published_stage_survives_compaction_and_a_scheduler_boundary(self):
        project = self.reduction_project()
        for i in range(20):
            (self.project_dir / f"notes-{i}.txt").write_text(
                f"Reference {i}. " + "Saved per-input totals. " * 160, encoding="utf-8")
        self.runtime.providers.save({**self.profile, "context_window": 56000})
        self.queue("ticket_coder", tool_group(
            ("write_file", "block", {"path": "plan.json", "content": '{"block": 4}'}),
            ("run_eval", "verify", {})))
        self.queue("ticket_coder", tool_reply("deliver", "save", summary="两块归约的核验版已留存。"))
        inspected = []

        def summarize(request):
            delivery = next(row for row in compact_source(request) if row.get("tool_call_id") == "save")
            receipt = json.loads(delivery["content"])
            return reply(f"Published stage {receipt['delivery_id']} references verified run {receipt['run_id']}.")

        self.queue("compact", summarize)

        def inspect(request):
            if inspected:
                return tool_reply("finish", "end", summary="核对已交付的版本后，等待新的数据。")
            if work_summary(request):
                inspected.append(request)
                return tool_reply("read_file", "after-compaction", path="plan.json")
            index = len(self.peer.captures["ticket_coder"]) - 3
            if index >= 20:
                return tool_reply("finish", "end-without-compaction", summary="History did not compact.")
            return tool_reply("read_file", f"check-{index}", path=f"notes-{index}.txt")

        self.peer.responders["ticket_coder"] = (inspect, False)
        task = self.request("POST", "/api/tickets", {"project_id": project["id"],
            "goal": "请持续缩减归约中间结果。保留通过核验的版本，然后和各批输入记录核对。",
            "options": {"continue_research": True, "budget_grant": {"max_model_calls_per_cycle": 1,
                        "max_cycles": 20, "max_evals": 5}}})
        route = f"/api/tickets/{task['id']}"
        final = self.wait_until(lambda: self.request("GET", route),
                                lambda row: row["wait_reason"] or row["status"] not in {"queued", "running"}, timeout=25)
        self.assertEqual(final["wait_reason"], "no_new_evidence", final["summary"])
        stage, = final["deliveries"]
        self.assertEqual(stage["run_id"], final["champion_run_id"])
        self.assertEqual(final["consumed"]["evals"], 2)
        source, resumed = self.single_compaction("ticket_coder")
        self.assertEqual(inspected, [resumed])
        self.assertTrue(any(row.get("tool_call_id") == "save" for row in source))
        summary = work_summary(resumed)
        self.assertIn(stage["id"], summary)
        self.assertIn(stage["run_id"], summary)
        self.assertNotIn("两块归约的核验版", summary)
        self.assertFalse(any(row.get("tool_call_id") == "save" for row in resumed["messages"]))
        coder = self.peer.captures["ticket_coder"]
        self.assertEqual(final["consumed"]["model_calls"], len(coder) + 1)
        self.assertTrue(all(row["progress"]["model_calls"] <= 1 for row in final["cycles"]))
        before, after = coder[-2:]
        self.assertEqual(before, resumed)
        self.assertEqual(after["messages"][-1]["tool_call_id"], "after-compaction")
        self.assertEqual(json.loads(after["messages"][-1]["content"])["content"].strip(), '{"block": 4}')
        raw = self.request("GET", f"{route}/deliveries/{stage['id']}", raw=True)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), stage["digest"])
        with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
            self.assertEqual(json.loads(bundle.read("source/plan.json")), {"block": 4})
        record("published_stage_after_compaction", self.append_only(before, after))

    def test_an_invalid_batch_on_the_last_call_of_a_slice_can_be_corrected_on_the_next(self):
        project = self.vector_project()
        snapshot = (self.project_dir / "vector_add.py").read_text(encoding="utf-8")
        self.queue("ticket_coder", tool_group(
            ("write_file", "uncommitted", {"path": "vector_add.py", "content": "not valid python!"}),
            ("read_file", "bad", {"path": "vector_add.py", "offset": 0})))
        self.queue("ticket_coder", tool_reply("read_file", "fixed", path="vector_add.py", start_line=1))
        self.queue("ticket_coder", tool_reply("deliver", "publish", summary="已核验原有实现。"))
        task = self.request("POST", "/api/tickets", {"project_id": project["id"],
            "goal": "检查当前实现，保留通过核验的源码。", "options": {"budget_grant": {
                "max_model_calls_per_cycle": 1, "max_cycles": 3, "max_model_calls": 3}}})
        done = self.settled_ticket(f"/api/tickets/{task['id']}", status="delivered")
        self.assertEqual(done["consumed"]["model_calls"], 3)
        self.assertEqual(done["consumed"]["evals"], 1)
        initial, corrected, published = self.peer.captures["ticket_coder"]
        rejected = corrected["messages"][-2:]
        self.assertEqual([m["tool_call_id"] for m in rejected], ["uncommitted", "bad"])
        self.assertIn("No calls", rejected[0]["content"])
        problem = json.loads(rejected[1]["content"])
        self.assertEqual(problem["code"], "invalid_tool_call")
        self.assertIn("start_line", problem["error"])
        self.assertIn("offset", problem["error"])
        self.assertEqual(published["messages"][-1]["tool_call_id"], "fixed")
        self.assertIn(snapshot.strip(), json.loads(published["messages"][-1]["content"])["content"])
        record("invalid_batch_across_slices", [self.append_only(initial, corrected),
                                                self.append_only(corrected, published)])

    def test_read_only_research_continues_across_single_call_cycles(self):
        project = self.vector_project()
        # A long native reply can occupy twice as much in the storage envelope
        # as on the wire. Chunking the scheduler must not cut into a live page.
        self.runtime.providers.save({**self.profile, "context_window": 262144, "max_tokens": 65536})
        self.runtime.set_advanced_settings({"history_hot_cap": 210000})
        guide = "Equal-length integer vectors are required. Two empty vectors return an empty result.\n"
        (self.project_dir / "README.md").write_text(guide, encoding="utf-8", newline="\n")
        original = (self.project_dir / "vector_add.py").read_bytes()
        goal = "请核对用法、空输入和长度要求，并确认原版的实际核验结果。保持源码不改，保留可下载的核验版，完成后等我提供新输入。"
        conclusion = "已核对文档、实现和实际基线，保留原版核验包，等待下一批输入。"
        steps = [
            ("read-guide", "fixture-note-documentation" + "a" * 40000),
            ("read-kernel", "fixture-note-implementation" + "b" * 40000),
            ("read-baseline", "fixture-note-recorded-check" + "c" * 40000),
            ("freeze-verified", "fixture-note-freeze-baseline" + "d" * 40000),
        ]

        def reasoned_tool(name, step, **arguments):
            identifier, marker = step
            response = tool_reply(name, identifier, **arguments)
            response["choices"][0]["message"]["reasoning_content"] = marker
            return response

        def read_baseline(request):
            for row in request["messages"]:
                content = row.get("content") or ""
                if row["role"] == "user" and content.startswith("Recorded inputs for this cycle:\n"):
                    baseline = json.loads(content.split("\n", 1)[1])["baseline"]
                    return reasoned_tool("read_run", steps[2], run_id=baseline["id"])
            return tool_reply("finish", "missing-baseline-receipt", summary="The baseline was unavailable.")

        self.queue("ticket_coder", reasoned_tool("read_file", steps[0], path="README.md"))
        self.queue("ticket_coder", reasoned_tool("read_file", steps[1], path="vector_add.py"))
        self.queue("ticket_coder", read_baseline)
        self.queue("ticket_coder", reasoned_tool("deliver", steps[3], summary="原版源码和基线验证可供下载。"))
        self.queue("ticket_coder", tool_reply("finish", "finish-inspection", summary=conclusion))
        ticket = self.request("POST", "/api/tickets", {"project_id": project["id"], "goal": goal,
            "options": {"continue_research": True, "criteria": {"correct": {"op": "verified"}},
                        "budget_grant": {"max_model_calls_per_cycle": 1, "max_cycles": 6, "max_evals": 3}}})
        route = f"/api/tickets/{ticket['id']}"
        final = self.wait_until(lambda: self.request("GET", route),
                                lambda row: row["wait_reason"] or row["status"] not in {"queued", "running"})
        self.assertEqual(final["wait_reason"], "no_new_evidence", final.get("summary"))
        self.assertEqual({row["plan"].get("status") for row in final["cycles"]}, {"not_requested"})
        self.assertEqual(final["summary"], conclusion)
        self.assertEqual(self.peer.captures["ticket_planner"], [])
        self.assertEqual(self.peer.captures["main_chat"], [])
        self.assertEqual([row["progress"]["model_calls"] for row in final["cycles"]], [1] * 5)
        self.assertEqual([row["progress"]["interruption"] for row in final["cycles"][:-1]],
                         ["model_call_limit"] * 4)
        baseline, = final["runs"]
        self.assertTrue(baseline["verified"])
        self.assertEqual(final["champion_run_id"], baseline["id"])
        self.assertEqual((self.project_dir / "vector_add.py").read_bytes(), original)
        published, = final["deliveries"]
        self.assertEqual(published["run_id"], baseline["id"])
        raw = self.request("GET", f"{route}/deliveries/{published['id']}", raw=True)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), published["digest"])
        with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
            self.assertEqual(bundle.read("source/vector_add.py"), original)
            self.assertEqual(bundle.read("source/README.md").decode("utf-8"), guide)
            report = json.loads(bundle.read("evaluation.json"))
            self.assertEqual(report["assessment"]["status"], "met")

        coder = self.peer.captures["ticket_coder"]
        self.assertEqual(len(coder), len(steps) + 1)
        self.assertIn(goal, [row["content"] for row in coder[0]["messages"] if row["role"] == "user"])
        transitions = []
        receipts = []
        for (identifier, marker), before, after in zip(steps, coder, coder[1:]):
            transitions.append(self.append_only(before, after))
            appended = after["messages"][len(before["messages"]):]
            self.assertEqual([row["role"] for row in appended], ["assistant", "tool"], identifier)
            assistant, tool_result = appended
            self.assertEqual(assistant["reasoning_content"], marker)
            self.assertEqual(assistant["tool_calls"][0]["id"], identifier)
            self.assertEqual(tool_result["tool_call_id"], identifier)
            receipts.append(json.loads(tool_result["content"]))
        self.assertEqual(receipts[0]["content"], guide)
        self.assertEqual(receipts[1]["content"], original.decode("utf-8"))
        self.assertEqual(receipts[2]["run_id"], baseline["id"])
        self.assertTrue(receipts[2]["evidence"]["verified"])
        self.assertEqual(receipts[3]["delivery_id"], published["id"])
        record("read_only_research_across_model_call_slices", transitions)

    def test_steering_and_restarting_from_champion_leave_expired_advice_and_history_behind(self):
        project = self.vector_project()
        original = (self.project_dir / "vector_add.py").read_text(encoding="utf-8")
        goal = "Refine this operator while keeping the numerical interface stable."
        steering = "改向后只核对空输入的行为。保留已验证的实现。"
        retired_note = "TEMPORARY-REFERENCE-733"
        steered_advice = "Try a fresh draft comparison QUESTION-51."
        draft_marker = "UNMEASURED-DRAFT-45"
        steered_marker = "UNMEASURED-DRAFT-92"
        card = self.request("POST", "/api/memory", {"topic": "Temporary work note", "body": retired_note})
        self.queue("ticket_coder", tool_reply("memory", "read-temporary-note", action="read", card_id=card["id"]))
        self.queue("ticket_coder", tool_reply("write_file", "initial-draft", path="vector_add.py",
                                            content=original + f"\n# {draft_marker}\n"))
        self.queue("ticket_coder", tool_reply("finish", "end-initial", summary="Keep the measured original available."))
        created = self.request("POST", "/api/tickets", {
            "project_id": project["id"], "goal": goal,
            "options": {"budget_grant": {"max_cycles": 3, "max_evals": 2}},
        })
        route = "/api/tickets/" + created["id"]
        first = self.settled_ticket(route)
        self.assertEqual(first["baseline_run_id"], first["champion_run_id"])
        _, with_memory, _ = self.peer.captures["ticket_coder"]
        self.assertEqual(self.peer.captures["ticket_planner"], [])
        self.assertIn(retired_note.encode(), encoded(with_memory))
        previous = first["cycles"][-1]["progress"]["handoff"]["history"]
        self.request("PUT", "/api/memory/" + card["id"], {"enabled": False, "expected_version": card["version"]})

        self.queue("ticket_planner", reply(steered_advice))
        self.queue("ticket_coder", tool_reply("history_read", "open-before-steering", locator=previous))
        self.queue("ticket_coder", tool_reply("write_file", "steered-draft", path="vector_add.py",
                                            content=original + f"\n# {steered_marker}\n"))
        self.queue("ticket_coder", tool_reply("finish", "end-steered", summary="The empty-input behavior is unchanged."))
        self.request("POST", route + "/steer", {"message": steering})
        second = self.settled_ticket(route)
        after_steer = self.peer.captures["ticket_coder"][3:]
        self.assertEqual(len(after_steer), 3)
        plan_request, = self.peer.captures["ticket_planner"]
        self.assertIn(steering.encode(), encoded(plan_request))
        self.assertIn(steered_advice.encode(), encoded(after_steer[0]))
        for marker in (draft_marker, retired_note):
            self.assertFalse(marker.encode() in encoded(after_steer), f"Steering retained {marker!r}")
        self.assertEqual(after_steer[1]["messages"][-1]["tool_call_id"], "open-before-steering")
        self.assertIn("outside authorized scopes", json.loads(after_steer[1]["messages"][-1]["content"])["error"])
        previous = second["cycles"][-1]["progress"]["handoff"]["history"]

        self.queue("ticket_coder", tool_reply("history_read", "open-before-restart", locator=previous))
        self.queue("ticket_coder", tool_reply("read_file", "read-champion", path="vector_add.py"))
        self.queue("ticket_coder", tool_reply("finish", "end-restarted", summary="The verified source was restored."))
        self.request("POST", route + "/restart", {})
        third = self.settled_ticket(route)
        after_restart = self.peer.captures["ticket_coder"][6:]
        self.assertEqual(len(after_restart), 3)
        self.assertEqual(third["champion_run_id"], first["champion_run_id"])
        for boundary in (after_steer, after_restart):
            self.assertIn(goal, [row["content"] for row in boundary[0]["messages"] if row["role"] == "user"])
            self.assertIn(steering, [row["content"] for row in boundary[0]["messages"] if row["role"] == "user"])
        self.assertEqual(after_restart[1]["messages"][-1]["tool_call_id"], "open-before-restart")
        self.assertIn("outside authorized scopes", json.loads(after_restart[1]["messages"][-1]["content"])["error"])
        restored = after_restart[-1]["messages"][-1]
        self.assertEqual(restored["tool_call_id"], "read-champion")
        self.assertEqual(json.loads(restored["content"])["content"], original)
        for marker in (steered_advice, draft_marker, steered_marker, retired_note):
            self.assertFalse(marker.encode() in encoded(after_restart), f"Restart retained {marker!r}")
        self.assertEqual(self.peer.captures["ticket_planner"], [plan_request])

    def test_web_activity_does_not_replace_the_prior_tool_group_in_main_chat(self):
        project = self.reduction_project()
        _, first = self.chat("Read the local plan.", tool_reply("read_file", "first-read", path="plan.json"),
                             project_id=project["id"])
        page = self.request("GET", "/api/chat/messages?activity=1")
        self.assertEqual(page["activity"], [{"turn_id": page["turn"]["id"], "tools": [
            {"name": "read_file", "succeeded": 1, "failed": 0}]}])
        self.assertNotIn("plan.json", json.dumps(page["activity"]))
        self.assertNotIn("tool", [item["role"] for item in page["messages"]])
        second, = self.chat("What did you just read?", project_id=project["id"])
        self.append_only(first, second)
        messages = second["messages"]
        call = next(item for row in messages for item in row.get("tool_calls", ()) if item["id"] == "first-read")
        self.assertEqual(json.loads(call["function"]["arguments"])["path"], "plan.json")
        result = next(row for row in messages if row.get("tool_call_id") == "first-read")
        self.assertEqual(json.loads(json.loads(result["content"])["content"]), {"block": 1})

    def test_two_projects_with_the_same_file_and_a_cleared_selection_keep_the_old_wire_prefix(self):
        left = self.reduction_project()
        right_dir = self.root / "second"
        right_dir.mkdir()
        (right_dir / "plan.json").write_text('{"depth": 3}', encoding="utf-8")
        right = self.request("POST", "/api/projects", {"root": str(right_dir), "name": "Second"})
        question = "  当前工程里的 plan.json 管什么？\n"

        def ask(**selection):
            sent, observed = self.chat(question, tool_reply("read_file", f"read-{self.user_index}", path="plan.json"),
                                       **selection)
            tag, text = sent["messages"][-1]["content"].split("\n", 1)
            self.assertEqual(text, question)
            data = json.loads(tag.removeprefix("[Workspace ").removesuffix("]"))
            row = [r for r in self.request("GET", "/api/chat/messages")["messages"] if r["role"] == "user"][-1]
            self.assertEqual((row["content"], row["id"]), (question, data["user_message_id"]))
            return data, json.loads(observed["messages"][-1]["content"])

        selection, contents = ask(project_id=left["id"])
        self.assertEqual(selection["active_project_id"], left["id"])
        self.assertEqual(json.loads(contents["content"]), {"block": 1})
        _, listed = self.chat("查看工程限制。", tool_reply("list_projects", "scope"))
        visible = json.loads(listed["messages"][-1]["content"])
        self.assertEqual(next(p for p in visible if p["active"])["contract"]["writable"], ["plan.json"])
        selection, contents = ask(project_id=right["id"])
        self.assertEqual(selection["active_project_id"], right["id"])
        self.assertEqual(selection["active_project_name"], "Second")
        self.assertEqual(json.loads(contents["content"]), {"depth": 3})
        self.request("POST", "/api/projects", {"root": str(right_dir), "name": "Renamed"})
        inherited, contents = ask()
        self.assertEqual(inherited["active_project_id"], right["id"])
        self.assertEqual(inherited["active_project_name"], "Renamed")
        self.assertEqual(json.loads(contents["content"]), {"depth": 3})
        unbound, contents = ask(project_id=None)
        self.assertIsNone(unbound["active_project_id"])
        self.assertNotIn("active_project_name", unbound)
        self.assertIn("error", contents)
        retry = {"message": question, "client_turn_id": f"prefix-fixture-{self.user_index}"}
        self.request("POST", "/api/chat/messages", {**retry, "project_id": None}, status=202)
        self.request("POST", "/api/chat/messages", retry, status=202)
        self.request("POST", "/api/chat/messages", {**retry, "project_id": left["id"]}, status=409)
        # A delayed retry with an implicit selection still belongs to the
        # original project. An explicit change cannot reuse its key.
        bound = {**retry, "client_turn_id": f"prefix-fixture-{self.user_index - 1}"}
        self.request("POST", "/api/chat/messages", bound, status=202)
        self.request("POST", "/api/chat/messages", {**bound, "project_id": None}, status=409)
        _, listed = self.chat("现在有选中的工程吗？", tool_reply("list_projects", "after-clear"))
        self.assertFalse(any(p["active"] for p in json.loads(listed["messages"][-1]["content"])))
        main = self.peer.captures["main_chat"]
        self.assertEqual(len(main), 12)
        record("workspace_selection", [self.append_only(a, b) for a, b in zip(main, main[1:])])

    def test_implicit_selection_never_returns_to_an_older_project_or_a_previous_chat(self):
        left = self.vector_project()
        right = self.request("POST", "/api/projects", {"root": str(self.root / "web")})
        self.chat("Read the first project.", project_id=left["id"])
        self.chat("Read the second project.", project_id=right["id"])
        self.request("DELETE", "/api/projects/" + right["id"])
        sent, listed = self.chat("Which project is active?", tool_reply("list_projects", "archived"))
        self.assertIn('"active_project_id":null', sent["messages"][-1]["content"])
        self.assertFalse(any(p["active"] for p in json.loads(listed["messages"][-1]["content"])))
        self.chat("Return to the first project.", project_id=left["id"])
        self.request("POST", "/api/chat/reset", {})
        sent, listed = self.chat("Start fresh.", tool_reply("list_projects", "fresh"))
        self.assertEqual(sent["messages"][-1]["content"], "Start fresh.")
        self.assertFalse(any(p["active"] for p in json.loads(listed["messages"][-1]["content"])))

    def test_paging_changes_only_the_selected_window_and_then_stabilizes(self):
        self.runtime.providers.save({**self.profile, "context_window": 32768})
        prior = None
        for index in range(16):
            request, = self.chat(f"PAGE-HISTORY-{index:02d} " + "p" * 2500)
            if prior is not None and b"Older context is outside this page" in encoded(request):
                break
            prior = request
        else:
            self.fail("The actual model requests never reached a history page")
        stats = observation(prior, request)
        self.assertTrue(stats["same_tool_schema"], stats)
        self.assertLess(stats["common_messages"], stats["old_messages"], stats)
        self.assertNotIn(b"PAGE-HISTORY-00", encoded(request))
        self.assertIn(b"PAGE-HISTORY-00", encoded(self.request("GET", "/api/chat/messages?limit=50")))
        next_request, = self.chat("Add a short follow-up within the new page.")
        record("paging", {"first_boundary": stats, "append_after_boundary": self.append_only(request, next_request)})

    def test_revoking_a_pin_removes_existing_pin_and_tool_copy(self):
        marker = "PINNED-REFERENCE-TO-REVOKE-4321"
        card = self.request("POST", "/api/memory", {"topic": "Temporary office rule", "body": marker, "pinned": True})
        before = self.chat("Read the temporary preference.", tool_reply("read_memory", "old-pin", card_id=card["id"]))[-1]
        seen = [message for message in before["messages"] if marker.encode() in encoded(message)]
        self.assertEqual({message["role"] for message in seen}, {"user", "tool"})
        self.request("PUT", "/api/memory/" + card["id"], {"enabled": False, "expected_version": card["version"]})
        after, = self.chat("Use the latest authorized preference.")
        stats = observation(before, after)
        self.assertTrue(stats["same_tool_schema"], stats)
        self.assertLess(stats["common_messages"], stats["old_messages"], stats)
        self.assertNotIn(marker.encode(), encoded(after))
        record("revocation", stats)
