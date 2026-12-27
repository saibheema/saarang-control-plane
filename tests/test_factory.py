import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from saarang import factory, kube, server


class Factory(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        token = Path(directory.name) / "access"
        token.write_text("a" * 40)
        self.env = {"SAARANG_ORIGIN": "https://factory.example.org", "SAARANG_TOKEN_FILE": str(token),
                    "SAARANG_DATA_DIR": directory.name, "PORT": "0"}
        self.service = factory.create_factory(self.env)
        self.thread = threading.Thread(target=self.service.serve_forever)
        self.thread.start()
        self.addCleanup(self.close)

    def close(self):
        self.service.shutdown()
        self.thread.join()
        self.service.runner.close()
        self.service.server_close()

    def request(self, path, data=None, **headers):
        url = f"http://127.0.0.1:{self.service.server_port}" + path
        auth = {"Host": self.service.host, "Origin": self.service.origin,
                "Authorization": "Bearer " + self.service.token, "Content-Type": "application/json"}
        request = Request(url, json.dumps(data).encode() if data is not None else None, {**auth, **headers})
        with urlopen(request, timeout=4) as response:
            return response.read()

    def test_ui_and_runner_are_served_by_one_factory(self):
        self.assertIn(b"/app.js", self.request("/", Authorization=""))
        for headers in ({"Authorization": ""}, {"Host": "other.example.org"}, {"Origin": "https://other.example.org"}):
            with self.assertRaises(HTTPError):
                self.request("/snapshot", **headers)
        snapshot = json.loads(self.request("/snapshot"))
        self.assertTrue(snapshot["factory"])
        self.assertEqual(snapshot["mode"], "off")
        self.request("/power", {"mode": "on", "generation": snapshot["generation"]})
        self.assertEqual(json.loads(self.request("/snapshot"))["mode"], "on")
        self.request("/power", {"mode": "off"})

    def test_reject_invalid_origins(self):
        for url in ("http://factory.example.org", "https://factory.example.org/path",
                    "https://user@factory.example.org", "https://factory.example.org?token=value"):
            with self.assertRaises(ValueError):
                factory.create_factory({**self.env, "SAARANG_ORIGIN": url})

    def test_snapshot_replays_only_new_events_and_resets_an_invalid_cursor(self):
        self.request("/file", {"task": "First story"})
        first = json.loads(self.request("/snapshot"))
        headers = {"X-Saarang-Cursor": first["event_cursor"]}
        self.assertEqual(json.loads(self.request("/snapshot", **headers))["events"], [])
        self.request("/file", {"task": "Second story"})
        delta = json.loads(self.request("/snapshot", **headers))
        self.assertEqual(delta["events_since"], first["event_cursor"])
        self.assertEqual(len(delta["events"]), 1)
        self.assertEqual(len(delta["jobs"]), 2)
        full = json.loads(self.request("/snapshot"))
        self.assertEqual(delta["events"] + first["events"], full["events"])
        self.assertEqual(delta["event_cursor"], full["event_cursor"])
        with self.service.runner.store.transaction() as db:
            db.execute("UPDATE events SET detail='{}' WHERE id=?", (first["events"][0]["id"],))
        reset = json.loads(self.request("/snapshot", **headers))
        self.assertIsNone(reset["events_since"])
        self.assertEqual(len(reset["events"]), 2)
        with self.assertRaises(HTTPError):
            self.request("/snapshot", Authorization="", **headers)

    def test_patch_requires_authorization_and_a_completed_story(self):
        payload = {"id": 1, "approval": "stale"}
        with self.assertRaises(HTTPError) as denied:
            self.request("/story/patch", payload, Authorization="")
        self.assertEqual(denied.exception.code, 403)
        self.request("/file", {"task": "Sample"})
        with self.assertRaises(HTTPError) as invalid:
            self.request("/story/patch", payload)
        self.assertEqual(invalid.exception.code, 409)

    def test_job_does_not_mount_factory_credentials(self):
        job = kube.job("saarang-test", "saarang-worker:local", {"sample.py": "print(1)"}, "python3 sample.py", {})
        pod = job["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertEqual([volume["name"] for volume in pod["volumes"]], ["tmp", "source"])
        self.assertTrue(pod["containers"][0]["volumeMounts"][1]["readOnly"])
        self.assertTrue(pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(job["spec"]["backoffLimit"], 0)

    def test_ambiguous_job_absence_is_reconciled_without_deleting_a_job(self):
        name = "saarang-" + "f"*32
        target = {"kind": "kubernetes", "jobs": "/jobs", "owner": "a"*32, "submitted": 1}
        self.service.runner.store.track_worker(name, True, target)
        def api(path, method="GET", body=None):
            self.assertEqual(method, "GET")
            return {"items": []} if path.startswith("/pods?") else None
        with patch.object(kube, "paths", return_value=("/jobs", "/pods")), patch.object(kube, "api", side_effect=api):
            with self.assertRaises(kube.PendingCreation):
                self.service.runner.cleanup_workers()
            self.assertEqual(json.loads(self.request("/snapshot"))["pending_workers"], [name])
            self.request("/worker/acknowledge", {"name": name})
            self.assertFalse(self.service.runner.store.pending_workers())

    def test_restart_reconciles_later_worker_and_records_uid_before_delete(self):
        path = Path(self.env["SAARANG_DATA_DIR"]) / "restart.sqlite"
        store = server.Store(path)
        missing, found = ("saarang-" + c * 32 for c in "ab")
        target = {"kind": "kubernetes", "jobs": "/jobs", "owner": "a"*32, "submitted": 1}
        for name in (missing, found):
            store.track_worker(name, True, target)
        deleted = []

        def api(route, method="GET", body=None):
            if route.startswith("/pods?"):
                return {"items": []}
            if route != "/jobs/" + found or deleted:
                return None
            if method == "DELETE":
                self.assertEqual(store.worker_target(found)["uid"], "recovered")
                self.assertEqual(body["preconditions"], {"uid": "recovered"})
                deleted.append(found)
                return None
            return {"metadata": {"uid": "recovered", "labels": {"saarang-owner": target["owner"]}}}

        with patch.object(kube, "paths", return_value=("/jobs", "/pods")), patch.object(kube, "api", side_effect=api):
            runner = server.Runner(path, factory=True)
            try:
                self.assertEqual(deleted, [found])
                self.assertEqual(runner.snapshot()["acknowledge_workers"], [missing])
                runner.request("/worker/acknowledge", {"name": missing})
                self.assertFalse(store.pending_workers())
            finally:
                runner.close()

    def test_early_acknowledgement_is_a_conflict(self):
        name = "saarang-" + "e"*32
        target = {"kind": "kubernetes", "jobs": "/jobs", "owner": "a"*32, "submitted": time.time()}
        self.service.runner.store.track_worker(name, True, target)
        with patch.object(kube, "paths", return_value=("/jobs", "/pods")), patch.object(kube, "api", return_value=None):
            self.assertEqual(json.loads(self.request("/snapshot"))["acknowledge_workers"], [])
            with self.assertRaises(HTTPError) as error:
                self.request("/worker/acknowledge", {"name": name})
            self.assertEqual(error.exception.code, 409)
            self.service.runner.store.track_worker(name, False)

    def test_worker_requires_complete_output_frame(self):
        self.assertEqual(kube.observation("SAARANG:6:MTIzNDU2:END\n"), "123456")
        for log in ("SAARANG:6:MTIz:END\n", "SAARANG:6:MTIzNDU2", "SAARANG:6:MTIzNDU2:END"):
            with self.assertRaises(kube.WorkerError):
                kube.observation(log)

    def test_worker_cancelled_before_creation_is_not_dispatched(self):
        with patch.dict("os.environ", SAARANG_KUBE_IMAGE="saarang-worker:local"), \
                patch.object(kube, "paths", return_value=("/jobs", "/pods")), \
                patch.object(kube, "api") as api:
            with self.assertRaises(kube.WorkerError):
                kube.execute({}, "python3 test.py", None, lambda: False, self.service.runner.store.track_worker)
            api.assert_not_called()
