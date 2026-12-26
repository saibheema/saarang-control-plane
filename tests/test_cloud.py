import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from saarang import cloud, fixture
from saarang.store import Conflict, Store


class HostedFixture(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(Path(root.name) / "test.sqlite", cloud_enabled=True)
        job = self.store.file(fixture.TASK, executor="cloud")
        self.generation = self.store.power("on")
        fixture.advance(self.store, self.generation)
        self.store.act(job, "approve", self.store.snapshot()["jobs"][0]["approval"])
        self.head = "a" * 40
        self.run_info = {"id": 123, "head_sha": self.head, "event": "workflow_dispatch",
                         "head_branch": "main", "path": ".github/workflows/fixture.yml",
                         "status": "completed", "conclusion": "success"}

    def api(self, path, payload=None):
        if path.endswith("/commits/main"):
            return {"sha": self.head}
        if path.endswith("/dispatches"):
            self.request = payload["inputs"]["request"]
            self.run_info["display_title"] = "Saarang " + self.request
            return {"workflow_run_id": 123}
        if path.endswith("/runs/123"):
            return self.run_info
        raise AssertionError(path)

    def artifact(self, *args):
        payload = {"request": self.request, "head": self.head, "run": 123,
                   "evidence": fixture.build()}
        (Path(args[-1]) / "evidence.json").write_text(json.dumps(payload))

    def test_verified_result(self):
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", self.artifact):
            fixture.advance(self.store, self.generation)
        job = self.store.snapshot()["jobs"][0]
        self.assertEqual(job["state"], "review")
        self.assertEqual(job["evidence"]["cloud"]["run"], 123)
        self.assertIsNone(self.store.pending_cloud())

    def test_ambiguous_dispatch_does_not_retry(self):
        def lose_response(path, payload=None):
            if payload:
                raise TimeoutError("Lost response")
            return self.api(path)
        with patch.object(cloud, "api", lose_response):
            fixture.advance(self.store, self.generation)
        pending = Store(self.store.path).pending_cloud()
        self.assertIsNotNone(pending)
        self.store.power("off")
        with self.assertRaises(Conflict):
            self.store.power("on")

    def test_wrong_head_is_rejected(self):
        self.run_info["head_sha"] = "b" * 40
        with patch.object(cloud, "api", self.api):
            fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")
        self.assertIsNotNone(self.store.pending_cloud())

    def test_mismatched_artifact(self):
        def tamper(*args):
            self.artifact(*args)
            path = Path(args[-1]) / "evidence.json"
            value = json.loads(path.read_text())
            value["run"] = 345
            path.write_text(json.dumps(value))
        with patch.object(cloud, "api", self.api), patch.object(cloud, "gh", tamper):
            fixture.advance(self.store, self.generation)
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "failed")

    def test_stop_during_dispatch(self):
        def stop(path, payload=None):
            result = self.api(path, payload)
            if payload:
                self.store.power("off")
            return result
        with patch.object(cloud, "api", stop):
            self.assertFalse(fixture.advance(self.store, self.generation))
        self.assertEqual(self.store.snapshot()["jobs"][0]["state"], "interrupted")
        record = self.store.pending_cloud()
        self.run_info["status"] = "in_progress"
        with patch.object(cloud, "api", side_effect=[self.run_info, {}]) as api:
            self.assertFalse(cloud.cancel(record))
            self.assertTrue(api.call_args.args[0].endswith("/123/cancel"))
        self.run_info["status"] = "completed"
        with patch.object(cloud, "api", self.api):
            self.assertTrue(cloud.cancel(record))
