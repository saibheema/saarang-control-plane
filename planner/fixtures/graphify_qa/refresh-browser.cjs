// Fixed host observation for overlapping refreshes of the same identity.
const fs = require("node:fs");
const { chromium } = require("playwright");
const {port, token} = JSON.parse(fs.readFileSync(0, "utf8"));
const origin = "http://127.0.0.1:" + port;
const search = "?job=41&revision=1&run=" + "a".repeat(64);
const graph = origin + "/planner/graph" + search;
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}
async function within(promise, message) {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), 4500);
    })]);
  } finally { clearTimeout(timer); }
}
(async () => {
  const browser = await chromium.launch({args: ["--no-sandbox", "--no-zygote", "--single-process",
    "--disable-dev-shm-usage", "--disable-gpu", "--renderer-process-limit=1",
    "--disable-threaded-animation", "--disable-threaded-scrolling", "--num-raster-threads=1"]});
  const held = [deferred(), deferred()];
  const release = [deferred(), deferred()];
  const delivered = [deferred(), deferred()];
  const captured = [], completed = [];
  let requested = 0, invalid = false, routeFailure = false, foreign = false, writes = false;
  try {
    const page = await browser.newPage({serviceWorkers: "block"});
    page.setDefaultTimeout(3500);
    await page.route("**/*", async route => {
      const request = route.request(), url = new URL(request.url());
      if (request.method() !== "GET") writes = true;
      if (url.origin !== origin ||
          !["/", "/app.js", "/app.css", "/snapshot", "/planner/events", "/planner/graph"].includes(url.pathname)) foreign = true;
      if (foreign || writes) {
        invalid = true;
        return route.abort();
      }
      if (url.pathname !== "/planner/graph") return route.continue();
      if (url.href !== graph || request.headers().authorization !== "Bearer " + token || requested >= 2) {
        invalid = true;
        return route.abort();
      }
      const sequence = requested++;
      try {
        const response = await route.fetch({maxRedirects: 0, timeout: 3500});
        const id = sequence === 0 ? "older-refresh" : "current-refresh";
        const body = await response.json();
        if (response.status() !== 200 || JSON.stringify(body) !== JSON.stringify({
          availability: "available", nodes: [{id, file: "app.py"}], edges: []
        })) throw new Error("Unexpected actual Handler response");
        captured.push(sequence);
        held[sequence].resolve();
        await release[sequence].promise;
        await route.fulfill({response});
        completed.push(sequence);
        delivered[sequence].resolve();
      } catch (_) {
        routeFailure = true;
        held[sequence].resolve();
        delivered[sequence].resolve();
      }
    });
    const button = name => page.getByRole("button", {name, exact: true});
    const inspector = page.locator("[data-graph-inspector]");
    await page.goto(origin + "/#" + token, {timeout: 3500, waitUntil: "domcontentloaded"});
    await button("Jobs").click();
    await page.locator(".card").filter({hasText: "Synthetic Graphify Job 41"}).click();
    await button("Dependency graph").click();
    await within(held[0].promise, "First request was not held");
    await button("Dependency graph").click();
    await within(held[1].promise, "Second request was not held");
    const bothHeld = captured.join(",") === "0,1" && completed.length === 0 && !routeFailure;
    release[1].resolve();
    await within(delivered[1].promise, "Newer response never reached Chromium");
    await button("current-refresh").click();
    const currentText = await inspector.textContent();
    const staleResponse = page.waitForResponse(r => r.url() === graph);
    release[0].resolve();
    await within(delivered[0].promise, "Older response never reached Chromium");
    await (await staleResponse).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const after = await inspector.allTextContents();
    const currentVisible = await button("current-refresh").isVisible();
    const oldVisible = await button("older-refresh").isVisible();
    const observation = {
      no_foreign_requests: !foreign,
      no_writes: !writes,
      identical_identity: !invalid && requested === 2,
      both_held: bothHeld,
      newer_then_older: completed.join(",") === "1,0" && !routeFailure,
      current_inspected: currentText.includes("current-refresh") && currentText.includes("app.py") &&
        !currentText.includes("older-refresh") && !currentText.includes("PRIVATE_SYNTHETIC_GRAPH_MARKER"),
      stale_graph_rendered: oldVisible,
      current_graph_preserved: currentVisible && !oldVisible,
      current_inspector_preserved: after.length === 1 && after[0] === currentText
    };
    process.stdout.write(JSON.stringify(observation));
  } finally {
    release.forEach(x => x.resolve());
    await browser.close();
  }
})().catch(error => {
  process.stderr.write(error.message);
  process.exitCode = 1;
});
