"""GitHub Actions entry point. Never accept code or ticket text as workflow inputs."""
import json
import os
import re
from pathlib import Path

from . import fixture


def main():
    request_id = os.environ["REQUEST_ID"]
    if not re.fullmatch("[0-9a-f]{32}", request_id):
        raise ValueError("Invalid request ID")
    evidence = fixture.build()
    if not evidence["passed"]:
        raise RuntimeError("Acceptance failed")
    payload = {"request": request_id, "head": os.environ["GITHUB_SHA"],
               "run": int(os.environ["GITHUB_RUN_ID"]), "evidence": evidence}
    Path("evidence.json").write_text(json.dumps(payload), encoding="utf-8")


if __name__ == "__main__":
    main()
