// Exercise production handlers without a browser dependency or timer sleeps.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const read = name => require("node:fs").readFileSync(process.argv[2] + "/" + name, "utf8");
const scripts = [read("index.html").split("<script>")[1].split("</script>")[0],
  ...["review-recovery.js", "project-history.js", "workflow-ux.js"].map(read)];
const noop = () => {};

function page() {
  const nodes = new Map(), requests = [], timers = [];
  const node = id => ({
    id, value: "", dataset: {}, events: {}, isConnected: true,
    classList: { add: noop, toggle: noop }, setAttribute: noop, getAttribute: noop, removeAttribute: noop,
    querySelector: noop, querySelectorAll: () => [], insertBefore: noop, appendChild: noop,
    closest(s) { return s.split(",").includes("#" + id) ? this : null; },
    addEventListener(k, fn) { (this.events[k] ??= []).push(fn); },
    fire(k, target = this) { return Promise.all(this.events[k].map(fn => fn({target}))); },
  });
  const get = id => {
    if (["pipeline", "autoRefresh", "projectStateTabs"].includes(id)) return null;
    if (!nodes.has(id)) nodes.set(id, node(id));
    return nodes.get(id);
  };
  get("tmPanel").parentElement = node();
  const document = Object.assign(node(), {getElementById: get, querySelector: get, createElement: node});
  const w = vm.createContext({
    document, URL, URLSearchParams, addEventListener: noop, setInterval: noop,
    location: new URL("http://localhost/"), history: {replaceState: noop},
    setTimeout: fn => timers.push(fn),
    fetch: path => new Promise((resolve, reject) => requests.push({
      path, send: data => resolve({ok: true, json: async () => data}), reject,
    })),
  });
  w.window = w;
  const run = expr => vm.runInContext(expr, w);
  scripts.forEach(run);
  requests.length = 0; // Leave the boot-time requests pending.
  run('overview={project:{game_version:"v1"}}; selectedRun="one"; detail={}; bindTaskForm()');
  return {w, get, requests, run, flush() { while (timers.length) timers.shift()(); }};
}

test("editing a plan input revokes a pending preflight, including change-and-undo", async () => {
  for (const field of ["taskMode", "taskVersion", "taskSource", "taskDotenv"]) {
    for (const undo of [false, true]) {
      const {get, requests, run} = page();
      const result = get("preflightTask").fire("click");
      for (const value of undo ? ["changed", ""] : ["changed"]) {
        get(field).value = value;
        await get(field).fire(field === "taskMode" ? "change" : "input");
      }
      requests[0].send({preflight_id: "old", plan_fingerprint: "abc"});
      await result;
      assert.equal(run("currentPreflight"), null, field);
      assert.equal(get("launchTask").disabled, true);
    }
  }
});

test("QA and review row results follow the last selection for every response order", async () => {
  for (const order of ["012", "021", "102", "120", "201", "210"]) {
    const {w, get, requests, run} = page();
    const qa = [1, 2, 3].map(() => w.loadQa());
    for (const i of order) {
      requests[i].send({available: true, total: Number(i), issues: []});
      await qa[i];
    }
    assert.equal(get("qaCount").textContent, "2 条", order);
    requests.length = 0;
    run('review.view="empty_translation"; review.rows=[{stable_identity:"x"},{stable_identity:"y"}]');
    w.renderUnitDetail = unit => { get("reviewDetail").textContent = unit.value; };
    const rows = [0, 1, 0].map(index => w.selectReviewRow(index));
    for (const i of order) {
      requests[i].send({value: i});
      await rows[i];
    }
    assert.equal(get("reviewDetail").textContent, "2", order);
    assert.equal(run("review.detail.value"), "2");
  }
});

test("a stale review session never replaces the live tab", async () => {
  for (const fail of [true, false]) {
    const {w, get, requests, run} = page();
    w.viewLive = () => "live";
    const pending = run('activeTab="review"; renderTab()');
    await run('activeTab="live"; renderTab()');
    if (fail) requests[0].reject(Error("late"));
    else requests[0].send({available: false, reason: "late"});
    await pending;
    assert.equal(get("tabBody").innerHTML, "live");
  }
});

test("review version falls back to project metadata without a task or release", () => {
  const {run} = page();
  assert.match(run('review.session={counters:{},notes:{}}; reviewShell()'), /value="v1"/);
});

test("history and recovery ignore older responses, including failures", async () => {
  for (const fail of [true, false]) {
    const {get, requests, run} = page();
    const old = get("historySearch").fire("click"), latest = get("historyRefresh").fire("click");
    requests[1].send({total: 0, log_revision: "new"});
    await latest;
    if (fail) requests[0].reject(Error("late"));
    else requests[0].send({total: 0, log_revision: "old"});
    await old;
    assert.match(get("historySummary").innerHTML, /new/);
    assert.doesNotMatch(get("historyQueue").innerHTML, /late/);
    const recovery = run('review.session={counters:{}}; review.view="recovery"; loadReviewQueue()');
    const glossary = run('review.view="glossary"; loadReviewQueue()');
    requests[3].send({clusters: []});
    await glossary;
    if (fail) requests[2].reject(Error("late"));
    else requests[2].send({operations: []});
    await recovery;
    assert.match(get("reviewQueue").innerHTML, /没有术语违规/);
  }
});

test("completing one POST releases only the originating control", async () => {
  for (const first of [0, 1]) {
    const {w, get, requests, flush} = page();
    const controls = [get("unitCommit"), get("unitDraft")];
    const posts = controls.map(control => {
      w.document.fire("click", control);
      return w.postApi("/api/review/decisions", {});
    });
    requests[first].send({});
    await posts[first];
    flush();
    assert.equal(controls[first].dataset.uxBusy, "false");
    assert.equal(controls[1 - first].dataset.uxBusy, "true");
    requests[1 - first].send({});
    await Promise.all(posts);
    flush();
    assert.equal(controls[1 - first].dataset.uxBusy, "false");
  }
});

test("a project switch commits one variant, even if older metadata finishes last", async () => {
  const {w, run} = page();
  const resolvers = {};
  w.api = (path, variant = run("selectedVariant")) => {
    if (path === "/api/overview") return Promise.resolve({
      project: {active_variant: variant, game_version: variant}, paths: {},
    });
    if (path === "/api/tasks") return new Promise(resolve => { resolvers[variant] = resolve; });
    return Promise.resolve({profiles: [], runs: []});
  };
  const slow = w.switchVariant("live");
  await new Promise(setImmediate);
  const fast = w.switchVariant("pts");
  await new Promise(setImmediate);
  resolvers.pts({tasks: []});
  await fast;
  resolvers.live({tasks: [{run_id:"wrong"}]});
  await slow;
  assert.equal(run("selectedVariant"), "pts");
  assert.equal(run("tasks.length"), 0);
  assert.equal(run("overview.project.active_variant"), "pts");
});

test("local checks cannot annotate an edit made after submission", async () => {
  const {get, run, requests} = page();
  run('activeTab="review"; renderUnitDetail({stable_identity:"one",source_text:"text"})');
  const check = get("unitCheck").fire("click");
  await get("tabBody").fire("input", {matches: () => true});
  requests[0].send({verdicts: [], not_evaluated: []});
  await check;
  assert.ok(!get("unitResult").innerHTML);
});

test("a successful draft save advances its revision without erasing ongoing edits", async () => {
  const {get, run, requests} = page();
  run('activeTab="review"; review.session={log_revision:"r0"}');
  const save = run('markReview("entry","draft","first version")');
  get("reviewDetail").innerHTML = "unsaved changes";
  await get("tabBody").fire("input", {matches: () => true});
  requests[0].send({log_revision:"r1"});
  await new Promise(setImmediate);
  assert.equal(requests.length, 1, "editing must suppress the queue reload");
  await save;
  assert.equal(run("review.session.log_revision"), "r1");
  assert.equal(get("reviewDetail").innerHTML, "unsaved changes");
});
