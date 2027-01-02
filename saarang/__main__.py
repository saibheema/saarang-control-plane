import argparse
import json
import tempfile
from pathlib import Path

from . import fixture, providers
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


def main():
    parser = argparse.ArgumentParser()
    recovery = ("acknowledge-missing", "link-legacy", "repair-run", "exclude-unrelated", "acknowledge-worker")
    parser.add_argument("command", choices=["demo", "serve", "mcp", *recovery])
    parser.add_argument("--run", type=int)
    parser.add_argument("--request")
    parser.add_argument("--desktop", action="store_true")
    parser.add_argument("--open-browser", action="store_true", help="Open the loopback UI in your default browser")
    parser.add_argument("--cloud", action="store_true")
    parser.add_argument("--planner-operator", type=Path, help="Host-owned native operator binding (local desktop only)")
    parser.add_argument("--db", type=Path, default=Path.home()/".saarang"/"demo.sqlite")
    args = parser.parse_args()
    try:
        providers.coding_provider()
    except ValueError as error:
        parser.error(str(error))
    if args.planner_operator and (args.command != "serve" or not args.desktop or args.cloud):
        parser.error("--planner-operator requires local desktop serve")
    if args.command == "demo":
        demo()
    elif args.command == "mcp":
        from .mcp_server import SaarangMCPServer

        SaarangMCPServer(args.db).serve_stdio()
    elif args.command in recovery:
        from . import runtime
        from . import cloud
        if not args.request:
            parser.error("Specify a request ID or Docker worker name with --request")
        store = Store(args.db, cloud_enabled=True)
        worker_path = store.path.with_name(store.path.name + ".worker.lock")
        with store.path.with_suffix(".runner.lock").open("a") as lock, worker_path.open("a") as worker:
            runtime.lock_exclusive(lock)
            runtime.lock_exclusive(worker)
            if args.command == "acknowledge-worker":
                from . import project
                if args.request not in store.pending_workers():
                    parser.error("No unresolved Docker worker with that name")
                target = store.worker_target(args.request)
                project.cleanup(args.request, target, store.track_worker, confirm_absent=True)
                store.power("off")
                store.track_worker(args.request, False)
                return
            record = store.pending_cloud()
            if not record or record["request"] != args.request:
                parser.error("No unresolved dispatch with that ID")
            if args.command == "exclude-unrelated":
                if not args.run or args.run not in store.duplicate_ids(args.request):
                    parser.error("Specify the recorded unverified run ID with --run")
                try:
                    ref = "legacy" if record["historical"] else record["ref"]
                    cloud.find_run({**record, "ref": ref, "run": cloud.check_run_id(args.run)}, store=store)
                except cloud.IdentityMismatch:
                    store.retire_unverified(args.request, args.run)
                    return
                parser.error("The run matches. Restart in cloud mode for reconciliation.")
            if args.command == "repair-run":
                if not record["run"] or not args.run or record["run"] == args.run:
                    parser.error("Specify a new independently verified run ID with --run")
                try:
                    cloud.find_run(record, store=store)
                except cloud.IdentityMismatch:
                    pass
                else:
                    parser.error("The existing run matches. Reopen in cloud mode to reconcile.")
                corrected = cloud.find_run({**record, "run": cloud.check_run_id(args.run)}, store=store)
                store.power("off")
                store.repair_cloud_link(record, corrected)
                return
            if record["run"]:
                parser.error("A run ID is already recorded")
            if args.command == "link-legacy":
                if not args.run:
                    parser.error("Specify the independently verified GitHub run ID with --run")
                store.power("off")
                cloud.resolve_legacy(store, record, args.run)
                return
            if cloud.find_run(record, verify_head=False, absence_check=True, store=store):
                if record["ref"] == "legacy":
                    parser.error("Run found. Use link-legacy with the verified run ID.")
                parser.error("Run found. Restart in cloud mode to reconcile.")
            candidate = store.cloud_candidate(args.request)
            if candidate:
                try:
                    cloud.find_run({**record, "run": candidate}, store=store)
                except cloud.IdentityMismatch:
                    pass
                else:
                    parser.error("Candidate found. Restart in cloud mode to reconcile.")
            store.power("off")
            store.acknowledge_missing(args.request, candidate)
    else:
        from .server import serve
        serve(args.db, args.desktop, args.cloud, args.open_browser, planner_operator=args.planner_operator)


if __name__ == "__main__":
    main()
