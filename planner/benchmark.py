"""Offline replay of one task through the direct Codex adapter and the full Saarang CLI."""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from saarang import project

from . import policy, spec, tools
from .workflow_fixture import DRAFT, SOURCE, WorkflowFixture

# Kept out of the editable source tree. Both arms run this exact suite on a new checkout.
CHECKS = """import unittest
from app import value

class Contract(unittest.TestCase):
    def test_default(self):
        self.assertEqual(value(), 1)
    def test_type(self):
        self.assertIs(type(value()), int)

unittest.main()
"""


def verify(edits):
    if set(edits) - {"app.py", "test_app.py"}:
        raise ValueError("Unexpected file in benchmark")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        for path, content in {**SOURCE, **edits}.items():
            (root / path).write_text(content)
        check = subprocess.run([sys.executable, "-I", "-B", "-c",
                                "import sys; sys.path.insert(0, '.'); " + CHECKS],
                               cwd=root, capture_output=True, timeout=10)
        return check.returncode == 0


def replay():
    fixture = WorkflowFixture()
    try:
        fixture.setUp()
        inputs = {"task": spec.Task.model_validate(DRAFT["tasks"][0]).model_dump(), "acceptance": DRAFT["acceptance"], "source": SOURCE}
        digest = policy.digest([inputs, CHECKS])
        schema = {"title": "Candidate"}
        start = time.monotonic()
        candidate, usage = project.model(json.dumps({"schema": schema, "data": inputs}),
                                         lambda: True, None, model_name=tools.DEFAULT_MODEL, effort="low")
        direct = verify(candidate["edits"])
        standalone = {"attempted": 1, "completed": 1, "verified": int(direct), "success_rate": float(direct),
                      "elapsed_ms": round((time.monotonic()-start)*1000), "calls": 1, "interventions": 0,
                      "cost": None, "models": [tools.DEFAULT_MODEL], **usage}
        fixture.calls.clear()
        start = time.monotonic()
        plan = fixture.plan()
        if plan["spec"]["acceptance"] != inputs["acceptance"] or plan["spec"]["tasks"] != [inputs["task"]]:
            raise ValueError("Benchmark task changed")
        fixture.approve(plan["hash"])
        build = fixture.cli("build", "repo", fixture.job, plan["hash"], "--db", fixture.journal)
        passed = verify(build["edits"])
        result = fixture.trace()["metrics"]
        result.update(elapsed_ms=round((time.monotonic()-start)*1000), verified=int(passed),
                      success_rate=float(passed))
        if fixture.repo.writes or digest != policy.digest([inputs, CHECKS]):
            raise ValueError("Benchmark inputs or side effects changed")
        return {"mode": "synthetic Codex replay", "contract_digest": digest, "standalone": standalone,
                "saarang": result}
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
