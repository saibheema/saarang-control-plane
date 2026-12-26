"""Opt-in live pilot for the public fixture workflow. No ticket text leaves this machine."""
import argparse
import json
import time
from pathlib import Path

from saarang import fixture
from saarang.server import Runner


def run(cancel):
    directory = Path.home() / ".saarang" / "pilots"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{time.time_ns()}.sqlite"
    runner = Runner(path, cloud_enabled=True)
    print("Pilot journal", path.name, flush=True)
    try:
        _run(runner, cancel)
    finally:
        runner.close()


def _run(runner, cancel):
    runner.request("/file", {"task": fixture.TASK, "executor": "cloud"})
    runner.power("on")
    deadline = time.monotonic() + 350
    while time.monotonic() < deadline:
        data = runner.snapshot()
        job = data["jobs"][0]
        if job["state"] == "design":
            runner.request("/act", {"id": job["id"], "action": "approve",
                                   "approval": job["approval"]})
        if job["state"] == "failed":
            raise RuntimeError(job["evidence"])
        if cancel and job.get("cloud", {}).get("run"):
            runner.power("off")
            break
        if job["state"] == "review":
            print(json.dumps(job["evidence"]["cloud"]), flush=True)
            runner.power("off")
            break
        time.sleep(1)
    else:
        raise TimeoutError("Worker did not complete")
    while time.monotonic() < deadline:
        data = runner.snapshot()
        if data["mode"] == "off":
            job = data["jobs"][0]
            if cancel and (job["state"] != "interrupted" or job["cloud"]["conclusion"] != "cancelled"):
                raise RuntimeError("Cancellation did not interrupt the job")
            print(json.dumps({"state": job["state"], "mode": data["mode"],
                              "cloud": job["cloud"]}))
            return
        time.sleep(1)
    raise TimeoutError("Stop could not be confirmed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cancel", action="store_true")
    run(parser.parse_args().cancel)
