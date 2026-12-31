const {cameraObservation, painted} = require("./spatial-browser.cjs");
const { chromium } = require("playwright");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const origin = "http://127.0.0.1:" + input.port;
(async () => {
  const browser = await chromium.launch({args:["--no-sandbox","--no-zygote","--single-process",
    "--disable-dev-shm-usage","--disable-gpu","--renderer-process-limit=1"]});
  try {
    const page = await browser.newPage({viewport:{width:1280,height:800},serviceWorkers:"block",acceptDownloads:true});
    let blocked = 0;
    await page.route("**/*", route => {
      const r = route.request(), url = new URL(r.url());
      if (url.origin !== origin || r.method() !== "GET" ||
          !["/", "/snapshot", "/planner/graph", "/app.js", "/app.css"].includes(url.pathname)) {
        blocked++; return route.abort();
      }
      return route.continue();
    });
    page.setDefaultTimeout(6500);
    const button = name => page.getByRole("button", {name,exact:true});
    const snapshotEvent = page.waitForResponse(r => new URL(r.url()).pathname==="/snapshot" && r.ok());
    await page.goto(origin+"/#"+input.token);
    const snapshot = await (await snapshotEvent).json();
    await button("Jobs").click();
    await page.locator(".card").filter({hasText:"Synthetic startup fixture"}).click();
    await button("Timeline").click();
    await page.getByRole("heading",{name:"Planner run " + input.run.slice(0,12),exact:true}).waitFor();
    const historyRow = await page.locator("[data-trace-id]").filter({hasText:"context"}).count() > 0;
    const graphEvent = page.waitForResponse(r => new URL(r.url()).pathname==="/planner/graph");
    await button("Dependency graph").click();
    const graph = await graphEvent, query = new URL(graph.url()).searchParams;
    const actual = await graph.json();
    await button(input.node).click();
    const inspected = (await page.locator("[data-graph-inspector]").innerText()).includes(input.file);
    await button("3D view").click();
    const spatial = page.locator("svg[data-graph-3d]");
    await spatial.waitFor();
    const camera = await cameraObservation(page, spatial, name => button(name).click());
    const selected = spatial.locator('[data-graph-node="beta"]');
    await selected.press("Enter");
    const inspector = page.locator("[data-graph-inspector]");
    const incoming = spatial.locator('[data-graph-source="alpha"][data-graph-target="beta"]');
    const outgoing = spatial.locator('[data-graph-source="beta"][data-graph-target="gamma"]');
    const selection = await inspector.getByRole("heading",{name:"beta",exact:true}).isVisible()
      && (await inspector.innerText()).includes(input.file)
      && await incoming.getAttribute("data-graph-highlight") === "incoming"
      && await outgoing.getAttribute("data-graph-highlight") === "outgoing"
      && await painted(page, spatial, incoming) && await painted(page, spatial, outgoing);
    await button("List view").click();
    const listFallback = await button("beta").isVisible() && !await spatial.isVisible();


    const headers = {Authorization:"Bearer "+input.token};
    const request = async (params, auth=headers) => {
      const query = new URLSearchParams({job:input.job,revision:input.revision,run:input.run,...params});
      const result = await page.request.get(origin+"/planner/graph?"+query,{headers:auth,maxRedirects:0});
      return [result.status(),await result.json()];
    };
    const exactUnavailable = result => result[0] === 200 && JSON.stringify(result[1]) === '{"availability":"unavailable"}';
    const denied = await request({}, {Authorization:"Bearer wrong-fixture-token"});
    const current = snapshot.planner_current_runs?.[input.job];
    process.stdout.write(JSON.stringify({
      genuine_planner_timeline_visible:historyRow,
      current_identity_scoped:current?.run===input.run && current?.revision===input.revision &&
        current?.ticket===input.ticket && snapshot.planner_current_runs?.[input.pendingJob]?.run===input.pendingRun,
      browser_used_timeline_identity:query.get("job")===String(input.job) &&
        query.get("revision")===String(input.revision) && query.get("run")===input.run,
      installed_reader_exact_projection:graph.status()===200 && JSON.stringify(actual)===
        JSON.stringify(input.expected),
      installed_reader_spatial_camera:camera.interaction && camera.metadata,
      installed_reader_spatial_inspector_and_edges:selection,
      installed_reader_spatial_list_fallback:listFallback,
      inspector_visible:inspected,
      wrong_revision_exact_unavailable:exactUnavailable(await request({revision:input.revision+1})),
      superseded_same_revision_run_unavailable:exactUnavailable(await request({run:input.olderRun})),
      foreign_job_run_unavailable:exactUnavailable(await request({job:input.pendingJob})),
      unapproved_run_unavailable:exactUnavailable(await request({job:input.pendingJob,run:input.pendingRun})),
      wrong_token_rejected:denied[0]===403 && denied[1].error==="Access denied",
      no_external_or_write_browser_requests:blocked===0
    }));
  } finally { await browser.close(); }
})().catch(err => { console.error(err.name); process.exitCode = 1; });
