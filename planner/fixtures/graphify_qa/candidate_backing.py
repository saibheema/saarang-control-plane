"""Trusted synthetic graph records; never imported by the candidate process."""
from threading import Event, Lock


RUN = "a" * 64
NEXT = "d" * 64
OTHER = "b" * 64
NEW_RUN = "c" * 64
COMMIT = "e" * 40
REPO = "saibheema/saarang-control-plane"
PRIVATE = "PRIVATE_SYNTHETIC_GRAPH_MARKER"
SCOPE = "repo"
KNOWN = {"job": 41, "revision": 1, "run": RUN}


class SyntheticBacking:
    """Only dependency records. No synthetic implementation of the graph endpoint."""
    planner_scope = SCOPE
    repository = REPO
    factory = False

    def __init__(self, scenario):
        self.scenario = scenario
        self.pending = Event()
        self.release = Event()
        self.reads = 0
        self.selections = set()
        self.invalid = False
        self.intake_reads = 0
        self.intake_changed = False
        self.connections = 0
        self.isolated_connections = set()
        self.repeatable_read_at_lookup = []
        self.reader_errors = 0
        self.lock = Lock()

    def snapshot(self, *_):
        revision = 2 if (self.scenario in ("requested_revision", "intake_change", "reader_failure") or
                         (self.scenario in ("stale_revision", "spatial_stale") and self.pending.is_set())) else 1
        jobs = [
            {"id": job, "task": f"Synthetic Graphify Job {job}", "ticket": f"story:fixture-{job}",
             "revision": rev, "story": True, "executor": "repository", "repository": REPO,
             "state": "complete", "attempt": 1, "approval": "synthetic-only", "plan": {
                 "commit": COMMIT, "branch": "fixture/local", "files": [], "scope": [SCOPE], "expected_checks": []}}
            for job, rev in ((41, revision), (77, 1))
        ]
        runs = {41: NEXT if revision == 2 else RUN, 77: OTHER}
        if self.scenario in ("stale_run","spatial_stale_run") and self.pending.is_set():
            runs[41] = NEW_RUN
        timeline = {job["id"]: [{"run_id": runs[job["id"]], "request_id": job["ticket"], "scope": SCOPE,
              "stage": "context", "agent": "planner", "attempt": 1, "revision": job["revision"],
              "timestamp": "2026-01-01T00:00:01Z", "status": "passed"}] for job in jobs}
        events = [{"id": i, "job": j["id"], "revision": j["revision"], "attempt": 1,
                   "kind": "complete", "stage": "delivery", "status": "complete", "created": 1767225600,
                   "run_id": runs[j["id"]]} for i, j in enumerate(jobs, 1)]
        return {"jobs": jobs, "events": events, "planner_timelines": timeline, "planner_scope": SCOPE,
                "repository": REPO, "mode": "off", "runner": True, "settings": {}}

    def intake_mapping(self):
        return {"id": "story:fixture-41", "revision": 2, "repository": REPO,
                "title": "Changed synthetic intake" if self.intake_changed else "Synthetic Graphify Job 41",
                "description": "Fixed approved observer fixture"}

    def record_read(self, job_id, revision, run_id):
        """Observe the exact synthetic selection and coordinate stale-response controls."""
        with self.lock:
            self.reads += 1
            self.selections.add((job_id, revision, run_id))
            # Only the second old-run read switches the snapshot. The first
            # graph must have been available for inspection before the race.
            if self.scenario in ("stale_run", "spatial_stale", "spatial_stale_run") and self.reads == 2 and (job_id, revision, run_id) == (41, 1, RUN):
                self.pending.set()
        if self.scenario in ("stale_job", "stale_revision") and (job_id, revision) == (41, 1):
            self.pending.set()
            self.release.wait(4)
        else:
            self.release.set()
