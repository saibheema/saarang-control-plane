"""Shared, read-only evidence resolution over the native workflow.

The shadow contract neither supersedes runtime authorization nor changes any
existing pass, release, or retry decision.
"""

from dataclasses import dataclass, replace

from . import checklist, evidence, fixture_continuation, policy, trace

STAGES = {
    "developer": ("test_acceptance", "tester"),
    "impact": ("integrate", "developer"),
    "wave_qa": ("test_acceptance", "tester"),
    "scenario_design": ("test_design", "tester"),
    "scenario_execution": ("test_scenarios", "tester"),
}


def manifest(execution, paths, developer, tester):
    """Derive supported drivers, inputs and order from scheduled handoffs."""
    dev = policy.require(developer, "dev_test", "tool")
    qa = policy.require(tester, "qa_test", "tool")
    image = execution["developer_image"]
    if not image or any(grant["images"]["developer"] != image for grant in (developer, tester)):
        raise PermissionError("Different Developer and QA runtime")
    if dev["test_file"] not in set(developer["paths"]) & set(paths):
        raise PermissionError("Developer suite outside scope")
    if qa["test_file"] not in set(tester["paths"]) & set(paths):
        raise PermissionError("QA suite outside scope")
    from .tester import EXPORT_CASES
    precedents, seen, rows = set(), set(), []
    for wave in execution["waves"]:
        for task in wave["handoffs"]:
            if not set(task["depends_on"]) <= precedents:
                raise PermissionError("Required dependency does not precede its consumer")
            readable = set(task["read_paths"])
            if not readable <= set(paths) & set(developer["paths"]) & set(tester["paths"]):
                raise PermissionError("Required staged input outside role scope")
            modes = {
                "job_export": ("download", "reject", "serializer", "python"),
                "graphify_metadata": ("graphify_http", "graphify_browser"),
            }.get(qa.get("browser"), ("python",))
            assigned = {c["id"]: c["test_case"] for c in task["checks"]}
            browser = "download" in modes
            if (browser and any(assigned.get(key) != name for key, name in EXPORT_CASES.items())
                    or not browser and set(assigned.values()) & set(EXPORT_CASES.values())):
                raise PermissionError("Browser runtime or exact check inventory unavailable")
            for check in task["checks"]:
                key = check["id"]
                if key in seen or check["test_file"] not in readable:
                    raise PermissionError("Ambiguous or absent scheduled test")
                seen.add(key)
                rows.append({"task": task["task"], "requirement": key,
                             "test": [check["test_file"], check["test_case"]],
                             "dependencies": task["depends_on"], "drivers": list(modes),
                             "producer": "developer", "earliest": "developer",
                             "runtime_status": "not_tested"})
        precedents.update(item["task"] for item in wave["handoffs"])
    observers = []
    if qa.get("browser") == "job_export":
        observers.append({"profile": "job_export", "required_checks": sorted(EXPORT_CASES),
                          "evidence": ["authenticated_download", "scoped_document", "rejection"],
                          "status": "not_tested"})
    if qa.get("browser") == "graphify_metadata":
        observers.append({"profile":"graphify_metadata",
                          "evidence":["independent_http","independent_browser","installed_reader_startup"],
                          "status":"not_tested"})
    return {"version": 1, "image": image, "profiles": {"developer": dev, "tester": qa},
            "checks": rows, "observers": observers}


@dataclass(frozen=True)
class Scope:
    run: str
    revision: int
    plan: str
    checklist: str
    source: str
    patch: str
    snapshot: str
    runtime: str
    policy: str


def scope(db, run, base, staged, grants):
    row = db.execute("SELECT revision,spec,spec_hash,approved_by FROM planner_runs WHERE id=%s",
                     (run,)).fetchone()
    spec = row["spec"]
    execution = spec["execution"]
    contract = execution.get("native_evidence")
    if not contract:
        return None  # Never derive v1 proof for a historical plan.
    if (contract["version"] != 1 or not contract.get("checks") or policy.digest(spec) != row["spec_hash"] or not row["approved_by"]
            or row["revision"] != spec["request"]["revision"]
            or policy.digest(grants) != execution["quality_policy_hashes"]["tester"]
            or execution["developer_image"] != grants["images"]["developer"]
            or base.keys() != staged.keys()):
        raise PermissionError("Native evidence scope differs from the approved run")
    return Scope(run, row["revision"], row["spec_hash"], execution["checklist"]["id"],
                 policy.digest(base), policy.digest({key: value for key, value in staged.items() if value != base[key]}),
                 policy.digest(staged), trace.runtime_pin(spec), policy.digest(grants))


def stamp(step, stage, bound, payload):
    """Seal only digests and scope metadata in existing events."""
    body = {"version": 1, "stage": stage, **vars(bound), "payload": policy.digest(payload)}
    step.details.update(native_evidence=body, review_inputs_digest=policy.digest(body))


def load(db, stage, bound, step_id, task, payload):
    name, role = STAGES[stage]
    row = trace.finished_evidence(db, bound.run, step_id, name, task, role)
    seal = {"version": 1, "stage": stage, **vars(bound), "payload": policy.digest(payload)}
    if (row["details"].get("native_evidence") != seal
            or row["payload"].get("review_inputs_digest") != policy.digest(seal)):
        raise PermissionError("Native evidence binding mismatch")
    return row


def _resolve(bound, stage, consumer, requirement, test, scenario, fixture, row, *,
             status="passed", owner=None, reason="", observed=None):
    identity = evidence.Identity(
        run=bound.run, revision=bound.revision, plan=bound.plan, source=bound.source, patch=bound.patch,
        candidate=bound.snapshot, checklist=bound.checklist, requirement=requirement, test=test, scenario=scenario,
        fixture=fixture, observer=policy.digest([stage, fixture, bound.runtime]),
        runtime=bound.runtime, policy=bound.policy)
    native = evidence.Receipt(identity=identity, producer=stage, status=status,
        owner=owner or STAGES[stage][1], reason=reason, origin=row["digest"], observation=observed)
    need = evidence.Need(identity, stage, stage, native.owner, "native_workflow")
    return evidence.resolve(need, consumer, lambda _: [native.model_dump_json()], lambda _: native)


def acceptance(db, stage, bound, task, suite, candidate, step_id, status, consumer):
    from . import tester
    gate = {"developer": "developer", "wave_qa": "qa"}[stage]
    results = tester.acceptance_evidence(db, bound.run, task, suite, candidate, gate, step_id, status)
    row = load(db, stage, bound, step_id, task["task"], results)
    plan = checklist.load(db, bound.run, task)
    cases = checklist.mark(plan, suite["cases"], suite["digest"])["children"]
    resolved = {}
    for raw, result in zip(suite["cases"], results, strict=True):
        child = policy.digest([plan["parents"][raw["check_id"]], raw["name"]])
        actual = result["passed"] is True
        issue = result.get("issue") or ""
        failed = issue in {"incorrect_result", "sensitive_rejection_alert"} or issue.endswith("_assertion")
        resolved[child] = _resolve(
            bound, stage, consumer, raw["check_id"], child, raw["name"], cases[child]["case_digest"], row,
            status="passed" if actual else "failed" if failed else "not_tested",
            reason="" if actual else result.get("issue") or "missing_observation",
            owner="tester" if actual else "developer" if failed else "qa_runtime",
            observed=result["observed"] if actual or failed else None).status
    return resolved


def aggregate(db, stage, bound, step_id, payload, consumer):
    row = load(db, stage, bound, step_id, None, payload)
    if row["status"] != "passed":
        raise PermissionError("Aggregate proof did not pass")
    # Aggregate impact or scenario evidence is not a child checklist verdict.
    return _resolve(bound, stage, consumer, "stage:" + stage, policy.digest([bound.checklist, stage]),
                    stage, policy.digest(payload), row, observed=policy.digest(payload)).status


def amended_scope(db, original, handoff, checkpoint, installed, review_step):
    """Resolve scope only through the independently reviewed continuation proof."""
    proof = fixture_continuation.reviewed_runtime(
        db, original.run, handoff, checkpoint, original=original.runtime, installed=installed,
        review_step=review_step)
    if proof["candidate"] != original.patch:
        raise PermissionError("Reviewed recovery does not match the exact patch")
    return replace(original, runtime=proof["reviewed_runtime"])


def diagnostic(record, key, invoke):
    """Keep comparison failures visible without changing ordinary gates."""
    try:
        result = invoke()
    except (PermissionError, ValueError, TypeError, KeyError, AttributeError) as error:
        record[key] = {"status": "unverified", "reason": type(error).__name__}
        return None
    record[key] = {"status": "checked"}
    if isinstance(result, (dict, list)):
        record[key]["results"] = result
    return result


def regression_inventory(base, staged, checks):
    """Compare selected baseline assertions without replacing their execution.

    A name match is not a pass. A removed method needs independent review
    even if a separately supplied stable identity could prove a rename.
    """
    decisions = {}
    for check in checks:
        path, method = check["test_file"], check["test_case"]
        key = policy.digest([path, method])
        # The rest of each snapshot is a conservative dependency closure.
        # Ambiguity or a changed closure is never permission to reuse.
        try:
            before = evidence.fingerprint(base[path], method, policy.digest({p: v for p, v in base.items() if p != path}))
            after = evidence.fingerprint(staged[path], method, policy.digest({p: v for p, v in staged.items() if p != path}))
        except (KeyError, SyntaxError, ValueError):
            decisions[key] = "requires_independent_replacement_review"
            continue
        decisions.update(evidence.classify({key: before}, {key: after}))
    return decisions
