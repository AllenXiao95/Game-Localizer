// Execute the Dashboard's form event handlers using its normal API response shapes.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const html = fs.readFileSync(process.argv[2], "utf8");
const start = html.indexOf("const $ =");
const core = html.slice(start, html.indexOf("</script>", start));
const fields = new Map();
function field(id) {
  if (!fields.has(id)) fields.set(id, {
    value: "", addEventListener(name, handler) { this[name] = handler; },
  });
  return fields.get(id);
}
const location = new URL("http://localhost/");
const profile = {id: "fixed", variant: "pts", version: "6.4.0.17"};
const versions = {"": "2.7.010", live: "1.44.0.10", pts: "1.45.0.03"};
const desktopSession = "test-desktop-session";
const requests = [];
let holdPtsRuns;
async function fetch(path, options) {
  const url = new URL(path, location);
  const variant = url.searchParams.get("variant") || "";
  assert.equal(options.headers["X-Localizer-Session"], desktopSession);
  requests.push(url.pathname);
  if (holdPtsRuns && variant === "pts" && url.pathname === "/api/runs") await holdPtsRuns();
  if (options.method === "POST") {
    assert.equal(url.pathname, "/api/tasks/publish");
    assert.equal(options.headers["X-Localizer-Action"], "1");
    assert.deepEqual(JSON.parse(options.body), {run_id: "sample", variant: "pts"});
    return {ok: true, json: async () => ({task_id: "publish-sample"})};
  }
  const responses = {
    "/api/overview": {project: {active_variant: variant, game_version: "1.0.0"}, paths: {}},
    "/api/task-profiles": {enabled: true, profiles: [profile]},
    "/api/runs": {runs: [], suggested_version: versions[variant]},
    "/api/tasks": {tasks: []},
  };
  assert.ok(responses[url.pathname], path);
  return {ok: true, json: async () => responses[url.pathname]};
}

async function main() {
  const context = vm.createContext({
    URL, URLSearchParams, fetch, localizerDesktopSession: desktopSession, setInterval() {},
    document: {getElementById: field, querySelector: field, addEventListener() {}},
    window: {location, history: {replaceState() {}}, addEventListener() {}},
  });
  const run = (code) => vm.runInContext(code, context);
  run(core);
  // Keep the real form bindings, scoped requests, initialization and refresh.
  run("renderVariantOptions = renderTaskProfiles = renderHeader = renderTm = renderTaskStatus = renderRuns = renderPipeline = () => {}");
  await new Promise(setImmediate);
  const version = field("taskVersion");
  assert.equal(version.value, versions[""]);
  assert.equal(requests.filter(path => path === "/api/runs").length, 1);
  version.value = "7.8.12";
  await run("refresh()");
  assert.equal(version.value, "7.8.12");

  field("taskVariant").value = "live";
  await field("taskVariant").change();
  assert.equal(version.value, versions.live);
  field("taskVariant").value = "pts";
  await field("taskVariant").change();
  assert.equal(version.value, versions.pts);

  let release, entered;
  const held = new Promise(resolve => { release = resolve; });
  const started = new Promise(resolve => { entered = resolve; });
  holdPtsRuns = () => { entered(); return held; };
  const late = run('switchVariant("pts")');
  await started;
  await assert.rejects(run('postApi("/api/tasks/run", {})'), /切换资源环境/);
  await run('switchVariant("live")');
  release();
  await late;
  assert.equal(version.value, versions.live);

  field("taskProfile").value = profile.id;
  await field("taskProfile").change();
  await run("refresh()");
  assert.equal(version.value, profile.version);
  const publish = await run('postApi("/api/tasks/publish", { run_id: "sample" })');
  assert.equal(publish.task_id, "publish-sample");
  run('readOnlyTaskNotice = "桌面原型为只读模式。"');
  const count = requests.length;
  await assert.rejects(run('postApi("/api/tasks/publish", { run_id: "sample" })'), /只读模式/);
  assert.equal(requests.length, count);
}
main().catch(error => { console.error(error); process.exitCode = 1; });
