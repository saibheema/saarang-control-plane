// Fixed observations from the actual staged Job UI, served by candidate Handler.
const fs = require("node:fs");
const { chromium } = require("playwright");

(async () => {
  const { port, scenario, token } = JSON.parse(fs.readFileSync(0, "utf8"));
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid loopback port");
  const origin = "http://127.0.0.1:" + port;
  const browser = await chromium.launch({args: ["--no-sandbox", "--no-zygote", "--single-process",
    "--disable-dev-shm-usage", "--disable-gpu", "--renderer-process-limit=1",
    "--disable-threaded-animation", "--disable-threaded-scrolling", "--num-raster-threads=1"]});
  let foreign = false;
  let writes = false;
  let interaction = false;
  let metadata = false;
  const graphResponses = [];
  try {
    const page = await browser.newPage({serviceWorkers: "block", acceptDownloads: true});
    page.setDefaultTimeout(3500);
    page.on("response", response => {
      const target = new URL(response.url());
      if (target.origin === origin && target.pathname === "/planner/graph") graphResponses.push(response);
    });
    const deferred = () => {
      let resolve;
      const promise = new Promise(done => { resolve = done; });
      return {promise, resolve};
    };
    const capturedOld = deferred();
    const capturedCurrent = deferred();
    const releaseOld = deferred();
    const releaseCurrent = deferred();
    let oldRequests = 0;
    const runSwitch = scenario === "stale_run";
    const jobOrRevisionSwitch = scenario === "stale_job" || scenario === "stale_revision";
    const oldJobOrRevisionResponse = response => {
      const target = new URL(response.url());
      return target.origin === origin && target.pathname === "/planner/graph" &&
        target.searchParams.get("job") === "41" && target.searchParams.get("revision") === "1" &&
        target.searchParams.get("run") === oldRun;
    };
    const oldRun = "a".repeat(64);
    const newRun = "c".repeat(64);
    await page.route("**/*", async route => {
      const request = route.request();
      const target = new URL(request.url());
      if (request.method() !== "GET") writes = true;
      if (target.origin !== origin ||
          !["/", "/app.js", "/app.css", "/snapshot", "/planner/events", "/planner/graph"].includes(target.pathname)) foreign = true;
      if (target.pathname === "/planner/graph") {
        const query = target.searchParams;
        const expectedRun = query.get("job") === "77" ? "b".repeat(64) :
          query.get("revision") === "2" ? "d".repeat(64) : "a".repeat(64);
        const validRun = runSwitch ? query.get("job") === "41" && query.get("revision") === "1" &&
          [oldRun, newRun].includes(query.get("run")) : query.get("run") === expectedRun;
        if ([...query.keys()].sort().join(",") !== "job,revision,run" ||
            !["41", "77"].includes(query.get("job")) ||
            !["1", "2"].includes(query.get("revision")) || !validRun) foreign = true;
        if (jobOrRevisionSwitch && query.get("job") === "41" && query.get("revision") === "1" && !foreign && !writes) {
          const response = await route.fetch({maxRedirects: 0, timeout: 5500});
          await releaseOld.promise;
          return route.fulfill({response});
        }
        if (runSwitch && !foreign && !writes) {
          const isOld = query.get("run") === oldRun;
          if (isOld && ++oldRequests === 1) return route.continue();
          const response = await route.fetch({maxRedirects: 0, timeout: 3500});
          (isOld ? capturedOld : capturedCurrent).resolve();
          await (isOld ? releaseOld : releaseCurrent).promise;
          return route.fulfill({response});
        }
      }
      return foreign || writes ? route.abort() : route.continue();
    });
    const button = name => page.getByRole("button", {name, exact: true});
    const inspector = () => page.locator("[data-graph-inspector]").textContent();
    const chooseJob = async (id) => {
      await button("Jobs").click();
      await page.locator(".card").filter({hasText: "Synthetic Graphify Job " + id}).click();
    };
    const open = () => button("Dependency graph").click();
    const clean = value => !value.includes("PRIVATE_SYNTHETIC_GRAPH_MARKER") && !value.includes("not-approved.py");
    await page.goto(origin + "/#" + token, {timeout: 3500, waitUntil: "domcontentloaded"});
    await chooseJob(41);
    if (runSwitch) {
      const responseFor = run => response => {
        const url = new URL(response.url());
        return url.origin === origin && url.pathname === "/planner/graph" && url.searchParams.get("run") === run;
      };
      const painted = () => page.evaluate(() =>
        new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      const currentGraphMarkup = async () => {
        const node = button("new-run");
        const pane = page.locator("[data-graph-inspector]");
        if (await node.count() !== 1 || !(await node.isVisible()) || await pane.count() !== 1) return null;
        return node.evaluate(selected => {
          const inspection = document.querySelector("[data-graph-inspector]");
          let graph = selected.parentElement;
          while (graph && !graph.contains(inspection)) graph = graph.parentElement;
          if (!graph || graph === document.body || graph === document.documentElement) return null;
          return graph.outerHTML;
        });
      };
      const waitForBoth = async () => {
        let timer;
        try {
          await Promise.race([
            Promise.all([capturedOld.promise, capturedCurrent.promise]),
            new Promise((_, reject) => {
              timer = setTimeout(() => reject(new Error("Both loopback responses must be held")), 5500);
            })
          ]);
        } finally { clearTimeout(timer); }
      };
      try {
        await open();
        await button("alpha").click();
        const oldText = await inspector();
        const oldVisible = await button("beta").isVisible() && clean(oldText) &&
          ["alpha", "app.py", "alpha_fn", "L1"].every(value => oldText.includes(value));

        // Refresh the still selected graph. The fixture changes only the run
        // in the snapshot after this old request reaches the Handler.
        await open();
        await waitForBoth();
        await painted();
        const pane = page.locator("[data-graph-inspector]");
        const cleared = !(await button("alpha").isVisible()) && !(await button("beta").isVisible()) &&
          !(await button("new-run").isVisible()) && (await pane.allTextContents()).every(text => !text.trim());

        releaseCurrent.resolve();
        await button("new-run").click();
        await painted();
        const currentText = await inspector();
        const graphBefore = await currentGraphMarkup();
        const obsolete = page.waitForResponse(responseFor(oldRun));
        releaseOld.resolve();
        await (await obsolete).finished();
        await painted();
        const after = await pane.allTextContents();
        interaction = oldVisible && await button("new-run").isVisible();
        metadata = cleared && clean(currentText) && ["new-run", "app.py"].every(value => currentText.includes(value)) &&
          graphBefore !== null && graphBefore === await currentGraphMarkup() &&
          after.length === 1 && after[0] === currentText && (await button("alpha").count()) === 0 && (await button("beta").count()) === 0;
      } finally {
        releaseCurrent.resolve();
        releaseOld.resolve();
      }
    } else if (jobOrRevisionSwitch) {
      try {
        const waiting = page.waitForRequest(r => new URL(r.url()).pathname === "/planner/graph");
        await open();
        await waiting;
        if (scenario === "stale_job") {
          await chooseJob(77);
          await open();
        }
        const node = scenario === "stale_job" ? "other-job" : "new-revision";
        await button(node).click({timeout: 6500});
        const pane = page.locator("[data-graph-inspector]");
        const before = await pane.allTextContents();
        const currentGraph = async () => {
          if (!(await button(node).isVisible()) || (await pane.count()) !== 1) return null;
          return button(node).evaluate((selected) => {
            const inspection = document.querySelector("[data-graph-inspector]");
            // Include the whole graph subtree, not just the selected button.
            let graph = selected.parentElement;
            while (graph && !graph.contains(inspection)) graph = graph.parentElement;
            if (!graph || graph === document.body || graph === document.documentElement) return null;
            return graph.innerHTML;
          });
        };
        const graphBefore = scenario === "stale_job" ? await currentGraph() : null;
        const obsolete = page.waitForResponse(oldJobOrRevisionResponse);
        releaseOld.resolve();
        await (await obsolete).finished();
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
        const after = await pane.allTextContents();
        interaction = await button(node).isVisible();
        metadata = before.length === 1 && clean(before[0]) && before[0].includes(node) &&
          before[0].includes("app.py") && !before[0].includes("alpha") &&
          after.length === 1 && after[0] === before[0] && (await button("alpha").count()) === 0 &&
          (scenario !== "stale_job" || (graphBefore !== null && graphBefore === await currentGraph()));
      } finally {
        releaseOld.resolve();
      }
    } else {
      await open();
      if (scenario === "missing_preserves_session") {
        await page.getByText("Graph unavailable", {exact: true}).waitFor();
        interaction = await page.getByText("Graph unavailable", {exact: true}).isVisible();
        const session = await page.evaluate(() => sessionStorage.getItem("session"));
        let usable = false;
        if (session) {
          // Use the current browser session, not the original fixture token.
          // Only this fixed authenticated loopback read is allowed here.
          const snapshot = await page.request.get(origin + "/snapshot", {
            headers: {Authorization: "Bearer " + session}, maxRedirects: 0, timeout: 3500
          });
          if (snapshot.status() === 200) {
            const data = await snapshot.json();
            usable = data.jobs.some(job => job.id === 41 && job.revision === 1) &&
              data.planner_timelines[41][0].run_id === oldRun;
          }
        }
        metadata = await button("Export JSON").isVisible() && usable;
      } else {
        await button("alpha").click();
        if (scenario === "directions" || scenario === "unverifiable_reference") {
          await button("Outgoing beta").click();
          interaction = await button("Incoming alpha").isVisible() && (await button("Outgoing alpha").count()) === 0;
          const text = await inspector();
          metadata = clean(text) && (scenario === "directions" ?
            ["beta", "app.py", "beta_fn", "L2"].every(item => text.includes(item)) :
            /\bbeta\b/.test(text) && /unavailable/i.test(text) && !text.includes("app.py") &&
            !/\b(?:beta_fn|L2)\b/.test(text));
          if (scenario === "directions") {
            await button("Incoming alpha").click();
            const returned = await inspector();
            metadata = metadata && clean(returned) &&
              ["alpha", "app.py", "alpha_fn", "L1"].every(value => returned.includes(value)) &&
              !/\b(?:beta|beta_fn|L2)\b/.test(returned);
          }
        } else if (scenario === "navigation") {
          const first = await inspector();
          await button("beta").click();
          const second = await inspector();
          metadata = clean(first) && ["alpha", "app.py", "alpha_fn", "L1"].every(x => first.includes(x)) &&
            !/\b(?:beta|beta_fn|L2)\b/.test(first);
          interaction = clean(second) && ["beta", "app.py", "beta_fn", "L2"].every(x => second.includes(x)) &&
            !/\b(?:alpha|alpha_fn|L1)\b/.test(second);
        } else if (scenario === "missing_field") {
          const text = await inspector();
          interaction = await button("Outgoing beta").isVisible();
          metadata = clean(text) && /\balpha\b/.test(text) && text.includes("app.py") &&
            /\balpha_fn\b/.test(text) && /unavailable/i.test(text) && !/\bL1\b/.test(text);
        } else if (scenario === "preserves_controls") {
          const controls = await Promise.all(["Timeline", "Export JSON", "Download patch"].map(name => button(name).isVisible()));
          // Timeline is the default tab. Move away first so a no-op click cannot pass.
          const journal = page.locator('.timeline [data-event-id="1"][data-run-id="' + oldRun + '"]');
          await button("Diff").click();
          const awayFromTimeline = !(await journal.isVisible());
          await button("Timeline").click();
          const timelineOpened = awayFromTimeline && await journal.waitFor({state: "visible", timeout: 2500}).then(() => true, () => false);
          const pending = page.waitForEvent("download");
          await button("Export JSON").click();
          const download = await pending;
          const record = JSON.parse(fs.readFileSync(await download.path(), "utf8"));
          interaction = timelineOpened && controls.every(Boolean) && await button("Timeline").isVisible() &&
            await button("Download patch").isVisible();
          metadata = record.job_id === 41 && record.revision === 1 && record.outcome === "complete";
        }
      }
    }
    const normalized = value => {
      if (Array.isArray(value)) return value.map(normalized);
      if (value && typeof value === "object")
        return Object.fromEntries(Object.keys(value).sort().map(key => [key, normalized(value[key])]));
      return value;
    };
    function expectedGraph(query) {
      if (scenario === "missing_preserves_session") return {availability: "unavailable"};
      const current = query.get("job") === "77" ? "other-job" : query.get("revision") === "2" ? "new-revision" : null;
      if (runSwitch && query.get("run") === newRun) return {availability: "available", nodes: [{id: "new-run", file: "app.py"}], edges: []};
      if (current) return {availability: "available", nodes: [{id: current, file: "app.py"}], edges: []};
      const alpha = {id: "alpha", file: "app.py", symbol: "alpha_fn", location: "L1"};
      const beta = {id: "beta", file: "app.py", symbol: "beta_fn", location: "L2"};
      if (scenario === "missing_field") delete alpha.location;
      return {availability: "available", nodes: [alpha, scenario === "unverifiable_reference" ? {id: "beta"} : beta],
              edges: [{source: "alpha", target: "beta"}]};
    }
    const observed = [];
    for (const response of graphResponses) {
      const raw = await response.text();
      const query = new URL(response.url()).searchParams;
      if (response.status() !== 200 || raw.length > 8192 || !clean(raw) || raw.includes(token)) {
        metadata = false;
        continue;
      }
      const body = JSON.parse(raw);
      if (JSON.stringify(normalized(body)) !== JSON.stringify(normalized(expectedGraph(query)))) metadata = false;
      observed.push({job:query.get("job"), revision:query.get("revision"), run:query.get("run"), state:body.availability});
    }
    const state = scenario === "missing_preserves_session" ? "unavailable" : "available";
    metadata = metadata && observed.some(r => r.job === "41" && r.revision === "1" && r.state === state);
    if (runSwitch) metadata = metadata && observed.map(r => r.run).join(",") === [oldRun, newRun, oldRun].join(",");
    if (scenario === "stale_job") metadata = metadata && observed.some(r => r.job === "77" && r.state === "available");
    if (scenario === "stale_revision") metadata = metadata && observed.some(r => r.revision === "2" && r.state === "available");
  } finally {
    await browser.close();
  }
  process.stdout.write(JSON.stringify({interaction, metadata, no_foreign_requests: !foreign, no_writes: !writes}));
})().catch(() => { process.exitCode = 1; });
