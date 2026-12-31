"""Loopback controls with real native checkpoint storage and a stub model provider."""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from saarang.server import create_server

from . import images, policy
from .__main__ import intake
from .build import Build
from .flow import Planner
from .workflow_fixture import REPO, SOURCE, WorkflowFixture


class LocalOperator(WorkflowFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, SAARANG_PLANNER_SCOPE="repo"))
        self.cli("register-tool", "repo_read", "--settings", json.dumps({"local": True, "commit": "c" * 40}))
        self.enterContext(patch.object(images, "read_snapshot", return_value=("c" * 40, SOURCE)))
        self.binding = self.journal.with_name("operator.json")
        self.fixture_job = intake(self.journal, self.job)
        self.identity = {"repository": REPO, "scope": "repo", "job": self.job,
                         "revision": self.fixture_job["revision"]}
        self.other = self.store.file_story(str(uuid4()), REPO, "Other job", "Do not touch this fixture.")

    @contextmanager
    def desktop(self, *, bound=True):
        server = create_server(self.journal, desktop=True, planner_operator=self.binding if bound else None)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            server.runner.close()

    def post(self, server, action="status", episode=None, *, identity=None, authorized=True, origin=True):
        data = {"action": action, "identity": identity or self.identity}
        if episode is not None:
            data["episode"] = episode
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers["Authorization"] = "Bearer " + server.token
        if origin:
            headers["Origin"] = server.origin
        request = Request(server.origin + "/planner/control", json.dumps(data).encode(), headers)
        try:
            with urlopen(request, timeout=5) as answer:
                return answer.status, json.load(answer)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def wait_status(self, server, expected):
        until = time.monotonic() + 15
        while time.monotonic() < until:
            status, value = self.post(server)
            if status == 200 and value["status"] == expected:
                return value
            time.sleep(0.05)
        self.fail(f"Expected {expected}; last operator response {status}, {value}")

    def hold(self, entered, release):
        entered.set()
        if not release.wait(12):
            raise RuntimeError("Fixture checkpoint was not released")

    def start_plan_binding(self):
        request = policy.Request.model_validate_json(self.request.read_text())
        planner = Planner(self.db, self.fixture_job, "repo", request, None)
        self.identity["run"] = planner.id
        self.binding.write_text(json.dumps({**self.identity, "request": request.model_dump()}))

    def inputs(self):
        return self.db.execute("""SELECT step,payload,digest FROM agent_events e
                               JOIN planner_steps s ON e.step_id=s.id
                               WHERE e.run_id=%s AND e.phase='finished' ORDER BY e.id""",
                               (self.identity["run"],)).fetchall()

    def test_real_planner_http_pause_ack_restart_resume(self):
        self.start_plan_binding()
        entered, release = threading.Event(), threading.Event()
        respond = self.response

        def hold_draft(schema, data):
            if schema == "NativeDraft":
                self.hold(entered, release)
            return respond(schema, data)

        other = intake(self.journal, self.other)
        other_plan = self.cli("plan", "repo", self.other, self.request, "--db", self.journal)
        self.assertIn("hash", other_plan)

        def other_native():
            row = self.db.execute("SELECT id,paused,spec_hash FROM planner_runs WHERE request_id=%s",
                                  (other["id"],)).fetchone()
            logs = self.db.execute("SELECT event FROM run_log WHERE run_id=%s ORDER BY id",
                                   (row["id"],)).fetchall()
            return row, logs

        unaffected = other_native()
        with self.desktop(bound=False) as server:
            self.assertEqual(self.post(server, "pause", 0)[0], 403)
        with patch.object(self, "response", hold_draft), self.desktop() as server:
            try:
                self.assertTrue(entered.wait(12))
                self.assertEqual(self.post(server, "pause", 0, authorized=False)[0], 403)
                self.assertEqual(self.post(server, "pause", 0, origin=False)[0], 403)
                for override in ({"job": self.other}, {"revision": 2}, {"run": "0" * 64},
                                 {"scope": "other"}, {"repository": "other/project"}):
                    self.assertEqual(self.post(server, "pause", 0, identity={**self.identity, **override})[0], 403)
                self.assertEqual(self.post(server, "pause", 9)[0], 409)
                self.assertEqual(self.post(server, "pause", 0)[1]["status"], "requested")
                self.assertFalse(self.post(server, "pause", 0)[1]["changed"])
                self.assertEqual(self.post(server, "resume", 0)[0], 403)
            finally:
                release.set()
            self.assertTrue(self.wait_status(server, "paused")["durable_paused"])
        completed = self.inputs()
        self.assertTrue(any(row["step"] == "draft" for row in completed))
        with self.desktop() as server:
            self.wait_status(server, "paused")
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: self.post(server, "resume", 0), range(2)))
            self.assertEqual([status for status, _ in results], [200, 200])
            self.assertEqual(sorted(value["changed"] for _, value in results), [False, True])
            end = self.wait_status(server, "finished")
            self.assertFalse(end["durable_paused"])
            self.assertEqual(end["episode"], 1)
        self.assertEqual(self.inputs()[:len(completed)], completed)
        steps = self.inputs()
        with self.desktop() as server:
            self.wait_status(server, "finished")
            self.assertFalse(self.post(server, "resume", 0)[1]["changed"])
        self.assertEqual(self.inputs(), steps)
        self.assertEqual(sum(row["step"] == "draft" for row in steps), 1)
        self.assertEqual(sum(row["step"] == "handoff_review" for row in steps), 1)
        self.assertEqual(intake(self.journal, self.other), other)
        self.assertEqual(other_native(), unaffected)
        self.assertIsNone(self.db.execute("SELECT approved_by FROM planner_runs WHERE id=%s",
                                         (self.identity["run"],)).fetchone()["approved_by"])

    def test_worker_cannot_resume_changed_checkpoint(self):
        self.start_plan_binding()
        entered, release = threading.Event(), threading.Event()
        respond = self.response

        def hold_draft(schema, data):
            if schema == "NativeDraft":
                self.hold(entered, release)
            return respond(schema, data)

        with patch.object(self, "response", hold_draft), self.desktop() as server:
            try:
                self.assertTrue(entered.wait(12))
                self.assertEqual(self.post(server, "pause", 0)[0], 200)
            finally:
                release.set()
            self.wait_status(server, "paused")
        self.db.execute("DELETE FROM checkpoint_writes WHERE thread_id=%s", (self.identity["run"],))
        with self.desktop() as server:
            self.assertTrue(self.post(server, "resume", 0)[1]["changed"])
            self.assertTrue(self.wait_status(server, "unavailable")["durable_paused"])
        self.assertFalse(any(row["step"] == "handoff_review" for row in self.inputs()))

    def test_approved_build_restores_saved_pre_review_checkpoint(self):
        plan = self.plan()
        self.approve(plan["hash"])
        self.identity["run"] = self.trace()["run_id"]
        self.binding.write_text(json.dumps({**self.identity, "plan": plan["hash"]}))
        entered, release = threading.Event(), threading.Event()
        save = Build.checkpoint

        def hold_first(build, *args):
            save(build, *args)
            if not entered.is_set():
                self.hold(entered, release)

        with patch.object(Build, "checkpoint", hold_first), self.desktop() as server:
            try:
                self.assertTrue(entered.wait(12))
                self.assertEqual(self.post(server, "pause", 0)[0], 200)
            finally:
                release.set()
            self.wait_status(server, "paused")
        previous = self.inputs()
        with self.desktop() as server:
            self.assertTrue(self.post(server, "resume", 0)[1]["changed"])
            self.wait_status(server, "finished")
        steps = self.inputs()
        self.assertEqual(steps[:len(previous)], previous)
        for name in ("implement", "sandbox", "restore", "review", "test_wave"):
            self.assertEqual(sum(row["step"] == name for row in steps), 1, name)
        self.assertEqual(self.repo.writes, [])

    def test_matching_request_cannot_control_an_intake_revised_after_pause(self):
        self.start_plan_binding()
        entered, release = threading.Event(), threading.Event()
        respond = self.response

        def hold_draft(schema, data):
            if schema == "NativeDraft":
                self.hold(entered, release)
            return respond(schema, data)

        with patch.object(self, "response", hold_draft), self.desktop() as server:
            try:
                self.assertTrue(entered.wait(12))
                self.assertEqual(self.post(server, "pause", 0)[0], 200)
            finally:
                release.set()
            self.wait_status(server, "paused")
            # Supersede the bound revision in the disposable local journal.
            with self.store.transaction() as db:
                db.execute("UPDATE jobs SET revision=revision+1 WHERE id=?", (self.job,))
            self.assertEqual(self.post(server, "resume", 0)[0], 403)
        states = self.db.execute("""SELECT phase FROM local_operator_events
                                   WHERE run_id=%s ORDER BY id""", (self.identity["run"],)).fetchall()
        self.assertEqual([entry["phase"] for entry in states], ["running", "requested", "paused"])


    def test_build_without_checkpoint_reports_unavailable_not_acknowledged(self):
        plan = self.plan()
        self.approve(plan["hash"])
        self.identity["run"] = self.trace()["run_id"]
        self.binding.write_text(json.dumps({**self.identity, "plan": plan["hash"]}))
        entered, release = threading.Event(), threading.Event()
        respond = self.response

        def hold_design_review(schema, data):
            if schema == "AcceptanceReview":
                self.hold(entered, release)
            return respond(schema, data)

        with patch.object(self, "response", hold_design_review), self.desktop() as server:
            try:
                self.assertTrue(entered.wait(12))
                self.assertEqual(self.post(server, "pause", 0)[1]["status"], "requested")
            finally:
                release.set()
            stopped = self.wait_status(server, "unavailable")
            self.assertTrue(stopped["durable_paused"])
            self.assertEqual(self.post(server, "resume", 0)[0], 403)
        self.assertFalse(any(row["step"] == "implement" for row in self.inputs()))
