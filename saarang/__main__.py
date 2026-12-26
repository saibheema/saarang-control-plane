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
    parser.add_argument("command", choices=["demo", "serve"])
    parser.add_argument("--desktop", action="store_true")
    parser.add_argument("--cloud", action="store_true")
    parser.add_argument("--db", type=Path, default=Path.home()/".saarang"/"demo.sqlite")
    args = parser.parse_args()
    if args.command == "demo":
        demo()
    else:
        from .server import serve
        serve(args.db, args.desktop, args.cloud)
