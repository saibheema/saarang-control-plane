"""A deliberately narrow offline worker. It executes only the built-in fixture."""
import difflib
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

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


def plan(task):
    if task != TASK:
        return {"question": "The demo only supports the label fixture. Use the sample task."}
    return {"file": "labels.py", "change": "Strip surrounding spaces and case-fold labels.",
            "checks": ["Whitespace", "Unicode case folding", "Empty label", "Mixed case"]}


def verify(source, lock_fd=None):
    with tempfile.TemporaryDirectory(prefix="saarang-") as directory:
        root = Path(directory)
        (root / "labels.py").write_text(source, encoding="utf-8")
        (root / "acceptance.py").write_text(TEST, encoding="utf-8")
        result = subprocess.run([sys.executable, "-E", "-s", "-B", "acceptance.py"],
                                cwd=root, capture_output=True, text=True, timeout=5,
                                pass_fds=() if lock_fd is None else (lock_fd,))
        try:
            checks = json.loads(result.stdout)
        except ValueError:
            checks = None
        return {"exit": result.returncode, "checks": checks, "output": result.stderr[-1500:]}


def candidate():
    patch = "".join(difflib.unified_diff(BEFORE.splitlines(True), AFTER.splitlines(True),
                                         "a/labels.py", "b/labels.py"))
    return {"base": hashlib.sha256(BEFORE.encode()).hexdigest(),
            "suite": hashlib.sha256(TEST.encode()).hexdigest(),
            "candidate": hashlib.sha256(AFTER.encode()).hexdigest(),
            "diff": patch}


def valid(result):
    if not isinstance(result, dict):
        return False
    for key, value in candidate().items():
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


def build(lock_fd=None, active=None):
    reviewed = AFTER == "def normalize(label):\n    return label.strip().casefold()\n"
    if active and not active():
        return {"error": "Claim revoked"}
    baseline = verify(BEFORE, lock_fd)
    if active and not active():
        return {"error": "Claim revoked"}
    result = {**candidate(), "before": baseline, "after": verify(AFTER, lock_fd),
              "review": "Fixture matches the expected implementation" if reviewed else "Mismatch"}
    result["passed"] = valid(result)
    return result


def advance(store, generation):
    token = store.claim(generation)
    return bool(token and store.run_claim(token))
