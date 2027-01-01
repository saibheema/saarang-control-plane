"""GitHub Actions cloud dispatch tracking and reconciliation methods for Store."""
from . import cloud
from .store_common import Conflict, event


class CloudStoreMixin:
    def reserve_cloud(self, token, request, head):
        with self.transaction() as db:
            self._machine(db)
            row = db.execute("SELECT id,revision FROM jobs WHERE claim=? AND state='building'", (token,)).fetchone()
            if not row:
                raise Conflict("Cloud claim revoked")
            db.execute("INSERT INTO dispatches(request,job,head) VALUES (?,?,?)",
                       (request, row["id"], head))
            db.execute("INSERT INTO dispatch_inputs VALUES (?,?)", (request, row["revision"]))
            db.execute("INSERT INTO dispatch_refs VALUES (?,?)", (request, cloud.REF))
            event(db, row["id"], "dispatch", {"request": request, "head": head})
            return {"request": request, "head": head, "run": None}

    def link_cloud(self, request, run):
        cloud.check_run_id(run)
        with self.transaction() as db:
            db.execute("UPDATE dispatches SET run=? WHERE request=?", (run, request))
            row = db.execute("SELECT job FROM dispatches WHERE request=?", (request,)).fetchone()
            event(db, row["job"], "cloud started", {"run": run})

    def record_candidate(self, request, run):
        cloud.check_run_id(run)
        with self.transaction() as db:
            db.execute("INSERT INTO dispatch_candidates VALUES (?,?)", (request, run))

    def observe_attempt(self, run):
        with self.transaction() as db:
            return self._observe(db, run)

    def _observe(self, db, run, request=None):
        if request is not None:
            db.execute("INSERT OR IGNORE INTO verified_runs VALUES (?,?)", (request, run["id"]))
        db.execute("INSERT OR IGNORE INTO observed_refs VALUES (?,?)", (run["id"], run["head_branch"]))
        previous = db.execute("SELECT attempt FROM unresolved_attempts WHERE run=?", (run["id"],)).fetchone()
        result = db.execute("""INSERT INTO observed_attempts VALUES (?,?)
                               ON CONFLICT(run) DO UPDATE SET attempt=excluded.attempt
                               WHERE excluded.attempt>=observed_attempts.attempt""",
                            (run["id"], run["run_attempt"]))
        return result.rowcount == 1 and (not previous or previous["attempt"] <= run["run_attempt"])

    def observed_ref(self, run_id):
        with self.transaction() as db:
            row = db.execute("SELECT ref FROM observed_refs WHERE run=?", (run_id,)).fetchone()
            return row["ref"] if row else None

    def record_unresolved(self, request, run):
        self.record_observations(request, [run])

    def record_observations(self, request, entries, associate=True):
        """Journal a complete listing before handling any individual run."""
        if not entries:
            return
        with self.transaction() as db:
            for run in entries:
                identifier = cloud.check_run_id(run["id"])
                attempt = run.get("run_attempt")
                if associate:
                    db.execute("INSERT OR IGNORE INTO duplicate_runs VALUES (?,?)", (request, identifier))
                if type(attempt) is int and 1 <= attempt < 2**63:
                    db.execute("""INSERT INTO unresolved_attempts VALUES (?,?)
                                  ON CONFLICT(run) DO UPDATE SET attempt=max(attempt,excluded.attempt)""",
                               (identifier, attempt))

    def observe_matches(self, request, matches, unresolved=()):
        """Persist all verified identities and attempts in one transaction before any further I/O."""
        with self.transaction() as db:
            accepted = True
            db.executemany("INSERT OR IGNORE INTO duplicate_runs VALUES (?,?)",
                           [(request, run_id) for run_id in unresolved])
            for run in matches:
                db.execute("INSERT OR IGNORE INTO duplicate_runs VALUES (?,?)", (request, run["id"]))
                if not self._observe(db, run, request):
                    accepted = False
            return accepted

    def cloud_candidate(self, request):
        with self.transaction() as db:
            row = db.execute("SELECT run FROM dispatch_candidates WHERE request=?", (request,)).fetchone()
            return row["run"] if row else None

    def mark_sent(self, token, request):
        with self.transaction() as db:
            self._machine(db)
            if self.stop_requested.is_set() or not db.execute(
                    """SELECT 1 FROM dispatches JOIN jobs ON jobs.id=dispatches.job
                       WHERE request=? AND claim=? AND state='building'""", (request, token)).fetchone():
                raise Conflict("Cloud claim revoked")
            db.execute("INSERT INTO sent_dispatches VALUES (?)", (request,))

    def finish_cloud(self, request, conclusion):
        with self.transaction() as db:
            updated = db.execute("""UPDATE dispatches SET conclusion=?
                                  WHERE request=? AND conclusion IS NULL""", (conclusion, request))
            if not updated.rowcount:
                return
            row = db.execute("SELECT job FROM dispatches WHERE request=?", (request,)).fetchone()
            event(db, row["job"], "cloud ended", {"conclusion": conclusion})

    def repair_cloud_link(self, record, verified):
        run = verified["id"]
        cloud.check_run_id(run)
        with self.transaction() as db:
            self._observe(db, verified, record["request"])
            changed = db.execute("""UPDATE dispatches SET run=? WHERE request=? AND run=?
                                    AND conclusion IS NULL""",
                                 (run, record["request"], record["run"])).rowcount
            if not changed:
                raise Conflict("Dispatch changed before repair")
            # An unverified historical link can be retired after the CLI disproves it.
            # Never discard an independently verified observation.
            db.execute("""INSERT OR IGNORE INTO duplicate_runs
                          SELECT ?,? WHERE EXISTS (SELECT 1 FROM observed_refs WHERE run=?)
                          OR EXISTS (SELECT 1 FROM observed_attempts WHERE run=?)""",
                       (record["request"], record["run"], record["run"], record["run"]))
            db.execute("""DELETE FROM duplicate_runs WHERE request=? AND run=?
                          AND NOT EXISTS (SELECT 1 FROM observed_refs WHERE run=?)
                          AND NOT EXISTS (SELECT 1 FROM observed_attempts WHERE run=?)""",
                       (record["request"], record["run"], record["run"], record["run"]))
            event(db, record["job"], "cloud link corrected", {"previous": record["run"], "run": run})

    def reopen_cloud(self, request):
        with self.transaction() as db:
            row = db.execute("SELECT job FROM dispatches WHERE request=?", (request,)).fetchone()
            db.execute("UPDATE dispatches SET conclusion=NULL WHERE request=?", (request,))
            event(db, row["job"], "cloud work resumed", {"request": request})

    def record_duplicates(self, request, matches):
        with self.transaction() as db:
            db.executemany("INSERT OR IGNORE INTO verified_runs VALUES (?,?)",
                           [(request, r["id"]) for r in matches])
            db.executemany("INSERT OR IGNORE INTO observed_refs VALUES (?,?)",
                           [(r["id"], r["head_branch"]) for r in matches])
            db.executemany("""INSERT INTO observed_attempts VALUES (?,?)
                              ON CONFLICT(run) DO UPDATE SET attempt=max(attempt,excluded.attempt)""",
                           [(r["id"], r["run_attempt"]) for r in matches])
            row = db.execute("SELECT job FROM dispatches WHERE request=?", (request,)).fetchone()
            db.executemany("INSERT OR IGNORE INTO duplicate_runs VALUES (?,?)",
                           [(request, r["id"]) for r in matches])
            event(db, row["job"], "duplicate runs", [{"run": r["id"], "status": r["status"]} for r in matches])

    def duplicate_ids(self, request):
        with self.transaction() as db:
            return [row["run"] for row in db.execute(
                "SELECT run FROM duplicate_runs WHERE request=?", (request,))]

    def excluded_ids(self, request):
        with self.transaction() as db:
            return {row["run"] for row in db.execute(
                "SELECT run FROM excluded_runs WHERE request=?", (request,))}

    def retire_unverified(self, request, run_id):
        with self.transaction() as db:
            job = db.execute("""SELECT job FROM dispatches WHERE request=? AND conclusion IS NULL
                                AND (run IS NULL OR run<>?)""", (request, run_id)).fetchone()
            owners = {row["request"] for row in db.execute("SELECT request FROM verified_runs WHERE run=?", (run_id,))}
            # Preserve older, unscoped observations unless ownership can be established.
            if not owners and db.execute("""SELECT 1 FROM observed_refs WHERE run=?
                                            UNION SELECT 1 FROM observed_attempts WHERE run=?""",
                                         (run_id, run_id)).fetchone():
                owners.add(request)
            if not job or request in owners:
                raise Conflict("Only unverified, non-primary runs can be removed")
            removed = db.execute("DELETE FROM duplicate_runs WHERE request=? AND run=?",
                                 (request, run_id)).rowcount
            if not removed:
                raise Conflict("Unverified ID was not recorded")
            db.execute("INSERT OR IGNORE INTO excluded_runs VALUES (?,?)", (request, run_id))
            db.execute("DELETE FROM dispatch_candidates WHERE request=? AND run=?", (request, run_id))
            event(db, job["job"], "unrelated workflow excluded", {"request": request, "run": run_id})

    def pending_cloud(self):
        with self.transaction() as db:
            row = db.execute("""SELECT d.*,r.ref,d.request IN (SELECT request FROM sent_dispatches) AS sent,
                                d.request IN (SELECT request FROM legacy_dispatches) AS historical
                                FROM dispatches d JOIN dispatch_refs r ON d.request=r.request
                                WHERE conclusion IS NULL""").fetchone()
            return dict(row) if row else None

    def recoverable_cloud(self, job):
        with self.transaction() as db:
            record = db.execute("""SELECT d.*,i.revision,r.ref,
                                   d.request IN (SELECT request FROM legacy_dispatches) AS historical
                                   FROM dispatches d
                                   JOIN dispatch_refs r ON d.request=r.request
                                   LEFT JOIN dispatch_inputs i
                                   ON d.request=i.request WHERE d.job=?
                                   ORDER BY d.rowid DESC LIMIT 1""",
                                (job["id"],)).fetchone()
            if record and record["revision"] is None and record["conclusion"] == "success":
                raise Conflict("Legacy run lacks a verified revision. Review its history before a new job.")
            if record and record["revision"] == job["revision"] and record["conclusion"] == "success":
                return dict(record)
            return None

    def bind_legacy_ref(self, request, ref):
        if ref not in ("main", cloud.REF):
            raise Conflict("Invalid historical worker ref")
        with self.transaction() as db:
            changed = db.execute("UPDATE dispatch_refs SET ref=? WHERE request=? AND ref='legacy'",
                                 (ref, request))
            if changed.rowcount:
                db.execute("INSERT OR IGNORE INTO legacy_dispatches VALUES (?)", (request,))

    def bind_legacy_run(self, request, verified):
        with self.transaction() as db:
            current = db.execute("""SELECT d.job FROM dispatches d JOIN dispatch_refs r
                                    ON r.request=d.request WHERE d.request=? AND d.run IS NULL
                                    AND d.conclusion IS NULL AND r.ref='legacy'""", (request,)).fetchone()
            if not current:
                raise Conflict("Legacy dispatch changed")
            self._observe(db, verified, request)
            db.execute("INSERT OR IGNORE INTO legacy_dispatches VALUES (?)", (request,))
            db.execute("UPDATE dispatches SET run=? WHERE request=?", (verified["id"], request))
            db.execute("UPDATE dispatch_refs SET ref=? WHERE request=?", (verified["head_branch"], request))
            event(db, current["job"], "legacy run linked", {"run": verified["id"], "ref": verified["head_branch"]})

    def acknowledge_missing(self, request, disproven_candidate=None):
        """Only for an operator who independently checked the project's Actions history."""
        with self.transaction() as db:
            machine = self._machine(db)
            row = db.execute("SELECT * FROM dispatches WHERE request=?", (request,)).fetchone()
            if machine["mode"] != "off" or not row or row["run"] or row["conclusion"]:
                raise Conflict("Only unresolved dispatches without a run ID can be acknowledged")
            if db.execute("SELECT 1 FROM duplicate_runs WHERE request=?", (request,)).fetchone():
                raise Conflict("Previously discovered runs require terminal confirmation")
            candidate = db.execute("SELECT run FROM dispatch_candidates WHERE request=?", (request,)).fetchone()
            if candidate:
                if candidate["run"] != disproven_candidate:
                    raise Conflict("The provider returned a run ID. Verify it before reconciliation.")
                event(db, row["job"], "unrelated candidate", {"run": disproven_candidate})
            db.execute("UPDATE dispatches SET conclusion='operator confirmed absent' WHERE request=?",
                       (request,))
            event(db, row["job"], "operator confirmed absent", {"request": request})
