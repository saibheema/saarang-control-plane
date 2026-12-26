import argparse
import json
import tempfile
from pathlib import Path

from . import fixture
from .store import Store


def demo():
    with tempfile.TemporaryDirectory() as root:
        store = Store(Path(root) / "demo.sqlite")
        job = store.file(fixture.TASK)
        generation = store.power("on")
        for stage in ("design", "review"):
            fixture.advance(store, generation)
            current = store.snapshot()["jobs"][0]
            if current["state"] != stage:
                raise RuntimeError(f"Expected {stage}, got {current['state']}")
            store.act(job, "approve", current["approval"])
        store.power("off")
        print(json.dumps(store.snapshot(), indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["demo", "serve", "acknowledge-missing"])
    parser.add_argument("--request")
    parser.add_argument("--desktop", action="store_true")
    parser.add_argument("--cloud", action="store_true")
    parser.add_argument("--db", type=Path, default=Path.home()/".saarang"/"demo.sqlite")
    args = parser.parse_args()
    if args.command == "demo":
        demo()
    elif args.command == "acknowledge-missing":
        import fcntl
        from . import cloud
        if not args.request:
            parser.error("Specify the missing correlation ID with --request")
        store = Store(args.db, cloud_enabled=True)
        worker_path = store.path.with_name(store.path.name + ".worker.lock")
        with store.path.with_suffix(".runner.lock").open("a") as lock, worker_path.open("a") as worker:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            record = store.pending_cloud()
            if not record or record["request"] != args.request or record["run"]:
                parser.error("No unresolved dispatch with that ID")
            if cloud.find_run(record, verify_head=False):
                parser.error("Run found. Restart in cloud mode to reconcile.")
            store.power("off")
            store.acknowledge_missing(args.request)
    else:
        from .server import serve
        serve(args.db, args.desktop, args.cloud)
