"""Read-only Dashboard oracle and finite browser observer for an enrolled fixture."""
import json
from pathlib import Path
import select
import subprocess

from . import policy, tester

ROOT = Path(__file__).with_name("fixtures") / "host_walkthrough"
INTERFACE = json.loads((ROOT / "dashboard-contract.json").read_text())
LABELS = INTERFACE["stages"]
OBSERVATIONS = (
    "staged_bytes", "initial_projection", "pause_click", "requested_render", "durable_ack",
    "paused_projection", "restart_projection", "first_resume_click", "duplicate_resume_click",
    "resume_requested_render", "continuation_render", "final_projection", "one_continuation", "checkpoint_unchanged",
    "no_completed_work_replay", "other_job_and_prior_revision_unchanged",
)


class Unavailable(RuntimeError):
    pass


class Browser:
    """The installed driver accepts only Dashboard observation/click operations."""

    def __enter__(self):
        self.process = subprocess.Popen(["node", str(ROOT / "operator-browser.cjs")],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True)
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=7)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            self.process.stdout.close()

    def command(self, action, **fields):
        if action not in ("open", "dashboard", "click-pause", "click-resume"):
            raise ValueError("Not an independent Dashboard operation")
        try:
            self.process.stdin.write(json.dumps({"action": action, **fields}) + "\n")
            self.process.stdin.flush()
            if not select.select([self.process.stdout], [], [], 12)[0]:
                raise Unavailable("Browser operation timed out")
            return json.loads(self.process.stdout.readline(32769))
        except (OSError, ValueError) as error:
            raise Unavailable("Cannot observe the local staged Dashboard") from error


def open_staged(browser, server, title, document):
    address = server.origin + "/#" + server.token
    result = browser.command("open", address=address, title=title)
    if result.get("snapshot") is not True or result.get("document") != document:
        raise Unavailable("Staged app bytes or authorized snapshot did not match")


def ledger(db, run):
    rows = db.execute("""SELECT episode,phase,checkpoint FROM local_operator_events
                       WHERE run_id=%s AND mode='build' ORDER BY id""", (run,)).fetchall()
    done = db.execute("""SELECT id,step,task_id,status,reason,details,started_at,finished_at
                       FROM planner_steps WHERE run_id=%s AND finished_at IS NOT NULL ORDER BY id""",
                      (run,)).fetchall()
    role = db.execute("""SELECT id,step_id,agent,digest FROM agent_events WHERE run_id=%s
                       AND phase='finished' ORDER BY id""", (run,)).fetchall()
    flag = db.execute("SELECT paused FROM planner_runs WHERE id=%s", (run,)).fetchone()
    if not flag:
        raise Unavailable("Native fixture run disappeared")
    return rows, done, role, flag["paused"]


def fingerprint(rows):
    return policy.digest([[row["id"], row["status"], row.get("details")] for row in rows])


def expected_dashboard(db, run, plan, finished):
    """Project expected visible rows independently from the product and browser."""
    tasks = [task for wave in plan["execution"]["waves"] for task in wave["handoffs"]]
    stages = (
        ("validate",), ("handoff_review",), ("test_plan",), ("test_plan_review",),
        ("implement", "sandbox"), ("review",), ("test_wave", "test_acceptance"), (),
    )
    expected = []
    for label, names in zip(LABELS, stages, strict=True):
        mapped = [row for row in finished if row["step"] in names
                  and (row["step"] != "test_acceptance" or row["details"].get("gate") == "qa")]
        completed = [row for row in mapped if row["status"] == "passed"]
        need_tasks = label in ("TDD Writer", "TDD Review", "Developer", "Code Review")
        exact = (all(any(row["step"] == name and row["task_id"] == task["task"] for row in completed)
                     for task in tasks for name in names) if need_tasks
                 else bool(names) and all(any(row["step"] == name for row in completed) for name in names))
        status = "PASS" if exact else "NOT TESTED"
        fail = next((row for row in reversed(mapped) if row["status"] in ("blocked", "failed")), None)
        if fail:
            status = "FAIL"
        elapsed = ""
        if mapped:
            elapsed = str(round((max(row["finished_at"] for row in mapped)
                                 - min(row["started_at"] for row in mapped)).total_seconds() * 1000))
        expected.append({"data-health-stage": label, "data-status": status, "data-elapsed-ms": elapsed,
                         "data-blocker": fail["reason"] if fail and fail["reason"] else ""})

    child_rows = []
    bound = plan["execution"]["checklist"]
    for task in tasks:
        suite = tester.acceptance_snapshot(db, run, task, None)
        if not suite:
            raise Unavailable("No independently reviewed case structure")
        qa = next((row for row in reversed(finished) if row["step"] == "test_acceptance"
                   and row["task_id"] == task["task"] and row["details"].get("gate") == "qa"
                   and row["status"] in ("passed", "failed")), None)
        results = {}
        if qa:
            results = {r["case"]: r for r in tester.acceptance_evidence(
                db, run, task, suite, qa["details"]["candidate"], "qa", qa["id"], qa["status"])}
        for case in suite["cases"]:
            item = results.get(case["name"])
            parent = bound["parents"][case["check_id"]]["parent"]
            child_rows.append({"data-health-child": policy.digest([parent, case["name"]]),
                               "data-status": ("PASS" if item["passed"] else "FAIL") if item else "NOT TESTED",
                               "data-role": "tester" if item else "",
                               "data-evidence": qa["details"]["results_digest"] if item else "",
                               "data-reason": item.get("issue","") if item else "Independent QA evidence unavailable"})
    return {"identity": {"data-run": run, "data-revision": str(plan["request"]["revision"])},
            "stages": expected, "children": child_rows}


def compare(surface, expected):
    if surface.get("present") is not True:
        raise Unavailable("No rendered Dashboard observation surface")
    matched = surface["identity"] == expected["identity"]
    for group in ("stages", "children"):
        rows = surface[group]
        wanted = expected[group]
        # A hidden marker or extra raw payload cannot stand in for the visible safe row.
        def normalize(text):
            return " ".join(text.split())
        matched &= ([row["values"] for row in rows] == wanted
                    and all(row["visible"] and normalize(row["text"]) ==
                            normalize(" ".join(value for value in values.values() if value))
                            for row, values in zip(rows, wanted)))
    return matched


def phase(surface, status, episode, paused):
    rows = surface.get("controls", [])
    values = {"data-phase":status,"data-episode":str(episode),"data-durable-paused":str(paused).lower()}
    return (len(rows) == 1 and rows[0]["visible"] and rows[0]["values"] == values
            and status in rows[0]["text"])


def action(receipt, identity, verb, changed, *, episode=0):
    if receipt.get("unavailable"):
        raise Unavailable("Browser closed before the control observation completed")
    encoded = {"action":verb,"identity":identity,"episode":episode}
    return (receipt.get("clicked") is True and receipt.get("http") == 200
            and receipt.get("request") == encoded and receipt.get("body", {}).get("changed") is changed)
