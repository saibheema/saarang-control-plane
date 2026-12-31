// Independent observation of the staged UI. The candidate cannot supply verdicts.
const fs = require("node:fs");
const { chromium } = require("playwright");

async function picture(page, graph, hidden) {
  const previous = hidden && await hidden.evaluate(element => {
    const visibility = [element.style.getPropertyValue("visibility"), element.style.getPropertyPriority("visibility")];
    element.style.setProperty("visibility", "hidden", "important");
    return visibility;
  });
  try {
    return (await graph.screenshot({animations:"disabled", timeout:3000})).toString("base64");
  } finally {
    if (hidden) await hidden.evaluate((element,original) => {
      if (original[0]) element.style.setProperty("visibility", original[0], original[1]);
      else element.style.removeProperty("visibility");
    },previous);
  }
}

async function painted(page, graph, element) {
  if (await element.count() !== 1) return false;
  const visible = await picture(page, graph);
  return visible !== await picture(page, graph, element);
}

async function geometry(graph, surfaceRelative = false) {
  return graph.evaluate((surface,relative) => {
    // Playwright may scroll the SVG into view for a screenshot. Camera
    // geometry is relative to that SVG, not to the page's scroll position.
    const origin = relative ? surface.getBoundingClientRect() : {x:0,y:0};
    return Object.fromEntries([...surface.querySelectorAll("[data-graph-node]")].map(node => {
      const b = node.getBoundingClientRect();
      return [node.getAttribute("data-graph-node"), [b.x - origin.x + b.width/2,
        b.y - origin.y + b.height/2, b.width, Number(node.getAttribute("data-graph-depth") ?? NaN)]];
    }));
  },surfaceRelative);
}

const distance = (a,b) => Math.hypot(a[0]-b[0],a[1]-b[1]);
function moved(a,b) {
  const ids=Object.keys(a);
  return ids.length===5 && ids.every(id=>b[id]) &&
    ids.filter(id=>distance(a[id],b[id])>5).length>=3 &&
    ids.some(i=>ids.some(j=>(a[i][3]-a[j][3])*(b[i][3]-b[j][3])<0)) &&
    ids.some(i=>ids.some(j=>Math.abs(distance(a[i],a[j])-distance(b[i],b[j]))>5));
}

async function readableLabel(page, graph, id) {
  const label=graph.getByText(id,{exact:true});
  if (await label.count()!==1 || !await label.isVisible()) return false;
  const bounds=await graph.boundingBox(), box=await label.boundingBox();
  return !!bounds && !!box && box.width>=8 && box.height>=10 &&
    box.x>=bounds.x && box.y>=bounds.y &&
    box.x+box.width<=bounds.x+bounds.width && box.y+box.height<=bounds.y+bounds.height &&
    await painted(page,graph,label);
}

async function directedGeometry(edge, from, to) {
  return edge.evaluate((el,{from,to})=>{
    if (!(el instanceof SVGGeometryElement)) return false;
    const length=el.getTotalLength(), matrix=el.getScreenCTM();
    if (!matrix || length<6) return false;
    const start=el.getPointAtLength(0).matrixTransform(matrix);
    const end=el.getPointAtLength(length).matrixTransform(matrix);
    const d=(p,v)=>Math.hypot(p.x-v[0],p.y-v[1]);
    // Edges may meet the node boundary rather than its center. Require
    // endpoints near their assigned nodes, and original direction, not labels.
    const tolerance=v=>Math.max(v[2]*0.75,18);
    return d(start,from)<=tolerance(from) && d(end,to)<=tolerance(to) &&
      d(start,from)<d(start,to) && d(end,to)<d(end,from);
  },{from,to});
}

async function frame(page) {
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
}

function held() {
  let release;
  const promise=new Promise(resolve=>release=resolve);
  return {promise,release};
}

async function staleRefresh(page, graph, click, pause, older, current, scenario) {
  await click("3D view");
  await graph.locator('[data-graph-node="alpha"]').waitFor();
  const nextNode = scenario==="spatial_stale_run" ? "new-run" :
    scenario==="spatial_same_refresh" ? "current-refresh" : "new-revision";
  let released=false;
  try {
    await click("Refresh graph");
    await pause.promise;
    await click("Refresh graph");
    await current.promise;
    await graph.locator('[data-graph-node="'+nextNode+'"]').click();
    const before=await picture(page,graph);
    const inspector=page.locator("[data-graph-inspector]");
    const text=await inspector.innerText();
    const currentInspected=text.includes(nextNode) && text.includes("app.py");
    const stale=page.waitForResponse(res=>new URL(res.url()).pathname==="/planner/graph");
    older.release(); released=true;
    await (await stale).finished();
    await frame(page);
    return (await graph.locator('[data-graph-node="alpha"],[data-graph-node="older-refresh"]').count())===0 &&
      currentInspected && text===await inspector.innerText() && before===await picture(page,graph);
  } finally {
    if (!released) older.release();
  }
}


async function cameraObservation(page, graph, click) {
  const before=await geometry(graph,true), bitmap=await picture(page,graph);
  const b=await graph.boundingBox();
  await page.mouse.move(b.x+b.width/2,b.y+b.height*0.75);
  await page.mouse.down();
  await page.mouse.move(b.x+b.width*0.82,b.y+b.height*0.30,{steps:12});
  await page.mouse.up();
  await frame(page);
  const rotated=await geometry(graph,true);
  const rotatedPixels=await picture(page,graph);
  await click("Zoom in"); await frame(page);
  const zoomed=await geometry(graph,true);
  const delta=rotated.alpha && rotated.beta && zoomed.alpha && zoomed.beta &&
     distance(zoomed.alpha,zoomed.beta)>distance(rotated.alpha,rotated.beta)*1.08;
  let interaction=moved(before,rotated) && bitmap!==rotatedPixels && delta && rotatedPixels!==await picture(page,graph);
  await click("Zoom out"); await frame(page);
  const zoomedOut=await geometry(graph,true);
  interaction=interaction && zoomedOut.alpha && zoomedOut.beta &&
    distance(zoomedOut.alpha,zoomedOut.beta)<distance(zoomed.alpha,zoomed.beta)*0.94;
  await click("Reset view"); await frame(page);
  const metadata=JSON.stringify(before)===JSON.stringify(await geometry(graph,true)) && bitmap===await picture(page,graph);
  return {interaction,metadata};
}

async function run(config) {
  const {port,scenario,token,projections}=config;
  if (!Number.isInteger(port)||port<1||port>65535) throw Error("Invalid loopback port");
  const origin="http://127.0.0.1:"+port;
  const browser=await chromium.launch({args:["--no-sandbox","--no-zygote","--single-process",
    "--disable-dev-shm-usage","--disable-gpu","--renderer-process-limit=1"]});
  const older=held(), pause=held(), current=held();
  const switching=["spatial_stale","spatial_stale_run","spatial_same_refresh"].includes(scenario);
  const checked=[];
  const normalized=value=>Array.isArray(value)?value.map(normalized):
    value && typeof value==="object"?Object.fromEntries(Object.keys(value).sort().map(k=>[k,normalized(value[k])])):value;
  let foreign=false,writes=false,reads=0,interaction=false,metadata=false;
  try {
    const page=await browser.newPage({viewport:{width:1280,height:800},serviceWorkers:"block",acceptDownloads:true});
    page.setDefaultTimeout(3000);
    await page.route("**/*",async route=>{
      const r=route.request(),u=new URL(r.url());
      writes ||= r.method()!=="GET";
      foreign ||= u.origin!==origin || !["/","/app.js","/app.css","/snapshot","/planner/events","/planner/graph"].includes(u.pathname);
      if(writes||foreign) return route.abort();
      if(u.pathname==="/planner/graph") {
        const revision=u.searchParams.get("revision");
        const run=u.searchParams.get("run");
        if ([...u.searchParams.keys()].sort().join(",")!=="job,revision,run" ||
            u.searchParams.get("job")!=="41" || !["1","2"].includes(revision) ||
            !((revision==="1"?"a":"d").repeat(64)===run || scenario==="spatial_stale_run" && revision==="1" && run==="c".repeat(64)) || r.headers().authorization!=="Bearer "+token) {
          foreign=true; return route.abort();
        }
        reads++;
        const sequence=reads;
        const response=await route.fetch({maxRedirects:0,timeout:4500});
        const view=await response.json();
        let expected=projections["41/"+revision+"/"+run] || {availability:"unavailable"};
        if (scenario==="spatial_same_refresh" && sequence>1) expected={availability:"available",
          nodes:[{id:sequence===2?"older-refresh":"current-refresh",file:"app.py"}],edges:[]};
        checked.push(response.status()===200 &&
          JSON.stringify(normalized(view))===JSON.stringify(normalized(expected)));
        if(switching && sequence===2) {
          pause.release();
          await older.promise;
        }
        await route.fulfill({response});
        if(switching && sequence>=3) current.release();
        return;      }
      return route.continue();
    });
    const button=name=>page.getByRole("button",{name,exact:true});
    const click=name=>button(name).click();
    await page.goto(origin+"/#"+token,{waitUntil:"domcontentloaded"});
    await click("Jobs");
    await page.locator(".card").filter({hasText:"Synthetic Graphify Job 41"}).click();
    await click("Dependency graph");
    const graph=page.locator("svg[data-graph-3d]");
    const inspector=page.locator("[data-graph-inspector]");
    if(switching) {
      interaction=metadata=await staleRefresh(page,graph,click,pause,older,current,scenario);
    } else {
      await click("3D view");
      if(scenario==="spatial_unavailable" || scenario==="spatial_empty") {
        const message="Graph unavailable";
        const notice=page.getByText(message,{exact:true});
        await notice.waitFor();
        metadata=await notice.isVisible() && await graph.locator("[data-graph-node]").count()===0;
        const toggle = name => button(name).getAttribute("aria-pressed");
        await click("List view");
        const listSelected = await toggle("List view")==="true" && await toggle("3D view")==="false";
        await click("3D view");
        const spatialSelected = await toggle("3D view")==="true" && await toggle("List view")==="false";
        await click("List view");
        const downloaded=page.waitForEvent("download");
        await click("Export JSON");
        const exportRecord=JSON.parse(fs.readFileSync(await (await downloaded).path(),"utf8"));
        interaction=listSelected && spatialSelected && await toggle("List view")==="true" &&
          await notice.isVisible() && exportRecord.job_id===41 && exportRecord.revision===1 &&
          exportRecord.outcome==="complete";
      } else {
        await graph.waitFor();
        if(scenario==="spatial_geometry") {
          const nodes=["alpha","beta","gamma","delta","epsilon"];
          const edges=[["alpha","beta"],["beta","gamma"],["gamma","delta"],["alpha","epsilon"]];
          const shape=await geometry(graph);
          const depths=Object.values(shape).map(x=>x[3]);
          const renderedIds = await graph.locator("[data-graph-node]").evaluateAll(items =>
            items.map(n=>n.getAttribute("data-graph-node")).sort());
          const renderedPairs = await graph.locator("[data-graph-source],[data-graph-target]").evaluateAll(items =>
            items.map(n=>[n.getAttribute("data-graph-source"),n.getAttribute("data-graph-target")].join(":")).sort());
          metadata=JSON.stringify(renderedIds)===JSON.stringify([...nodes].sort()) &&
            JSON.stringify(renderedPairs)===JSON.stringify(edges.map(edge=>edge.join(":")).sort()) &&
            depths.every(Number.isFinite) && new Set(depths).size>=3;
          interaction=true;
          for(const id of nodes) {
            interaction=interaction && await painted(page,graph,graph.locator('[data-graph-node="'+id+'"]')) &&
              await readableLabel(page,graph,id);
          }
          for(const [from,to] of edges) {
            const edge=graph.locator('[data-graph-source="'+from+'"][data-graph-target="'+to+'"]');
            if (await edge.count()!==1) { interaction=false; continue; }
            const marker=await edge.evaluate(e=>e.getAttribute("marker-end")||getComputedStyle(e).markerEnd);
            interaction=interaction && !!marker && marker!=="none" && await directedGeometry(edge,shape[from],shape[to]) &&
              await painted(page,graph,edge);
          }
        } else if(scenario==="spatial_camera") {
          ({interaction,metadata}=await cameraObservation(page,graph,click));
        } else if(scenario==="spatial_selection") {
          await graph.locator('[data-graph-node="beta"]').click();
          const value=await inspector.innerText();
          const inEdge=graph.locator('[data-graph-source="alpha"][data-graph-target="beta"]');
          const outEdge=graph.locator('[data-graph-source="beta"][data-graph-target="gamma"]');
          metadata=["beta","app.py","L2","beta_fn"].every(v=>value.includes(v)) && !value.includes("alpha_fn");
          const colors=await Promise.all([inEdge,outEdge].map(e=>e.evaluate(n=>getComputedStyle(n).stroke)));
          interaction=await inEdge.getAttribute("data-graph-highlight")==="incoming" &&
            await outEdge.getAttribute("data-graph-highlight")==="outgoing" && colors[0]!==colors[1]
            && await painted(page,graph,inEdge) && await painted(page,graph,outEdge);
          await graph.locator('[data-graph-node="gamma"]').click();
          const changedStroke=await outEdge.evaluate(n=>getComputedStyle(n).stroke);
          metadata=metadata && (await inspector.innerText()).includes("gamma") &&
            !(await inspector.innerText()).includes("beta_fn") &&
            await outEdge.getAttribute("data-graph-highlight")==="incoming" &&
            changedStroke===colors[0] && changedStroke!==colors[1] && await painted(page,graph,outEdge);
        } else if(scenario==="spatial_controls") {
          await click("List view");
          const label=button("alpha");
          const list=await label.isVisible() && !await graph.isVisible();
          await label.click();
          const listInspector=await inspector.innerText();
          const inspectedAlpha=listInspector.includes("alpha") && listInspector.includes("app.py") &&
            listInspector.includes("alpha_fn") && listInspector.includes("L1") && !listInspector.includes("beta_fn");
          const journal=page.locator('.timeline [data-event-id="1"]');
          await click("Diff"); const away=!await journal.isVisible();
          await click("Timeline"); await journal.waitFor();
          const download=page.waitForEvent("download"); await click("Export JSON");
          const data=JSON.parse(fs.readFileSync(await (await download).path(),"utf8"));
          metadata=data.job_id===41 && data.revision===1 && data.outcome==="complete";
          interaction=list && inspectedAlpha && away && await button("Timeline").isVisible() && await button("Download patch").isVisible();
        }
      }
    }
  } finally { older.release(); await browser.close(); }
  return {interaction,metadata:Boolean(metadata && reads>0 && checked.length===reads && checked.every(Boolean) &&
      (scenario!=="spatial_same_refresh" || reads===3)),no_foreign_requests:!foreign,no_writes:!writes};
}

module.exports={moved,painted,readableLabel,directedGeometry,cameraObservation};
if (require.main===module || module.id==="[eval]") {
  run(JSON.parse(fs.readFileSync(0,"utf8")))
    .then(result=>process.stdout.write(JSON.stringify(result)))
    .catch(error=>{process.stderr.write(error.message);process.exitCode=1;});
}
