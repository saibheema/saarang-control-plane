"""The Timeline route uses its own read-only binding, not the graph reader."""

import json
import os
import subprocess
import sys
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.parse import urlsplit

from . import timeline
from .workflow_fixture import REPO, WorkflowFixture


class CurrentProjection(TestCase):
    def test_projection_omits_foreign_and_stale_history(self):
        run = "1" * 64
        job = {"id": 1, "revision": 3, "ticket": "story:fixture"}
        row = {"run_id": run, "scope": "repo", "request_id": job["ticket"], "revision": 3}
        for delta in ({}, {"request_id": "story:foreign"}, {"revision": 2}, {"scope": "foreign"},
                      {"run_id": "noncanonical-run"}):
            histories = {1: [{**row, **delta}]}
            with patch.dict(os.environ, SAARANG_PLANNER_TIMELINE_DB=""), \
                    patch("planner.trace.for_jobs", return_value=(histories, {})):
                _, _, current = timeline.snapshot("repo", [job])
            expected = {1: {"run": run, "ticket": job["ticket"], "revision": 3}} if not delta else {}
            self.assertEqual(current, expected)


class ScopedTimeline(WorkflowFixture):
    def test_real_desktop_snapshot_uses_existing_timeline_authority(self):
        plan = self.plan()
        self.assertIn("hash", plan)
        # The other reader cannot connect. The existing authorized test
        # schema is available only to the separately configured Timeline.
        env = {key: os.environ[key] for key in ("PATH", "HOME", "SAARANG_ARTIFACT_DIR")}
        env.update(SAARANG_PLANNER_SCOPE="repo", SAARANG_REPOSITORY=REPO,
                   SAARANG_PLANNER_DB="host=127.0.0.1 port=1",
                   SAARANG_PLANNER_TIMELINE_DB=os.environ["SAARANG_PLANNER_DB"])
        with subprocess.Popen([sys.executable, "-m", "saarang", "serve", "--desktop", "--db", str(self.journal)],
                              env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            try:
                url = urlsplit(process.stdout.readline().strip())
                self.assertEqual(url.hostname, "127.0.0.1")
                endpoint = f"http://127.0.0.1:{url.port}/snapshot"
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(endpoint, timeout=5)
                self.assertEqual(rejected.exception.code, 403)
                rejected.exception.close()
                request = Request(endpoint, headers={"Authorization": "Bearer " + url.fragment})
                with urlopen(request, timeout=5) as response:
                    body = json.load(response)
                self.assertNotIn("planner_error", body)
                job = next(job for job in body["jobs"] if job["id"] == self.job)
                rows = body["planner_timelines"][str(self.job)]
                self.assertTrue(rows)
                current = body["planner_current_runs"][str(self.job)]
                self.assertEqual(current, {"run": self.trace()["run_id"], "ticket": job["ticket"],
                                           "revision": job["revision"]})
                self.assertTrue(all(row["run_id"] == current["run"] for row in rows))
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
