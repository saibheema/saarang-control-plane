"""Kubernetes Job execution for the factory. Only raw observations return to the controller."""
import base64
import json
import os
import re
import shlex
import ssl
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SERVICE = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class WorkerError(RuntimeError):
    pass


class Rejected(WorkerError):
    """The API rejected admission before creating a Job."""


class PendingCreation(WorkerError):
    """The Job may still be created after the client has lost its response."""


def api(path, method="GET", body=None):
    from .project import docker_timeout
    token = (SERVICE / "token").read_text().strip()
    request = urllib.request.Request("https://kubernetes.default.svc" + path,
                                     method=method, data=json.dumps(body).encode() if body else None,
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, context=ssl.create_default_context(cafile=str(SERVICE / "ca.crt")),
                                    timeout=docker_timeout(5)) as response:
            data = response.read(1024 * 1024 + 1)
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        if code == 404 and method in ("GET", "DELETE"):
            return None
        if method == "POST" and code in (400, 401, 403, 404, 413, 422):
            raise Rejected("Kubernetes rejected the worker Job") from error
        raise WorkerError("Kubernetes worker request failed") from error
    if len(data) > 1024 * 1024:
        raise WorkerError("Worker output exceeded the limit")
    return data.decode() if "/log?" in path else json.loads(data)


def paths():
    namespace = (SERVICE / "namespace").read_text().strip()
    return f"/apis/batch/v1/namespaces/{namespace}/jobs", f"/api/v1/namespaces/{namespace}/pods"


def job(name, image, files, command, value, owner=None):
    content = json.dumps({"files": files, "command": shlex.split(command), "input": value}, ensure_ascii=False)
    payload = base64.b64encode(content.encode()).decode()
    if len(payload) > 512000:
        raise WorkerError("Worker input exceeds the limit")
    labels = {"app": "saarang-worker", "saarang-run": name}
    if owner:
        labels["saarang-owner"] = owner
    security = {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]}}
    resources = {"requests": {"cpu": "250m", "memory": "512Mi"},
                 "limits": {"cpu": "1", "memory": "512Mi"}}
    pod = {
        "restartPolicy": "Never", "automountServiceAccountToken": False, "enableServiceLinks": False,
        "terminationGracePeriodSeconds": 2,
        "securityContext": {"runAsNonRoot": True, "runAsUser": 65532, "runAsGroup": 65532,
                            "fsGroup": 65532, "seccompProfile": {"type": "RuntimeDefault"}},
        "volumes": [{"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}},
                    {"name": "source", "emptyDir": {"sizeLimit": "4Mi"}}],
        "initContainers": [{
            "name": "prepare", "image": image, "imagePullPolicy": "IfNotPresent",
            "args": ["prepare"] + [payload[i:i + 64000] for i in range(0, len(payload), 64000)],
            "securityContext": security, "resources": resources,
            "volumeMounts": [{"name": "source", "mountPath": "/work"}],
        }],
        "containers": [{
            "name": "test", "image": image, "imagePullPolicy": "IfNotPresent", "args": ["execute"],
            "securityContext": security, "resources": resources,
            "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"},
                             {"name": "source", "mountPath": "/work", "readOnly": True}],
        }],
    }
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "labels": labels},
            "spec": {"backoffLimit": 0, "activeDeadlineSeconds": 60, "ttlSecondsAfterFinished": 120,
                     "template": {"metadata": {"labels": labels}, "spec": pod}}}


def can_acknowledge(target):
    return (target.get("kind") == "kubernetes" and not target.get("uid")
            and target.get("submitted") and time.time() >= target["submitted"] + 180)


def cleanup(name, target, confirm_absent=False, track=None):
    from .project import docker_timeout
    jobs, pods = paths()
    if not re.fullmatch(r"saarang-[0-9a-f]{32}", name) or target["jobs"] != jobs:
        raise WorkerError("Check the original Kubernetes namespace")
    path = jobs + "/" + name
    current = api(path)
    if current:
        if confirm_absent:
            raise WorkerError("The Kubernetes Job exists. Check it before confirming absence.")
        metadata = current["metadata"]
        if (metadata["labels"].get("saarang-owner") != target["owner"]
                or metadata["uid"] != target.get("uid", metadata["uid"])):
            raise WorkerError("Worker identity changed")
        if not target.get("uid"):
            if not track:
                raise WorkerError("Cannot record the recovered Job identity")
            target["uid"] = metadata["uid"]
            track(name, True, target)
        api(path, "DELETE", {"propagationPolicy": "Foreground", "preconditions": {"uid": metadata["uid"]}})
    elif target.get("submitted") and not target.get("uid") and not confirm_absent:
        raise PendingCreation("Kubernetes creation unconfirmed. Check the Job before acknowledging absence.")
    if confirm_absent and not can_acknowledge(target):
        raise WorkerError("Wait for the Kubernetes Job deadline before confirming absence")
    deadline = time.monotonic() + docker_timeout(15)
    while time.monotonic() < deadline:
        if api(path) is None and not api(pods + "?labelSelector=saarang-run%3D" + name)["items"]:
            return
        time.sleep(0.25)
    raise WorkerError("Kubernetes worker termination unconfirmed")


def observation(log):
    if not log or not log.endswith(":END\n"):
        raise WorkerError("Missing complete worker output")
    fields = log[:-1].split(":")
    if len(fields) != 4 or fields[0] != "SAARANG" or not fields[1].isdigit() or len(fields[1]) > 6:
        raise WorkerError("Unexpected worker output")
    try:
        decoded = base64.b64decode(fields[2], validate=True)
        if not decoded or len(decoded) != int(fields[1]) or len(decoded) > 256 * 1024:
            raise WorkerError("Worker output length mismatch")
        return decoded.decode()
    except ValueError as error:
        raise WorkerError("Invalid worker output") from error


def execute(files, command, value, active, track):
    image = os.environ["SAARANG_KUBE_IMAGE"]
    if not re.fullmatch(r"[a-z0-9./_-]+@sha256:[0-9a-f]{64}", image) and image != "saarang-worker:local":
        raise WorkerError("Use a pinned Kubernetes worker image")
    jobs, pods = paths()
    name = "saarang-" + uuid.uuid4().hex
    target = {"kind": "kubernetes", "jobs": jobs, "owner": uuid.uuid4().hex}
    request = job(name, image, files, command, value, target["owner"])
    if not active():
        raise WorkerError("Worker cancelled")
    track(name, True, target)
    attempted = False
    try:
        # Use the same dispatch gate as Off. The journal precedes any external write.
        with track.__self__.dispatch_lock:
            if not active():
                raise WorkerError("Worker cancelled")
            target["submitted"] = time.time()
            track(name, True, target)
            attempted = True
            try:
                created = api(jobs, "POST", request)
            except Rejected:
                attempted = False
                raise
        target["uid"] = created["metadata"]["uid"]
        track(name, True, target)
        deadline = time.monotonic() + 70
        while active() and time.monotonic() < deadline:
            result = api(jobs + "/" + name)
            if not result or result["metadata"]["uid"] != target["uid"]:
                raise WorkerError("Worker identity changed")
            status = result.get("status", {})
            if status.get("failed"):
                raise WorkerError("Kubernetes test failed")
            if status.get("succeeded") == 1:
                matching = api(pods + "?labelSelector=saarang-run%3D" + name)["items"]
                if len(matching) != 1 or not any(ref["uid"] == target["uid"]
                                                  for ref in matching[0]["metadata"]["ownerReferences"]):
                    raise WorkerError("Unexpected test pod")
                log = api(pods + "/" + matching[0]["metadata"]["name"] + "/log?container=test")
                return observation(log)
            time.sleep(0.3)
        raise WorkerError("Worker cancelled or timed out")
    finally:
        if attempted:
            cleanup(name, target, track=track)
        track(name, False)
