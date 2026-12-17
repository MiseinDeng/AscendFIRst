"""One unavailable endpoint must not put other assignments or the caller to sleep."""

import json
import threading
import time
import unittest

from ascendfirst.providers import ProviderError

if __package__:
    from . import test_autonomous_work as jobs
else:
    import test_autonomous_work as jobs


class WorkModelWait(unittest.TestCase):
    open = jobs.AutonomousWork.open
    submit = jobs.AutonomousWork.submit
    wait = jobs.AutonomousWork.wait
    respond = jobs.AutonomousWork.respond

    def setUp(self):
        jobs.AutonomousWork.setUp(self)
        self.app.work_concurrency = 1
        for name in ("plan", "busy", "alternate", "main"):
            self.app.save_model({"id": name, "model": name, "base_url": "http://127.0.0.1:7331"})
        for role, name in (("planner", "plan"), ("coder", "busy"), ("main", "main")):
            self.app.set_model_selection(role, name)
        self.visits = []

        def complete(messages, *, model_id, **kw):
            opening = next(m for m in reversed(messages) if m["role"] == "user")
            facts = json.loads(opening["content"].removeprefix("Recorded inputs for this cycle:\n"))
            self.visits.append((model_id, facts["assignment"], kw["conversation"]))
            return self.respond(messages, **kw)
        self.app.providers.complete = complete

    def test_other_role_runs_before_retry_and_switch_only_resumes_failed_assignment(self):
        def model(facts, messages, purpose, scope):
            if facts.get("can_conclude"):
                if "returns" in facts:
                    return jobs.tools(jobs.finish("Reviewed", close_ticket=True))
                return jobs.tools(jobs.delegate("Implement"), jobs.delegate("Inspect", role="planner"),
                                  jobs.finish("Assigned"))
            if self.visits[-1][0] == "busy":
                raise ProviderError("Busy", "transient", "rate_limit", retry_at=time.time() + 600)
            return jobs.tools(jobs.finish())

        self.submit(model)
        asleep = self.wait("model_unavailable")
        self.assertEqual([(m, cmd) for m, cmd, _ in self.visits[1:]], [("busy", "Implement"), ("plan", "Inspect")])
        self.assertEqual(asleep["work_counts"]["waiting"], 1)
        until = time.monotonic() + 1
        self.assertEqual(self.app.wait_for_ticket(self.ticket, lambda: time.monotonic() > until), "waiting")
        self.app.set_model_selection("main", "alternate")
        self.app.set_model_selection("coder", "busy")
        self.assertEqual(self.wait("model_unavailable")["retry_at"], asleep["retry_at"])
        self.app.set_model_selection("coder", "alternate")
        done = self.wait("completed")
        self.assertEqual(done["attempt_no"], asleep["attempt_no"])
        self.assertEqual(self.visits[3], ("alternate", "Implement", self.visits[1][2]))
        self.assertEqual([m for m, _, _ in self.visits], ["plan", "busy", "plan", "alternate", "plan"])
        self.assertEqual(done["consumed"]["physical_runs"], 1)

    def test_switch_during_failure_is_not_lost_between_model_call_and_ticket_wait(self):
        called, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def model(*args):
            if not called.is_set():
                called.set()
                self.assertTrue(release.wait(5))
                raise ProviderError("Unavailable", "transient", retry_at=time.time() + 300)
            return jobs.tools(jobs.finish(close_ticket=True))

        self.submit(model, continuous=False)
        self.assertTrue(called.wait(5))
        self.app.set_model_selection("coder", "alternate")
        release.set()
        self.wait("completed")
        self.assertEqual([m for m, _, _ in self.visits], ["busy", "alternate"])

    def test_pause_and_restart_preserve_delay_until_affected_role_is_switched(self):
        def model(*args):
            raise ProviderError("Unavailable", "transient", retry_at=time.time() + 600)

        self.submit(model, continuous=False)
        asleep = self.wait("model_unavailable")
        self.app.pause_ticket(self.ticket)
        self.app.close()
        self.script = lambda *args: jobs.tools(jobs.finish(close_ticket=True))
        self.open()
        self.app.resume_ticket(self.ticket)
        self.assertEqual(self.wait("model_unavailable")["retry_at"], asleep["retry_at"])
        self.app.pause_ticket(self.ticket)
        self.app.set_model_selection("coder", "alternate")
        self.assertEqual(self.app.ticket(self.ticket)["status"], "paused")
        self.app.resume_ticket(self.ticket)
        done = self.wait("completed")
        self.assertEqual(done["consumed"]["model_calls"], 2)
        self.assertEqual(done["consumed"]["physical_runs"], 1)

    def test_different_delays_survive_other_roles_resuming(self):
        def model(facts, messages, role, scope):
            assignment = facts["assignment"]
            if facts.get("can_conclude"):
                if "returns" in facts:
                    return jobs.tools(jobs.finish(close_ticket=True))
                return jobs.tools(jobs.delegate("Implementation"), jobs.delegate("Audit", role="planner"),
                                  jobs.finish("Assigned"))
            if self.visits[-1][0] != "alternate":
                delay = 120 if assignment == "Implementation" else 600
                raise ProviderError("Unavailable " + assignment, "transient", retry_at=time.time() + delay)
            return jobs.tools(jobs.finish())

        self.submit(model)
        early = self.wait("model_unavailable")
        self.assertEqual(early["work_counts"]["waiting"], 2)
        self.assertIn("Implementation", early["summary"])
        self.app.set_model_selection("planner", "alternate")
        until = time.monotonic() + 4
        while time.monotonic() < until:
            later = self.wait("model_unavailable")
            if later["work_counts"]["waiting"] == 1:
                break
            time.sleep(.02)
        self.assertEqual(later["work_counts"]["waiting"], 1)
        self.assertEqual(later["retry_at"], early["retry_at"])
        self.assertEqual([m for m, _, _ in self.visits], ["plan", "busy", "plan", "alternate"])
        self.app.set_model_selection("coder", "alternate")
        self.wait("completed")
        self.assertEqual([cmd for _, cmd, _ in self.visits].count("Audit"), 2)
        self.assertEqual([cmd for _, cmd, _ in self.visits].count("Implementation"), 2)
