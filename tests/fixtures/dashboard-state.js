// Exercise production handlers without a browser dependency or timer sleeps.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const read = name => require("node:fs").readFileSync(process.argv[2] + "/" + name, "utf8");
const scripts = [read("index.html").split("<script>")[1].split("</script>")[0],
  ...["review-recovery.js", "project-history.js", "workflow-ux.js", "tm-onboarding.js", "tm-audit.js"].map(read)];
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

test("a new project TM is distinct from legacy shadow and migrated stores", () => {
  const {get, run} = page();
  run('overview.tm={available:true,authoritative:false,by_origin:{human:1},legacy_sync:[]}; renderTm(); renderHeader()');
  assert.match(get("tmPanel").innerHTML, /项目 SQLite TM/);
  assert.equal(get("tmChip").textContent, "项目 TM 已连接");
  run('overview.tm.by_origin.legacy=1; renderTm(); renderHeader()');
  assert.match(get("tmPanel").innerHTML, /影子库/);
  assert.match(get("tmChip").textContent, /非权威/);
  run('overview.tm.by_origin={}; overview.tm.legacy_sync=[{}]; renderHeader()');
  assert.match(get("tmChip").textContent, /非权威/);
  run('overview.tm.authoritative=true; renderTm(); renderHeader()');
  assert.match(get("tmPanel").innerHTML, /已切换为权威/);
  assert.equal(get("tmChip").textContent, "TM 已是权威源");
});

test("an old game cannot restore an import preview or upload into a new variant", async () => {
  const {get, run, requests} = page();
  run('dashboard.onboardingEnabled=true; dashboard.onboarding.reset()');
  const lookup = get("onboardInspect").fire("click");
  assert.equal(requests[0].path, "/api/tm/onboard/preview");
  run('selectedVariant="test"; dashboard.onboarding.reset()');
  requests[0].send({can_apply:true, fingerprint:"old"});
  await lookup;
  assert.equal(get("onboardResult").hidden, true);
  assert.equal(get("onboardApply").disabled, true);
  let finish;
  get("onboardFile").files = [{text: () => new Promise(resolve => { finish = resolve; })}];
  const uploading = get("onboardInspect").fire("click");
  run('selectedVariant="live"; dashboard.onboarding.reset()');
  finish('{"schema_version":1,"entries":[]}');
  await uploading;
  assert.equal(requests.length, 1);
});

test("TM audit ignores duplicate clicks and cannot restore a previous environment's snapshot", async () => {
  const {get, requests, run} = page();
  const button = get("tmAuditRun");
  await button.onclick();
  assert.equal(requests.length, 0, "read-only mode");
  run("dashboard.onboardingEnabled=true; dashboard.onboarding.reset()");
  const first = button.onclick();
  await button.onclick();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, "/api/tm/audit");
  run('selectedVariant="other"; dashboard.onboarding.reset()');
  const second = button.onclick();
  requests[0].send({subject:{variant:"first"}});
  await first;
  assert.equal(button.disabled, true);
  assert.equal(get("tmAuditResult").hidden, true);
  requests[1].send({subject:{variant:"other"}, summary:{findings_by_severity:{}},
    storage:{}, correlation:{status:"unavailable"}, findings:[]});
  await second;
  assert.equal(button.disabled, false);
  assert.equal(JSON.parse(get("tmAuditReport").value).subject.variant, "other");
  get("tmAuditScope").onchange();
  assert.equal(get("tmAuditReport").value, "");
  assert.equal(get("tmAuditResult").hidden, true);
});

test("TM onboarding binds the review to its preview and refreshes coverage after inserting", async () => {
  const {w, get, run} = page();
  run('dashboard.onboardingEnabled=true; dashboard.onboarding.reset(); currentPreflight={id:"old"}');
  const calls = [];
  let saved = false;
  w.refresh = async () => {};
  get("onboardMessage").append = () => {};
  w.postApi = async (path, body) => {
    calls.push({path, body});
    if (path.endsWith("/apply")) {
      saved = true;
      return {receipt_id:"receipt", written:1};
    }
    const status = saved ? "covered" : "candidate";
    return {
      project_id:"new", input:"resources", fingerprint:"hash", total:1, can_apply:!saved,
      plan:{extracted_units:1, tm_hits:Number(saved), by_match_scope:{}}, counts:{[status]:1},
      rows:[{status, logical_key:"<unsafe>", source_text:"Start", translation:"开始"}],
    };
  };
  await get("onboardInspect").fire("click");
  assert.match(get("onboardBody").innerHTML, /&lt;unsafe&gt;/);
  assert.equal(get("onboardApply").disabled, true);
  get("onboardActor").value = " reviewer ";
  await get("onboardActor").fire("input");
  assert.equal(get("onboardApply").disabled, true);
  get("onboardAttest").checked = true;
  await get("onboardAttest").fire("change");
  assert.equal(get("onboardApply").disabled, false);
  await get("onboardApply").fire("click");
  await new Promise(setImmediate);
  assert.equal(calls[1].path, "/api/tm/onboard/apply");
  assert.equal(calls[1].body.fingerprint, "hash");
  assert.equal(calls[1].body.accepted_by, "reviewer");
  assert.equal(calls[2].path, "/api/tm/onboard/preview");
  assert.equal(run("currentPreflight"), null);
  assert.equal(get("onboardAttest").checked, false);
  assert.equal(get("onboardReview").hidden, true);
  assert.equal(get("onboardApply").disabled, true);
});

test("only the latest tokenizer probe can update settings, even after returning to the original model", async () => {
  const {w, get, requests, run, flush} = page();
  const fields = {
    "provider.model": "api-model", "provider.tokenizer.model": "owner/one",
    "provider.tokenizer.revision": "old", "provider.tokenizer.local_files_only": false,
    "build.encryption": "none", "build.password_env": null,
  };
  const controls = Object.keys(fields).map(key => {
    const input = get(key === "provider.tokenizer.model" ? "configTokenizer" : key);
    input.dataset.setting = key;
    input.toggleAttribute = noop;
    // DOM controls stringify boolean values assigned via .value.
    let value = "";
    Object.defineProperty(input, "value", {get: () => value, set: next => {value = String(next);}});
    return input;
  });
  get("configPanel").querySelectorAll = selector => selector === "[data-setting]" ? controls : [];
  get("configTokenizerOptions").replaceChildren = noop;
  w.clearTimeout = noop;
  w.document.body = get("body");
  run('overview.provider={model:"api-model",tokenizer:{model:"owner/one",revision:"old"}}');
  run(read("project-config.js"));
  run("dashboard.settings.init(true)");
  flush();
  const open = run("dashboard.settings.open()");
  requests[1].send({variant:"", revision:"document", fields, paths:{}, adapters:[], cached_tokenizers:[]});
  await open;
  flush();
  assert.equal(requests.length, 2, "opening the form reuses the initialization check");
  const select = async (node, value) => {
    node.value = value;
    await get("configFields").fire("input", node);
    await get("configFields").fire("change", node);
    flush();
  };
  await select(get("configTokenizer"), "owner/two");
  assert.equal(get("provider.tokenizer.revision").value, "");
  await select(get("configTokenizer"), "owner/one");
  await select(get("provider.model"), "another-api-model");
  assert.equal(requests.length, 5);
  assert.match(requests[4].path, /config\/tokenizer\?model=owner%2Fone&revision=$/);
  requests[4].send({status:"ready", source:"correct snapshot"});
  await new Promise(setImmediate);
  requests[0].send({status:"missing"});
  requests[2].reject(Error("previous model"));
  requests[3].send({status:"ready", source:"outdated snapshot"});
  await new Promise(setImmediate);
  assert.equal(get("configTokenizerStatus").dataset.status, "ready");
  assert.equal(get("configTokenizerSource").textContent, "correct snapshot");
  await select(get("configTokenizer"), "");
  assert.equal(get("configTokenizerStatus").dataset.status, "builtin");
  assert.equal(requests.length, 5, "the built-in estimator needs no files");
  const download = get("configTokenizerDownload");
  assert.equal(download.hidden, true);
  await select(get("configTokenizer"), "owner/three");
  await select(get("provider.tokenizer.revision"), "v3");
  requests[6].send({status:"missing"});
  await new Promise(setImmediate);
  assert.equal(download.hidden, false);
  await select(get("provider.tokenizer.local_files_only"), "true");
  assert.equal(download.disabled, true);
  await select(get("provider.tokenizer.local_files_only"), "false");
  assert.equal(download.disabled, false);
  const calls = [];
  let finish;
  w.postApi = (path, body) => new Promise(resolve => {
    calls.push({path, ...body});
    finish = resolve;
  });
  const pending = download.fire("click");
  await download.fire("click");
  assert.equal(get("configTokenizerStatus").dataset.status, "downloading");
  assert.equal(get("configFields").disabled, true);
  assert.deepEqual(calls, [{
    path:"/api/config/tokenizer/download", revision:"document", model:"owner/three", tokenizer_revision:"v3",
  }]);
  finish({status:"missing", downloaded:true, cached_tokenizers:[]});
  await pending;
  assert.equal(get("configTokenizerStatus").dataset.status, "download-error");
  assert.equal(download.disabled, false);
  const retry = download.fire("click");
  finish({status:"ready", downloaded:true, source:"verified", cached_tokenizers:[]});
  await retry;
  requests[5].send({status:"missing"});
  await new Promise(setImmediate);
  assert.equal(get("configTokenizerStatus").dataset.status, "ready");
  assert.equal(get("configTokenizerSource").textContent, "verified");
  assert.equal(download.hidden, true);
  assert.equal(get("configFields").disabled, false);
  assert.equal(get("provider.model").value, "another-api-model");
  assert.equal(get("configCheck").disabled, false, "the form retains its unsaved draft");
});
