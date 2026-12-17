"""Stage 5 acceptance on the published Vue assets and a real loopback workspace."""

import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from ascendfirst.eval import ProjectContract, VERIFIED, source_identity
from ascendfirst.providers import usage_totals
from ascendfirst.runtime import EventHub, Runtime
from ascendfirst.server import CLIENT_HEADER, TOKEN_HEADER, WorkspaceServer
from ascendfirst.store import encode, new_id, now


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
SOURCE = ROOT / "frontend" / "src"
TAURI = ROOT / "desktop" / "src-tauri"
EVE_SHA256 = {
    "app.js": "e50ce00bb7854300d59339244f644341c45b026d8c8248dd002770d71e24ccc2",
    "index.html": "f03d2a5d8ba01795246d70911255f5962db11fc9766c10c613d38b5c45383b7e",
    "project-intake.js": "99384e5fe78803fdda04bb20b4b864968905b8768ce8747df2a3514811212e3c",
    "style.css": "6d67ec5441a83ebbf6983583ee78cd6163d07a60f710caf5a404645dd14eb022",
}


class FrontendDesktopIntegration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.project = self.scratch / "example"
        self.project.mkdir()
        self.runtime = Runtime(self.scratch / "state")
        self.addCleanup(self.runtime.close)
        self.runtime.providers.complete = lambda *args, **kwargs: {
            "role": "assistant", "content": "Acceptance reply", "reasoning_content": "private trace"}
        self.server = WorkspaceServer(self.runtime, port=0, web_dir=os.environ.get("ASCENDFIRST_TEST_WEB_DIR"))
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.session, _ = self.http("GET", "/api/session")

    def stop_server(self):
        self.server.stopping.set()
        self.server.shutdown()
        self.thread.join(3)

    def http(self, method, path, body=None, *, status=200, headers=None, raw=False):
        request_headers = dict(headers or {})
        if method != "GET":
            request_headers[TOKEN_HEADER] = self.session["csrf_token"]
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request(method, path, json.dumps(body) if body is not None else None, request_headers)
            response = conn.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, data[:200])
            return (data if raw else json.loads(data)), response.headers
        finally:
            conn.close()

    def seed_frozen_zip(self, db, ticket, run_id, source):
        delivery_id = new_id()
        path = self.scratch / f"delivery-{delivery_id}.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("source/example.py", source)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        db.execute("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?)", (
            delivery_id, ticket["id"], ticket["attempt_no"], run_id, digest,
            encode({"path": str(path), "hash": digest, "size": path.stat().st_size}), now(),
        ))
        return delivery_id, digest

    def seed_delivery(self):
        project = self.runtime.store.save_project({"root": str(self.project)})
        ticket = self.runtime.store.create_ticket(project["id"], "Frontend acceptance ticket", status="delivered")
        run_id = new_id()
        with self.runtime.store.transaction() as db:
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                run_id, ticket["id"], ticket["attempt_no"], None, None, "a" * 64, "b" * 64,
                "independent_reference_verified", 1, encode({}), encode({"verified": True}), now(),
            ))
            db.execute("UPDATE tickets SET baseline_run_id=?,champion_run_id=? WHERE id=?",
                       (run_id, run_id, ticket["id"]))
            delivery_id, digest = self.seed_frozen_zip(db, ticket, run_id, "print(7)\n")
        return ticket["id"], delivery_id, digest

    def seed_web_versions(self, project_id, name, criteria, contract):
        """Frozen, promoted and most recent versions have different timings and source objects."""
        from ascendfirst.actions import ExecutionGrant
        from ascendfirst.source_versions import record_evaluation

        store = self.runtime.store
        spec = ProjectContract.from_dict(contract, root=self.project)
        (self.project / "example.py").write_bytes(b"print(1)\n")
        grant = ExecutionGrant.freeze(spec, {})
        task = store.create_ticket(project_id, name, {
            "contract": spec.as_dict(), "criteria": criteria, "continue_research": True,
            "execution_grant": grant.as_dict(),
        }, status="completed")
        run_ids = []
        for i, elapsed in enumerate((100, 89, 84, 88), start=1):
            run_id = new_id()
            code = f"print({i})\n".encode()
            blob = store.put_object(code)
            source = {**grant.source_manifest, "example.py": {"hash": blob["hash"], "mode": 0}}
            digest = source_identity(source)
            manifest = {"source_hash": digest, "source": {**source, "example.py": {**blob, "mode": 0}},
                        "artifacts": [], "contract_digest": grant.contract_digest,
                        "identity": {"source_identity": digest, "measurement_protocol": "fixed",
                                     "environment_fingerprint": "fixture", "input_set_digest": "fixture-inputs"}}
            evidence = {"verified": True, "metrics": {"latency": elapsed}, "promoted": i < 4}
            with store.transaction() as db:
                manifest["version_id"] = record_evaluation(db, task, spec, run_id, manifest, None, baseline=i == 1)
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                    run_id, task["id"], 1, None, None, digest, hashlib.sha256(run_id.encode()).hexdigest(),
                    VERIFIED, 1, encode(manifest), encode(evidence), now(),
                ))
                if i == 2:
                    self.seed_frozen_zip(db, task, run_id, code)
            run_ids.append(run_id)
        store.write("UPDATE tickets SET baseline_run_id=?,champion_run_id=? WHERE id=?",
                    (run_ids[0], run_ids[2], task["id"]))
        return task["id"]

    def seed_workbench_assessment(self, *, web=False):
        contract = {"writable": ["example.py"], "stages": {"verify": ["fixture"]},
                    "metrics": [{"name": "latency", "unit": "us", "direction": "min"}],
                    "target": {"type": "ssh", "host": "fixture-a", "python": "/opt/original/bin/python",
                               "resource_id": "physical-a", "environment_fingerprint": "host-a",
                               "env": {"AF_NPU_ARCH": "fixture", "AF_CANN_SET_ENV": "/opt/original/env.sh"}}}
        ProjectContract.from_dict(contract, root=self.project).save()
        project = self.runtime.store.save_project({"root": str(self.project)})
        same_target, _ = self.http("POST", "/api/targets", {"name": "Same test host", "type": "ssh", "host": "fixture-a"})
        new_target, _ = self.http("POST", "/api/targets", {"name": "Other test host", "type": "ssh", "host": "fixture-b",
                                                           "python": "/opt/other/bin/python", "env": {"AF_CANN_HOME": "/opt/other"}})
        obj = self.runtime.store.put_object(b"print(7)\n")
        manifest = {"source": {"example.py": {"hash": obj["hash"], "mode": 0o644}}, "artifacts": [], "contract_digest": "a" * 64}
        evidence = {"verified": True, "metrics": {"latency": 94}}

        def completed_work(name, status, criteria, *, project_contract=contract, budget=None):
            ticket = self.runtime.store.create_ticket(project["id"], name, {
                "contract": project_contract, "criteria": criteria, "continue_research": status == "completed",
                **({"execution_grant": {"budget_grant": budget}} if budget else {}),
            }, status=status)
            ticket_id = ticket["id"]
            with self.runtime.store.transaction() as db:
                run_id = new_id()
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                    run_id, ticket_id, ticket["attempt_no"], None, None, source_identity(manifest["source"]), "b" * 64,
                    VERIFIED, 1, encode(manifest), encode(evidence), now(),
                ))
                db.execute("UPDATE tickets SET baseline_run_id=?,champion_run_id=? WHERE id=?", (run_id, run_id, ticket_id))
            return ticket_id

        objectives = {
            "latency": {"metric": "latency", "op": "improve_percent", "value": 10, "unit": "%"},
            "review": {"requirement": "保持既有接口"}, "verified": {"op": "verified"},
        }
        ticket_id = (self.seed_web_versions(project["id"], "Frontend assessment ticket", objectives, contract)
                     if web else completed_work("Frontend assessment ticket", "completed", objectives))
        planner_usage = usage_totals([{"input_tokens": 100, "output_tokens": 17, "cache_read_input_tokens": 10}, {}])
        coder_usage = usage_totals([{}, {"input_tokens": 900, "cache_read_input_tokens": 450}])
        progress = {"model_calls": 4, "model_usage": {
            "ticket_planner": {**planner_usage, "logical_calls": 1, "http_attempts": 2},
            "ticket_coder": {**coder_usage, "logical_calls": 2, "http_attempts": 2},
        }}
        self.runtime.store.write("UPDATE cycles SET progress=? WHERE ticket_id=?", (encode(progress), ticket_id))
        sample_metric = "同向配对时延"
        blocked_contract = {**contract, "metrics": [*contract["metrics"], {"name": sample_metric, "unit": "us", "direction": "min"}]}
        cases = {"blocked": completed_work("Frontend blocked freeze fixture", "blocked", {
            "verified": {"op": "verified"}, "fixture-small-sample": {"metric": sample_metric, "op": "improve_percent", "value": 10},
        }, project_contract=blocked_contract)}
        cases.update({status: completed_work(f"Frontend {status} freeze fixture", status, {"verified": {"op": "verified"}})
                      for status in ("failed", "paused", "stopped")})
        cases["stopped-with-champion"] = completed_work("Frontend stopped-with-champion freeze fixture", "stopped",
            {"verified": {"op": "verified"}}, budget={"max_seconds": 36 * 3600, "max_model_calls": 240})
        draft = self.runtime.store.state_dir / "tickets" / cases["blocked"] / "attempts" / "1" / "draft"
        draft.mkdir(parents=True)
        (draft / "example.py").write_text("# retained local draft\n", encoding="utf-8")
        self.runtime.store.write("UPDATE cycles SET plan=? WHERE ticket_id=?", (encode({"steps": ["Inspect failure"]}), cases["blocked"]))
        self.runtime.store.write("UPDATE tickets SET champion_run_id=NULL WHERE id=?", (cases["stopped"],))
        failures = {
            "blocked": {"status": "environment_unavailable", "verified": False, "preparation": {
                "status": "failed", "step": "install", "category": "network_unavailable", "packages": ["fixture==1"],
                "attempts": [{"source": "pypi", "step": "install", "category": "network_unavailable", "status": "failed"}],
                "error": "Package download timed out.",
            }},
            "failed": {"status": "cleanup_unknown", "verified": False, "failed_side": "reference",
                       "stages": [{"name": "verify", "exit_code": 9}],
                       "error": "Cleanup receipt missing. " + "Pending process state. " * 14 + "Cleanup tail marker."},
        }
        log = self.runtime.store.put_object(b"Begin stage log\n" + b"." * 2600 + b"End stage log")
        changed = self.runtime.store.put_object(b"print(8)\n")
        source = {"example.py": {"hash": changed["hash"], "mode": 0}}
        blocked = self.runtime.store.ticket(cases["blocked"])
        baseline_id, winner_id = blocked["baseline_run_id"], new_id()
        observed = {"verified": True, "comparison_context": {"measurement": "matching fixture conditions"}}
        baseline = {**observed, "metrics": {**evidence["metrics"], sample_metric: 1000}}
        paired = {"reference_run_id": baseline_id, "samples": [
            {"order": order, "a": baseline, "b": {**observed, "metrics": {sample_metric: value}}}
            for order, value in (("AB", 888), ("BA", 866))
        ]}
        winner = {**observed, "metrics": {**evidence["metrics"], sample_metric: 877}, "paired": paired}
        with self.runtime.store.transaction() as db:
            db.execute("UPDATE runs SET result=? WHERE id=?", (encode(baseline), baseline_id))
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                winner_id, blocked["id"], blocked["attempt_no"], baseline_id, baseline_id, source_identity(source), "e" * 64,
                VERIFIED, 4, encode({**manifest, "source": source}), encode(winner), now(),
            ))
            db.execute("UPDATE tickets SET champion_run_id=? WHERE id=?", (winner_id, blocked["id"]))
            for status, failure in failures.items():
                snapshot = {}
                if status == "failed":
                    snapshot = {"source": source, "diff": "-print(7)\n+print(8)\n",
                                "artifacts": [{"sample": 1, "stage": "verify", "name": "stderr.log", **log}]}
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                    new_id(), cases[status], 1, None, None, source_identity(source), "d" * 64,
                    failure["status"], 1, encode(snapshot), encode(failure), now(),
                ))
        self.runtime.steer_ticket(cases["paused"], "只核对独立校验结果。", {"criteria": {"verified": {"op": "verified"}}})
        inline_root = self.scratch / "inline fixture"
        inline_root.mkdir()
        (inline_root / "kernel.asc").write_text("fixture source\n", encoding="utf-8")
        (inline_root / "verify.py").write_text('print(\'{"checks_passed":true}\')\n', encoding="utf-8")
        (inline_root / "bench.py").write_text('print(\'{"elapsed_us":12.5}\')\n', encoding="utf-8")
        fixture_script = ('# <script>window.approvalPreviewRan = true</script>\n'
                          + ''.join(f'# Review line {number}\n' for number in range(1, 21))
                          + 'raise RuntimeError("approval fixture must not execute")\n')
        policy = self.runtime.actions.policy()
        self.runtime.actions.set_policy(policy["mode"], [*policy["roots"], str(inline_root.resolve())], policy["mounts"],
                                        {**policy["budget_grant"], "max_model_calls": 240}, expected_version=policy["revision"])
        normal_reply = self.runtime.providers.complete
        inline_purposes = []

        def complete(messages, *args, **kwargs):
            latest = messages[-1] if messages else {}
            if latest.get("role") == "user" and latest.get("content") == "Fixture refine assessment":
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "fixture-revision", "name": "steer_ticket",
                    "arguments": {"ticket_id": ticket_id, "approval_reason": "请确认更新验收目标并在达标后收尾。",
                                  "changes": {"continue_research": False, "criteria": {
                        "latency": {"metric": "latency", "op": "improve_percent", "value": 15, "unit": "%"}, "review": None,
                        "verified": {"op": "verified"},
                    }}}}]}
            purpose = kwargs.get("purpose")
            if purpose == "main_chat" and latest.get("role") == "user" and latest.get("content") == "Fixture inspect inline approval":
                inline_purposes.append(purpose)
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "fixture-inline-handoff", "name": "delegate",
                    "arguments": {"outcome": "verified_delivery", "root": str(inline_root.resolve())}}]}
            if purpose == "project_intake":
                # Intake can resume after a rejection. The fixture must accept
                # the decision, not propose the same ticket on every call.
                if "project_intake" in inline_purposes:
                    return {"role": "assistant", "content": "已取消这次建单。"}
                inline_purposes.append(purpose)
                return {"role": "assistant", "content": "", "tool_calls": [{"id": "fixture-inline", "name": "create_ticket",
                    "arguments": {"approval_reason": "核对这份工程的自定义评测脚本后再建单", "contract": {
                        "writable": ["kernel.asc"], "trusted_execution": ["verify.py", "bench.py"],
                        "stages": [{"name": "10", "command": ["{python}", "{script}"], "script": fixture_script,
                                    "verify": True, "timeout": 8, "stdout_json": {"verified": "checks_passed"}},
                                   {"name": "2", "command": ["{python}", "bench.py"],
                                    "stdout_json": {"metrics": {"latency": "elapsed_us"}}}],
                        "metrics": [{"name": "latency", "direction": "min", "unit": "us"}],
                        "target": {"type": "local", "env": {"FIXTURE_TOKEN": "inline-secret-fixture"}},
                    }}}]}
            return normal_reply(messages, *args, **kwargs)

        self.runtime.providers.complete = complete
        inline = self.runtime.route("Fixture inspect inline approval")
        self.assertEqual(inline_purposes, ["main_chat", "project_intake"])
        approval, = inline["approvals"]
        preview, _ = self.http("GET", f'/api/approvals/{approval["id"]}')
        self.assertEqual([stage["name"] for stage in preview["execution_stages"]], ["10", "2"])
        self.assertEqual(preview["execution_stages"][0]["script"], fixture_script)
        response, = [row["content"]["content"] for row in self.runtime.store.messages("router") if row["role"] == "tool"
                     and row["content"].get("tool_call_id") == "fixture-inline"]
        self.assertEqual(json.loads(response), {"approval": {key: approval[key] for key in ("id", "kind", "status", "digest")}})
        base = "https://www.hiascend.com/doc_center/source/zh/CANNCommunityEdition/791"
        pages = {base + "/index/index.html": b'<a href="../API/ascendcopapi/index.html">Ascend C API</a>',
                 base + "/API/ascendcopapi/index.html": b'<a href="GetBlockIdx.html">GetBlockIdx</a>',
                 base + "/API/ascendcopapi/GetBlockIdx.html": b'<h1>GetBlockIdx</h1><p>Original official fixture.</p>'}
        self.runtime.knowledge.official.fetch = pages.__getitem__
        return [ticket_id, project["id"], same_target["id"], new_target["id"], encode(cases), approval["id"]]

    def seed_workbench_handoff(self):
        root = self.scratch / "handoff fixture"
        root.mkdir()
        (root / "example.py").write_text("value = 7\n", encoding="utf-8")
        (root / "verify.py").write_text(
            "from pathlib import Path\nimport sys\n"
            "Path(sys.argv[1]).write_text('{\"verified\":true,\"metrics\":{\"value\":7}}', encoding='utf-8')\n",
            encoding="utf-8",
        )
        project = self.runtime.save_contract(root, {
            "writable": ["example.py"], "target": {"type": "local", "python": sys.executable},
            "stages": {"verify": {"command": ["{python}", "{source_dir}/verify.py", "{result_path}"], "verify": True}},
            "metrics": [{"name": "value", "direction": "min"}],
        })["project"]
        can_evaluate = threading.Event()
        storage = patch("ascendfirst.continuation.storage_available", side_effect=lambda _: can_evaluate.is_set())
        storage.start()
        self.addCleanup(storage.stop)
        automatic = "Fixture delegate background verification"
        manual = "Fixture delegate beyond the preapproval"
        resume = "Fixture keep the verified result after storage is available"
        fallback = self.runtime.providers.complete

        def complete(messages, *args, **kwargs):
            latest = messages[-1] if messages else {}
            content = latest.get("content")
            if latest.get("role") == "tool" and latest.get("tool_call_id") == "fixture-handoff-auto":
                return {"role": "assistant", "content": "已交给后台研发。", "tool_calls": []}
            if latest.get("role") == "user" and content in (automatic, manual):
                tool = {"id": "fixture-handoff-auto" if content == automatic else "fixture-handoff-manual",
                        "name": "delegate", "arguments": {
                    "outcome": "verified_delivery",
                    "options": {"criteria": {"verified": {"op": "verified"}}, "distill": False,
                                "budget_grant": {"max_seconds": 3600 if content == automatic else 37 * 3600}},
                }}
                if content == manual:
                    tool["arguments"]["approval_reason"] = "Fixture one-time approval beyond 36 hours"
                return {"role": "assistant", "content": "", "tool_calls": [tool]}
            if latest.get("role") == "user" and content == resume:
                ticket = next(item for item in self.runtime.store.tickets() if item["goal"] == automatic)
                can_evaluate.set()
                return {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "fixture-steer", "name": "steer_ticket", "arguments": {"ticket_id": ticket["id"]},
                }]}
            return fallback(messages, *args, **kwargs)

        self.runtime.providers.complete = complete
        return project["id"]

    def seed_browser_reply(self, project_id, ticket_id, delivery_id):
        prompt = "Fixture render a long Markdown reply in Web"
        preview_prompt = "Fixture render committed thinking and a source link in Web"
        delivery_href = f"/api/tickets/{ticket_id}/deliveries/{delivery_id}"
        project_root = Path(self.runtime.store.project(project_id)["root"])
        (project_root / "web-reply-preview.md").write_text(
            "# Fixture notes\nThis is the referenced line.\nThis is the next line.\n", encoding="utf-8")
        code = "\n".join((
            '''const value = '<tag title="&">雪</tag>';''',
            r'''  printf("%s\n", value);''',
            "",
            "  // " + "very_long_identifier_" * 12,
            "",
        ))
        message = "\n\n".join((
            "# Web Markdown reply fixture",
            "这里是 **加粗的 `inline_value`**，以及内联公式 $a^2+b^2=c^2$。",
            "## 步骤与结果",
            "1. 第一项\n   - 嵌套说明\n   - 复核结果\n2. 第二项",
            "| 执行范围 | 测量边界 | 基线版本 | 当前结果 | 证据来源 |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| 局部验证 | 同步结束 | baseline-reference-run | 通过 | 原始记录 |",
            f"```javascript\n{code}\n```",
            r"$$\sum_{i=1}^n i = \frac{n(n+1)}{2}$$",
            r"保留价格 $5 与 $10、无法解析的 $\unknownmacro{}$ 和代码 `$x$`。",
            "[可用的 HTTPS 链接](https://example.invalid/markdown-report?from=fixture#result)  \n"
            "https://example.invalid/markdown-raw  \n"
            "http://example.invalid/markdown-http",
            "[脚本链接](javascript:window.__webReplyScript=1)  \n"
            "[数据链接](data:text/html,unsafe)  \n"
            "![外部图片](https://web-reply-probe.invalid/pixel.png)",
            '<img src="https://web-reply-probe.invalid/raw.png" onerror="window.__webReplyImage=1">',
            "<script>window.__webReplyScript=1</script>",
            *(f"## 复核记录 {index:02d}\n\n第 {index:02d} 项独立说明。保留验证边界、结果来源以及可供复查的正文。"
              for index in range(1, 16)),
            "## 长回复结束标记\n\n最后一段正文应当可以完整读到。",
        ))
        fallback = self.runtime.providers.complete

        def complete(messages, *args, **kwargs):
            latest = messages[-1] if messages else {}
            if kwargs.get("purpose") == "main_chat" and latest.get("role") == "user":
                if latest.get("content") == prompt:
                    return {"role": "assistant", "content": message}
                if latest.get("content") == preview_prompt:
                    # Only return the committed provider reply. The real Web submission supplies
                    # router scope, user origin, project binding, and the current chat epoch.
                    return {"role": "assistant", "wire": {"provider_family": "openai_compatible"},
                            "content": "[工作区说明](web-reply-preview.md#L2) 和 "
                                       "[外部资料](https://example.invalid/web-reply-reference)。\n\n"
                                       f"交付：`{delivery_href}`、[冻结版本]({delivery_href})、{delivery_href}。",
                            "reasoning_content": "Checked which workspace file contains the referenced line."}
            return fallback(messages, *args, **kwargs)

        self.runtime.providers.complete = complete

    def seed_browser_streaming_reply(self):
        prompt = "Fixture stream a Web reply in two parts"
        next_part = "Fixture allow the next Web reply part"
        finish = "Fixture let the Web reply finish"
        first = "流式首段：正在整理证据。"
        second = "流式续段：验证结果已经核对。"
        barriers = {next_part: threading.Event(), finish: threading.Event()}
        submit = self.runtime.submit_chat
        fallback = self.runtime.providers.complete

        def submit_chat(message, *args, **kwargs):
            result = submit(message, *args, **kwargs)
            if message in barriers:
                # Release only once the ordinary chat endpoint has accepted the queued message.
                barriers[message].set()
            return result

        def wait_for(message, cancel):
            deadline = time.monotonic() + 12
            while not barriers[message].wait(0.05):
                if cancel and cancel():
                    return False
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Browser did not submit {message!r} while the reply was streaming")
            return True

        def complete(messages, *args, **kwargs):
            latest = messages[-1] if messages else {}
            if kwargs.get("purpose") == "main_chat" and latest.get("role") == "user":
                message = latest.get("content")
                if message == prompt:
                    observe = kwargs["text_observer"]
                    observe(None)
                    observe(first)
                    if not wait_for(next_part, kwargs.get("cancel")):
                        return {"role": "assistant", "content": first}
                    observe("\n\n" + second)
                    if not wait_for(finish, kwargs.get("cancel")):
                        return {"role": "assistant", "content": first}
                    return {"role": "assistant", "content": first + "\n\n" + second}
                if message in barriers:
                    return {"role": "assistant", "content": "已处理流式续段消息。" if message == next_part else "已处理流式结束消息。"}
            return fallback(messages, *args, **kwargs)

        self.enterContext(patch.object(self.runtime, "submit_chat", new=submit_chat))
        self.enterContext(patch.object(self.runtime.providers, "complete", new=complete))

    def seed_workspace_approval_history(self):
        root = self.scratch / "approval history fixture"
        root.mkdir()
        fallback = self.runtime.providers.complete

        def complete(messages, *args, **kwargs):
            latest = messages[-1] if messages else {}
            if kwargs.get("purpose") == "main_chat" and latest.get("role") == "user":
                if latest.get("content") == "Fixture hold the active reply":
                    end = time.monotonic() + 12
                    while not kwargs["cancel"]() and time.monotonic() < end:
                        time.sleep(0.02)
                    return {"role": "assistant", "content": "Late response from cancelled turn"}
                if latest.get("content") == "Fixture keep the queued message":
                    return {"role": "assistant", "content": "Queued reply received"}
            if (kwargs.get("purpose") == "main_chat" and latest.get("role") == "user"
                    and latest.get("content") == "Fixture register a project from Web chat"):
                return {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "fixture-read-projects", "name": "list_projects", "arguments": {},
                }, {
                    "id": "fixture-register-history", "name": "workspace",
                    "arguments": {"operation": "register_project", "params": {"root": str(root)},
                                  "approval_reason": "登记这份临时工程供后续选择"},
                }]}
            return fallback(messages, *args, **kwargs)

        self.runtime.providers.complete = complete

    def seed_browser_operations(self):
        prompt = "Fixture inspect projects and the execution environment"
        stress_prompt = "Fixture exercise the Web operation transcript"
        stress_turns = set()
        starts = []
        commentary_prompt = "Fixture explain the project and environment checks as they run"
        private_argument = "fixture-private-probe-executable"
        commentary_argument = "fixture-private-timeline-executable"
        project_turns = {}
        fallback = self.runtime.providers.complete
        read_projects = self.runtime.router.list_projects
        read_tickets = self.runtime.router.list_tickets
        probe_environment = self.runtime.environments.probe
        gates = {name: threading.Event() for name in (
            "projects", "environment", "commentary-projects", "commentary-environment", "commentary-answer",
            "trace-start", "trace-end")}
        probe_gates = {private_argument: gates["environment"], commentary_argument: gates["commentary-environment"]}

        def public_reply(kwargs, content, *calls):
            observe = kwargs["text_observer"]
            observe(None)
            observe(content)
            return {"role": "assistant", "content": content, "tool_calls": list(calls),
                    "reasoning_content": "fixture-private-timeline-reasoning"}

        def complete(messages, *args, **kwargs):
            latest = messages[-1] if messages else {}
            if kwargs.get("purpose") == "main_chat":
                if latest.get("role") == "user" and latest.get("content") == stress_prompt:
                    stress_turns.add(self.runtime.router.turn_id)
                    return {"role": "assistant", "content": "我会核对工程和后台工作。", "tool_calls": [
                        {"id": "stress-" + str(i), "name": "list_tickets" if i % 2 else "list_projects",
                         "arguments": {}} for i in range(72)]}
                if latest.get("role") == "tool" and latest.get("tool_call_id") == "stress-71":
                    observe = kwargs["text_observer"]
                    observe(None)
                    observe("[[AF_FINAL]]\n")
                    parts = ["核对完成。\n\n"] + ["这些是用于检查滚动位置的流式文本。" for _ in range(96)]
                    for index, part in enumerate(parts):
                        if index % 12 == 0:
                            part = parts[index] = "\n\n" + part
                        observe(part)
                        time.sleep(.016)
                    return {"role": "assistant", "content": "[[AF_FINAL]]\n" + "".join(parts)}
                if latest.get("role") == "user" and latest.get("content") == "Fixture save a directly downloadable file":
                    return {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "web-save-1", "name": "save_file", "arguments": {"path": "sample.py", "content": "print(1)\n"}},
                        {"id": "web-save-2", "name": "save_file", "arguments": {"path": "sample.py", "content": "print(2)\n"}}]}
                if latest.get("role") == "tool" and latest.get("tool_call_id") == "web-save-2":
                    return {"role": "assistant", "content": "已保存演示脚本。"}
                if latest.get("role") == "user" and latest.get("content") == prompt:
                    project_turns[self.runtime.router.turn_id] = gates["projects"]
                    return {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "fixture-live-list", "name": "list_projects", "arguments": {}},
                        {"id": "fixture-live-probe", "name": "probe_environment",
                         "arguments": {"executables": [private_argument]}},
                    ]}
                if latest.get("role") == "tool" and latest.get("tool_call_id") == "fixture-live-probe":
                    return {"role": "assistant", "content": "Fixture operations finished."}
                if latest.get("role") == "user" and latest.get("content") == commentary_prompt:
                    project_turns[self.runtime.router.turn_id] = gates["commentary-projects"]
                    return public_reply(kwargs, "我先查看工作区有哪些工程。", {
                        "id": "fixture-timeline-list", "name": "list_projects", "arguments": {},
                    })
                if latest.get("role") == "tool" and latest.get("tool_call_id") == "fixture-timeline-list":
                    return public_reply(kwargs, "工程已查看，接下来检查执行环境。", {
                        "id": "fixture-timeline-probe", "name": "probe_environment",
                        "arguments": {"executables": [commentary_argument]},
                    })
                if latest.get("role") == "tool" and latest.get("tool_call_id") == "fixture-timeline-probe":
                    observe = kwargs["text_observer"]
                    observe(None)
                    observe("[[AF_")
                    observe("FINAL]]\n工程清单和执行环境")
                    self.assertTrue(gates["commentary-answer"].wait(12), "Browser did not observe the answer stream")
                    observe("均已核对。")
                    return {"role": "assistant", "content": "[[AF_FINAL]]\n工程清单和执行环境均已核对。"}
            return fallback(messages, *args, **kwargs)

        def simulated_read(name):
            # Keep the real runtime, SSE stream and disk writes. Only the
            # provider and time spent inside these two tools are synthetic.
            starts.append([name, time.time_ns() / 1_000_000])
            if len(starts) in (1, 72):
                gate = gates["trace-start" if len(starts) == 1 else "trace-end"]
                self.assertTrue(gate.wait(12), "Browser did not observe gated operation")
            time.sleep(.075 if len(starts) <= 28 else .003)
            return {}

        def list_tickets():
            return simulated_read("tickets") if self.runtime.router.turn_id in stress_turns else read_tickets()

        def list_projects():
            if self.runtime.router.turn_id in stress_turns:
                return simulated_read("projects")
            if gate := project_turns.get(self.runtime.router.turn_id):
                self.assertTrue(gate.wait(12), "Browser did not observe the running project read")
            return read_projects()

        def probe(target_id=None, executables=(), modules=(), **context):
            for argument in executables:
                if gate := probe_gates.get(argument):
                    self.assertTrue(gate.wait(12), "Browser did not observe the running environment probe")
            return probe_environment(target_id, executables, modules, **context)

        class BrowserOperationsHandler(self.server.RequestHandlerClass):
            def do_GET(self):
                # Let the browser hold real tool execution until it sees each
                # live summary. This hook exists only on the temporary test server.
                if self.path == "/api/chat/messages":
                    if self.headers.get("X-AscendFIRst-Test-Release") == "trace-times":
                        return self._json(starts)
                    gate = gates.get(self.headers.get("X-AscendFIRst-Test-Release"))
                    if gate is not None:
                        gate.set()
                return super().do_GET()

        self.enterContext(patch.object(self.runtime.providers, "complete", new=complete))
        self.enterContext(patch.object(self.runtime.router, "list_projects", new=list_projects))
        self.enterContext(patch.object(self.runtime.router, "list_tickets", new=list_tickets))
        self.enterContext(patch.object(self.runtime.environments, "probe", new=probe))
        self.enterContext(patch("ascendfirst.environments.discover_ssh_targets", return_value=[]))
        self.enterContext(patch.object(self.server, "RequestHandlerClass", BrowserOperationsHandler))
        for gate in gates.values():
            self.addCleanup(gate.set)

    def seed_web_decisions(self):
        fallback = self.runtime.providers.complete

        def call(name, /, **arguments):
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": "browser-" + name, "name": name, "arguments": arguments}]}

        def complete(messages, *args, **kwargs):
            row = messages[-1]
            if kwargs.get("purpose") != "main_chat":
                return fallback(messages, *args, **kwargs)
            if row["role"] == "user":
                text = row["content"]
                if text == "Fixture decide on a version":
                    return call("ask_user", question="保留哪份结果？", options=["第一份", "第二份"],
                                reason="两个实现都已通过校验。", fallback="暂时保留两份。")
                if text == "第二份，保留原始日志":
                    self.assertEqual(row["input_context"]["answer_to"]["question"], "保留哪份结果？")
                    return {"content": "已收到版本选择。"}
                if text == "Fixture create a private Skill":
                    user = self.runtime.store.chat_page()["messages"][-1]
                    return call("draft_private_skill", name="review-sample-logs",
                                source_quote={"message_id": user["id"], "text": text},
                                markdown="---\nname: review-sample-logs\ndescription: Review sample logs.\n---\n"
                                         "# Read timestamps\n\nKeep the original units. PRIVATE-EXAMPLE-123")
                if text == "Fixture remember this execution method":
                    return call("probe_environment", target_id="local")
            if row["role"] == "tool":
                if row.get("tool_call_id") == "browser-probe_environment":
                    observation = json.loads(row["content"])
                    user = self.runtime.store.chat_page()["messages"][-1]
                    return call("propose_environment_method", name="示例工作环境", target_id="local",
                                method="METHOD-PREVIEW-456", note="保留原有配置。",
                                receipt_id=observation["receipt_id"],
                                source_quote={"message_id": user["id"], "text": user["content"]})
                if row.get("tool_call_id", "").startswith("browser-"):
                    return {"content": "其余工作已完成。"}
            return fallback(messages, *args, **kwargs)

        self.enterContext(patch.object(self.runtime.providers, "complete", new=complete))

    def test_e01_published_assets_and_session_are_served(self):
        html, _ = self.http("GET", "/", raw=True)
        bundle, _ = self.http("GET", "/app.js", raw=True)
        self.assertEqual(html, (self.server.web_dir / "index.html").read_bytes())
        self.assertEqual(bundle, (self.server.web_dir / "app.js").read_bytes())
        self.assertIn(b'src="./app.js"', html)
        self.assertIn(b'href="./style.css"', html)
        self.assertNotIn(b"/eve/", html)
        for route in (b"/session", b"/chat/messages", b"/approvals", b"/tickets", b"/projects", b"/events"):
            self.assertIn(route, bundle, route)
        forbidden = ("/api/chat", "/chat/changes", "/chat/turns", "/chat/proposals", "/chat/attention",
                     "/api/tasks", "/knowledge/cards", "/extensions/skills", "/model-settings")
        decoded = bundle.decode()
        for route in forbidden:
            self.assertIsNone(re.search(re.escape(route) + r"""['"\x60?]""", decoded), route)
        self.assertNotRegex((SOURCE / "app" / "App.vue").read_text(encoding="utf-8"), r"features/episodes|/eve/")
        self.assertTrue(self.session["workspace_id"])
        self.assertEqual(self.session["event_epoch"], self.runtime.events.epoch)

    def test_e02_uuid_can_be_listed_read_and_used_as_delivery_path(self):
        ticket_id, delivery_id, digest = self.seed_delivery()
        tickets, _ = self.http("GET", "/api/tickets")
        self.assertIn(ticket_id, [item["id"] for item in tickets["tickets"]])
        self.assertRegex(ticket_id, r"^[0-9a-f]{32}$")
        self.assertRegex(delivery_id, r"^[0-9a-f]{32}$")
        detail, _ = self.http("GET", f"/api/tickets/{ticket_id}")
        self.assertEqual(detail["last_delivery"]["digest"], digest)
        for path in ("features/chat/activity.ts", "features/evidence/evidence.ts", "features/evidence/download.ts",
                     "features/knowledge/knowledge.ts", "app/App.vue"):
            self.assertNotRegex((SOURCE / path).read_text(encoding="utf-8"), r"[TJ]-\[0-9a-f\]\{16\}")
        self.assertIn("^[0-9a-f]{32}$", (SOURCE / "api/ids.ts").read_text(encoding="utf-8"))
        toast = (TAURI / "src/windows_native.rs").read_text(encoding="utf-8")
        self.assertNotRegex(toast, r"""(?:strip_prefix|starts_with)\("T-"\)""")

    def test_e03_ring_overflow_and_epoch_drift_signal_authoritative_reload(self):
        self.runtime.events = EventHub(capacity=2)
        for index in range(4):
            self.runtime.events.emit("ticket.updated", {"id": str(index)})
        epoch = self.runtime.events.epoch
        for requested in (epoch, self.session["event_epoch"]):
            with self.subTest(requested=requested):
                conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
                try:
                    conn.request("GET", f"/api/events?after=0&event_epoch={requested}")
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, 200)
                        while line := response.readline():
                            if line.startswith(b"data: "):
                                event = json.loads(line[6:])
                                break
                        else:
                            self.fail("No SSE event")
                    self.assertEqual(event["type"], "resync.required")
                    self.assertEqual(event["payload"]["event_epoch"], epoch)
                finally:
                    conn.close()
        session, _ = self.http("GET", "/api/session")
        self.assertEqual(session["event_epoch"], epoch)
        self.assertGreaterEqual(session["event_cursor"], 4)

    def test_e04_replaying_a_lost_submission_receipt_reuses_the_turn(self):
        payload = {"message": "Keep the original goal", "client_turn_id": new_id()}
        first, _ = self.http("POST", "/api/chat/messages", payload, status=202)
        replay, _ = self.http("POST", "/api/chat/messages", payload, status=202)
        self.assertEqual(first["turn_id"], replay["turn_id"])
        self.http("POST", "/api/chat/messages", {**payload, "message": "Changed input"}, status=409)
        limit = time.monotonic() + 4
        while time.monotonic() < limit:
            page, _ = self.http("GET", "/api/chat/messages?after=0&limit=10")
            if page["turn"]["status"] == "completed":
                break
            time.sleep(.01)
        self.assertEqual([row["content"] for row in page["messages"] if row["role"] == "user"], [payload["message"]])
        self.assertNotIn("private trace", str(page))

    def test_e05_modes_are_versioned_and_action_digest_is_required(self):
        api = "/api/settings/approval"
        policy, _ = self.http("GET", api)
        self.assertEqual(policy["mode"], "project_turbo")
        for mode in ("confirm", "unrestricted_turbo", "project_turbo", "confirm"):
            old_version = policy["version"]
            policy, _ = self.http("PUT", api, {"mode": mode, "expected_version": old_version})
            self.assertEqual(policy["mode"], mode)
            stale, _ = self.http("PUT", api, {"mode": "confirm", "expected_version": old_version}, status=409)
            self.assertEqual(stale["current_version"], policy["version"])
        proposal = self.runtime.request_approval("run_command", {"root": str(self.project), "command": "echo fixture"})
        route = f'/api/approvals/{proposal["id"]}/approve'
        self.http("POST", route, {}, status=400)
        self.http("POST", route, {"expected_digest": "a" * 64}, status=409)
        with patch("ascendfirst.runtime.run_command", return_value={"exit_code": 0, "stdout": "fixture"}) as run:
            result, _ = self.http("POST", route, {"expected_digest": proposal["digest"]})
        self.assertEqual(result["approval"]["status"], "succeeded")
        run.assert_called_once()

    def test_e06_closed_side_tab_is_absent_and_cannot_be_restored(self):
        owner = "stage5-tab"
        headers = {CLIENT_HEADER: owner}
        side, _ = self.http("POST", "/api/side-chats", {"owner_client": owner}, status=201, headers=headers)
        api = f'/api/side-chats/{side["id"]}'
        self.http("POST", api + "/messages", {"message": "Ephemeral evidence"}, headers=headers)
        self.http("POST", api + "/heartbeat", {}, headers=headers)
        self.http("GET", api + "/messages", status=404, headers={CLIENT_HEADER: "reloaded-client"})
        self.http("DELETE", api, headers=headers)
        self.http("GET", api + "/messages", status=404, headers=headers)
        page, _ = self.http("GET", "/api/chat/messages")
        self.assertEqual(page["messages"], [])
        self.assertFalse(self.runtime.store.query("SELECT 1 FROM messages"))
        self.assertFalse(self.runtime.store.query("SELECT 1 FROM fragments"))

    def test_e07_download_bytes_match_record_etag_and_cross_origin_headers(self):
        ticket_id, delivery_id, expected = self.seed_delivery()
        detail, _ = self.http("GET", f"/api/tickets/{ticket_id}")
        for path in (f"/deliveries/{delivery_id}", "/delivery"):
            data, headers = self.http("GET", f"/api/tickets/{ticket_id}{path}", raw=True,
                                      headers={"Origin": "http://tauri.localhost"})
            self.assertEqual(headers["Content-Type"], "application/zip")
            self.assertEqual(headers["ETag"], f'"{expected}"')
            self.assertEqual(headers["Access-Control-Allow-Origin"], "http://tauri.localhost")
            self.assertTrue({"ETag", "Content-Disposition", "Content-Range"}
                            <= set(map(str.strip, headers["Access-Control-Expose-Headers"].split(","))))
            self.assertEqual(hashlib.sha256(data).hexdigest(), detail["last_delivery"]["digest"])

    def test_e08_shell_evidence_paths_use_tickets_and_check_confinement(self):
        lib = (TAURI / "src/lib.rs").read_text(encoding="utf-8")
        evidence_path = lib.partition("fn task_data_path(")[2].partition("\nfn ")[0]
        self.assertIn('.join("tickets")', evidence_path)
        self.assertNotIn('.join("tasks")', evidence_path)
        self.assertIn("fs::canonicalize(", lib)
        self.assertIn("canonical_local_path(&task.join(relative))", evidence_path)
        self.assertIn(".starts_with(", evidence_path)

    def test_e09_explicit_python_then_314_is_prioritized(self):
        rust = (TAURI / "src/lib.rs").read_text(encoding="utf-8")
        launcher = (ROOT / "tools/windows/Launcher.cs").read_text(encoding="utf-8-sig")
        for source in (rust, launcher):
            explicit = source.index("ASCENDFIRST_PYTHON")
            version_314 = re.search(r"Python314|3\.14", source[explicit:], re.I)
            earlier = re.search(r"Python31[123]|3\.1[123]", source[explicit:], re.I)
            self.assertIsNotNone(version_314)
            self.assertIsNotNone(earlier)
            self.assertLess(version_314.start(), earlier.start())

    def test_e10_shell_embeds_the_build_and_eve_bytes_stay_identical(self):
        spec = json.loads((TAURI / "tauri.conf.json").read_text(encoding="utf-8"))
        assets = (TAURI / spec["build"]["frontendDist"]).resolve()
        self.assertEqual(assets, WEB)
        for asset in ("index.html", "app.js", "style.css"):
            self.assertGreater((assets / asset).stat().st_size, 0)
        eve = assets / "eve"
        hashes = {path.relative_to(eve).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in eve.rglob("*") if path.is_file()}
        self.assertEqual(hashes, EVE_SHA256)


def run_browser(shell):
    case = FrontendDesktopIntegration("test_e01_published_assets_and_session_are_served")
    case.setUp()
    try:
        # The policy revision is part of a pending approval's frozen authorization.
        if shell == "web":
            policy = case.runtime.actions.policy()
            case.runtime.actions.set_policy(policy["mode"], policy["roots"], policy["mounts"],
                                            {**policy["budget_grant"], "max_seconds": 36 * 3600},
                                            expected_version=policy["revision"])
        ticket_id, delivery_id, digest = case.seed_delivery()
        args = [case.server.url, ticket_id, delivery_id, digest]
        root = {"root": str(case.project)}
        objective_fixture = case.seed_workbench_assessment(web=shell == "web")
        approval = case.runtime.request_approval("run_command", {**root, "command": "echo fixture"})
        handoff_project = case.seed_workbench_handoff()
        browser_args = [*args, approval["id"], approval["digest"], *objective_fixture, handoff_project]
        if shell == "desktop":
            case.seed_browser_operations()
            subprocess.run(["node", str(ROOT / "tests/stage5_client.mjs"), *args, case.session["csrf_token"]],
                           check=True, cwd=ROOT, timeout=20)
            browser_args.append(encode({"ready": True, "url": case.server.url, "token": case.session["csrf_token"],
                                        "workspace_id": case.session["workspace_id"]}))
        else:
            # The browser requires a default model. Provider completions above are fixtures.
            case.runtime.save_model({"id": "browser-fixture", "model": "fixture", "name": "Browser fixture",
                                     "base_url": case.server.url, "default": True})
            case.runtime.save_model({"id": "browser-worker", "model": "worker", "name": "Background model",
                                     "base_url": case.server.url})
            case.seed_browser_reply(handoff_project, ticket_id, delivery_id)
            case.seed_browser_streaming_reply()
            case.seed_workspace_approval_history()
            case.seed_browser_operations()
            case.seed_web_decisions()
        subprocess.run(["node", str(ROOT / "tests/stage5_browser.mjs"), *browser_args],
                       check=True, cwd=ROOT, timeout=125)
    finally:
        case.doCleanups()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--browser"]:
        shells = sys.argv[2:] or ("desktop", "web")
        if len(shells) > 2 or any(shell not in ("desktop", "web") for shell in shells):
            sys.exit("Usage: python -m tests.test_frontend_desktop_integration --browser [desktop|web]")
        for shell in shells:
            run_browser(shell)
    else:
        unittest.main()
