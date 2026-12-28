"""A deliberately narrow offline worker. It executes only the built-in fixture."""
import difflib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import runtime

TASK = "Normalize labels by trimming whitespace and ignoring case"
BEFORE = "def normalize(label):\n    return label\n"
AFTER = "def normalize(label):\n    return label.strip().casefold()\n"
TEST = """import json
from labels import normalize
cases = [("  QA  ", "qa"), ("Straße", "strasse"), ("  ", ""), ("Ready", "ready"), ("", "")]
results = [normalize(label) == expected for label, expected in cases]
print(json.dumps(results))
raise SystemExit(0 if all(results) else 1)
"""
KUBE_TEST = """import json,sys
from labels import normalize
print(json.dumps([normalize(label) for label in json.load(sys.stdin)]))"""
INPUTS = ["  QA  ", "Straße", "  ", "Ready", ""]
EXPECTED = ["qa", "strasse", "", "ready", ""]


def plan(task):
    if task != TASK:
        return {"question": "The demo only supports the label fixture. Use the sample task."}
    return {"file": "labels.py", "change": "Strip surrounding spaces and case-fold labels.",
            "checks": ["Whitespace", "Unicode case folding", "Empty label", "Mixed case"]}


def verify(source, lock_fd=None, active=None, track=None):
    if os.environ.get("SAARANG_KUBE_IMAGE"):
        from . import kube, project
        files = {"labels.py": source, "acceptance.py": KUBE_TEST}
        output = project.observation(kube.execute(files, "python3 acceptance.py", INPUTS, active, track))
        if not isinstance(output, list) or not all(isinstance(label, str) for label in output):
            raise kube.WorkerError("Expected an array of normalized labels")
        checks = [actual == expected for actual, expected in zip(output, EXPECTED, strict=True)]
        return {"exit": int(not all(checks)), "checks": checks, "output": ""}
    with tempfile.TemporaryDirectory(prefix="saarang-") as directory:
        root = Path(directory)
        (root / "labels.py").write_text(source, encoding="utf-8")
        (root / "acceptance.py").write_text(TEST, encoding="utf-8")
        with runtime.inherit(lock_fd) as (_, options):
            # The desktop runner reads its parent-lifetime pipe on a separate thread.
            # The fixture takes no input and must never share that pipe.
            result = subprocess.run([sys.executable, "-E", "-s", "-B", "acceptance.py"],
                                    cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    timeout=10, **options)
        try:
            checks = json.loads(result.stdout)
        except ValueError:
            checks = None
        return {"exit": result.returncode, "checks": checks, "output": result.stderr[-1500:]}


def candidate(kubernetes=False):
    suite = json.dumps([KUBE_TEST, INPUTS, EXPECTED]) if kubernetes else TEST
    patch = "".join(difflib.unified_diff(BEFORE.splitlines(True), AFTER.splitlines(True),
                                         "a/labels.py", "b/labels.py"))
    return {"base": hashlib.sha256(BEFORE.encode()).hexdigest(),
            "suite": hashlib.sha256(suite.encode()).hexdigest(),
            "candidate": hashlib.sha256(AFTER.encode()).hexdigest(),
            "diff": patch}


def valid(result):
    if not isinstance(result, dict):
        return False
    kubernetes = result.get("suite") == candidate(True)["suite"]
    for key, value in candidate(kubernetes).items():
        if result.get(key) != value:
            return False
    for key, exit_code, checks in (("before", 1, [False]*4 + [True]), ("after", 0, [True]*5)):
        test = result.get(key)
        if not isinstance(test, dict) or type(test.get("exit")) is not int:
            return False
        if test["exit"] != exit_code or test.get("output") != "":
            return False
        if test.get("checks") != checks or not all(type(x) is bool for x in test["checks"]):
            return False
    return result.get("review") == "Fixture matches the expected implementation"


def build(lock_fd=None, active=None, track=None):
    reviewed = AFTER == "def normalize(label):\n    return label.strip().casefold()\n"
    if active and not active():
        return {"error": "Claim revoked"}
    def check(source):
        if track:
            return verify(source, lock_fd, active, track)
        return verify(source, lock_fd)
    baseline = check(BEFORE)
    if active and not active():
        return {"error": "Claim revoked"}
    result = {**candidate(bool(os.environ.get("SAARANG_KUBE_IMAGE"))), "before": baseline, "after": check(AFTER),
              "review": "Fixture matches the expected implementation" if reviewed else "Mismatch"}
    result["passed"] = valid(result)
    return result


def advance(store, generation):
    token = store.claim(generation)
    return bool(token and store.run_claim(token))
