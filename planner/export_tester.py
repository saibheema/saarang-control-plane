"""Export-profile browser contract, coverage and sandbox probes."""
import ast
import json
import re

from saarang import audit

from . import developer, policy


def _acceptance_case():
    from .tester import AcceptanceCase
    return AcceptanceCase


def journal_stages():
    return {stage for stage, _ in audit.STAGES.values()}


def export_contract():
    """Share the planned wire format, never a candidate's output, with design, review and implementation."""
    job = dict(id=41, revision=2, attempt=1, state="complete", ticket="story:example",
               story=True, executor="repository", task="Example task", approval=None,
               plan={"commit": "a"*40, "branch": "main", "files": ["saarang/ui/app.js"],
                     "scope": ["saarang/ui/app.js"], "expected_checks": ["left", "right"]},
               evidence={"candidate": "c"*64, "base": "b"*40, "suite": "d"*64,
                         "before": {"exit": 1, "checks": {"left": False, "right": True}},
                         "after": {"exit": 0, "checks": {"left": True, "right": True}}})
    build = dict(id=7, job=41, revision=2, attempt=1, run_id="a"*64, created=1700000007,
                 kind="building", stage="developer", status="running", detail={})
    check = dict(build, id=8, created=1700000008, kind="verification check", stage="tester", status="failed",
                 detail=dict(build=7, revision=2, attempt=1, phase="baseline", case="left", passed=False))
    entry = dict(request_id=job["ticket"], revision=2, run_id="b"*64, stage="test_plan",
                 status="passed", attempt=1, timestamp="2026-01-01 00:00:00+00")
    return {
        "journal_stages": sorted(journal_stages()),
        "journal_examples": {kind: {"stage": stage, "status": status}
                             for kind, (stage, status) in audit.STAGES.items()},
        "snapshot_example": dict(mode="off", runner=True, generation=1, desktop=True, sample="Example",
                                 repository="owner/project", pending_creations=[], linear_retries=[],
                                 jobs=[job], events=[check, build], planner_timelines={"41": [entry]}),
        "output_fields": {
            "job_id": "job.id", "revision": "job.revision", "run_id": "matching journal run_id",
            "outcome": "job.state", "requirements": ["job_id", "revision"],
            "events": ["id", "stage", "status", "created", "attempt"],
            "approvals": ["id", "kind", "action"], "planned_checks": "zero-based numeric positions",
            "verification_history": ["position", "attempt", "build", "phase", "passed"],
            "evidence": {"candidate": "digest", "base": "digest", "suite": "digest",
                         "before": {"exit": "integer", "checks": "boolean array"},
                         "after": {"exit": "integer", "checks": "boolean array"}},
            "planner": {"run_id": "independent ID", "timeline": ["stage", "status", "attempt", "timestamp"]}},
        "rules": [
            "Use the first job for the fixture driver. Include complete display fields on each event.",
            "requirements is an object. events, approvals, verification_history and planner.timeline are "
            "arrays of objects with the indicated keys. Do not export arbitrary labels or map keys.",
            "Sort by numeric event id. Pair approved/approve and complete/accept_story using detail.action.",
            "For verification check use detail.case identity within revision, attempt, build and phase. "
            "Position follows first occurrence in that group. Preserve null starts and true/false verdicts.",
            "Preserve ordered boolean arrays or map values independently for before and after. "
            "Fixture plans can have four checks and five recorded verdicts. Never infer evidence.base from plan.commit.",
            "Use planner_stages for valid stages. Match request_id to ticket and revision, order by timestamp. "
            "Omit planner for invalid identity or unsafe planner stage/status. Do not substitute invented values. "
            "Missing evidence can be omitted or null.",
        ],
        "driver_observations": {
            "download": "Real Chromium opens the Job timeline, asserts exactly one Export JSON button, clicks it "
                        "and parses exactly one download. The driver fails on page errors, alerts or side effects.",
            "protected_browser_gate": "Separately from model fixtures, the host always exercises completed and held "
                                      "jobs and invalid first planner identity in Chromium. On the completed job it "
                                      "clicks Download patch and compares the actual downloaded bytes with a local response.",
            "reject": "Expected counts are 1 alert and 0 downloads. forbidden_text is checked against raw alerts before redaction. "
                      "An explicit inputs.export_job_index selects that card by its unique task label. The driver checks "
                      "the Job heading before export and returns selected:true only for the intended card; if selection "
                      "is wrong, it returns selected:false with zero alerts and downloads without clicking export.",
            "serializer": "The host checks the entire source snapshot for mutation including array order. "
                          "Only a thrown rejection produces the driver's {error:true} observation. "
                          "Returning an error document fails.",
            "store_inputs": "Use serializer inputs {store_fixture:'filed'} for the extra queued attempt-zero "
                            "boundary and {store_fixture:'review'} for the A03 actual offline Store. The driver "
                            "files fixture.TASK, and for review advances, approves and advances again. "
                            "Both select job 1 revision 1. Host coverage_store cases compare actual Store identity, "
                            "event tuples, outcome and approvals, including the timestamps of the same snapshot. "
                            "Use separate synthetic snapshots for repository maps and recovery actions.",
            "comparison": "absent forbids a field. absent_or_null accepts omission or null and removes that key "
                          "before comparison, even with exact=true. Keep these keys outside expected. "
                          "forbidden_text rejects synthetic sentinels recursively in keys and strings, or raw "
                          "alert text for rejection cases. exact compares the remaining document."}}


EXPORT_CASES = {"A01": "test_export_completed_browser_download", "A02": "test_export_held_browser_download",
                "A08": "test_export_missing_first_planner_id_browser"}


# This script is part of the versioned tester, independent of candidate-authored tests.
# Only the approved UI assets are copied into the browser sandbox.
EXPORT_BROWSER = r"""
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const crypto = require("node:crypto");
const root = "http://127.0.0.1";
const hash = x => crypto.createHash("sha256").update(x).digest("hex");
const marker = "PRIVATE_SYNTHETIC_";
const jobs = [
  {id: 41, revision: 2, state: "complete", attempt: 1, ticket: "story:" + marker + "FIRST",
   task: "Normalize a label", story: true, executor: "repository", approval: marker + "APPROVED",
   plan: {commit: "a".repeat(40), branch: "fixture", files: ["app.py"], scope: ["app.py"],
          expected_checks: ["case"], checks: ["check"], test_command: "python check.py"},
   evidence: {before:{checks:{[marker+"CASE"]:false},exit:1}, after:{checks:{case:true},exit:0},
              diff: marker+"DIFF", review: marker+"REVIEW", candidate:"c".repeat(64), passed:true}},
  {id: 77, revision: 3, state: "held", attempt: 0, ticket: "story:" + marker + "SECOND",
   task: "Hold a label", story: true, executor: "repository", approval: marker + "HELD",
   plan: null, evidence: null}
];
const events = [];
function event(job, id, kind, stage, status, action) {
  events.push({id,job:job.id,revision:job.revision,attempt:kind==="filed"?0:job.attempt,
    created:1700000000+id,run_id:hash(job.ticket+job.revision),kind,stage,status,
    detail:{action,approval:marker+"TOKEN",prompt:marker+"PROMPT"}});
}
event(jobs[0],1,"filed","intake","accepted");
event(jobs[1],2,"filed","intake","accepted");
event(jobs[0],3,"planning","planner","running");
event(jobs[1],4,"held","approval","held","takeover");
event(jobs[0],5,"design","approval","waiting");
event(jobs[0],6,"approved","approval","approved","approve");
event(jobs[0],7,"building","developer","running");
event(jobs[0],8,"review","approval","waiting");
event(jobs[0],9,"complete","delivery","complete","accept_story");
const snapshot = {mode:"off",runner:true,generation:1,desktop:true,jobs,events:[...events].reverse(),
  sample:"Sample",repository:"owner/project",coding_provider:"codex",pending_creations:[],linear_retries:{}};
const results = [];
let stage = "browser_launch";
async function download(page, label) {
  const pending = page.waitForEvent("download",{timeout:5000});
  await page.getByRole("button",{name:label,exact:true}).click();
  const file = await pending;
  assert.equal(await file.failure(),null);
  const path = await file.path();
  assert.ok(fs.statSync(path).size <= 262144);
  return {name:file.suggestedFilename(),bytes:fs.readFileSync(path)};
}
async function launch() {
  return chromium.launch({args:["--disable-gpu","--disable-software-rasterizer",
    "--renderer-process-limit=1","--disable-threaded-animation","--disable-threaded-scrolling","--num-raster-threads=1"]});
}
async function check(session, job, missingPlanner, input=snapshot, reject=false, control=false) {
  return withPage(session, page=>exercise(page,job,missingPlanner,input,reject,control));
}
async function withPage(session, run) {
  // Chromium can stall while allocating its first renderer. Recover only before
  // any page interaction, using a new context with no inherited storage.
  for(let attempt=0; attempt<2; attempt++){
    stage="browser_launch";
    const context=await session.browser.newContext({acceptDownloads:true});
    let timer;
    try {
      const page=await Promise.race([context.newPage(),new Promise((_,reject)=>{
        timer=setTimeout(()=>reject(new Error("renderer_startup")),4000);
      })]);
      clearTimeout(timer);
      return await run(page);
    } catch(error) {
      if(attempt || !["renderer_startup","navigation_startup"].includes(error.message)) throw error;
    } finally {
      clearTimeout(timer);
      await context.close();
    }
    await session.browser.close();
    session.browser=await launch();
  }
}
// Keep one browser and bound consecutive navigations on each page.
async function rejectBatch(session, inputs) {
  // A renderer crashed as early as the seventh load in the verification batch.
  const batchSize=6;
  while(results.length<inputs.length) {
    const end=Math.min(results.length+batchSize,inputs.length);
    await withPage(session, async page=>{
      const first=results.length;
      for (let index=first; index<end; index++) {
        caseIndex=index;
        const input=inputs[index];
        const selectedIndex = input.export_job_index ?? 0;
        const outcome=await exercise(page,input.jobs[selectedIndex],false,input,true,false,index,index===first);
        results.push(outcome);
      }
    });
  }
}
async function exercise(page, job, missingPlanner, input, reject, control, index=null, first=true) {
  page.setDefaultTimeout(5000);
  // The parent may kill Node before its error handler can report the active case.
  const mark = name => {
    stage=name;
    if(reject) process.stderr.write(stage+":"+index+":active\n");
  };
  let writes=0, errors=0, exports=0;
  let pageError;
  page.on("pageerror",error=>{
    errors++;
    pageError ??= error;
  });
  page.on("download",()=>exports++);
  const sample={...input};
  const alerts=[];
  page.on("dialog",async dialog=>{alerts.push(dialog.message());await dialog.dismiss();});
  // Keep the application's periodic refresh out of the export observation window.
  if(first) await page.addInitScript(()=>{
    window.setInterval=()=>0;
    if(location.origin==="http://127.0.0.1") {
      sessionStorage.clear();
      localStorage.clear();
    }
  });
  let snapshots=0;
  if(missingPlanner) sample.planner_timelines={[job.id]:[
    {id:"first",stage:"context",status:"passed",revision:job.revision,request_id:job.ticket,
     timestamp:"2026-01-01T00:00:00Z"},
    {id:"second",stage:"validate",status:"passed",revision:job.revision,request_id:job.ticket,
     timestamp:"2026-01-01T00:01:00Z",run_id:"d".repeat(64)}]};
  try {
    await page.route("**/*",async route=>{
      const req=route.request(),url=new URL(req.url());
      if(url.origin!==root) {errors++;return route.abort();}
      const path=url.pathname;
      if(path==="/") return route.fulfill({contentType:"text/html",body:fs.readFileSync("saarang/ui/index.html")});
      if(path==="/app.js") return route.fulfill({contentType:"text/javascript",body:fs.readFileSync("saarang/ui/app.js")});
      if(path==="/app.css") return route.fulfill({contentType:"text/css",body:""});
      if(path==="/snapshot" && req.method()==="GET") {
        snapshots++;
        return route.fulfill({json:sample});
      }
      if(path==="/story/patch" && req.method()==="POST"){
        writes++;
        const data=req.postDataJSON();
        if(data.id!==job.id || data.approval!==job.approval) errors++;
        return route.fulfill({json:{patch:"synthetic patch"}});
      }
      errors++;
      return route.abort();
    });
    mark("page_load");
    // The deferred application script is ready at DOMContentLoaded. Wait for the
    // actual snapshot and rendered controls rather than unrelated load events.
    try {
      await Promise.all([
        page.waitForResponse(response => response.url() === root+"/snapshot" && response.ok()),
        page.goto(root+"/?case="+(index ?? 0)+"#synthetic-local-fixture", {waitUntil:"domcontentloaded"})
      ]);
    } catch(error) {
      if(error.name==="TimeoutError" && !errors && !snapshots && !writes && !exports)
        throw new Error("navigation_startup");
      throw error;
    }
    mark("job_navigation");
    // Wait for the Job card after the snapshot has been applied by the app.
    await page.getByRole("button",{name:"Jobs",exact:true}).click();
    stage=control ? "control_navigation" : missingPlanner ? "missing_planner_navigation" : "job_navigation";
    await page.locator(".card").filter({hasText:job.task}).click();
    if(pageError) throw pageError;
    if(await page.locator("#title").textContent()==="Jobs") throw new Error("selection_lost");
    await page.getByRole("button",{name:"Timeline",exact:true}).waitFor();
    const explicitSelection = reject && input.export_job_index !== undefined;
    if (explicitSelection && (await page.locator("#view h1").textContent()) !== job.task)
      return {selected:false,alerts:[],downloads:0};
    const before=await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]);
    const requests=snapshots;
    mark("download");
    assert.equal(await page.getByRole("button",{name:"Export JSON",exact:true}).count(),1);
    if(reject){
      await page.getByRole("button",{name:"Export JSON",exact:true}).click();
      await page.waitForTimeout(80);
      assert.equal(errors,0);
      assert.equal(writes,0);
      assert.equal(snapshots,requests);
      assert.deepEqual(await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]),before);
      return {...(explicitSelection ? {selected:true} : {}),alerts,downloads:exports};
    }
    const file=await download(page,"Export JSON");
    stage="side_effects";
    assert.equal(exports,1);
    assert.equal(writes,0);
    assert.equal(snapshots,requests);
    assert.deepEqual(await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]),before);
    assert.match(file.name,/^[a-zA-Z0-9_.-]+\.json$/);
    stage="parse";
    const raw=file.bytes.toString("utf8"), parsed=JSON.parse(raw);
    if(control){
      assert.equal(exports,1);
      assert.equal(alerts.length,0);
      assert.equal(errors,0);
      return parsed;
    }
    stage="privacy";
    assert.ok(!raw.includes(marker) && !file.name.includes(marker));
    const ids=events.filter(e=>e.job===job.id);
    const other=events.find(e=>e.job!==job.id);
    assert.ok(!raw.includes(other.run_id));
    assert.ok(!raw.includes("synthetic patch"));
    stage="identity";
    const record=parsed.job || parsed;
    assert.equal(record.job_id ?? record.id ?? parsed.job_id,job.id);
    assert.equal(record.revision ?? parsed.revision,job.revision);
    assert.equal(record.run_id ?? parsed.run_id,ids[0].run_id);
    assert.equal(parsed.outcome ?? parsed.state ?? record.state,job.state);
    stage="timeline";
    const history=parsed.events ?? parsed.stages ?? parsed.timeline ?? parsed.journal?.events;
    assert.ok(Array.isArray(history));
    assert.deepEqual(history.map(e=>[e.id??e.event_id,e.stage,e.status,e.created??e.timestamp]),
                     ids.map(e=>[e.id,e.stage,e.status,e.created]));
    stage="planner_identity";
    if(missingPlanner) assert.ok(parsed.planner==null && parsed.planner_history==null && !raw.includes("d".repeat(64)));
    stage="held_isolation";
    if(job.state==="held"){
      assert.ok(parsed.evidence==null && !raw.includes("c".repeat(64)));
      assert.ok(!raw.includes("complete") && !raw.includes("approved"));
      assert.ok(!parsed.approvals || parsed.approvals.length===0);
      await page.getByRole("button",{name:"Hand back",exact:true}).waitFor();
    } else if(!missingPlanner){
      stage="completed_evidence";
      assert.ok(raw.includes("c".repeat(64)));
      assert.equal(parsed.approvals?.length,2);
      stage="patch_control";
      const patch=await download(page,"Download patch");
      assert.equal(patch.bytes.toString(),"synthetic patch");
      assert.equal(writes,1);
    }
    stage="page_errors";
    assert.equal(errors,0);
    const summary={id:job.id,revision:job.revision,run_id:ids[0].run_id,outcome:job.state,
                  events:ids.length,digest:hash(file.bytes),bytes:file.bytes.length};
    if(typeof inspectFields !== "undefined" && job.state==="complete" && !missingPlanner){
      // Only report presence, never values or arbitrary keys from a candidate download.
      summary.fields={
        planned_commit:Object.hasOwn(job.plan,"commit"),
        input_base:Object.hasOwn(job.evidence,"base"),
        output_base:Object.hasOwn(parsed.evidence??{},"base"),
        output_candidate:Object.hasOwn(parsed.evidence??{},"candidate")
      };
    }
    if (typeof collectBytes !== "undefined") summary.raw=raw;
    results.push(summary);
  } catch(error) {
    // A rendering exception can prevent the next locator from ever appearing.
    throw pageError ?? error;
  } finally {
    if(index===null) await page.close();
    else {
      await page.unrouteAll({behavior:"wait"});
      page.removeAllListeners("pageerror");
      page.removeAllListeners("dialog");
      page.removeAllListeners("download");
    }
  }
}
(async()=>{
  const session={browser:await launch()};
  try {await check(session,jobs[0],false);await check(session,jobs[1],false);await check(session,jobs[0],true);}
  finally {await session.browser.close();}
  process.stdout.write(JSON.stringify(results));
})().catch(()=>{process.stdout.write(JSON.stringify({failure:stage}));process.exitCode=1});
"""


def export_preflight(grants, files, code):
    """Check the assembled UI and pure serializer in the pinned offline developer image."""
    policy.require(grants, "dev_test", "tool")
    policy.require(grants, "dev_read", "tool")
    policy.require(grants, "dev_write", "tool")
    path = "saarang/ui/app.js"
    if path not in grants["paths"]:
        raise PermissionError("Missing export UI permission")
    probe = EXPORT_BROWSER.split("const results = [];")[0] + "\n" + code + """
const selected = jobs[0];
const copy = JSON.stringify(snapshot);
const doc = serializeJobExport(snapshot, selected.id);
assert.equal(doc.job_id, selected.id);
assert.equal(doc.revision, selected.revision);
assert.equal(doc.run_id, events[0].run_id);
assert.deepEqual(doc.events.map(e=>e.id), [1,3,5,6,7,8,9]);
assert.equal(JSON.stringify(snapshot), copy);
assert.throws(()=>serializeJobExport({...snapshot, events:[]}, selected.id));
"""
    runner = developer.WORKSPACE + """
import subprocess
for stage, args in [("javascript_syntax", ["--check", "saarang/ui/app.js"]),
                    ("serializer", ["-e", data["probe"]])]:
    result = subprocess.run(["node", *args], capture_output=True, timeout=10)
    if result.returncode:
        print(stage)
        sys.exit(1)
print("ok")
"""
    result = developer.sandbox(grants["images"]["developer"]["image"],
                               {"files": {path: files[path]}, "probe": probe}, runner)
    stage = result.stdout.strip()
    if result.returncode == 0 and stage == "ok":
        return None
    if result.returncode == 1 and stage in ("javascript_syntax", "serializer"):
        return stage
    raise RuntimeError("Export preflight unavailable")


def planner_stages(source):
    """Derive stage names from the pinned history producer, including the two run-log stages."""
    tree = ast.parse(source["planner/trace.py"])
    exits = next(node.value for node in tree.body if isinstance(node, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "EXITS" for t in node.targets))
    return sorted(set(ast.literal_eval(exits)) | {"control", "delivery"})


def export_controls(handoff, stages, *, complete=False):
    """Add known regression examples to the agent fixtures for the matching public contracts."""
    checks = {c["test_case"]: c["id"] for c in handoff["checks"]}
    job = dict(id=41, revision=2, state="complete", attempt=1, ticket="story:fixture")
    build = dict(id=7, job=41, revision=2, attempt=1, kind="building", stage="developer",
                 status="running", run_id="a"*64, created=1700000007)
    cases = []
    if check := checks.get("test_export_revision_and_attempt_isolation"):
        events = [build]
        history = []
        for phase, results in (("baseline", [("A", False), ("B", True)]),
                               ("candidate", [("B", True), ("A", False)])):
            for position, (label, verdict) in enumerate(results):
                for passed in (None, verdict):
                    status = "running" if passed is None else "passed" if passed else "failed"
                    detail = dict(revision=2, attempt=1, build=7, phase=phase, case=label, passed=passed)
                    events.append(dict(build, id=7 + len(events), kind="verification check",
                                       stage="tester", status=status, detail=detail))
                    history.append(dict(position=position, attempt=1, build=7, phase=phase, passed=passed))
        evidence = {"before": {"checks": {"A": False, "B": True}}, "after": {"checks": {"B": True, "A": False}}}
        fixture_job = job
        if complete:
            example = export_contract()["snapshot_example"]["jobs"][0]
            fixture_job = {**example, **job}
            evidence = {**example["evidence"], "before": {"exit": 1, **evidence["before"]},
                        "after": {"exit": 0, **evidence["after"]}}
        expected = {"verification_history": history, "evidence": {"before": {"checks": [False, True]},
                                                                   "after": {"checks": [True, False]}}}
        swapped = [dict(row, position=1-row["position"]) if row["phase"] == "candidate" else row for row in history]
        cases.append(_acceptance_case()(check_id=check, name="phase_local_verdicts", driver="serializer",
                                    inputs={"jobs": [dict(fixture_job, evidence=evidence)], "events": events},
                                    expected=expected, defect="Reuse the baseline positions after reversing case order.",
                                    wrong_output=dict(expected, verification_history=swapped)))
    if check := checks.get("test_export_planner_identity_subtests"):
        if not stages:
            raise ValueError("Missing planner history stages")
        timeline = [dict(stage=stage, status="passed", attempt=1,
                         timestamp=f"2026-01-01 00:00:00.{index * 1000:06d}+00")
                    for index, stage in enumerate(stages)]
        entries = [dict(row, request_id=job["ticket"], revision=2, run_id="b"*64) for row in reversed(timeline)]
        planner = {"run_id": "b"*64, "timeline": timeline}
        cases.append(_acceptance_case()(check_id=check, name="all_planner_stages", driver="serializer",
                                    inputs={"jobs": [job], "events": [build], "planner_timelines": {"41": entries}},
                                    expected={"planner": planner}, defect="Drop a valid stage from an outdated list.",
                                    wrong_output={"planner": dict(planner, timeline=timeline[:-1])}))
    return cases


EXPORT_VARIANT_METHODS = {
    **EXPORT_CASES,
    "A03": "test_export_check_positions_and_approval_pairs",
    "A04": "test_export_revision_and_attempt_isolation",
    "A05": "test_export_rejects_invalid_journal_identity",
    "A06": "test_export_rejects_verification_identity_mismatches",
    "A07": "test_export_planner_identity_subtests",
    "A09": "test_export_privacy_allowlist_unit",
}


def coverage_inventory(cases):
    inventory = {}
    for case in cases:
        inventory.setdefault(case.check_id, []).append(case.name)
    return inventory


def export_coverage(handoff):
    """Freeze executable variants for the registered nine-check export contract."""
    assigned = {check["id"]: check["test_case"] for check in handoff["checks"]}
    if assigned != EXPORT_VARIANT_METHODS:
        return []
    original = export_contract()["snapshot_example"]
    job = original["jobs"][0]
    check, build = original["events"]
    timeline = original["planner_timelines"]["41"]
    marker = "PRIVATE_SYNTHETIC_EXPORT_COVERAGE"
    cases = []

    def snapshot(*events, **changes):
        return {**original, "events": list(events), **changes}

    def fields(event):
        return {key: event[key] for key in ("id", "stage", "status", "created", "attempt")}

    def add(check_id, name, driver, inputs, expected, wrong, defect, **options):
        cases.append(_acceptance_case()(check_id=check_id, name="coverage_" + name, driver=driver,
                                    inputs=inputs, expected=expected, wrong_output=wrong,
                                    defect=defect, **options))

    def reject(check_id, name, inputs):
        defect = ("The exporter coerces an unsafe numeric build reference and continues without "
                  "requiring a real earlier building event."
                  if name == "unsafe_build" else "An invalid " + name.replace("_", " ") + " is accepted.")
        add(check_id, "reject_" + name, "reject", {**inputs, "sample": marker}, {"alerts": 1, "downloads": 0},
            {"alerts": 0, "downloads": 1}, defect, forbidden_text=[marker])

    held = dict(job, id=77, revision=3, attempt=0, state="held", task="Held export fixture",
                ticket="story:held-coverage", approval=marker, plan=None, evidence=None)
    held_run = "f" * 64
    filed = dict(build, id=2, job=77, revision=3, attempt=0, run_id=held_run, kind="filed",
                 stage="intake", status="accepted", detail={})
    takeover = dict(filed, id=4, kind="held", stage="approval", status="held",
                    detail={"action": "takeover", "label": marker})
    approved = dict(build, id=5, kind="approved", stage="approval", status="approved", detail={"action": "approve"})
    waiting = dict(build, id=9, kind="review", stage="approval", status="waiting", created=1700000009)
    accepted = dict(build, id=10, kind="complete", stage="delivery", status="complete",
                    created=1700000010, detail={"action": "accept_story"})
    completed = {"job_id": 41, "revision": 2, "run_id": build["run_id"], "outcome": "complete",
                 "verification_history": [{"position": 0, "attempt": 1, "build": 7,
                                           "phase": "baseline", "passed": False}],
                 "events": [fields(event) for event in (approved, build, check, waiting, accepted)],
                 "approvals": [{"id": event["id"], "kind": event["kind"], "action": event["detail"]["action"]}
                               for event in (approved, accepted)],
                 "planned_checks": [0, 1],
                 "evidence": {**{key: job["evidence"][key] for key in ("candidate", "base", "suite")},
                              "before": {"exit": 1, "checks": [False, True]},
                              "after": {"exit": 0, "checks": [True, True]}}}
    add("A01", "completed_digests", "download", snapshot(accepted, waiting, takeover, check, approved, filed, build,
        jobs=[job, held]), completed, {**completed, "evidence": {
            key: value for key, value in completed["evidence"].items() if key not in ("base", "suite")}},
        "The completed export drops the base and suite references.",
        forbidden_text=[marker, held_run, held["ticket"], held["task"]])
    held_expected = {"job_id": 77, "revision": 3, "run_id": held_run, "outcome": "held",
                     "requirements": {"job_id": 77, "revision": 3}, "events": [fields(filed), fields(takeover)],
                     "approvals": [], "planned_checks": [], "verification_history": []}
    borrowed = {**job["evidence"], "before": {"exit": 1, "checks": [False, True]},
                "after": {"exit": 0, "checks": [True, True]}}
    add("A02", "held_takeover", "download", snapshot(accepted, waiting, takeover, check, approved, filed, build,
        jobs=[held, job]), held_expected, {**held_expected, "evidence": borrowed},
        "The held job inherits the completed job's evidence.", exact=True, absent_or_null=["evidence"])

    add("A03", "store_review", "serializer", {"store_fixture": "review"},
        {"planned_checks": [0, 1, 2, 3], "evidence": {
            "before": {"exit": 1, "checks": [False] * 4 + [True]},
            "after": {"exit": 0, "checks": [True] * 5}}},
        {"planned_checks": [0, 1, 2, 3], "evidence": {
            "before": {"exit": 1, "checks": [False] * 4},
            "after": {"exit": 0, "checks": [True] * 5}}},
        "The exporter truncates Store results to the number of planned checks.")
    add("A03", "store_filed", "serializer", {"store_fixture": "filed"},
        {"job_id": 1, "revision": 1, "approvals": []},
        {"job_id": 1, "revision": 1, "approvals": [{"id": 1, "kind": "approved", "action": "approve"}]},
        "A newly filed job incorrectly exports an approval.", absent_or_null=["evidence"])
    recovery = [dict(build, id=11+i, kind=kind, stage="approval", status="waiting", detail={"action": action})
                for i, (kind, action) in enumerate((("held", "handback"), ("interrupted", "resume"),
                    ("reconciled", "reconcile"), ("draft", "approve"), ("approved", "resume"), ("complete", "approve")))]
    approvals = [{"id": e["id"], "kind": e["kind"], "action": e["detail"]["action"]} for e in (approved, accepted)]
    add("A03", "recovery_is_not_approval", "serializer", snapshot(*recovery, accepted, approved, build, check),
        {"approvals": approvals, "evidence": {"before": {"checks": [False, True]}, "after": {"checks": [True, True]}}},
        {"approvals": approvals + [{"id": 14, "kind": "draft", "action": "approve"}],
         "evidence": {"before": {"checks": [False, True]}, "after": {"checks": [True, True]}}},
        "An unmatched draft action is treated as approval.")

    planned_reference = "1" * 40
    partial_evidence = {key: value for key, value in job["evidence"].items() if key != "base"}
    add("A03", "no_base_from_planned_commit", "serializer", snapshot(build, jobs=[
        dict(job, plan=dict(job["plan"], commit=planned_reference), evidence=partial_evidence)]),
        {"evidence": {"candidate": partial_evidence["candidate"], "suite": partial_evidence["suite"],
                      "before": {"checks": [False, True]}, "after": {"checks": [True, True]}}},
        {"evidence": {"candidate": partial_evidence["candidate"], "suite": partial_evidence["suite"],
                      "before": {"checks": [False, True]}, "after": {"checks": [True, True]},
                      "base": planned_reference}},
        "An unobserved evidence base is invented from the pinned plan commit.", forbidden_text=[planned_reference])

    later = dict(build, id=10, attempt=2)
    old_revision = dict(build, id=2, revision=1, run_id="d"*64)
    early_build = dict(build, id=5)
    start = dict(check, id=6, detail={**check["detail"], "build": 5, "passed": None})
    end = dict(check, detail={**check["detail"], "build": 5})
    history = [dict(position=0, attempt=1, build=5, phase="baseline", passed=passed) for passed in (None, False)]
    add("A04", "superseded_revision", "serializer", snapshot(old_revision, end, start, early_build),
        {"events": [fields(e) for e in (early_build, start, end)], "verification_history": history},
        {"events": [fields(e) for e in (old_revision, early_build, start, end)], "verification_history": history},
        "A superseded revision is included in a current revision's ordered journal.")
    for state in ("queued", "building"):
        value = {"events": [fields(e) for e in (early_build, start, end, later)],
                 "outcome": state, "verification_history": history}
        current = dict(job, state=state, attempt=2, evidence=None)
        if state == "queued":
            current["plan"] = None
            value["planned_checks"] = []
        add("A04", "cleared_" + state, "serializer",
            snapshot(later, end, old_revision, start, early_build, jobs=[current]),
            value, dict(value, verification_history=[]), "A later attempt discards older recorded check events.",
            absent_or_null=["evidence"])

    current_evidence = {"before": {"exit": 1, "checks": [True, False]},
                        "after": {"exit": 0, "checks": [False, True]}}
    later_checks = [
        dict(check, id=11+position, attempt=2, status="passed" if passed else "failed",
             detail=dict(check["detail"], case=label, build=10, attempt=2, passed=passed))
        for position, (label, passed) in enumerate((("right", True), ("left", False)))
    ]
    full_history = history + [dict(position=i, attempt=2, build=10, phase="baseline",
                                   passed=e["detail"]["passed"]) for i, e in enumerate(later_checks)]
    current_events = [fields(e) for e in (early_build, start, end, later, *later_checks)]
    add("A04", "current_evidence_is_not_history", "serializer",
        snapshot(later, end, old_revision, start, early_build, *later_checks,
                 jobs=[dict(job, state="building", attempt=2, evidence=current_evidence)]),
        {"events": current_events, "evidence": current_evidence, "verification_history": full_history},
        {"events": current_events, "verification_history": full_history,
         "evidence": {**current_evidence, "before": {"exit": 1, "checks": [False]}}},
        "The earlier failed verification result replaces the current attempt's evidence.")

    unsafe = 2**53
    secret_event = dict(build, detail={"prompt": marker})
    reject("A05", "empty_journal", snapshot())
    for name, changes in (
        ("uppercase_run", {"run_id": "A"*64}), ("short_run", {"run_id": "a"*63}),
        ("unsafe_event_id", {"id": unsafe}),
        ("string_event_id", {"id": "7"}), ("null_event_id", {"id": None}),
        ("unsafe_event_attempt", {"attempt": unsafe}), ("string_event_attempt", {"attempt": "1"}),
    ):
        reject("A05", name, snapshot(dict(secret_event, **changes)))
    nonhex_secret = "private_synthetic_run_id".ljust(64, "z")
    add("A05", "reject_nonhex_run", "reject", snapshot(dict(secret_event, run_id=nonhex_secret)),
        {"alerts": 1, "downloads": 0}, {"alerts": 0, "downloads": 1},
        "The exporter accepts nonhex journal identity.", forbidden_text=[nonhex_secret])
    reject("A05", "missing_run", snapshot({k:v for k,v in secret_event.items() if k != "run_id"}))
    reject("A05", "missing_event_id", snapshot({k:v for k,v in secret_event.items() if k != "id"}))
    reject("A05", "mixed_run", snapshot(secret_event, dict(secret_event, id=8, run_id="b"*64)))
    reject("A05", "duplicate_event", snapshot(secret_event, dict(secret_event, status="failed")))
    for name, changes in (
        ("unsafe_job_id", {"id": unsafe}), ("string_job_id", {"id": "41"}),
        ("unsafe_revision", {"revision": unsafe}), ("string_revision", {"revision": "2"}),
        ("unsafe_job_attempt", {"attempt": unsafe}), ("null_job_id", {"id": None}),
    ):
        selected = dict(job, **changes)
        reject("A05", name, snapshot(dict(secret_event, job=selected["id"], revision=selected["revision"]),
                                     jobs=[selected]))
    missing_id = {k: v for k, v in held.items() if k != "id"}
    reject("A05", "missing_job_id", snapshot({k: v for k, v in filed.items() if k != "job"}, build, jobs=[missing_id, job]))
    second_missing_id = dict(missing_id, task="Second malformed job")
    add("A05", "reject_second_missing_job_id", "reject",
        snapshot({k: v for k, v in filed.items() if k != "job"}, build,
                 jobs=[missing_id, second_missing_id, job], export_job_index=1, sample=marker),
        {"selected": True, "alerts": 1, "downloads": 0},
        {"selected": False, "alerts": 0, "downloads": 0},
        "Clicking the second malformed card opens the first one instead.", forbidden_text=[marker])
    add("A05", "unrelated_event_control", "download",
        snapshot(dict(build, id=1, revision=1, run_id=None), dict(build, id=2, job=77, run_id=None), build),
        {"events": [fields(build)]}, {"driver_failure": "alert_or_missing_download"},
        "An unrelated row invalidates a selected job's valid journal, so the download driver would fail.")

    for name, changes in (
        ("detail_revision", {"revision": 3}), ("detail_attempt", {"attempt": 2}), ("unsafe_build", {"build": unsafe}),
        ("missing_build", {"build": None}), ("unknown_build", {"build": 99}),
    ):
        reject("A06", name, snapshot(build, dict(check, detail={**check["detail"], **changes, "label": marker})))
    for name, changes in (
        ("later_build", {"id": 9, "created": 1700000009}), ("not_building", {"kind": "filed"}),
        ("foreign_job", {"job": 77}), ("foreign_revision", {"revision": 3}),
        ("foreign_run", {"run_id": "b"*64}), ("foreign_attempt", {"attempt": 2}),
    ):
        reference = dict(check, detail={**check["detail"], "build": changes["id"]}) if "id" in changes else check
        if name == "foreign_run":
            add("A06", "reject_foreign_run", "reject", snapshot(dict(build, **changes), reference, sample=marker),
                {"alerts": 1, "downloads": 0}, {"alerts": 0, "downloads": 1},
                "An exporter drops both run fences: the selected journal admits mixed runs and "
                "the verification lookup accepts a building record from the wrong run.",
                forbidden_text=[marker])
        else:
            reject("A06", name, snapshot(dict(build, **changes), reference))
    verified = {"verification_history": [dict(position=0, attempt=1, build=7, phase="baseline", passed=False)]}
    add("A06", "prior_build_control", "download", snapshot(build, check), verified,
        {"verification_history": []}, "A valid earlier build loses its verification check.")

    planner_entry = timeline[0]
    for name, entries in (
        ("absent", []), ("foreign_revision", [dict(planner_entry, revision=1)]),
        ("missing_later_id", [planner_entry, {k:v for k,v in planner_entry.items() if k != "run_id"}]),
        ("uppercase", [dict(planner_entry, run_id="B"*64)]),
        ("malformed", [dict(planner_entry, run_id="b"*63)]),
        ("mixed", [planner_entry, dict(planner_entry, run_id="c"*64)]),
    ):
        add("A07", "planner_" + name, "serializer", snapshot(build, planner_timelines={"41": entries}),
            {"run_id": build["run_id"], "events": [fields(build)]},
            {"run_id": build["run_id"], "events": [fields(build)], "planner": {}},
            "Invalid planner identity adds planner data to the journal.", absent=["planner"])
    valid_stage = {k: planner_entry[k] for k in ("stage", "status", "attempt", "timestamp")}
    foreign_stage = dict(valid_stage, timestamp="2026-01-02 00:00:00+00")
    add("A07", "planner_filters_foreign_revision", "serializer", snapshot(
        build, planner_timelines={"41": [{**planner_entry, **foreign_stage, "revision": 1}, planner_entry]}),
        {"planner": {"run_id": planner_entry["run_id"], "timeline": [valid_stage]}},
        {"planner": {"run_id": planner_entry["run_id"], "timeline": [valid_stage, foreign_stage]}},
        "Planner history includes a foreign revision.")

    tagged = {k: marker for k in ("credentials", "prompt", "review", "diff", "logs", "approval")}
    digest_key = "e" * 64
    private_job = dict(job, **tagged, task=marker, ticket=marker, evidence={
        **job["evidence"], **tagged, "before": {"exit": 1, "checks": {digest_key: False, "right": True}}})
    private_timeline = [dict(planner_entry, **tagged, request_id=marker)]
    safe_document = {
        "job_id": 41, "revision": 2, "run_id": build["run_id"], "outcome": "complete",
        "requirements": {"job_id": 41, "revision": 2}, "events": [fields(build)], "approvals": [],
        "planned_checks": [0, 1], "verification_history": [],
        "evidence": {**completed["evidence"], "before": {"exit": 1, "checks": [False, True]},
                     "after": {"exit": 0, "checks": [True, True]}},
        "planner": {"run_id": planner_entry["run_id"], "timeline": [valid_stage]},
    }
    add("A09", "private_markers", "serializer", snapshot(dict(build, detail=tagged), jobs=[private_job],
        planner_timelines={"41": private_timeline}), safe_document,
        {**safe_document, "evidence": {**safe_document["evidence"], digest_key: False}},
        "A digest-shaped private check-map key is copied into an unapproved evidence field.",
        forbidden_text=[marker, digest_key], exact=True)
    add("A09", "private_outcome", "serializer", snapshot(build, jobs=[dict(job, state=marker)]),
        {"error": True}, {"job_id": 41, "outcome": marker},
        "An unsafe job state is copied into the output instead of rejecting the export.",
        forbidden_text=[marker])
    for field in ("stage", "status"):
        add("A09", "private_event_" + field, "serializer", snapshot(dict(build, **{field: marker})),
            {"error": True}, {"events": [dict(fields(build), **{field: marker})]},
            "An unsafe journal " + field + " appears in the export.", forbidden_text=[marker])
        add("A09", "private_planner_" + field, "serializer",
            snapshot(build, planner_timelines={"41": [dict(planner_entry, **{field: marker})]}),
            {"job_id": 41, "events": [fields(build)]},
            {"job_id": 41, "events": [fields(build)], "planner": {
                "run_id": planner_entry["run_id"], "timeline": [dict(valid_stage, **{field: marker})]}},
            "An unsafe planner " + field + " appears in the export.", absent=["planner"], forbidden_text=[marker])
    return cases


def export_regression_probe(grants, source, code):
    """Independent, deterministic checks for phase ordering and complete planner history."""
    policy.require(grants, "dev_test", "tool")
    policy.require(grants, "dev_read", "tool")
    stages = planner_stages(source)
    probe = EXPORT_BROWSER.split("const results = [];")[0] + "\n" + code + """
const selected = jobs[0], build = events.find(event => event.kind === "building");
const input = {jobs:[selected], events:[build]};
selected.evidence.before.checks = {A:false,B:true};
selected.evidence.after.checks = {B:true,A:false};
for (const [phase, verdicts] of [["baseline", selected.evidence.before.checks],
                                 ["candidate", selected.evidence.after.checks]]) {
  for (const [label, verdict] of Object.entries(verdicts)) {
    for (const passed of [null, verdict]) {
      input.events.push({...build,id:build.id+input.events.length,kind:"verification check",
        stage:"tester",status:passed === null ? "running" : passed ? "passed" : "failed",
        detail:{revision:build.revision,attempt:build.attempt,build:build.id,phase,case:label,passed}});
    }
  }
}
const stages = JSON.parse(fs.readFileSync(0,"utf8"));
const entries = stages.map((stage,index)=>({stage,request_id:selected.ticket,revision:selected.revision,
  run_id:build.run_id,status:"passed",attempt:1,timestamp:"2026-01-01 00:00:00."+String(index*10000).padStart(6,"0")+"+00"}));
input.planner_timelines = {[selected.id]: [...entries].reverse()};
const before = JSON.stringify(input);
const doc = serializeJobExport(input,selected.id);
assert.equal(JSON.stringify(input),before);
const rows = doc.verification_history.filter(row=>row.phase==="candidate");
const positions = rows.map(row=>row.position);
const verdicts = rows.filter(row=>row.passed!==null).map(row=>doc.evidence.after.checks[row.position]);
const history = doc.planner?.timeline || [];
const a04 = JSON.stringify(positions)==="[0,0,1,1]" && JSON.stringify(verdicts)==="[true,false]";
const a07 = history.length===entries.length && history.every((row,i)=>row.stage===entries[i].stage &&
  row.status===entries[i].status && row.timestamp===entries[i].timestamp);
console.log(JSON.stringify({A04:a04,A07:a07,positions,verdicts,planner_entries:history.length}));
"""
    runner = developer.WORKSPACE + """
import subprocess
subprocess.run(["node","-e",data["probe"]],input=json.dumps(data["stages"]),text=True,check=True,timeout=10)
"""
    result = developer.sandbox(grants["images"]["developer"]["image"],
                               {"files": {}, "probe": probe, "stages": stages}, runner)
    if result.returncode or len(result.stdout) > 1024:
        raise ValueError("Export regression probe failed to execute")
    report = json.loads(result.stdout)
    report["passed"] = report["A04"] is True and report["A07"] is True
    report["expected_entries"] = len(stages)
    return report


def export_rejection_probe(grants, files):
    """Click on real Job cards for malformed identity and cross-build negative controls."""
    profile = policy.require(grants, "qa_test", "tool")
    paths = ("saarang/ui/app.js", "saarang/ui/index.html")
    if profile.get("browser") != "job_export" or not set(paths) <= set(grants["paths"]):
        raise PermissionError("Require approved browser assets")
    job = dict(id=41, revision=2, task="Control", state="held", attempt=1, ticket="story:fixture",
               executor="repository", story=True, approval="synthetic")
    base = dict(jobs=[job], events=[], mode="off", runner=True, desktop=True, generation=1,
                sample="Sample", repository="owner/project", pending_creations=[], linear_retries={})
    missing = {**job}
    del missing["id"]
    event = dict(job=41, revision=2, attempt=1, run_id="a"*64, created=1700000001)
    build = dict(event, id=2, kind="building", stage="developer", status="running")
    verdict = dict(event, id=3, kind="verification check", stage="tester", status="passed",
                   detail=dict(revision=2, attempt=1, build=2, passed=True, phase="candidate", case="test"))
    cases = [dict(base, jobs=[missing], events=[dict(event, id=1, kind="filed", stage="intake", status="accepted")]),
             dict(base, events=[build, dict(verdict, detail={**verdict["detail"], "build": 99})]),
             dict(base, events=[dict(build, job=77), verdict])]
    data = {"files": {key: files[key] for key in paths}, "inputs": cases, "browser": export_runner()}
    result = developer.sandbox(grants["images"]["developer"]["image"], data, developer.WORKSPACE + """
import subprocess
result = subprocess.run(["node", "--v8-pool-size=1", "-e", data["browser"]], input=json.dumps(data["inputs"]),
                        capture_output=True, text=True, timeout=25)
if result.returncode:
    print(result.stderr.rsplit("\\n", 1)[-1][:100])
    sys.exit(1)
print(result.stdout[:4096])
""")
    if result.returncode:
        match = re.fullmatch(r"(browser_launch|page_load|job_navigation|download|side_effects):([0-2]):"
                             r"(selection_lost|timeout|renderer_startup|navigation_startup|assertion|other)",
                             result.stdout.strip())
        if match:
            return {"stage": match[1], "case": int(match[2]), "kind": match[3]}
        return {"stage": "rejection_probe"}
    rows = json.loads(result.stdout)
    if not isinstance(rows, list) or len(rows) != len(cases):
        raise ValueError("Missing browser rejection results")
    for index, row in enumerate(rows):
        if (row.get("downloads") != 0 or len(row.get("alerts", [])) != 1 or
                not row["alerts"][0].strip() or "synthetic" in row["alerts"][0].lower()):
            return {"stage": "rejection", "case": index}
    return None


def export_runner():
    browser, _ = EXPORT_BROWSER.rsplit("(async()=>{", 1)
    runner = "const collectBytes=true;\n" + browser + """
let caseIndex=0;
(async()=>{
  const inputs=JSON.parse(fs.readFileSync(0,"utf8"));
  const session={browser:await launch()};
  try {
    if (inputs === null) {
      await check(session,jobs[0],false);
      await check(session,jobs[1],false);
      await check(session,jobs[0],true);
    } else if (!Array.isArray(inputs)) {
      results.push(await check(session,inputs.jobs[0],false,inputs,false,true));
    } else {
      await rejectBatch(session,inputs);
    }
  } finally {await session.browser.close();}
  process.stdout.write(JSON.stringify(results));
})().catch(error=>{
  const message=String(error.message);
  const kind=error.name==="TimeoutError" ? "timeout" :
    error.name==="AssertionError" ? "assertion" :
    message.includes("ERR_ABORTED") ? "aborted" :
    message.includes("ERR_FAILED") ? "request_failed" :
    message.includes("ERR_INSUFFICIENT_RESOURCES") ? "resources" :
    message.includes("closed") ? "closed" :
    message.includes("crashed") ? "crashed" :
    error.name==="TypeError" ? "type_error" :
    error.message==="renderer_startup" ? "renderer_startup" :
    error.message==="navigation_startup" ? "navigation_startup" :
    error.message==="selection_lost" ? "selection_lost" : "other";
  process.stderr.write(stage+":"+caseIndex+":"+kind);
  process.exitCode=1;
});
"""
    return runner


def export_support():
    """Standalone local test drivers for the assigned Python file. No product logic."""
    runner = export_runner()
    return '''
import functools
import shutil

@functools.lru_cache(maxsize=1)
def _export_ready():
    if not shutil.which("node"):
        return False
    probe = """
try { require.resolve("playwright"); }
catch (error) {
  if (error.code === "MODULE_NOT_FOUND") process.exit(2);
  throw error;
}
require("playwright").chromium.launch({timeout: 5000}).then(browser => browser.close()).catch(error => {
  if (error.message.includes("Executable doesn't exist at")) process.exit(2);
  throw error;
});
"""
    result = subprocess.run(["node", "-e", probe], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, timeout=10)
    if result.returncode == 2:
        return False
    result.check_returncode()
    return True

def _export_node(script, data):
    result = subprocess.run(["node", "--v8-pool-size=1", "-e", script], input=json.dumps(data), capture_output=True,
                            text=True, cwd=Path(__file__).resolve().parents[1], timeout=25)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, "node", stderr=result.stderr[-4096:])
    return json.loads(result.stdout)

@functools.lru_cache(maxsize=1)
def _export_downloads():
    return [json.loads(record["raw"]) for record in _export_node(_EXPORT_BROWSER, None)]

def _export_rejections(snapshots):
    return _export_node(_EXPORT_BROWSER, snapshots)

def _export_control(snapshot):
    return _export_node(_EXPORT_BROWSER, snapshot)[0]

def _export_serialize(snapshot, job):
    text = (Path(__file__).resolve().parents[1] / "saarang/ui/app.js").read_text()
    block = text.split("// BEGIN JOB EXPORT\\n")[1].split("// END JOB EXPORT")[0]
    return _export_node(block + _EXPORT_SERIALIZER, [snapshot, job])

_EXPORT_SERIALIZER = r"""
const [snapshot,job] = JSON.parse(require("node:fs").readFileSync(0,"utf8"));
process.stdout.write(JSON.stringify(serializeJobExport(snapshot, job.id)));
"""
_EXPORT_BROWSER = ''' + repr(runner) + "\n"
