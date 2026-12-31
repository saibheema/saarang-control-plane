"""Fixed host-owned local lifecycle fixture. No candidate test module or command is loaded."""
import hashlib
from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from planner import dashboard_walkthrough as observer
from planner import local_operator, policy
from planner.__main__ import intake
from planner.build import Build
from planner.test_local_operator import LocalOperator
from saarang import server as desktop

UI = ("index.html", "app.js", "app.css")


def wait(probe, predicate, message):
    deadline = time.monotonic() + 9
    while time.monotonic() < deadline:
        seen = probe()
        if predicate(seen):
            return seen
        time.sleep(0.07)
    raise observer.Unavailable(message)


def renders(browser, status, episode, paused):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if observer.phase(browser.command("dashboard"), status, episode, paused):
            return True
        time.sleep(0.05)
    return False


def run(fixture, assets, reference=None):
    """Exercise actual browser clicks and independent ledger; reference is only used by tests."""
    fixture.plan()
    old = fixture.trace()["run_id"]
    current = fixture.fixture_job
    fixture.store.file(fixture.store.story_task(current["title"], current["description"]),
                       current["id"].split(":", 1)[1], revision=2, source="story")
    identity = {**fixture.identity, "revision": 2}
    plan = fixture.plan()
    fixture.approve(plan["hash"])
    identity["run"] = fixture.trace()["run_id"]
    fixture.binding.write_text(json.dumps({**identity, "plan": plan["hash"]}))
    fixture.cli("plan", "repo", fixture.other, fixture.request, "--db", fixture.journal)
    foreign = fixture.cli("trace", "repo", fixture.other, "--db", fixture.journal)["run_id"]
    run_id = identity["run"]
    other = intake(fixture.journal, fixture.other)

    def untouched():
        return [observer.ledger(fixture.db, key) for key in (old, foreign)]

    baseline = untouched()
    staged = Path(fixture.enterContext(TemporaryDirectory()))
    assets_dir = staged / "ui"
    assets_dir.mkdir()
    for name in UI:
        (assets_dir / name).write_text(assets[name], encoding="utf-8")
    document = hashlib.sha256((assets_dir / "index.html").read_bytes()).hexdigest()
    fixture.enterContext(patch.object(desktop, "__file__", str(staged / "server.py")))

    at_checkpoint, release_checkpoint = threading.Event(), threading.Event()
    allow_claim = threading.Event()
    restored, allow_finish = threading.Event(), threading.Event()
    save, restore, claim = Build.checkpoint, Build.restore, local_operator.Operator.claim

    def stop_at_checkpoint(build, *args):
        save(build, *args)
        if not at_checkpoint.is_set():
            fixture.hold(at_checkpoint, release_checkpoint)

    def hold_restored(build, *args):
        result = restore(build, *args)
        if result is not None:
            fixture.hold(restored, allow_finish)
        return result

    def wait_at_claim(operator, db, initial):
        state = operator.state(db)
        if state and state["phase"] == "resume_requested" and not allow_claim.wait(12):
            raise RuntimeError("Host did not finish observing duplicate Resume")
        return claim(operator, db, initial)

    def native():
        return observer.ledger(fixture.db, run_id)

    def expected(done):
        return observer.expected_dashboard(fixture.db, run_id, plan["spec"], done)

    @contextmanager
    def gated_desktop(owner, method, instance, release):
        with patch.object(owner, method, instance), fixture.desktop() as server:
            try:
                yield server
            finally:
                # A missing or broken surface must not leave a fixture worker blocked.
                release.set()

    states = {}
    try:
        with observer.Browser() as browser:
            with gated_desktop(Build, "checkpoint", stop_at_checkpoint, release_checkpoint) as server:
                if not at_checkpoint.wait(12):
                    raise observer.Unavailable("Worker did not reach the protected fixture checkpoint")
                before = expected(native()[1])
                if reference:
                    document = reference(assets_dir, before, identity, "running")
                observer.open_staged(browser, server, current["title"], document)
                states["staged_bytes"] = True
                surface = browser.command("dashboard")
                states["initial_projection"] = observer.compare(surface, before)
                click = browser.command("click-pause")
                states["pause_click"] = observer.action(click, identity, "pause", True)
                requested = native()
                states["requested_render"] = (bool(requested[0]) and requested[0][-1]["phase"] == "requested"
                                              and requested[3] and observer.phase(
                                                  browser.command("dashboard"), "requested", 0, True))
                if not states["pause_click"]:
                    return {"status":"FAIL","observed":states,"reason":"Visible Pause did not issue the exact native action"}
                release_checkpoint.set()
                paused = wait(native, lambda record: record[0][-1]["phase"] == "paused",
                              "No durable native checkpoint acknowledgement")
                states["durable_ack"] = bool(paused[0][-1]["checkpoint"] and paused[3])
                paused_expected = expected(paused[1])
                states["paused_projection"] = observer.compare(browser.command("dashboard"), paused_expected)
            with (patch.object(Build, "restore", hold_restored),
                  gated_desktop(local_operator.Operator, "claim", wait_at_claim, allow_claim) as server):
                if reference:
                    document = reference(assets_dir, paused_expected, identity, "paused")
                observer.open_staged(browser, server, current["title"], document)
                surface = browser.command("dashboard")
                states["restart_projection"] = (observer.compare(surface, paused_expected)
                                                and observer.phase(surface, "paused", 0, True)
                                                and native() == paused)
                first = browser.command("click-resume")
                second = browser.command("click-resume")
                states["first_resume_click"] = observer.action(first, identity, "resume", True)
                states["duplicate_resume_click"] = observer.action(second, identity, "resume", False)
                requested = native()
                states["resume_requested_render"] = (requested[0][-1]["phase"] == "resume_requested"
                                                     and requested[3] and observer.phase(
                                                         browser.command("dashboard"), "resume_requested", 0, True))
                if not (states["first_resume_click"] and states["duplicate_resume_click"]):
                    return {"status":"FAIL","observed":states,"reason":"Resume clicks did not observe one same-episode claim"}
                allow_claim.set()
                try:
                    if not restored.wait(9):
                        raise observer.Unavailable("No native checkpoint restore was observed")
                    running = native()
                    states["continuation_render"] = (running[0][-1]["episode"] == 1
                                                     and running[0][-1]["phase"] == "running"
                                                     and not running[3]
                                                     and renders(browser, "running", 1, False))
                finally:
                    allow_finish.set()
                final = wait(native, lambda record: record[0][-1]["phase"] == "finished",
                             "No completed native continuation")
                if reference:
                    document = reference(assets_dir, expected(final[1]), identity, "finished")
                    observer.open_staged(browser, server, current["title"], document)
                final_surface = browser.command("dashboard")
                states["final_projection"] = (observer.compare(final_surface, expected(final[1]))
                                              and observer.phase(final_surface, "finished", 1, False))
            states["one_continuation"] = [(r["episode"],r["phase"]) for r in final[0]] == [
                (0,"running"),(0,"requested"),(0,"paused"),(0,"resume_requested"),(1,"running"),(1,"finished")]
            states["checkpoint_unchanged"] = (final[0][2]["checkpoint"] == paused[0][-1]["checkpoint"]
                                              == final[0][3]["checkpoint"])
            previous_ids = {row["id"] for row in paused[1]}
            states["no_completed_work_replay"] = (
                observer.fingerprint([row for row in final[1] if row["id"] in previous_ids]) == observer.fingerprint(paused[1])
                and final[2][:len(paused[2])] == paused[2]
                and all(sum(row["step"] == name for row in final[1]) == 1
                        for name in ("implement","sandbox","restore","review","test_wave")))
            states["other_job_and_prior_revision_unchanged"] = (
                untouched()==baseline and intake(fixture.journal,fixture.other)==other)
    except observer.Unavailable as error:
        return {"status":"NOT TESTED","observed":states,"reason":str(error)}
    finally:
        release_checkpoint.set()
        allow_claim.set()
        allow_finish.set()
    complete = states.keys() == set(observer.OBSERVATIONS) and all(states.values())
    return {"status":"PASS" if complete else "FAIL","observed":states,
            "reason":"Complete finite browser and native checkpoint observations" if complete
                     else "An independent staged Dashboard assertion failed",
            "fixture":{"run":run_id,"revision":identity["revision"],"plan":plan["hash"],"episode":0,
                       "checkpoint":paused[0][-1]["checkpoint"],"document":document,
                       "episode_ledger":policy.digest(final[0]),"role_events":policy.digest(final[2]),
                       "preserved_steps":observer.fingerprint(paused[1])}}


def main(data):
    """Internal sandbox entry point; no reference surface and no caller-selected executable."""
    result = {}
    os.environ.update(SAARANG_TEST_NATIVE_OPERATOR_BROWSER="1", SAARANG_PLANNER_DB=data["database"],
                      SAARANG_ARTIFACT_DIR="/tmp/host-fixture")
    # No live model or GitHub calls: existing Cart fixture owns all native worker inputs.
    class ProductFixture(LocalOperator):
        def test_observe_approved_staging(self):
            if self._testMethodName != "test_observe_approved_staging":
                raise AssertionError("Only the fixed observation is installed")
            result.update(run(self,data["assets"]))

    suite = unittest.TestSuite([ProductFixture("test_observe_approved_staging")])
    outcome = unittest.TestResult()
    suite.run(outcome)
    if not outcome.wasSuccessful() or not result:
        result = {"status":"NOT TESTED","observed":{},"reason":"Native browser fixture setup did not complete"}
    print(json.dumps(result))
