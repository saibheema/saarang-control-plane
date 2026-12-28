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

    const click = name => page.getByRole("button", {name, exact: true}).click();
    await page.goto(line.toString().trim());

    await page.getByText(/(?:Demo|Runner) · off/).waitFor();
    if (process.argv[3] === "--intake") {
      await page.getByLabel("Story title").fill("Default cart quantity");
      await page.getByLabel("Acceptance criteria").fill("Return one item for a new cart. Keep the integer type.");
      await click("Create story");
      await page.getByText("Job 1", {exact: true}).first().waitFor();
      await click("Execution");
      await page.getByText("intake · Queued").waitFor();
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
      const created = await submit("Create job", "/file");
      assert.equal(created.jobs[0].state, "queued");
      await page.getByText("Job 1", {exact: true}).first().waitFor();
      const started = await submit("On", "/power");
      assert.equal(started.mode, "on");
      await page.getByText(/(?:Demo|Runner) · on/).waitFor();
      await click("Jobs");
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
      await waitFor(page.getByText("Needs you 1"), "Plan decision");
      await page.getByRole("button", {name: "Inbox 1"}).click();
      await page.locator(".card").click();
      const approved = await submit("Approve plan", "/act");
      // The worker may already have claimed the approved job before the response arrives.
      assert.equal(approved.events.filter(event => event.job === 1 && event.kind === "approved").length, 1);
      await waitFor(page.getByRole("button", {name: "Create demo draft", exact: true}), "Candidate review");
      await submit("Create demo draft", "/act");
      await page.getByText("demo-pr/1").waitFor();
      await click("Off");
      await page.getByText(/(?:Demo|Runner) · off/).waitFor();
    }
    await click("Execution");
    const card = page.locator(".execution-job");
    await card.waitFor();
    assert.match(await card.innerText(), journal ? /merged/ : /delivery · Demo draft/);
    assert.match(await card.innerText(), /Approved/);
    if (journal) {
      await click("Benchmarks");
      await page.getByText(/1 completed \/ 1 attempted/).waitFor();
      await page.getByText(/Cost unknown/).waitFor();
      await click("Execution");
    }
    await card.click();
    await page.reload();
    await click("Jobs");
    await page.locator(".card").click();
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
        ["off", "draft", "review", "building", "approved", "design", "planning", "on", "filed"]);
      const query = "import json, sqlite3, sys; print(json.dumps(sqlite3.connect(sys.argv[1]).execute('SELECT id,kind,run_id FROM events WHERE job=1 ORDER BY id DESC').fetchall()))";
      const persisted = JSON.parse(compose ?
        execFileSync("docker", ["compose", "exec", "-T", "app", "python", "-c", query, "/data/demo.sqlite"]) :
        execFileSync(python, ["-c", query, db], {env}));
      assert.deepEqual(rows, persisted);
      assert.deepEqual(await page.locator("[data-event-id]").evaluateAll(nodes =>
        nodes.map(node => node.textContent.split("  ·  ").at(-1))),
        ["Demo draft", "Review candidate", "Building", "Ready to build", "Approve plan", "Planning", "filed"]);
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
