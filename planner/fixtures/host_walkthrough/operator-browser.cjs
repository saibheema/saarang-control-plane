// Optional local diagnostic, not a Dashboard product or host acceptance receipt.
const readline = require("node:readline");
const crypto = require("node:crypto");
const { chromium } = require("playwright");
const contract = require("./dashboard-contract.json");

(async () => {
  const browser = await chromium.launch(process.platform === "linux"
    ? { args: ["--no-sandbox", "--no-zygote", "--single-process", "--disable-dev-shm-usage", "--disable-background-networking"] }
    : { channel: "chrome", args: ["--disable-background-networking"] });
  let page, address, context;
  try {
    for await (const line of readline.createInterface({ input: process.stdin })) {
      const input = JSON.parse(line);
      if (input.action === "open") {
        address = new URL(input.address);
        if (address.protocol !== "http:" || address.hostname !== "127.0.0.1" || !address.hash)
          throw new Error("Expected a disposable loopback app");
        if (context) await context.close();
        context = await browser.newContext({ serviceWorkers: "block" });
        await context.route("**/*", async route => {
          const request = route.request();
          const url = new URL(request.url());
          const reads = ["/", "/app.js", "/app.css", "/snapshot", "/planner/events", "/planner/graph"];
          if (url.origin === address.origin &&
              ((request.method() === "GET" && reads.includes(url.pathname)) ||
               (request.method() === "POST" && url.pathname === contract.endpoint))) {
            await route.continue();
          } else {
            await route.abort();
          }
        });
        page = await context.newPage();
        const response = await page.goto(address.href);
        if (!response || !response.ok()) throw new Error("App did not load");
        const snapshot = await page.evaluate(async token => {
          const result = await fetch("/snapshot", { headers: { Authorization: "Bearer " + token } });
          return result.ok && Array.isArray((await result.json()).jobs);
        }, address.hash.slice(1));
        const document = crypto.createHash("sha256").update(await response.body()).digest("hex");
        if (input.title && !await page.locator(contract.region).isVisible()) {
          const jobs = page.getByRole("button", { name: "Jobs", exact: true });
          if (await jobs.isVisible()) {
            await jobs.click();
            const card = page.locator(".card").filter({ hasText: input.title });
            if (await card.count() === 1) await card.click();
          }
        }
        process.stdout.write(JSON.stringify({ snapshot, document }) + "\n");
        continue;
      }
      if (page && input.action === "dashboard") {
        const root = page.locator(contract.region);
        try {
          await root.waitFor({ state: "visible", timeout: 2500 });
        } catch {
          process.stdout.write(JSON.stringify({ present: false }) + "\n");
          continue;
        }
        const details = root.locator(contract.childList);
        if (await details.count() === 1 && await details.getAttribute("open") === null) {
          await details.locator("summary").click();
        }
        const visible = async (selector, attributes) => {
          const rows = [];
          for (const row of await root.locator(selector).all()) {
            const values = {};
            for (const attr of attributes) values[attr] = await row.getAttribute(attr);
            rows.push({ visible: await row.isVisible(), text: await row.innerText(), values });
          }
          return rows;
        };
        const identity = {};
        for (const attr of contract.identityAttributes) identity[attr] = await root.getAttribute(attr);
        const observation = {
          present: true, identity,
          stages: await visible(contract.stageRow, contract.stageAttributes),
          children: await visible(contract.childRow, contract.childAttributes),
          controls: await visible(contract.control, contract.controlAttributes),
        };
        process.stdout.write(JSON.stringify(observation) + "\n");
        continue;
      }
      if (page && ["click-pause", "click-resume"].includes(input.action)) {
        const verb = input.action === "click-pause" ? "pause" : "resume";
        const expectedName = verb === "pause" ? contract.pause : contract.resume;
        const button = page.locator(contract.region).getByRole("button", { name: expectedName, exact: true });
        if (await button.count() !== 1 || !await button.isVisible() || !await button.isEnabled()) {
          process.stdout.write(JSON.stringify({ clicked: false }) + "\n");
          continue;
        }
        const response = page.waitForResponse(r => {
          const request = r.request();
          if (new URL(r.url()).pathname !== contract.endpoint || request.method() !== "POST") return false;
          try { return request.postDataJSON()?.action === verb; } catch { return false; }
        }, { timeout: 5500 }).catch(() => null);
        let clicked;
        try {
          await button.click({ timeout: 4500 });
          clicked = true;
        } catch {
          clicked = false;
        }
        const result = await response;
        const observation = { clicked };
        if (page.isClosed()) observation.unavailable = true;
        if (result) Object.assign(observation, { http: result.status(),
          request: result.request().postDataJSON(), body: await result.json() });
        process.stdout.write(JSON.stringify(observation) + "\n");
        continue;
      }
      if (!page || !["pause", "resume", "status", "duplicate-resume"].includes(input.action))
        throw new Error("Unknown browser fixture action");
      const response = await page.evaluate(async ({ input, token }) => {
        const { action, identity, episode, unauthorized } = input;
        async function post(verb) {
          const result = await fetch("/planner/control", {
            method: "POST", headers: {
              "Content-Type": "application/json",
              Authorization: "Bearer " + (unauthorized ? "denied" : token),
            },
            body: JSON.stringify(verb === "status" ? { action: verb, identity } : { action: verb, identity, episode }),
          });
          return { http: result.status, body: await result.json() };
        }
        if (action === "duplicate-resume") return Promise.all([post("resume"), post("resume")]);
        return post(action);
      }, { input, token: address.hash.slice(1) });
      process.stdout.write(JSON.stringify(response) + "\n");
    }
  } finally {
    await browser.close();
  }
})().catch(() => { process.exitCode = 1; });
