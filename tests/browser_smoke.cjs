const { chromium } = require("playwright");
const { spawn, execFileSync } = require("node:child_process");
const { once } = require("node:events");
const { mkdtempSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const assert = require("node:assert/strict");

const python = process.env.SAARANG_PYTHON || (process.platform === "win32" ? "python" : "python3");
const compose = process.argv[2] === "--compose";
const journal = compose ? null : process.argv[2];
const requireDrawit = Boolean(journal) && process.env.SAARANG_TEST_DRAWIT === "1";
const root = mkdtempSync(join(tmpdir(), "saarang smoke "));
const db = journal || join(root, "workflow.sqlite");
const env = { PATH: process.env.PATH, HOME: root, USERPROFILE: root, SystemRoot: process.env.SystemRoot,
              TEMP: root, TMP: root, PYTHONUTF8: "1" };
if (journal) {
  Object.assign(env, {SAARANG_PLANNER_SCOPE: "repo", SAARANG_ARTIFACT_DIR: process.env.SAARANG_ARTIFACT_DIR, SAARANG_PLANNER_DB: process.env.SAARANG_PLANNER_DB,
                      SAARANG_REPOSITORY: "owner/project"});
}

async function main() {
  const server = compose ? null : spawn(python, ["-m", "saarang", "serve", "--desktop", "--db", db], {env});
  const exit = server && once(server, "exit");

  let browser;
  try {
    const [line] = compose ? [execFileSync("docker", ["compose", "exec", "-T", "app", "python", "-m",
                                                        "saarang.quickstart", "url"])] : await Promise.race([once(server.stdout, "data"), exit.then(() => {
      throw new Error("Saarang failed to start");
    })]);
    browser = await chromium.launch();
    const page = await browser.newPage();
    page.setDefaultTimeout(20000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));

    const click = name => page.getByRole("button", {name, exact: true})
      .or(page.getByRole("tab", {name, exact: true}))
      .or(page.getByRole("radio", {name, exact: true})).first().click();
    let plannerDashboard;
    if (requireDrawit) {
      page.on("response", response => {
        const path = new URL(response.url()).pathname;
        if (response.ok() && (path === "/snapshot" || path === "/runs/dashboard")) {
          plannerDashboard = response.json().then(body =>
            path === "/snapshot" ? body.runs_dashboard : body).catch(() => null);
        }
      });
    }
    await page.goto(line.toString().trim());

    await page.getByText(/Engine · Idle/).waitFor();
    assert.equal(await page.getByRole("button", {name: "Runs", exact: true}).count(), 0);
    await page.getByRole("button", {name: "Pipelines", exact: true}).waitFor();
    if (process.argv[3] === "--intake") {
      await page.getByLabel("Story title").fill("Default cart quantity");
      await page.getByLabel("Acceptance criteria").fill("Return one item for a new cart. Keep the integer type.");
      await click("Create story");
      await page.getByText("Run #1", {exact: true}).first().waitFor();
      await click("Pipelines");
      await page.getByText("Default cart quantity").waitFor();
      assert.deepEqual(errors, []);
      console.log("Story submitted through browser");
      return;
    }
    if (!journal) {
      const submit = async (name, endpoint) => {
        const pending = page.waitForResponse(res => res.url().endsWith(endpoint) && res.request().method() === "POST");
        await click(name);
        const response = await pending;
        assert.ok(response.ok(), endpoint + " returned " + response.status());
        return response.json();
      };
      await click("Use sample task");
      const created = await submit("Create run", "/file");
      assert.equal(created.jobs[0].state, "queued");
      await page.getByText("Run #1", {exact: true}).first().waitFor();
      const started = await submit("Start", "/power");
      assert.equal(started.mode, "on");
      await page.getByText(/Engine · Active/).waitFor();
      const waitFor = async (locator, stage) => {
        try {
          await locator.waitFor();
        } catch {
          const status = await page.evaluate(async () => {
            const res = await fetch("/snapshot", {
              headers: {Authorization: "Bearer " + sessionStorage.getItem("session")}
            });
            const body = await res.json();
            return {mode: body.mode, jobs: body.jobs?.map(j => j.state), fault: body.fault,
                    events: body.events?.map(e => e.kind),
                    failure: body.events?.find(e => e.kind === "failed")?.detail?.error,
                    error: document.querySelector("#error").hidden ? null : document.querySelector("#error").textContent};
          });
          throw new Error(stage + " · " + JSON.stringify(status));
        }
      };
      await waitFor(page.getByRole("button", {name: "Approvals 1", exact: true}), "Plan decision");
      await page.getByRole("button", {name: "Approvals 1"}).click();
      await page.locator(".card").click();
      const approved = await submit("Approve plan", "/act");
      // The worker may already have claimed the approved job before the response arrives.
      assert.equal(approved.events.filter(event => event.job === 1 && event.kind === "approved").length, 1);
      await waitFor(page.getByRole("button", {name: "Record draft", exact: true}), "Candidate review");
      await submit("Record draft", "/act");
      await page.getByText("demo-pr/1").waitFor();
      await click("Stop");
      await page.getByText(/Engine · Idle/).waitFor();
    }
    const requirement = "\n  \n  Short story title  \n\nPreserve <strong>literal text</strong>.";
    if (!journal) {
      // Exercise planner-supplied whitespace that normal story intake trims away.
      await page.route("**/runs/dashboard?*", async route => {
        const response = await route.fetch();
        const dashboard = await response.json();
        dashboard.runs[0].task = requirement;
        await route.fulfill({response, json: dashboard});
      });
    }
    await click("Pipelines");
    const runRow = page.locator("table.runs-table tbody tr").first();
    await runRow.waitFor();
    if (!journal) {
      assert.equal(await runRow.locator(".run-task-cell").innerText(), "Short story title");
      const info = runRow.getByRole("button", {name: "View full requirement for Run #1"});
      const dialog = page.getByRole("dialog", {name: "Full requirement · Run #1"});
      await info.press("Enter");
      await dialog.waitFor();
      const content = dialog.getByRole("region", {name: "Full requirement text"});
      assert.equal(await content.textContent(), requirement);
      assert.equal(await content.locator("strong").count(), 0);
      await page.keyboard.press("Escape");
      await dialog.waitFor({state: "hidden"});
      assert.ok(await info.evaluate(button => button === document.activeElement));
      await info.click();
      await dialog.getByRole("button", {name: "Close", exact: true}).click();
      await dialog.waitFor({state: "hidden"});
      assert.ok(await runRow.isVisible());
    }
    let selectedRunId;
    if (requireDrawit) {
      selectedRunId = (await runRow.innerText()).match(/Run #(\d+)/)?.[1];
      assert.ok(selectedRunId, "Missing selected run ID");
    }
    await runRow.click();
    await page.locator(".adlc-stepper").waitFor();
    await page.locator(".checklist-matrix-table").waitFor();
    await click("Agent Work");
    await page.locator(".agent-work .work-table").waitFor();
    if (journal) {
      const writer = page.locator(".agent-work details").filter({hasText: "Writer · Implementer"});
      if (!await writer.evaluate(element => element.open)) {
        await writer.locator("summary").click();
      }
      await page.locator(".work-case").first().waitFor();
    }
    if (!journal) {
      const qa = page.locator(".work-table tbody tr");
      assert.equal(await qa.count(), 5);
      assert.equal(await qa.locator("td:last-child").filter({hasText: "Verified"}).count(), 5);
      assert.ok(await qa.locator("td:nth-child(2)").filter({hasText: "Failed"}).count() > 0);
    }
    await click("Hawkeye");
    await page.getByRole("link", {name: /Open Hawkeye repository/}).waitFor();
    await click("Drawit");
    const currentSelector = 'section[aria-label="Current review diagrams"]:visible';
    const previousSelector = 'section[aria-label="Diagram history"]:visible, '
      + 'section[aria-label="Previous pending reviews"]:visible';
    const missingText = /diagram (?:has )?not (?:been )?generated(?: yet)?/i;
    const pendingText = /^Diagram validation pending\.$/i;
    const currentSections = page.locator(currentSelector);
    await currentSections.first().waitFor({state: "visible"});
    const taskSections = page.locator("[data-drawit-task]:visible");
    const scopes = await taskSections.count() ? await taskSections.all() : [page.locator(".work-preview:visible")];
    let selectedRun;
    if (requireDrawit) {
      const dashboard = await plannerDashboard;
      assert.ok(dashboard?.runs?.length, "Missing planner dashboard response");
      selectedRun = dashboard.runs.find(run => String(run.job_id) === selectedRunId);
      assert.equal(selectedRun?.source, "planner", "Selected planner run missing from dashboard");
      assert.ok(selectedRun.drawit?.tasks?.length, "Missing selected run Drawit projection");
      assert.deepEqual(await taskSections.evaluateAll(nodes => nodes.map(node => node.dataset.drawitTask)),
        selectedRun.drawit.tasks.map(group => group.task));
    }
    const checkImage = async image => {
      assert.match(await image.getAttribute("alt") || "", /drawit|diagram/i);
      const svg = await image.evaluate(async node => {
        if (!(node instanceof HTMLImageElement)) return null;
        await node.decode();
        const bounds = node.getBoundingClientRect();
        if (!node.complete || node.naturalWidth <= 0 || node.naturalHeight <= 0
            || bounds.width <= 0 || bounds.height <= 0) return null;
        const source = node.currentSrc;
        if (!source.startsWith("data:image/svg+xml;charset=utf-8,")) return null;
        return decodeURIComponent(source.slice(source.indexOf(",") + 1));
      });
      assert.ok(svg, "Missing decoded SVG source");
      return svg;
    };
    function* objects(value) {
      if (!value || typeof value !== "object") return;
      if (!Array.isArray(value)) yield value;
      for (const child of Object.values(value)) yield* objects(child);
    }
    const checkReview = view => {
        const query = `
import json, os, sys
import psycopg

run_id, task, review_id = sys.argv[1:]
with psycopg.connect(os.environ["SAARANG_PLANNER_DB"]) as db:
    row = db.execute(
        "SELECT details FROM planner_steps WHERE run_id=%s AND task_id=%s "
        "AND id=%s AND step='review'",
        (run_id, task, int(review_id)),
    ).fetchone()
print(json.dumps(row[0]))
`;
      assert.match(view.diff_digest, /^[a-f0-9]{64}$/);
      const review = JSON.parse(execFileSync(python,
        ["-c", query, String(view.run_id), view.task, String(view.review_id)], {env}));
      assert.equal(review.candidate, view.candidate);
      assert.equal(view.reviewer, review.model);
      const pending = [...objects(review)].filter(item => item.status === "pending"
        && item.run_id === String(view.run_id) && item.candidate === view.candidate
        && item.reviewer === review.model && item.evidence === view.evidence);
      assert.equal(pending.length, 1, "Expected one matching reviewer diagram");
      assert.equal(view.diff_digest, pending[0].diff_digest);
    };
    let checkedImages = 0;
    let checkedPending = 0;
    const verifiedCurrent = [];
    for (const [index, scope] of scopes.entries()) {
      const group = selectedRun?.drawit.tasks[index];
      const current = scope.locator(currentSelector);
      const previous = scope.locator(previousSelector);
      assert.equal(await current.count(), 1);
      assert.equal(await scope.locator("script, iframe, object, embed, svg, [srcdoc], [onload], [onerror]").count(), 0);
      assert.doesNotMatch(await scope.innerText(), /<(?:script|html|iframe|svg)\b/i);
      const missing = current.getByRole("status").filter({hasText: missingText});
      const currentReviews = current.locator("article:visible");
      const previousReviews = previous.locator("article:visible");
      assert.equal(await missing.count(), await currentReviews.count() ? 0 : 1);
      assert.equal(await previous.getByRole("status").filter({hasText: missingText}).count(), 0);
      if (!journal) {
        assert.equal(await missing.count(), 1);
        assert.equal(await scope.locator("img:visible").count(), 0);
      }
      let scopedImages = 0;
      for (const [reviews, historical] of [[currentReviews, false], [previousReviews, true]]) {
        const expected = group ? (historical ? [...(group.history || [])] : [group.current].filter(Boolean)) : [];
        if (group) assert.equal(await reviews.count(), expected.length);
        for (const article of await reviews.all()) {
          const heading = await article.locator("h4").innerText();
          assert.match(heading, historical ? /^Previous review · / : /^(?:Latest review|Earlier review of this candidate) · /);
          const images = article.locator("img:visible");
          const pending = article.getByRole("status").filter({hasText: pendingText});
          const failed = article.getByRole("status").filter({hasText: /Diagram generation failed\./i});
          const imageCount = await images.count();
          const pendingCount = await pending.count();
          const failedCount = await failed.count();
          assert.equal(imageCount + pendingCount + failedCount, 1, "Expected one review outcome");
          const status = imageCount ? "ready" : pendingCount ? "pending" : "failed";
          const svg = imageCount ? await checkImage(images) : null;
          scopedImages += imageCount;
          checkedImages += imageCount;
          if (!group) continue;
          const candidate = await article.locator("p > code").first().innerText();
          const reviewer = await article.getByText(/^Reviewer · /).innerText();
          const match = expected.findIndex(item => item.status === status
            && item.run_id === selectedRun.run_id && item.revision === selectedRun.revision
            && item.task === group.task && item.candidate === candidate && item.reviewer
            && reviewer === `Reviewer · ${item.reviewer}`
            && heading.endsWith(` · Revision ${item.revision} · Attempt ${item.attempt}`)
            && (status !== "ready" || item.svg === svg));
          assert.notEqual(match, -1, "Review must match its selected planner task and section");
          const [view] = expected.splice(match, 1);
          assert.ok(Number.isSafeInteger(view.review_id) && view.review_id > 0);
          assert.equal(view.evidence, `review:${view.review_id}`);
          if (status === "ready" || status === "pending") checkReview(view);
          if (status === "ready" && !historical) verifiedCurrent.push(view);
          if (status === "pending") checkedPending += 1;
        }
        assert.equal(expected.length, 0, "Missing projected review");
      }
      assert.equal(await scope.locator("img:visible").count(), scopedImages);
    }
    assert.equal(await page.locator(".work-preview img:visible").count(), checkedImages);
    if (requireDrawit) {
      const projected = selectedRun.drawit.tasks.flatMap(group =>
        [group.current, ...(group.history || [])].filter(Boolean));
      assert.equal(checkedImages, projected.filter(item => item.status === "ready").length);
      assert.equal(checkedPending, projected.filter(item => item.status === "pending").length);
      assert.ok(verifiedCurrent.length, "Expected a verified current Planner diagram");
      assert.equal(verifiedCurrent.length,
        selectedRun.drawit.tasks.filter(group => group.current?.status === "ready").length);

      // Only reuse SVGs independently published from persisted QA evidence for this run.
      const query = `
import json
import os
import sys

import psycopg

from planner.test_drawit import objects
from saarang import drawit

run_id = sys.argv[1]
with psycopg.connect(os.environ["SAARANG_PLANNER_DB"]) as db:
    rows = db.execute(
        "SELECT details FROM planner_steps WHERE run_id=%s AND step <> 'review'",
        (run_id,),
    ).fetchall()
records = []
for (details,) in rows:
    for item in objects(details):
        if item.get("status") != "ready" or item.get("run_id") != run_id or "svg" not in item:
            continue
        public = drawit.public(item)
        if public and public.get("status") == "ready":
            records.append(public)
print(json.dumps(records))
`;
      const qa = JSON.parse(execFileSync(python, ["-c", query, selectedRun.run_id],
        {env, maxBuffer: 16 * 1024 * 1024}));
      for (const view of verifiedCurrent) {
        assert.ok(qa.some(record => record.svg === view.svg && record.candidate === view.candidate
          && record.reviewer === view.reviewer && record.diff_digest === view.diff_digest
          && record.evidence === view.evidence && record.run_id === selectedRun.run_id),
        "Current diagram must match persisted QA evidence");
      }

      // Browser-only fixture. Keep the real run identity and verified SVG bytes intact.
      const ready = verifiedCurrent[0];
      const prior = verifiedCurrent.find(view => view.svg !== ready.svg) || ready;
      const fixtureReview = (source, task, id, attempt, candidate, reviewer) => ({
        ...source, task, review_id: id, evidence: `review:${id}`, attempt, candidate, reviewer,
      });
      const latest = fixtureReview(ready, "fixture-ready", 91001, 3, "a".repeat(64), "fixture-reviewer-ready");
      const earlier = fixtureReview(prior, "fixture-missing", 91002, 1, "b".repeat(64), "fixture-reviewer-prior");
      const waiting = fixtureReview(ready, "fixture-pending", 91003, 2, "c".repeat(64), "fixture-reviewer-pending");
      waiting.status = "pending";
      delete waiting.svg;
      const tasks = [
        {task: latest.task, current: latest, history: []},
        {task: earlier.task, current: null, history: [earlier]},
        {task: waiting.task, current: waiting, history: []},
      ];
      const endpoints = url => url.pathname === "/snapshot" || url.pathname === "/runs/dashboard";
      let fixtureResponses = 0;
      let jobAttempt;
      const fixtureRoute = async route => {
        const response = await route.fetch();
        if (!response.ok()) return route.fulfill({response});
        const body = await response.json();
        const snapshot = new URL(route.request().url()).pathname === "/snapshot";
        const dashboard = snapshot ? body.runs_dashboard : body;
        if (snapshot) {
          const job = body.jobs.find(item => item.id === selectedRun.job_id && item.revision === selectedRun.revision);
          if (job) jobAttempt = job.attempt;
        }
        const run = dashboard?.runs?.find(item => item.source === "planner"
          && item.job_id === selectedRun.job_id && item.run_id === selectedRun.run_id
          && item.revision === selectedRun.revision && item.ticket === selectedRun.ticket
          && item.repository === selectedRun.repository);
        if (run) {
          run.drawit = {...run.drawit, tasks};
          fixtureResponses += 1;
        }
        await route.fulfill({response, json: body});
      };
      await page.route(endpoints, fixtureRoute);
      try {
        await page.reload();
        await click("Pipelines");
        const fixtureRow = page.locator("table.runs-table tbody tr").filter({
          has: page.getByText(`Run #${selectedRunId}`, {exact: true}),
        });
        await fixtureRow.click();
        await page.locator(".checklist-matrix-table").waitFor();
        await click("Drawit");
        await taskSections.nth(2).waitFor();
        assert.ok(fixtureResponses > 0, "Missing isolated Planner fixture response");
        assert.ok(Number.isSafeInteger(jobAttempt));
        assert.deepEqual(await taskSections.evaluateAll(nodes => nodes.map(node => node.dataset.drawitTask)),
          tasks.map(group => group.task));
        const visibleLabel = async (locator, text) => {
          assert.equal(await locator.count(), 1);
          assert.ok(await locator.isVisible(), `Hidden label ${text}`);
          assert.equal(await locator.innerText(), text);
        };
        for (const [index, group] of tasks.entries()) {
          const scope = taskSections.nth(index);
          const current = scope.locator(currentSelector);
          const previous = scope.locator(previousSelector);
          const view = group.current || group.history[0];
          const historical = !group.current;
          const pending = view.status === "pending";
          await visibleLabel(scope.locator(":scope > h3"), group.task);
          assert.equal(await current.count(), 1);
          assert.equal(await previous.count(), historical ? 1 : 0);
          await visibleLabel(current.locator(":scope > h4"),
            `Current · Revision ${selectedRun.revision} · Attempt ${group.current?.attempt ?? jobAttempt}`);
          assert.equal(await current.locator("article:visible").count(), historical ? 0 : 1);
          assert.equal(await previous.locator("article:visible").count(), historical ? 1 : 0);
          assert.equal(await scope.locator("article:visible").count(), 1);
          assert.equal(await scope.locator("img:visible").count(), pending ? 0 : 1);
          assert.equal(await current.locator("img:visible").count(), historical || pending ? 0 : 1);
          assert.equal(await previous.locator("img:visible").count(), historical ? 1 : 0);
          assert.equal(await scope.getByRole("status").count(), historical || pending ? 1 : 0);
          assert.equal(await scope.getByRole("status").filter({hasText: missingText}).count(), historical ? 1 : 0);
          assert.equal(await scope.getByRole("status").filter({hasText: pendingText}).count(), pending ? 1 : 0);
          assert.equal(await previous.getByRole("status").count(), 0);
          if (historical) {
            await visibleLabel(current.getByRole("status"), "Diagram not generated for the current revision and attempt.");
            await visibleLabel(previous.locator(":scope > h3"), "History");
            assert.equal(await previous.getAttribute("aria-label"), "Diagram history");
            assert.equal(await current.locator("code:visible").count(), 0);
          }
          const article = (historical ? previous : current).locator("article:visible");
          const label = historical ? "Previous review" : "Latest review";
          await visibleLabel(article.locator("h4"), `${label} · Revision ${view.revision} · Attempt ${view.attempt}`);
          await visibleLabel(article.getByText(/^Reviewer · /), `Reviewer · ${view.reviewer}`);
          await visibleLabel(article.locator("p > code"), view.candidate);
          await visibleLabel(article.getByText(/^Candidate digest · /), `Candidate digest · ${view.candidate}`);
          if (pending) {
            await visibleLabel(article.getByRole("status"), "Diagram validation pending.");
          } else {
            const image = article.locator("img:visible");
            assert.equal(await checkImage(image), view.svg);
            assert.equal(await image.getAttribute("alt"),
              `Drawit review diagram for revision ${view.revision}, attempt ${view.attempt}`);
          }
          const text = await scope.innerText();
          for (const other of [latest, earlier, waiting]) {
            if (other === view) continue;
            for (const value of [other.task, other.candidate, other.reviewer]) {
              assert.ok(!text.includes(value), `Unexpected ${other.task} content in ${group.task}`);
            }
          }
        }
        assert.equal(await currentSections.count(), 3);
        assert.equal(await page.locator(previousSelector).count(), 1);
        assert.equal(await page.locator(".work-preview img:visible").count(), 2);
        assert.equal(await page.locator(".work-preview article:visible").count(), 3);
        assert.equal(await page.locator(".work-preview").getByRole("status").count(), 2);
      } finally {
        await page.unroute(endpoints, fixtureRoute);
        await page.reload();
      }
    }
    await click("Configurables");
    await page.getByText(/Role-based access matrix pending/).waitFor();
    await click("New skill");
    const skill = page.getByLabel("Skill definition (YAML)");
    assert.match(await skill.inputValue(), /^name: acceptance-edge-cases\ninstructions: \|-/);
    await skill.fill("name: bad/name\ninstructions: |-\n  Check a boundary.");
    await click("Create skill");
    await page.getByText(/Use a name followed by instructions/).waitFor();
    await click("Restore example");
    await click("Create skill");
    await page.getByText(/acceptance-edge-cases saved to the catalog/).waitFor();
    await page.reload();
    await click("Pipelines");
    await runRow.click();
    await click("Timeline");
    const snapshot = await page.evaluate(async () => (await fetch("/snapshot", {
      headers: {Authorization: "Bearer " + sessionStorage.getItem("session")}
    })).json());
    assert.equal(snapshot.coding_provider, "codex");
    const rows = await page.locator("[data-event-id]").evaluateAll(nodes =>
      nodes.map(node => [Number(node.dataset.eventId), node.dataset.kind, node.dataset.runId]));
    const events = snapshot.events.filter(e => e.job === 1);
    assert.deepEqual(rows, events.map(e => [e.id, e.kind, e.run_id]));
    if (journal) {
      const trace = JSON.parse(execFileSync(python, ["-m", "planner", "trace", "repo", "1", "--db", db], {env}));
      assert.ok(trace.timeline.length);
      const shown = await page.locator("[data-trace-id]").evaluateAll(nodes =>
        nodes.map(node => [node.dataset.traceId, node.dataset.runId, node.textContent.split("  ·  ").slice(1)]));
      assert.deepEqual(shown, trace.timeline.reverse().map(e => [e.id, e.run_id,
        [e.stage, e.task_id, e.attempt && "Attempt " + e.attempt, e.status].filter(Boolean)]));
    } else {
      assert.deepEqual(snapshot.events.map(e => e.kind),
        ["configuration_changed", "off", "draft", "review", "building", "approved", "design", "planning", "on", "filed"]);
      const query = "import json, sqlite3, sys; print(json.dumps(sqlite3.connect(sys.argv[1]).execute('SELECT id,kind,run_id FROM events WHERE job=1 ORDER BY id DESC').fetchall()))";
      const persisted = JSON.parse(compose ?
        execFileSync("docker", ["compose", "exec", "-T", "app", "python", "-c", query, "/data/demo.sqlite"]) :
        execFileSync(python, ["-c", query, db], {env}));
      assert.deepEqual(rows, persisted);
      assert.deepEqual(await page.locator("[data-event-id]").evaluateAll(nodes =>
        nodes.map(node => node.dataset.kind)),
        ["draft", "review", "building", "approved", "design", "planning", "filed"]);
    }
    assert.deepEqual(errors, []);
    console.log(journal ? "Planner timeline matched CLI" : "Browser workflow matched SQLite");
  } finally {
    if (browser) await browser.close();
    if (server) server.stdin.end();
    await exit;
    rmSync(root, {recursive: true, force: true});
  }
}
main().catch(error => { console.error(error.message); process.exitCode = 1; });
