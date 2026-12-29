"""Platform-independent entry point, journal, ownership and audit checks."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from saarang import fixture, linear, project, providers, runtime
from saarang.store import Conflict, Store


class Portable(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="saarang tests ")
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "queue.sqlite"
        self.store = Store(self.path)

    def test_demo_cli_audit(self):
        result = subprocess.run([sys.executable, "-m", "saarang", "demo"], check=True,
                                capture_output=True, timeout=20)
        data = json.loads(result.stdout)
        events = data["events"][::-1]
        self.assertEqual([(e["kind"], e["stage"], e["status"]) for e in events], [
            ("filed", "intake", "accepted"), ("on", "runner", "on"),
            ("planning", "planner", "running"), ("design", "approval", "waiting"),
            ("approved", "approval", "approved"), ("building", "developer", "running"),
            ("review", "approval", "waiting"), ("draft", "delivery", "draft"), ("off", "runner", "off")])
        self.assertEqual([e["id"] for e in events], list(range(1, 10)))
        self.assertEqual([e["created"] for e in events], sorted(e["created"] for e in events))
        job_events = [event for event in events if event["job"] == 1]
        self.assertEqual(len({e["run_id"] for e in job_events}), 1)
        self.assertRegex(job_events[0]["run_id"], r"^[a-f0-9]{64}$")
        self.assertEqual([e["attempt"] for e in job_events], [0, 1, 1, 1, 1, 1, 1])
        self.assertEqual(data["jobs"][0]["pr"], "demo-pr/1")

    def test_stop_resume_and_restart_preserve_order(self):
        job = self.store.file(fixture.TASK, "fixture-1")
        generation = self.store.power("on")
        claim = self.store.claim(generation)
        self.store.power("off")
        self.assertFalse(self.store.run_claim(claim))
        self.store = Store(self.path)
        current = self.store.snapshot()["jobs"][0]
        self.assertEqual(current["state"], "interrupted")
        generation = self.store.power("on")
        self.store.act(job, "resume", current["approval"])
        self.assertTrue(fixture.advance(self.store, generation))
        self.store.power("off")
        events = Store(self.path).snapshot()["events"][::-1]
        self.assertEqual([e["kind"] for e in events],
                         ["filed", "on", "planning", "interrupted", "off", "on", "queued", "planning", "design", "off"])
        self.assertEqual([e["attempt"] for e in events if e["job"]], [0, 1, 1, 1, 2, 2])
        self.assertEqual(len({e["run_id"] for e in events if e["job"]}), 1)
        self.assertEqual(events[6]["detail"]["action"], "resume")
        self.assertEqual(events[3]["detail"], "off")

    def test_revision_changes_correlation_and_rejects_stale_approval(self):
        job = self.store.file(fixture.TASK, "fixture-1")
        generation = self.store.power("on")
        fixture.advance(self.store, generation)
        old = self.store.snapshot()["jobs"][0]["approval"]
        self.store.file("Different request", "fixture-1", revision=2)
        with self.assertRaises(Conflict):
            self.store.act(job, "approve", old)
        fixture.advance(self.store, generation)
        data = self.store.snapshot()
        self.assertEqual(data["jobs"][0]["state"], "blocked")
        events = [e for e in data["events"][::-1] if e["job"]]
        self.assertEqual([(e["kind"], e["revision"]) for e in events],
                         [("filed", 1), ("planning", 1), ("design", 1),
                          ("revised", 2), ("planning", 2), ("blocked", 2)])
        self.assertNotEqual(events[0]["run_id"], events[-1]["run_id"])

    def test_legacy_events_survive_migration(self):
        path = self.path.with_name("legacy.sqlite")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,job INTEGER,created REAL,kind TEXT,detail TEXT)")
            db.execute("INSERT INTO events VALUES (1,NULL,100,'off','null')")
        store = Store(path)
        store.file(fixture.TASK)
        events = Store(path).snapshot()["events"]
        self.assertEqual([e["kind"] for e in events], ["filed", "off"])
        self.assertIsNone(events[1]["run_id"])
        self.assertEqual(events[0]["stage"], "intake")

    def test_owner_lock_is_exclusive_and_released(self):
        path = self.path.with_suffix(".lock")
        with path.open("a") as first, path.open("a") as second:
            runtime.lock_exclusive(first)
            with self.assertRaises(BlockingIOError):
                runtime.lock_exclusive(second)
        with path.open("a") as third:
            runtime.lock_exclusive(third)

    def test_process_output_timeout_and_cancellation(self):
        code = [sys.executable, "-I", "-c", "import sys; sys.stdout.write(sys.stdin.read())"]
        result = project.run(code, lambda: True, 10, payload="example " * 17000)
        self.assertEqual(result.stdout, "example " * 17000)
        with self.assertRaisesRegex(project.PlanningError, "output limit"):
            project.run([sys.executable, "-c", "print('x'*1100000)"], lambda: True, 10)
        wait = [sys.executable, "-c", "import time; time.sleep(30)"]
        with self.assertRaisesRegex(project.PlanningError, "timed out"):
            project.run(wait, lambda: True, 0.2)
        with self.assertRaisesRegex(project.PlanningError, "revoked"):
            project.run(wait, iter([True, False]).__next__, 10)

    def test_provider_defaults_to_codex_and_rejects_unknown(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(providers.coding_provider().name, "codex")
            os.environ["SAARANG_CODING_PROVIDER"] = "unknown"
            with self.assertRaisesRegex(ValueError, "codex"):
                providers.coding_provider()
            os.environ["SAARANG_CODING_PROVIDER"] = "codex"
            self.assertEqual(providers.coding_provider().name, "codex")

    def test_pipe_inheritance_and_lifetime(self):
        reader, writer = os.pipe()
        try:
            with runtime.inherit(reader) as (descriptor, options):
                child = subprocess.Popen([sys.executable, "-c",
                    "import os,sys; from saarang.runtime import pipe_fd; print(os.read(pipe_fd(sys.argv[1]),1).hex())",
                    descriptor], stdout=subprocess.PIPE, **options)
            with child:
                os.write(writer, b"x")
                self.assertTrue(runtime.readable(child.stdout, 10))
                self.assertEqual(child.communicate(timeout=10)[0].strip(), b"78")
        finally:
            os.close(reader)
            os.close(writer)

    def test_non_mac_credential_files_and_missing_key(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(sys, "platform", "linux"), \
                patch.object(subprocess, "check_output") as command:
            with self.assertRaises(linear.IntakeError):
                linear.api_key()
            key = self.path.with_suffix(".key")
            key.write_text("synthetic-key")
            os.environ["SAARANG_LINEAR_READ_FILE"] = str(key)
            self.assertEqual(linear.api_key(), "synthetic-key")
            with self.assertRaises(linear.IntakeError):
                linear.api_key(writer=True)
            command.assert_not_called()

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
    block = text.split("// BEGIN JOB EXPORT\n")[1].split("// END JOB EXPORT")[0]
    return _export_node(block + _EXPORT_SERIALIZER, [snapshot, job])

_EXPORT_SERIALIZER = r"""
const [snapshot,job] = JSON.parse(require("node:fs").readFileSync(0,"utf8"));
process.stdout.write(JSON.stringify(serializeJobExport(snapshot, job.id)));
"""
_EXPORT_BROWSER = 'const collectBytes=true;\n\nconst {chromium} = require("playwright");\nconst assert = require("node:assert/strict");\nconst fs = require("node:fs");\nconst crypto = require("node:crypto");\nconst root = "http://127.0.0.1";\nconst hash = x => crypto.createHash("sha256").update(x).digest("hex");\nconst marker = "PRIVATE_SYNTHETIC_";\nconst jobs = [\n  {id: 41, revision: 2, state: "complete", attempt: 1, ticket: "story:" + marker + "FIRST",\n   task: "Normalize a label", story: true, executor: "repository", approval: marker + "APPROVED",\n   plan: {commit: "a".repeat(40), branch: "fixture", files: ["app.py"], scope: ["app.py"],\n          expected_checks: ["case"], checks: ["check"], test_command: "python check.py"},\n   evidence: {before:{checks:{[marker+"CASE"]:false},exit:1}, after:{checks:{case:true},exit:0},\n              diff: marker+"DIFF", review: marker+"REVIEW", candidate:"c".repeat(64), passed:true}},\n  {id: 77, revision: 3, state: "held", attempt: 0, ticket: "story:" + marker + "SECOND",\n   task: "Hold a label", story: true, executor: "repository", approval: marker + "HELD",\n   plan: null, evidence: null}\n];\nconst events = [];\nfunction event(job, id, kind, stage, status, action) {\n  events.push({id,job:job.id,revision:job.revision,attempt:kind==="filed"?0:job.attempt,\n    created:1700000000+id,run_id:hash(job.ticket+job.revision),kind,stage,status,\n    detail:{action,approval:marker+"TOKEN",prompt:marker+"PROMPT"}});\n}\nevent(jobs[0],1,"filed","intake","accepted");\nevent(jobs[1],2,"filed","intake","accepted");\nevent(jobs[0],3,"planning","planner","running");\nevent(jobs[1],4,"held","approval","held","takeover");\nevent(jobs[0],5,"design","approval","waiting");\nevent(jobs[0],6,"approved","approval","approved","approve");\nevent(jobs[0],7,"building","developer","running");\nevent(jobs[0],8,"review","approval","waiting");\nevent(jobs[0],9,"complete","delivery","complete","accept_story");\nconst snapshot = {mode:"off",runner:true,generation:1,desktop:true,jobs,events:[...events].reverse(),\n  sample:"Sample",repository:"owner/project",coding_provider:"codex",pending_creations:[],linear_retries:{}};\nconst results = [];\nlet stage = "browser_launch";\nasync function download(page, label) {\n  const pending = page.waitForEvent("download",{timeout:5000});\n  await page.getByRole("button",{name:label,exact:true}).click();\n  const file = await pending;\n  assert.equal(await file.failure(),null);\n  const path = await file.path();\n  assert.ok(fs.statSync(path).size <= 262144);\n  return {name:file.suggestedFilename(),bytes:fs.readFileSync(path)};\n}\nasync function launch() {\n  return chromium.launch({args:["--disable-gpu","--disable-software-rasterizer",\n    "--renderer-process-limit=1","--disable-threaded-animation","--disable-threaded-scrolling","--num-raster-threads=1"]});\n}\nasync function check(session, job, missingPlanner, input=snapshot, reject=false, control=false) {\n  return withPage(session, page=>exercise(page,job,missingPlanner,input,reject,control));\n}\nasync function withPage(session, run) {\n  // Chromium can stall while allocating its first renderer. Recover only before\n  // any page interaction, using a new context with no inherited storage.\n  for(let attempt=0; attempt<2; attempt++){\n    stage="browser_launch";\n    const context=await session.browser.newContext({acceptDownloads:true});\n    let timer;\n    try {\n      const page=await Promise.race([context.newPage(),new Promise((_,reject)=>{\n        timer=setTimeout(()=>reject(new Error("renderer_startup")),4000);\n      })]);\n      clearTimeout(timer);\n      return await run(page);\n    } catch(error) {\n      if(attempt || !["renderer_startup","navigation_startup"].includes(error.message)) throw error;\n    } finally {\n      clearTimeout(timer);\n      await context.close();\n    }\n    await session.browser.close();\n    session.browser=await launch();\n  }\n}\n// Keep one browser and bound consecutive navigations on each page.\nasync function rejectBatch(session, inputs) {\n  // A renderer crashed as early as the seventh load in the verification batch.\n  const batchSize=6;\n  while(results.length<inputs.length) {\n    const end=Math.min(results.length+batchSize,inputs.length);\n    await withPage(session, async page=>{\n      const first=results.length;\n      for (let index=first; index<end; index++) {\n        caseIndex=index;\n        const input=inputs[index];\n        const selectedIndex = input.export_job_index ?? 0;\n        const outcome=await exercise(page,input.jobs[selectedIndex],false,input,true,false,index,index===first);\n        results.push(outcome);\n      }\n    });\n  }\n}\nasync function exercise(page, job, missingPlanner, input, reject, control, index=null, first=true) {\n  page.setDefaultTimeout(5000);\n  // The parent may kill Node before its error handler can report the active case.\n  const mark = name => {\n    stage=name;\n    if(reject) process.stderr.write(stage+":"+index+":active\\n");\n  };\n  let writes=0, errors=0, exports=0;\n  let pageError;\n  page.on("pageerror",error=>{\n    errors++;\n    pageError ??= error;\n  });\n  page.on("download",()=>exports++);\n  const sample={...input};\n  const alerts=[];\n  page.on("dialog",async dialog=>{alerts.push(dialog.message());await dialog.dismiss();});\n  // Keep the application\'s periodic refresh out of the export observation window.\n  if(first) await page.addInitScript(()=>{\n    window.setInterval=()=>0;\n    if(location.origin==="http://127.0.0.1") {\n      sessionStorage.clear();\n      localStorage.clear();\n    }\n  });\n  let snapshots=0;\n  if(missingPlanner) sample.planner_timelines={[job.id]:[\n    {id:"first",stage:"context",status:"passed",revision:job.revision,request_id:job.ticket,\n     timestamp:"2026-01-01T00:00:00Z"},\n    {id:"second",stage:"validate",status:"passed",revision:job.revision,request_id:job.ticket,\n     timestamp:"2026-01-01T00:01:00Z",run_id:"d".repeat(64)}]};\n  try {\n    await page.route("**/*",async route=>{\n      const req=route.request(),url=new URL(req.url());\n      if(url.origin!==root) {errors++;return route.abort();}\n      const path=url.pathname;\n      if(path==="/") return route.fulfill({contentType:"text/html",body:fs.readFileSync("saarang/ui/index.html")});\n      if(path==="/app.js") return route.fulfill({contentType:"text/javascript",body:fs.readFileSync("saarang/ui/app.js")});\n      if(path==="/app.css") return route.fulfill({contentType:"text/css",body:""});\n      if(path==="/snapshot" && req.method()==="GET") {\n        snapshots++;\n        return route.fulfill({json:sample});\n      }\n      if(path==="/story/patch" && req.method()==="POST"){\n        writes++;\n        const data=req.postDataJSON();\n        if(data.id!==job.id || data.approval!==job.approval) errors++;\n        return route.fulfill({json:{patch:"synthetic patch"}});\n      }\n      errors++;\n      return route.abort();\n    });\n    mark("page_load");\n    // The deferred application script is ready at DOMContentLoaded. Wait for the\n    // actual snapshot and rendered controls rather than unrelated load events.\n    try {\n      await Promise.all([\n        page.waitForResponse(response => response.url() === root+"/snapshot" && response.ok()),\n        page.goto(root+"/?case="+(index ?? 0)+"#synthetic-local-fixture", {waitUntil:"domcontentloaded"})\n      ]);\n    } catch(error) {\n      if(error.name==="TimeoutError" && !errors && !snapshots && !writes && !exports)\n        throw new Error("navigation_startup");\n      throw error;\n    }\n    mark("job_navigation");\n    // Wait for the Job card after the snapshot has been applied by the app.\n    await page.getByRole("button",{name:"Jobs",exact:true}).click();\n    stage=control ? "control_navigation" : missingPlanner ? "missing_planner_navigation" : "job_navigation";\n    await page.locator(".card").filter({hasText:job.task}).click();\n    if(pageError) throw pageError;\n    if(await page.locator("#title").textContent()==="Jobs") throw new Error("selection_lost");\n    await page.getByRole("button",{name:"Timeline",exact:true}).waitFor();\n    const explicitSelection = reject && input.export_job_index !== undefined;\n    if (explicitSelection && (await page.locator("#view h1").textContent()) !== job.task)\n      return {selected:false,alerts:[],downloads:0};\n    const before=await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]);\n    const requests=snapshots;\n    mark("download");\n    assert.equal(await page.getByRole("button",{name:"Export JSON",exact:true}).count(),1);\n    if(reject){\n      await page.getByRole("button",{name:"Export JSON",exact:true}).click();\n      await page.waitForTimeout(80);\n      assert.equal(errors,0);\n      assert.equal(writes,0);\n      assert.equal(snapshots,requests);\n      assert.deepEqual(await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]),before);\n      return {...(explicitSelection ? {selected:true} : {}),alerts,downloads:exports};\n    }\n    const file=await download(page,"Export JSON");\n    stage="side_effects";\n    assert.equal(exports,1);\n    assert.equal(writes,0);\n    assert.equal(snapshots,requests);\n    assert.deepEqual(await page.evaluate(()=>[JSON.stringify(localStorage),JSON.stringify(sessionStorage)]),before);\n    assert.match(file.name,/^[a-zA-Z0-9_.-]+\\.json$/);\n    stage="parse";\n    const raw=file.bytes.toString("utf8"), parsed=JSON.parse(raw);\n    if(control){\n      assert.equal(exports,1);\n      assert.equal(alerts.length,0);\n      assert.equal(errors,0);\n      return parsed;\n    }\n    stage="privacy";\n    assert.ok(!raw.includes(marker) && !file.name.includes(marker));\n    const ids=events.filter(e=>e.job===job.id);\n    const other=events.find(e=>e.job!==job.id);\n    assert.ok(!raw.includes(other.run_id));\n    assert.ok(!raw.includes("synthetic patch"));\n    stage="identity";\n    const record=parsed.job || parsed;\n    assert.equal(record.job_id ?? record.id ?? parsed.job_id,job.id);\n    assert.equal(record.revision ?? parsed.revision,job.revision);\n    assert.equal(record.run_id ?? parsed.run_id,ids[0].run_id);\n    assert.equal(parsed.outcome ?? parsed.state ?? record.state,job.state);\n    stage="timeline";\n    const history=parsed.events ?? parsed.stages ?? parsed.timeline ?? parsed.journal?.events;\n    assert.ok(Array.isArray(history));\n    assert.deepEqual(history.map(e=>[e.id??e.event_id,e.stage,e.status,e.created??e.timestamp]),\n                     ids.map(e=>[e.id,e.stage,e.status,e.created]));\n    stage="planner_identity";\n    if(missingPlanner) assert.ok(parsed.planner==null && parsed.planner_history==null && !raw.includes("d".repeat(64)));\n    stage="held_isolation";\n    if(job.state==="held"){\n      assert.ok(parsed.evidence==null && !raw.includes("c".repeat(64)));\n      assert.ok(!raw.includes("complete") && !raw.includes("approved"));\n      assert.ok(!parsed.approvals || parsed.approvals.length===0);\n      await page.getByRole("button",{name:"Hand back",exact:true}).waitFor();\n    } else if(!missingPlanner){\n      stage="completed_evidence";\n      assert.ok(raw.includes("c".repeat(64)));\n      assert.equal(parsed.approvals?.length,2);\n      stage="patch_control";\n      const patch=await download(page,"Download patch");\n      assert.equal(patch.bytes.toString(),"synthetic patch");\n      assert.equal(writes,1);\n    }\n    stage="page_errors";\n    assert.equal(errors,0);\n    const summary={id:job.id,revision:job.revision,run_id:ids[0].run_id,outcome:job.state,\n                  events:ids.length,digest:hash(file.bytes),bytes:file.bytes.length};\n    if(typeof inspectFields !== "undefined" && job.state==="complete" && !missingPlanner){\n      // Only report presence, never values or arbitrary keys from a candidate download.\n      summary.fields={\n        planned_commit:Object.hasOwn(job.plan,"commit"),\n        input_base:Object.hasOwn(job.evidence,"base"),\n        output_base:Object.hasOwn(parsed.evidence??{},"base"),\n        output_candidate:Object.hasOwn(parsed.evidence??{},"candidate")\n      };\n    }\n    if (typeof collectBytes !== "undefined") summary.raw=raw;\n    results.push(summary);\n  } catch(error) {\n    // A rendering exception can prevent the next locator from ever appearing.\n    throw pageError ?? error;\n  } finally {\n    if(index===null) await page.close();\n    else {\n      await page.unrouteAll({behavior:"wait"});\n      page.removeAllListeners("pageerror");\n      page.removeAllListeners("dialog");\n      page.removeAllListeners("download");\n    }\n  }\n}\n\nlet caseIndex=0;\n(async()=>{\n  const inputs=JSON.parse(fs.readFileSync(0,"utf8"));\n  const session={browser:await launch()};\n  try {\n    if (inputs === null) {\n      await check(session,jobs[0],false);\n      await check(session,jobs[1],false);\n      await check(session,jobs[0],true);\n    } else if (!Array.isArray(inputs)) {\n      results.push(await check(session,inputs.jobs[0],false,inputs,false,true));\n    } else {\n      await rejectBatch(session,inputs);\n    }\n  } finally {await session.browser.close();}\n  process.stdout.write(JSON.stringify(results));\n})().catch(error=>{\n  const message=String(error.message);\n  const kind=error.name==="TimeoutError" ? "timeout" :\n    error.name==="AssertionError" ? "assertion" :\n    message.includes("ERR_ABORTED") ? "aborted" :\n    message.includes("ERR_FAILED") ? "request_failed" :\n    message.includes("ERR_INSUFFICIENT_RESOURCES") ? "resources" :\n    message.includes("closed") ? "closed" :\n    message.includes("crashed") ? "crashed" :\n    error.name==="TypeError" ? "type_error" :\n    error.message==="renderer_startup" ? "renderer_startup" :\n    error.message==="navigation_startup" ? "navigation_startup" :\n    error.message==="selection_lost" ? "selection_lost" : "other";\n  process.stderr.write(stage+":"+caseIndex+":"+kind);\n  process.exitCode=1;\n});\n'

@unittest.skipUnless(shutil.which("node"), "Requires Node")
class Export(unittest.TestCase):
    @unittest.skipUnless(_export_ready(), "Requires Playwright and Chromium")
    def test_export_completed_browser_download(self):
        document = _export_downloads()[0]
        self.assertEqual((document['job_id'], document['revision'], document['run_id'], document['outcome']), (41, 2, '92b370da3aaf9d0ba80c1c1c5d1eb478444a5d8dd7a9931002305f36b4372bb0', 'complete'))
        self.assertEqual(document['requirements'], {'job_id': 41, 'revision': 2})
        self.assertEqual([(e['id'], e['stage'], e['status'], e['created'], e['attempt']) for e in document['events']], [(1, 'intake', 'accepted', 1700000001, 0), (3, 'planner', 'running', 1700000003, 1), (5, 'approval', 'waiting', 1700000005, 1), (6, 'approval', 'approved', 1700000006, 1), (7, 'developer', 'running', 1700000007, 1), (8, 'approval', 'waiting', 1700000008, 1), (9, 'delivery', 'complete', 1700000009, 1)])
        self.assertEqual(document['approvals'], [{'id': 6, 'kind': 'approved', 'action': 'approve'}, {'id': 9, 'kind': 'complete', 'action': 'accept_story'}])
        self.assertEqual(document['planned_checks'], [0])
        self.assertEqual(document['evidence']['candidate'], 'c' * 64)
        self.assertNotIn('base', document['evidence'])
        self.assertEqual(document['evidence']['before'], {'exit': 1, 'checks': [False]})
        self.assertEqual(document['evidence']['after'], {'exit': 0, 'checks': [True]})
        self.assertNotIn('PRIVATE_SYNTHETIC_', json.dumps(document))
        self.assertNotIn('b621469c49fd8a2b746939f024b7e4aff6b0c1414db1a69f1d281edcc219cb76', json.dumps(document))

    @unittest.skipUnless(_export_ready(), "Requires Playwright and Chromium")
    def test_export_held_browser_download(self):
        document = _export_downloads()[1]
        self.assertEqual((document['job_id'], document['revision'], document['run_id'], document['outcome']), (77, 3, 'b621469c49fd8a2b746939f024b7e4aff6b0c1414db1a69f1d281edcc219cb76', 'held'))
        self.assertEqual(document['requirements'], {'job_id': 77, 'revision': 3})
        self.assertEqual(document['events'], [{'id': 2, 'stage': 'intake', 'status': 'accepted', 'created': 1700000002, 'attempt': 0}, {'id': 4, 'stage': 'approval', 'status': 'held', 'created': 1700000004, 'attempt': 0}])
        self.assertEqual(document['approvals'], [])
        self.assertEqual(document['planned_checks'], [])
        self.assertEqual(document['verification_history'], [])
        self.assertIsNone(document.get('evidence'))
        self.assertNotIn('92b370da3aaf9d0ba80c1c1c5d1eb478444a5d8dd7a9931002305f36b4372bb0', json.dumps(document))
        self.assertNotIn('PRIVATE_SYNTHETIC_', json.dumps(document))

    def test_export_check_positions_and_approval_pairs(self):
        import copy
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'jobs.sqlite')
            job_id = store.file(fixture.TASK, ticket='ABC-1')
            generation = store.power('on')
            self.assertTrue(fixture.advance(store, generation))
            store.act(job_id, 'approve', store.snapshot()['jobs'][0]['approval'])
            self.assertTrue(fixture.advance(store, generation))
            snapshot = store.snapshot()
            job = snapshot['jobs'][0]
            document = _export_serialize(snapshot, job)
            self.assertEqual(document['planned_checks'], [0, 1, 2, 3])
            self.assertEqual(document['evidence']['before']['exit'], 1)
            self.assertEqual(document['evidence']['before']['checks'], [False, False, False, False, True])
            self.assertEqual(document['evidence']['after']['exit'], 0)
            self.assertEqual(document['evidence']['after']['checks'], [True, True, True, True, True])
            self.assertIn(('approval', 'waiting'), [(e['stage'], e['status']) for e in document['events']])
        job = {'id': 41, 'revision': 2, 'attempt': 1, 'state': 'complete', 'ticket': 'story:example', 'task': 'Example task', 'plan': {'expected_checks': ['left', 'right']}, 'evidence': {'candidate': 'c' * 64, 'base': 'b' * 40, 'suite': 'd' * 64, 'before': {'exit': 1, 'checks': {'left': False, 'right': True}}, 'after': {'exit': 0, 'checks': {'left': True, 'right': False}}}}
        def event(number, kind, action):
            return {'id': number, 'job': 41, 'revision': 2, 'attempt': 1, 'run_id': 'a' * 64, 'created': 1700000000 + number, 'kind': kind, 'stage': 'approval', 'status': 'waiting', 'detail': {'action': action}}
        events = [event(1, 'held', 'handback'), event(2, 'interrupted', 'resume'), event(3, 'reconciled', 'reconcile'), event(4, 'draft', 'approve'), event(5, 'approved', 'resume'), event(6, 'complete', 'approve'), event(7, 'approved', 'approve'), event(8, 'complete', 'accept_story')]
        with self.subTest('repository_maps_and_recovery'):
            snapshot = {'jobs': [job], 'events': events}
            before = copy.deepcopy(snapshot)
            document = _export_serialize(snapshot, job)
            self.assertEqual(snapshot, before)
            self.assertEqual(document['planned_checks'], [0, 1])
            self.assertEqual(document['evidence'], {'candidate': 'c' * 64, 'base': 'b' * 40, 'suite': 'd' * 64, 'before': {'exit': 1, 'checks': [False, True]}, 'after': {'exit': 0, 'checks': [True, False]}})
            self.assertEqual(document['approvals'], [{'id': 7, 'kind': 'approved', 'action': 'approve'}, {'id': 8, 'kind': 'complete', 'action': 'accept_story'}])

    def test_export_revision_and_attempt_isolation(self):
        import copy
        job = {'id': 41, 'revision': 2, 'attempt': 2, 'state': 'queued', 'ticket': 'story:example', 'task': 'Example task', 'plan': None, 'evidence': None}
        def event(number, revision, attempt, kind, detail):
            return {'id': number, 'job': 41, 'revision': revision, 'attempt': attempt, 'run_id': ('a' if revision == 2 else 'b') * 64, 'created': 1700000000 + number, 'kind': kind, 'stage': 'tester' if kind == 'verification check' else 'developer', 'status': 'running', 'detail': detail}
        events = [event(10, 2, 2, 'building', {}), event(8, 2, 1, 'verification check', {'revision': 2, 'attempt': 1, 'build': 5, 'phase': 'baseline', 'case': 'left', 'passed': False}), event(2, 1, 1, 'building', {}), event(6, 2, 1, 'verification check', {'revision': 2, 'attempt': 1, 'build': 5, 'phase': 'baseline', 'case': 'left', 'passed': None}), event(5, 2, 1, 'building', {})]
        for name, state, plan in [('retry', 'queued', None), ('replan', 'building', {'expected_checks': ['left', 'right']}), ('later_build', 'building', None), ('superseded_revision', 'queued', None)]:
            with self.subTest(name=name):
                selected = copy.deepcopy(job)
                selected.update(state=state, plan=plan)
                snapshot = {'jobs': [selected], 'events': copy.deepcopy(events)}
                original = copy.deepcopy(snapshot)
                document = _export_serialize(snapshot, selected)
                self.assertEqual(snapshot, original)
                self.assertEqual([e['id'] for e in document['events']], [5, 6, 8, 10])
                self.assertEqual(document['outcome'], state)
                self.assertEqual(document['planned_checks'], [0, 1] if plan else [])
                self.assertIsNone(document.get('evidence'))
                self.assertEqual(document['verification_history'], [{'position': 0, 'attempt': 1, 'build': 5, 'phase': 'baseline', 'passed': None}, {'position': 0, 'attempt': 1, 'build': 5, 'phase': 'baseline', 'passed': False}])
        with self.subTest(name='phase_local_positions'):
            selected = copy.deepcopy(job)
            selected['evidence'] = {'before': {'checks': {'A': False, 'B': True}}, 'after': {'checks': {'B': True, 'A': False}}}
            checks = []
            for number, phase, case, passed in [(8, 'baseline', 'A', None), (9, 'baseline', 'A', False), (10, 'baseline', 'B', None), (11, 'baseline', 'B', True), (12, 'candidate', 'B', None), (13, 'candidate', 'B', True), (14, 'candidate', 'A', None), (15, 'candidate', 'A', False)]:
                checks.append(event(number, 2, 1, 'verification check', {'revision': 2, 'attempt': 1, 'build': 5, 'phase': phase, 'case': case, 'passed': passed}))
            snapshot = {'jobs': [selected], 'events': list(reversed([event(5, 2, 1, 'building', {})] + checks))}
            original = copy.deepcopy(snapshot)
            document = _export_serialize(snapshot, selected)
            self.assertEqual(snapshot, original)
            self.assertEqual([(v['position'], v['phase'], v['passed']) for v in document['verification_history']], [(0, 'baseline', None), (0, 'baseline', False), (1, 'baseline', None), (1, 'baseline', True), (0, 'candidate', None), (0, 'candidate', True), (1, 'candidate', None), (1, 'candidate', False)])
            self.assertEqual(document['evidence']['before']['checks'], [False, True])
            self.assertEqual(document['evidence']['after']['checks'], [True, False])

    @unittest.skipUnless(_export_ready(), "Requires Playwright and Chromium")
    def test_export_rejects_invalid_journal_identity(self):
        import copy
        job = {'id': 41, 'revision': 2, 'attempt': 1, 'state': 'held', 'ticket': 'story:example', 'story': True, 'executor': 'repository', 'task': 'Example task', 'approval': None, 'plan': None, 'evidence': None}
        event = {'id': 7, 'job': 41, 'revision': 2, 'attempt': 1, 'run_id': 'a' * 64, 'created': 1700000007, 'kind': 'building', 'stage': 'developer', 'status': 'running', 'detail': {'prompt': 'PRIVATE_SYNTHETIC_EXPORT_COVERAGE'}}
        base = {'mode': 'off', 'runner': True, 'desktop': True, 'generation': 1, 'sample': 'Example', 'repository': 'owner/project', 'pending_creations': [], 'linear_retries': [], 'jobs': [job], 'events': [event], 'planner_timelines': {}}
        cases = []
        def add(name, snapshot):
            cases.append((name, snapshot))
        s = copy.deepcopy(base); s['events'] = []; add('no_matching_events', s)
        for name, value in [('uppercase_run', 'A' * 64), ('short_run', 'a' * 63), ('nonhex_run', 'z' * 64)]:
            s = copy.deepcopy(base); s['events'][0]['run_id'] = value; add(name, s)
        s = copy.deepcopy(base); del s['events'][0]['run_id']; add('missing_run', s)
        s = copy.deepcopy(base); extra = copy.deepcopy(s['events'][0]); extra.update(id=8, run_id='b' * 64); s['events'].append(extra); add('mixed_run', s)
        s = copy.deepcopy(base); extra = copy.deepcopy(s['events'][0]); extra['status'] = 'failed'; s['events'].append(extra); add('duplicate_event', s)
        for field in ['id', 'attempt']:
            for name, value in [('unsafe', 9007199254740992), ('string', '7'), ('null', None), ('fractional', 7.5), ('boolean', True)]:
                s = copy.deepcopy(base); s['events'][0][field] = value; add(name + '_event_' + field, s)
            s = copy.deepcopy(base); del s['events'][0][field]; add('missing_event_' + field, s)
        for field in ['id', 'revision', 'attempt']:
            for name, value in [('unsafe', 9007199254740992), ('string', '2'), ('null', None), ('fractional', 2.5)]:
                s = copy.deepcopy(base); s['jobs'][0][field] = value
                if field in ('id', 'revision'):
                    s['events'][0]['job' if field == 'id' else field] = value
                add(name + '_job_' + field, s)
        s = copy.deepcopy(base); del s['jobs'][0]['id']; del s['events'][0]['job']; add('missing_job_id', s)
        results = _export_rejections([snapshot for _, snapshot in cases])
        self.assertEqual(len(results), len(cases))
        for (name, _), result in zip(cases, results):
            with self.subTest(name=name):
                self.assertEqual(len(result['alerts']), 1)
                self.assertEqual(result['downloads'], 0)
                self.assertNotIn('PRIVATE_SYNTHETIC_EXPORT_COVERAGE', result['alerts'][0])
        control = copy.deepcopy(base)
        foreign = copy.deepcopy(event); foreign.update(id=2, job=77, run_id=None)
        older = copy.deepcopy(event); older.update(id=1, revision=1, run_id=None)
        control['events'] = [older, foreign, copy.deepcopy(event)]
        document = _export_control(control)
        self.assertEqual(document['job_id'], 41)
        self.assertEqual([e['id'] for e in document['events']], [7])

    @unittest.skipUnless(_export_ready(), "Requires Playwright and Chromium")
    def test_export_rejects_verification_identity_mismatches(self):
        import copy
        job = {'id': 41, 'revision': 2, 'attempt': 1, 'state': 'held', 'ticket': 'story:example', 'story': True, 'executor': 'repository', 'task': 'Example task', 'approval': None, 'plan': {'expected_checks': ['left']}, 'evidence': None}
        build = {'id': 7, 'job': 41, 'revision': 2, 'attempt': 1, 'run_id': 'a' * 64, 'created': 1700000007, 'kind': 'building', 'stage': 'developer', 'status': 'running', 'detail': {}}
        check = {'id': 8, 'job': 41, 'revision': 2, 'attempt': 1, 'run_id': 'a' * 64, 'created': 1700000008, 'kind': 'verification check', 'stage': 'tester', 'status': 'failed', 'detail': {'revision': 2, 'attempt': 1, 'build': 7, 'phase': 'baseline', 'case': 'left', 'passed': False}}
        base = {'mode': 'off', 'runner': True, 'desktop': True, 'generation': 1, 'sample': 'Example', 'repository': 'owner/project', 'pending_creations': [], 'linear_retries': [], 'jobs': [job], 'events': [build, check], 'planner_timelines': {}}
        control = _export_control(copy.deepcopy(base))
        self.assertEqual(control['job_id'], 41)
        self.assertEqual(control['verification_history'], [{'position': 0, 'attempt': 1, 'build': 7, 'phase': 'baseline', 'passed': False}])
        cases = []
        for name, field, value in [('detail_revision', 'revision', 3), ('detail_attempt', 'attempt', 2), ('unsafe_build', 'build', 9007199254740992), ('fractional_build', 'build', 7.4), ('unknown_build', 'build', 99)]:
            s = copy.deepcopy(base); s['events'][1]['detail'][field] = value; cases.append((name, s))
        s = copy.deepcopy(base); del s['events'][1]['detail']['build']; cases.append(('missing_build', s))
        s = copy.deepcopy(base); s['events'][0]['id'] = 9; s['events'][1]['detail']['build'] = 9; cases.append(('later_build', s))
        for name, field, value in [('not_building', 'kind', 'filed'), ('foreign_job', 'job', 77), ('foreign_revision', 'revision', 3), ('foreign_run', 'run_id', 'b' * 64), ('foreign_attempt', 'attempt', 2)]:
            s = copy.deepcopy(base); s['events'][0][field] = value; cases.append((name, s))
        results = _export_rejections([snapshot for _, snapshot in cases])
        self.assertEqual(len(results), len(cases))
        for (name, _), result in zip(cases, results):
            with self.subTest(name=name):
                self.assertEqual(len(result['alerts']), 1)
                self.assertEqual(result['downloads'], 0)

    def test_export_planner_identity_subtests(self):
        import copy
        job = {'id': 41, 'revision': 2, 'attempt': 1, 'state': 'complete', 'ticket': 'story:example', 'task': 'Example task', 'plan': None, 'evidence': None}
        event = {'id': 7, 'job': 41, 'revision': 2, 'attempt': 1, 'run_id': 'a' * 64, 'created': 1700000007, 'kind': 'building', 'stage': 'developer', 'status': 'running', 'detail': {}}
        first = {'request_id': 'story:example', 'revision': 2, 'run_id': 'b' * 64, 'stage': 'test_plan', 'status': 'passed', 'attempt': 1, 'timestamp': '2026-01-01 00:00:00+00'}
        second = {'request_id': 'story:example', 'revision': 2, 'run_id': 'b' * 64, 'stage': 'test_design', 'status': 'passed', 'attempt': 1, 'timestamp': '2026-01-02 00:00:00+00'}
        foreign_ticket = dict(first, request_id='story:other', stage='review')
        foreign_revision = dict(first, revision=1, stage='review')
        missing = dict(second); del missing['run_id']
        variants = {'valid': [second, foreign_ticket, foreign_revision, first], 'absent': [], 'wrong_ticket': [foreign_ticket], 'wrong_revision': [foreign_revision], 'missing_later_id': [first, missing], 'uppercase_id': [dict(first, run_id='B' * 64)], 'malformed_id': [dict(first, run_id='b' * 63)], 'mixed_ids': [first, dict(second, run_id='c' * 64)]}
        for name, entries in variants.items():
            with self.subTest(name=name):
                snapshot = {'jobs': [copy.deepcopy(job)], 'events': [copy.deepcopy(event)], 'planner_timelines': {'41': copy.deepcopy(entries)}}
                original = copy.deepcopy(snapshot)
                document = _export_serialize(snapshot, snapshot['jobs'][0])
                self.assertEqual(snapshot, original)
                self.assertEqual(document['run_id'], 'a' * 64)
                self.assertEqual([e['id'] for e in document['events']], [7])
                if name == 'valid':
                    self.assertEqual(document['planner'], {'run_id': 'b' * 64, 'timeline': [{'stage': 'test_plan', 'status': 'passed', 'attempt': 1, 'timestamp': '2026-01-01 00:00:00+00'}, {'stage': 'test_design', 'status': 'passed', 'attempt': 1, 'timestamp': '2026-01-02 00:00:00+00'}]})
                else:
                    self.assertNotIn('planner', document)

    @unittest.skipUnless(_export_ready(), "Requires Playwright and Chromium")
    def test_export_missing_first_planner_id_browser(self):
        document = _export_downloads()[2]
        self.assertEqual((document['job_id'], document['revision'], document['run_id'], document['outcome']), (41, 2, '92b370da3aaf9d0ba80c1c1c5d1eb478444a5d8dd7a9931002305f36b4372bb0', 'complete'))
        self.assertEqual([e['id'] for e in document['events']], [1, 3, 5, 6, 7, 8, 9])
        self.assertNotIn('planner', document)

    def test_export_privacy_allowlist_unit(self):
        import copy
        markers = ['SECRET_TASK', 'SECRET_TICKET', 'SECRET_APPROVAL', 'SECRET_CREDENTIAL', 'SECRET_PROMPT', 'SECRET_LOG', 'SECRET_DIFF', 'SECRET_REVIEW', 'SECRET_LABEL', 'e' * 64]
        job = {'id': 41, 'revision': 2, 'attempt': 1, 'state': 'complete', 'ticket': markers[1], 'task': markers[0], 'approval': markers[2], 'credentials': markers[3], 'plan': {'expected_checks': [markers[8], 'right']}, 'evidence': {'candidate': 'c' * 64, 'base': 'b' * 40, 'suite': 'd' * 64, 'before': {'exit': 1, 'checks': {markers[9]: False, 'right': True}}, 'after': {'exit': 0, 'checks': {'left': True, 'right': True}}, 'logs': markers[5], 'diff': markers[6], 'review': markers[7]}}
        event = {'id': 7, 'job': 41, 'revision': 2, 'attempt': 1, 'run_id': 'a' * 64, 'created': 1700000007, 'kind': 'building', 'stage': 'developer', 'status': 'running', 'detail': {'prompt': markers[4], 'credentials': markers[3]}}
        planner = {'request_id': markers[1], 'revision': 2, 'run_id': 'f' * 64, 'stage': 'test_plan', 'status': 'passed', 'attempt': 1, 'timestamp': '2026-01-01 00:00:00+00', 'details': markers[5]}
        snapshot = {'jobs': [job], 'events': [event], 'planner_timelines': {'41': [planner]}}
        original = copy.deepcopy(snapshot)
        document = _export_serialize(snapshot, job)
        self.assertEqual(snapshot, original)
        for marker in markers:
            self.assertNotIn(marker, json.dumps(document))
        self.assertEqual(document['requirements'], {'job_id': 41, 'revision': 2})
        self.assertEqual(document['planned_checks'], [0, 1])
        self.assertEqual(document['evidence'], {'candidate': 'c' * 64, 'base': 'b' * 40, 'suite': 'd' * 64, 'before': {'exit': 1, 'checks': [False, True]}, 'after': {'exit': 0, 'checks': [True, True]}})
        self.assertEqual(document['events'], [{'id': 7, 'stage': 'developer', 'status': 'running', 'created': 1700000007, 'attempt': 1}])
        for field in ('stage', 'status'):
            with self.subTest(source='journal', field=field):
                invalid = copy.deepcopy(snapshot); invalid['events'][0][field] = 'SECRET_STRUCTURED_VALUE'
                with self.assertRaises(subprocess.CalledProcessError):
                    _export_serialize(invalid, invalid['jobs'][0])
            with self.subTest(source='planner', field=field):
                invalid = copy.deepcopy(snapshot); invalid['planner_timelines']['41'][0][field] = 'SECRET_STRUCTURED_VALUE'
                exported = _export_serialize(invalid, invalid['jobs'][0])
                self.assertNotIn('SECRET_STRUCTURED_VALUE', json.dumps(exported))
                self.assertEqual(exported['events'], document['events'])

    def test_export_filed_attempt_zero_unit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'jobs.sqlite')
            job_id = store.file(fixture.TASK, ticket='ABC-1')
            snapshot = store.snapshot()
            job = snapshot['jobs'][0]
            self.assertEqual(job['id'], job_id)
            self.assertEqual(job['attempt'], 0)
            document = _export_serialize(snapshot, job)
            journal = sorted((e for e in snapshot['events'] if e['job'] == job_id and e['revision'] == job['revision']), key=lambda e: e['id'])
            self.assertTrue(journal)
            self.assertEqual(document['job_id'], job_id)
            self.assertEqual(document['revision'], job['revision'])
            self.assertEqual(document['outcome'], job['state'])
            self.assertEqual(document['run_id'], journal[0]['run_id'])
            self.assertRegex(document['run_id'], r'^[0-9a-f]{64}$')
            self.assertEqual(document['events'], [{key: event[key] for key in ('id', 'stage', 'status', 'created', 'attempt')} for event in journal])
            self.assertEqual([event['attempt'] for event in document['events']], [0])
            self.assertEqual(document['approvals'], [])
            self.assertIsNone(document.get('evidence'))


@unittest.skipUnless(shutil.which("node"), "Requires Node")
class ExportProducerCompatibility(unittest.TestCase):
    def snapshot(self):
        directory = tempfile.TemporaryDirectory(prefix="saarang-export-contract-")
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "journal.sqlite")
        job_id = store.file(fixture.TASK, ticket="ABC-1")
        snapshot = store.snapshot()
        return store, snapshot["jobs"][0]

    def test_export_journal_producer_statuses(self):
        from saarang.store import event
        store, job = self.snapshot()
        kinds = ['CI failed', 'CI missing', 'CI passed', 'CI pending', 'CI requested', 'Linear comment absent', 'Linear comment cancelled', 'Linear comment confirmed', 'Linear comment reserved', 'branch requested', 'branch retired locally', 'closed PR archived', 'cloud ended', 'cloud link corrected', 'cloud started', 'cloud work resumed', 'dispatch', 'draft requested', 'duplicate runs', 'legacy evidence abandoned', 'legacy run linked', 'operator confirmed absent', 'publication absence confirmed', 'unrelated candidate', 'unrelated workflow excluded']
        with store.transaction() as db:
            for kind in kinds:
                event(db, job["id"], kind, {"note": "PRIVATE_SYNTHETIC_EXPORT"})
        snapshot = store.snapshot()
        document = _export_serialize(snapshot, job)
        self.assertEqual(document["events"], [
            {key: row[key] for key in ("id", "stage", "status", "created", "attempt")}
            for row in sorted(snapshot["events"], key=lambda row: row["id"])
        ])
        self.assertNotIn("PRIVATE_SYNTHETIC_EXPORT", json.dumps(document))

    def test_export_stopped_and_delivery_planner_history(self):
        store, job = self.snapshot()
        snapshot = store.snapshot()
        expected = [
            {"stage": stage, "status": status, "attempt": 1 if stage == "draft" else None,
             "timestamp": f"2026-01-01T00:00:{index:02d}Z"}
            for index, (stage, status) in enumerate([['delivery', 'learning_proposed'], ['delivery', 'build_verified'], ['delivery', 'followup_filed'], ['delivery', 'publication_prepared'], ['delivery', 'feedback'], ['delivery', 'pull_request_intent'], ['delivery', 'followup_queued'], ['delivery', 'branch_intent'], ['delivery', 'recheck_passed'], ['delivery', 'recheck_failed'], ['draft', 'stopped']])
        ]
        run_id = "b" * 64
        snapshot["planner_timelines"] = {str(job["id"]): [
            {**entry, "request_id": job["ticket"], "revision": job["revision"], "run_id": run_id}
            for entry in reversed(expected)
        ]}
        document = _export_serialize(snapshot, job)
        self.assertEqual(document["planner"], {"run_id": run_id, "timeline": expected})

    def test_export_unknown_producer_labels_remain_private(self):
        store, job = self.snapshot()
        snapshot = store.snapshot()
        marker = "PRIVATE_SYNTHETIC_STATUS"
        snapshot["events"][0]["status"] = marker
        with self.assertRaises(subprocess.CalledProcessError):
            _export_serialize(snapshot, job)
        snapshot = store.snapshot()
        snapshot["planner_timelines"] = {str(job["id"]): [
            {"request_id": job["ticket"], "revision": job["revision"], "run_id": "b" * 64,
             "stage": "delivery", "status": marker, "attempt": None,
             "timestamp": "2026-01-01T00:00:00Z"}
        ]}
        document = _export_serialize(snapshot, job)
        self.assertNotIn("planner", document)
        self.assertNotIn(marker, json.dumps(document))
        for stage in ("control", "delivery"):
            with self.subTest(stage=stage):
                snapshot["planner_timelines"][str(job["id"])][0].update(stage=stage, status="stopped")
                self.assertNotIn("planner", _export_serialize(snapshot, job))

    def test_export_known_label_does_not_admit_wrong_stage(self):
        store, job = self.snapshot()
        snapshot = store.snapshot()
        snapshot["events"][0]["stage"] = "worker"
        snapshot["events"][0]["status"] = "branch requested"
        with self.assertRaises(subprocess.CalledProcessError):
            _export_serialize(snapshot, job)


@unittest.skipUnless(shutil.which("node"), "Requires Node")
class ExportOrdering(unittest.TestCase):
    def test_export_aligns_results_after_store_round_trip(self):
        from saarang.store import encode, event
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "jobs.sqlite")
            job_id = store.file(fixture.TASK, ticket="ABC-1")
            with store.transaction() as db:
                db.execute("UPDATE jobs SET attempt=1,state='building' WHERE id=?", (job_id,))
                event(db, job_id, "building")
                build = db.execute("SELECT max(id) AS id FROM events").fetchone()["id"]
                for phase, checks in (("baseline", {"z-last": False, "a-first": True}),
                                      ("candidate", {"a-first": False, "z-last": True})):
                    for label, verdict in checks.items():
                        for passed in (None, verdict):
                            event(db, job_id, "verification check", {
                                "revision": 1, "attempt": 1, "build": build,
                                "phase": phase, "case": label, "passed": passed,
                            })
                evidence = {"before": {"exit": 1, "checks": {"z-last": False, "a-first": True}},
                            "after": {"exit": 1, "checks": {"a-first": False, "z-last": True}}}
                db.execute("UPDATE jobs SET evidence=? WHERE id=?", (encode(evidence), job_id))
            snapshot = store.snapshot()
            job = snapshot["jobs"][0]
            self.assertEqual(list(job["evidence"]["before"]["checks"]), ["a-first", "z-last"])
            document = _export_serialize(snapshot, job)
            for phase, side in (("baseline", "before"), ("candidate", "after")):
                rows = [entry for entry in document["verification_history"]
                        if entry["phase"] == phase and entry["passed"] is not None]
                self.assertEqual([entry["passed"] for entry in rows],
                                 [document["evidence"][side]["checks"][entry["position"]] for entry in rows])
            self.assertEqual(document["evidence"]["before"]["checks"], [False, True])
            self.assertNotIn("z-last", json.dumps(document))

    def test_export_preserves_postgres_microsecond_order(self):
        # Captured from Store.snapshot() and planner.trace.history() on local PostgreSQL.
        # The draft started exactly on the second and finished one microsecond later.
        snapshot = json.loads('{"jobs":[{"id":1,"ticket":"story:1499f871-3bde-4736-a0fa-744ae4a02b4a","task":"Default cart quantity\\n\\nReturn one item for a new cart. Keep the integer type.","state":"queued","revision":1,"attempt":0,"pr":null,"approval":"2ff5b03a8d1dda42484478de4f9def3aa969a236047a2e457b3bfb98720a782e","executor":"repository","repository":"owner/project","story":true,"model_limit":12,"model_calls":0,"plan":null,"evidence":null}],"events":[{"id":1,"job":1,"created":1798512715.025718,"kind":"filed","detail":{"revision":1,"task":"Default cart quantity\\n\\nReturn one item for a new cart. Keep the integer type."},"run_id":"142448b7020751d7c7973b075622577069393242ae3843d2987ad13a69daaeee","revision":1,"attempt":0,"stage":"intake","status":"accepted"}],"planner_timelines":{"1":[{"run_id":"dd96046a97a5911153ec1b5aeb2700e5f3815e0cb96dab4d497b3f13786dd978","request_id":"story:1499f871-3bde-4736-a0fa-744ae4a02b4a","revision":1,"scope":"repo","stage":"draft","agent":"planner","task_id":"time-probe","attempt":1,"id":"step:20:start","timestamp":"2026-01-01 00:00:00+00","status":"running"},{"run_id":"dd96046a97a5911153ec1b5aeb2700e5f3815e0cb96dab4d497b3f13786dd978","request_id":"story:1499f871-3bde-4736-a0fa-744ae4a02b4a","revision":1,"scope":"repo","stage":"draft","agent":"planner","task_id":"time-probe","attempt":1,"id":"step:20:end","timestamp":"2026-01-01 00:00:00.000001+00","status":"passed","reason":"complete"}]}}')
        job = snapshot["jobs"][0]
        timeline = snapshot["planner_timelines"][str(job["id"])]
        expected = [(row["status"], row["timestamp"]) for row in timeline]
        timeline.reverse()
        document = _export_serialize(snapshot, job)
        self.assertEqual([(row["status"], row["timestamp"]) for row in document["planner"]["timeline"]], expected)

    def test_export_partial_results_do_not_shift_recorded_positions(self):
        from saarang.store import encode, event
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "jobs.sqlite")
            job_id = store.file(fixture.TASK, ticket="ABC-1")
            with store.transaction() as db:
                db.execute("UPDATE jobs SET attempt=1,state='building' WHERE id=?", (job_id,))
                event(db, job_id, "building")
                build = db.execute("SELECT max(id) AS id FROM events").fetchone()["id"]
                for label, passed in (("unobserved", None), ("recorded", True)):
                    event(db, job_id, "verification check", {
                        "revision": 1, "attempt": 1, "build": build,
                        "phase": "baseline", "case": label, "passed": passed,
                    })
                db.execute("UPDATE jobs SET evidence=? WHERE id=?",
                           (encode({"before": {"checks": {"recorded": True}}}), job_id))
            snapshot = store.snapshot()
        document = _export_serialize(snapshot, snapshot["jobs"][0])
        self.assertEqual(document["evidence"]["before"]["checks"], [None, True])
        self.assertNotIn("unobserved", json.dumps(document))
