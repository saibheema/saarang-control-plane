const { chromium } = require("playwright");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const { mkdtempSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const assert = require("node:assert/strict");

async function testReconnect(browser, url) {
  const page = await browser.newPage();
  page.setDefaultTimeout(6000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const click = name => page.getByRole("button", {name, exact: true}).click();
  await page.addInitScript(() => {
    const fetchOriginal = window.fetch;
    const digest = crypto.subtle.digest.bind(crypto.subtle);
    window.writes = [];
    crypto.subtle.digest = async (...args) => {
      if (window.delayHash) {
        window.delayHash = false;
        await new Promise(resolve => window.resume = resolve);
      }
      return digest(...args);
    };
    window.fetch = async (path, options) => {
      if (path === "/snapshot") {
        if (window.holdCIRecovery) {
          window.holdCIRecovery = false;
          await new Promise(resolve => window.resumeCI = resolve);
        }
        if (window.failRefresh) {
          window.failRefresh = false;
          return Response.json({error: "Unavailable"}, {status: 503});
        }
        if (window.holdPoll) {
          window.holdPoll = false;
          await new Promise(resolve => window.releasePoll = resolve);
          return new Response(null, {status: 403});
        }
        if (window.expired) {
          window.expired = false;
          return new Response(null, {status: 403});
        }
        const snapshot = await (await fetchOriginal(path, options)).json();
        if (window.review) Object.assign(snapshot, window.review);
        return Response.json({...snapshot, factory: true, desktop: false});
      }
      if (path === "/linear/preview") {
        await new Promise(resolve => window.resume = resolve);
        return new Response(null, {status: 403});
      }
      if (path === "/story/patch") {
        return Response.json({patch: "--- a/one.py\n+++ b/one.py\n@@ -1 +1 @@\n-a\n+b\n"});
      }
      if (path === "/linear/recover") {
        window.review.pending_creations = [];
        if (window.failRecovery) window.failRefresh = true;
        return Response.json({snapshot: window.review, job: 1});
      }
      if (path === "/power") {
        return Response.json({...data, factory: true, mode: "on"});
      }
      if (path === "/act" && JSON.parse(options.body).action === "revise") {
        await new Promise(resolve => window.finishRevision = resolve);
        return Response.json({...window.review, factory: true});
      }
      if (path === "/act" && JSON.parse(options.body).action === "refresh_ci") {
        if (window.delayCI) {
          await new Promise(resolve => window.releaseCI = resolve);
          window.review.jobs[0].ci = {status: "unconfirmed"};
          window.review.jobs[0].approval = "rotated";
          window.holdCIRecovery = true;
          return Response.json({error: "CI unavailable"}, {status: 409});
        }
        if (JSON.parse(options.body).approval !== "rotated") return Response.json({error: "Stale"}, {status: 409});
        const job = window.review.jobs[0];
        job.ci = {head: "b".repeat(40), status: "failed", checked_at: 1234567890,
          results: [{name: "build", app: 7, result: "failed"}]};
        return Response.json({...window.review, factory: true});
      }
      if (path === "/linear/comment" || path === "/linear/comment/check") {
        window.writes.push(path);
        const comment = window.review.jobs[0].comment;
        if (path === "/linear/comment") {
          comment.id = "reserved-id";
          return Response.json({error: "Lost response"}, {status: 502});
        }
        comment.confirmed = true;
        return Response.json({...window.review, factory: true});
      }
      window.writes.push(path);
      return Response.json({}, {status: 400});
    };
  });
  await page.goto(url);
  const token = new URL(url).hash.slice(1);
  for (const action of ["Preview issues", "Create story", "Create Linear issue"]) {
    await page.getByText("Factory · off").waitFor();
    const story = action === "Create story";
    await click(story ? "Home" : "Linear");
    if (action !== "Preview issues") {
      if (!story) await page.getByText("New Linear issue").click();
      await page.getByLabel(story ? "Story title" : "Issue title").fill("Retry");
      await page.getByLabel("Acceptance criteria").fill("Preserve session");
      await page.evaluate(() => window.delayHash = true);
    }
    const button = await page.getByRole("button", {name: action, exact: true}).elementHandle();
    await button.click();
    await page.waitForFunction(() => window.resume);
    if (action === "Preview issues") {
      await page.evaluate(() => window.holdPoll = true);
      await page.waitForFunction(() => window.releasePoll);
      await page.evaluate(() => window.resume());
    } else {
      await page.evaluate(() => window.expired = true);
    }
    await page.getByLabel("Factory access token").fill(token);
    assert.equal(await page.locator("#title").textContent(), "Home");
    assert.equal(await page.locator("#count").textContent(), "");
    assert.equal(await page.locator('nav [aria-current="page"]').count(), 0);
    assert.equal(await page.locator("[data-power][aria-pressed=true]").count(), 0);
    await click("Connect");
    await page.getByText("Factory · off").waitFor();
    if (action === "Preview issues") {
      await click("On");
      await page.getByText("Factory · on").waitFor();
    }
    await page.evaluate(() => {
      if (window.releasePoll) {
        window.releasePoll();
        delete window.releasePoll;
      } else {
        window.resume();
      }
      delete window.resume;
    });
    await page.waitForFunction(previous => !previous.disabled, button);
    if (action === "Preview issues") await page.getByText("Factory · off").waitFor();
    assert.equal(await page.locator("#status").textContent(), "Factory · off");
    assert.deepEqual(await page.evaluate(() => window.writes), []);
  }
  await page.evaluate(() => {
    const plan = {
      change: "Validate run identity", checks: ["Check mismatch"], question: "Add a malformed response case",
      usage: {input_tokens: 10, output_tokens: 1},
      assessment: {passed: false, critic: "Missing case", judge: "Add a malformed response case",
                   usage: [{input_tokens: 20, output_tokens: 2}, {input_tokens: 30, output_tokens: 3}]}
    };
    window.review = {
      jobs: [{id: 1, task: "Validate evidence", state: "blocked", story: true, repository: "owner/project", plan}],
      events: [{job: 1, kind: "blocked", detail: plan}, {job: 1, kind: "failed", detail: {usage: [
        {input_tokens: 40, output_tokens: 4}]}}]
    };
  });
  await click("Jobs");
  await page.locator(".card").click();
  await page.getByText("Critic · Missing case").waitFor();
  await page.getByText("Judge · Blocked · Add a malformed response case").waitFor();
  assert.equal(await page.getByRole("button", {name: "Approve plan"}).count(), 0);
  await click("System");
  await click("Spend");
  await page.getByText("Job 1 · 100 input tokens · 10 output tokens · Unpriced").waitFor();
  await page.evaluate(() => {
    const job = window.review.jobs[0];
    job.state = "complete";
    job.plan = {...job.plan, commit: "a".repeat(40), files: ["one.py"], scope: ["one.py"],
                expected_checks: ["sample"], branch: "main", test_command: "python3 one.py"};
  });
  await click("Jobs");
  await page.locator(".card").click();
  const download = page.waitForEvent("download");
  await click("Download patch");
  assert.equal((await download).suggestedFilename(), "saarang-1-aaaaaaaaaaaa.patch");
  await page.evaluate(() => window.webkit = {messageHandlers: {savePatch: {postMessage: data => window.saved = data}}});
  await click("Download patch");
  await page.waitForFunction(() => window.saved);
  assert.equal(await page.evaluate(() => window.saved.patch), "--- a/one.py\n+++ b/one.py\n@@ -1 +1 @@\n-a\n+b\n");
  await page.evaluate(() => {
    const job = window.review.jobs[0];
    job.story = false;
    job.state = "draft";
    job.linear = {identifier: "TEST-1", url: "https://linear.app/test/issue/TEST-1"};
    job.comment = {body: "Candidate passed 1 of 1 checks.", approval: "preview"};
    Object.assign(window.review, {mode: "on", publishing_enabled: true, linear_comments: true});
  });
  await page.getByText("Linear verification summary").click();
  await page.getByText("Candidate passed 1 of 1 checks.").waitFor();
  await click("Post to TEST-1");
  await page.getByText("Awaiting confirmation · reserved-id").waitFor();
  assert.equal(await page.getByRole("button", {name: "Post to TEST-1"}).count(), 0);
  await click("Check comment");
  await page.getByText("Posted to TEST-1").waitFor();
  assert.deepEqual(await page.evaluate(() => window.writes), ["/linear/comment", "/linear/comment/check"]);
  await page.evaluate(() => {
    window.review.ci_enabled = true;
    window.delayCI = true;
    Object.assign(window.review.jobs[0], {pr: "https://github.com/owner/project/pull/1", pr_status: "draft", ci_available: true,
      ci: {status: "passed", head: "b".repeat(40), checked_at: 1234567890, results: []}});
  });
  await page.getByText("GitHub CI · passed").waitFor();
  await click("Check GitHub CI");
  await page.waitForFunction(() => window.releaseCI);
  await page.getByText("GitHub CI · Checking…").waitFor();
  assert.equal(await page.getByRole("button", {name: "Check GitHub CI"}).isDisabled(), true);
  await page.evaluate(() => { window.delayCI = false; window.releaseCI(); });
  await page.waitForFunction(() => window.resumeCI);
  assert.equal(await page.getByRole("button", {name: "Check GitHub CI"}).isDisabled(), true);
  await page.evaluate(() => window.resumeCI());
  await page.getByText("GitHub CI · unconfirmed").waitFor();
  await click("Check GitHub CI");
  await page.getByText("GitHub CI · failed").waitFor();
  await page.getByText("App 7 · build · failed").waitFor();
  await click("Jobs");
  await page.getByText("Needs you 1").waitFor();
  await page.getByText("CI failed", {exact: true}).waitFor();
  await page.evaluate(() => {
    const job = window.review.jobs[0];
    job.state = "building";
    delete job.ci;
    window.review.pending_creations = ["recoverable"];
    const check = build => ({job: 1, kind: "verification check", detail: {
      phase: "baseline", case: "labels", passed: null, build
    }});
    window.review.events = [check(4), {job: 1, kind: "building", id: 4},
      {job: 1, kind: "interrupted"}, check(1), {job: 1, kind: "building", id: 1}];
  });
  await click("Linear");
  await click("Check issue recoverable");
  await page.getByText(/Baseline · labels · Started · Build 4/).waitFor();
  await page.getByText(/Baseline · labels · Interrupted · Build 1/).waitFor();
  await page.evaluate(() => {
    window.review.jobs[0].state = "interrupted";
    window.review.events.unshift({job: 1, kind: "interrupted"});
  });
  await page.getByText(/Baseline · labels · Interrupted · Build 4/).waitFor();
  await page.evaluate(() => {
    window.review.pending_creations = ["lost-response"];
    window.failRecovery = true;
  });
  await click("Linear");
  await click("Check issue lost-response");
  const guidance = page.locator("#view [role=status]").filter({hasText: "Open Jobs to check the Linear update."});
  await guidance.waitFor();
  await page.getByText("Factory · on").waitFor();
  assert.equal(await page.getByRole("button", {name: "Check issue lost-response"}).count(), 0);
  assert.equal(await guidance.isVisible(), true);
  await page.evaluate(() => {
    window.review.jobs = ["First task", "Second task"].map((task, index) => ({
      id: index + 1, task, state: "design", approval: "original", revision: 1
    }));
  });
  await click("Jobs");
  await page.locator(".card").filter({hasText: "First task"}).click();
  await page.getByText("Revise task and replan").click();
  await page.getByLabel("Revised task").fill("First draft");
  await click("Submit revision");
  await page.waitForFunction(() => window.finishRevision);
  await click("Jobs");
  await page.locator(".card").filter({hasText: "Second task"}).click();
  await page.getByText("Revise task and replan").click();
  await page.getByLabel("Revised task").fill("Second draft");
  await page.evaluate(() => {
    window.review.jobs[1].approval = "changed";
    window.finishRevision();
  });
  await page.getByText("This job changed. Check the new task before revising.").waitFor();
  assert.equal(await page.getByLabel("Revised task").inputValue(), "Second draft");
  assert.equal(await page.getByRole("button", {name: "Submit revision"}).isDisabled(), true);
  await click("Load current task");
  assert.equal(await page.getByLabel("Revised task").inputValue(), "Second task");
  await page.getByText("Revise task and replan").click();
  await page.getByLabel("Revised task").fill("Private revision");
  await page.evaluate(() => window.expired = true);
  await page.getByLabel("Factory access token").waitFor();
  assert.equal(await page.evaluate(() => revisionDraft), null);
  await page.getByLabel("Factory access token").fill(token);
  await click("Connect");
  await page.getByText("Factory · on").waitFor();
  await click("Jobs");
  await page.getByRole("searchbox").fill("private search");
  await page.evaluate(() => window.expired = true);
  await page.getByLabel("Factory access token").waitFor();
  assert.equal(await page.getByRole("searchbox").inputValue(), "");
  assert.equal(await page.locator("#count").textContent(), "");
  assert.deepEqual(errors, []);
  await page.close();
}

async function main() {
  const root = mkdtempSync(join(tmpdir(), "saarang-ui-"));
  const host = `
from pathlib import Path
from unittest.mock import patch
from saarang import linear, server
import sys
issue = {"id": "alpha", "team": {"id": "11111111-1111-4111-8111-111111111111"}, "identifier": "TEST-1", "title": "Fix labels",
         "description": "<b>Untrusted text</b>", "url": "https://linear.app/test/issue/TEST-1",
         "updatedAt": "2026-12-01T12:00:00Z", "archivedAt": None,
         "state": {"type": "unstarted", "id": "22222222-2222-4222-8222-222222222222"},
         "labels": {"nodes": [{"name": "saarang", "id": "33333333-3333-4333-8333-333333333333"}], "pageInfo": {"hasNextPage": False}}}
response = {"data": {"team": {"id": "11111111-1111-4111-8111-111111111111", "issues": {
    "nodes": [issue], "pageInfo": {"hasNextPage": False}}}}}
def fetch(team, after, key, timeout, issue_id):
    return {"data": {"issue": issue}} if issue_id else response
def create(team, uid, title, description, authorize):
    authorize()
    return linear.parse_ticket(dict(issue, id=uid, identifier="TEST-2", title=title, description=description,
                                    url="https://linear.app/test/issue/TEST-2"), team)
with patch.object(server.project, "github", return_value={"full_name":"owner/project","archived":False,"default_branch":"main"}), \
        patch.object(linear, "write_issue", create), patch.object(linear, "fetch", fetch), \
        patch.object(linear, "api_key", return_value="test-key"), \
        patch.object(linear, "run_preview", linear.read_issues):
    server.serve(Path(sys.argv[1]), desktop=True)
`;
  const server = spawn(process.env.SAARANG_PYTHON || (process.platform === "win32" ? "python" : "python3"), ["-c", host, join(root, "demo.sqlite")],
                       {env: {...process.env, SAARANG_REPOSITORY: "owner/project",
                              SAARANG_LINEAR_WRITE: "1",
                              LINEAR_STATE_ID: "22222222-2222-4222-8222-222222222222",
                              LINEAR_LABEL_ID: "33333333-3333-4333-8333-333333333333",
                              LINEAR_TEAM_ID: "11111111-1111-4111-8111-111111111111"}});
  let browser;
  try {
    const [line] = await once(server.stdout, "data");
    const legacyUrl = line.toString().trim().replace(/\/(?=#)/, "/legacy");
    browser = await chromium.launch();
    await testReconnect(browser, legacyUrl);
    const page = await browser.newPage({viewport: {width: 1200, height: 800}});
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    const click = name => page.getByRole("button", {name, exact: true}).click();
    await page.goto(legacyUrl);
    await page.getByText("Runner · off").waitFor();
    await click("Linear");
    await click("Preview issues");
    await page.getByText("TEST-1 · Fix labels").click();
    await page.getByText("<b>Untrusted text</b>").waitFor();
    await page.getByText("Updated 2026-12-01").waitFor();
    await page.getByText("https://linear.app/test/issue/TEST-1").waitFor();
    await click("Home");
    await click("Use sample task");
    await page.getByRole("button", {name: "Create job"}).evaluate(button => {
      button.click();
      button.click();
    });
    await click("Take over");
    await click("Hand back");
    await click("On");
    await click("Jobs");
    await page.getByText("Needs you 1").waitFor();
    await page.getByRole("button", {name: "Inbox 1"}).click();
    await page.locator(".card").click();
    await page.getByText("Revise task and replan").click();
    await page.getByLabel("Revised task").fill("Preserve this revision while polling");
    await page.getByLabel("Revised task").evaluate(input => input.setSelectionRange(4, 6));
    await page.evaluate(() => {
      // An unrelated open disclosure must not displace the revision editor during a refresh.
      const other = document.createElement("details");
      other.open = true;
      document.querySelector("#view").prepend(other);
      render();
    });
    assert.equal(await page.getByLabel("Revised task").inputValue(), "Preserve this revision while polling");
    assert.deepEqual(await page.getByLabel("Revised task").evaluate(input => [input.selectionStart, input.selectionEnd]), [4, 6]);
    await click("Pause");
    await page.getByText("Runner · Paused").waitFor();
    assert.equal(await page.getByLabel("Revised task").inputValue(), "Preserve this revision while polling");
    assert.deepEqual(await page.getByLabel("Revised task").evaluate(input => [input.selectionStart, input.selectionEnd]), [4, 6]);
    await click("Submit revision");
    await page.getByText(/Revision 2/).waitFor();
    await click("On");
    await page.getByText("Runner · on").waitFor();
    await page.getByText("Needs clarification", {exact: true}).first().waitFor();
    if (!(await page.locator("details").evaluate(item => item.open))) {
      await page.getByText("Revise task and replan").click();
    }
    await page.getByRole("button", {name: "Use sample task"}).click();
    await click("Submit revision");
    await click("Approve plan");
    await click("Diff");
    await page.getByText("return label.strip().casefold()").waitFor();
    if (process.env.SAARANG_SCREENSHOT) {
      await page.screenshot({path: process.env.SAARANG_SCREENSHOT});
    }
    await click("Evidence");
    await page.getByText('"passed": true').waitFor();
    await click("Create demo draft");
    await page.getByText("demo-pr/1").waitFor();
    const response = page.waitForResponse(res => res.url().endsWith("/power"));
    await click("Off");
    const first = await (await response).json();
    await page.getByText("Runner · off").waitFor();
    const secondResponse = page.waitForResponse(res => res.url().endsWith("/power"));
    await click("Off");
    const second = await (await secondResponse).json();
    assert.equal(second.generation, first.generation + 1);
    await page.getByText("Runner · off").waitFor();
    await click("Jobs");
    await click("List");
    await page.getByRole("searchbox").fill("normalize");
    assert.equal(await page.locator(".card").count(), 1);
    await click("System");
    await click("Activity");
    await page.getByText(/Job 1\s+·\s+Demo draft/).waitFor();
    const activity = page.locator(".timeline > *");
    const count = await activity.count();
    const delta = page.waitForResponse(res => res.url().endsWith("/snapshot") &&
      res.request().headers()["x-saarang-cursor"] === second.event_cursor &&
      res.json().then(body => body.events.length > 0));
    const headers = {Authorization: "Bearer " + await page.evaluate(() => sessionStorage.getItem("session"))};
    const started = await page.request.post(new URL("/power", page.url()).href, {
      headers, data: {mode: "on", generation: second.generation}
    });
    assert.ok(started.ok());
    const update = await (await delta).json();
    assert.equal(update.events_since, second.event_cursor);
    assert.deepEqual(update.events.map(event => event.kind), ["on"]);
    await page.getByText("Runner · on").waitFor();
    assert.equal(await activity.count(), count + 1);
    await click("Off");
    await page.getByText("Runner · off").waitFor();
    await page.reload();
    await click("Jobs");
    await page.getByText("Demo draft").waitFor();
    await click("Linear");
    await click("Preview issues");
    await page.getByText("TEST-1 · Fix labels").click();
    // Delay an import response while a newer poll observes another operator's change.
    await page.evaluate(() => {
      const fetchOriginal = window.fetch;
      window.fetch = async (path, options) => {
        const response = await fetchOriginal(path, options);
        if (path === window.holdPath) {
          window.holdPath = null;
          await new Promise(resolve => window.release = resolve);
          window.release = null;
        }
        if (path === "/linear/create") window.created = true;
        return response;
      };
      window.holdPath = "/linear/import";
    });
    await click("Import issue");
    await page.waitForFunction(() => window.release);
    await page.request.post(new URL("/file", page.url()).href, {headers, data: {task: "Concurrent task"}});
    await page.waitForFunction(() => data.jobs.length === 3);
    await page.evaluate(() => {
      window.jobCounts = [];
      new MutationObserver(() => window.jobCounts.push(data.jobs.length)).observe(
        document.querySelector("#view"), {childList: true, subtree: true});
    });
    await page.evaluate(() => window.release());
    await page.getByText("TEST-1 · owner/project").waitFor();
    assert.equal(await page.evaluate(() => data.jobs.length), 3);
    assert.ok(await page.evaluate(() => window.jobCounts.every(count => count === 3)));
    await page.getByText("Queued", {exact: true}).waitFor();
    await click("Jobs");
    await page.getByText("TEST-1", {exact: true}).waitFor();
    await click("Linear");
    await page.getByText("New Linear issue").click();
    await page.getByLabel("Acceptance criteria").fill("Trim whitespace");
    await page.getByLabel("Issue title").fill("\u0085");
    await click("Create Linear issue");
    await page.getByText("Enter a title and acceptance criteria.").waitFor();
    await page.getByLabel("Issue title").fill("\u0085Fix names\u0085");
    // Deliver the create response before an older poll. Its refresh must follow that poll.
    await page.evaluate(() => { window.holdPath = "/snapshot"; });
    await page.waitForFunction(() => window.release);
    await click("Create Linear issue");
    await page.waitForFunction(() => window.created);
    await page.evaluate(() => window.release());
    await page.getByText("TEST-2 · owner/project").waitFor();
    await page.getByText("Runner · off").waitFor();
    await click("System");
    await page.getByRole("button", {name: "Health", exact: true}).waitFor();
    const settingsRes = await page.evaluate(async () => {
      const token = sessionStorage.getItem("session");
      const h = {Authorization: "Bearer " + token, "Content-Type": "application/json"};
      const snap = await (await fetch("/snapshot", {headers: h})).json();
      const check = await (await fetch("/repository/check", {
        method: "POST", headers: h, body: JSON.stringify({repository: "owner/project"})
      })).json();
      const save = await fetch("/settings", {
        method: "POST", headers: h,
        body: JSON.stringify({
          settings: {repository: "owner/project", team: "11111111-1111-4111-8111-111111111111", cloud: true,
                     files: "", protected: "", command: "", image: "", cases: ""},
          generation: snap.generation
        })
      });
      const stale = await fetch("/settings", {
        method: "POST", headers: h,
        body: JSON.stringify({
          settings: {repository: "owner/stale", team: "", cloud: false,
                     files: "", protected: "", command: "", image: "", cases: ""},
          generation: snap.generation
        })
      });
      return {check, saveStatus: save.status, staleStatus: stale.status};
    });
    assert.equal(settingsRes.check.repository, "owner/project");
    assert.equal(settingsRes.check.branch, "main");
    assert.equal(settingsRes.saveStatus, 200);
    assert.equal(settingsRes.staleStatus, 409);
    assert.deepEqual(errors, []);
    console.log("Desktop workflow passed");
  } finally {
    if (browser) await browser.close();
    server.stdin.end();
    await once(server, "exit");
    rmSync(root, {recursive: true, force: true});
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
