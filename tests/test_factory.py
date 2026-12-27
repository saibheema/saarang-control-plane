import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from saarang import factory, kube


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
