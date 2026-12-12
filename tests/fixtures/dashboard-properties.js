// Run the server's assembled extension scripts with an offline DOM/event adapter.
"use strict";
const assert = require("node:assert/strict");
const vm = require("node:vm");
const html = require("node:fs").readFileSync(0, "utf8");
const noop = () => {};
class Element {
  constructor(id) {
    this.id = id;
    this.dataset = {};
    this.isConnected = true;
    this.attrs = new Map();
    this.handlers = {};
    this.classList = {add: noop, remove: noop, toggle: noop};
  }
  setAttribute(k, v) { this.attrs.set(k, v); }
  getAttribute(k) { return this.attrs.get(k); }
  hasAttribute(k) { return this.attrs.has(k); }
  removeAttribute(k) { this.attrs.delete(k); }
  closest(s) { return s.split(",").includes("#" + this.id) ? this : null; }
  addEventListener(type, fn) { (this.handlers[type] ??= []).push(fn); }
  dispatchEvent(e) { for (const fn of this.handlers[e.type] || []) fn(e); }
  querySelectorAll(s) {
    return s === "[data-ux-scope]" ? Object.values(nodes).filter(n => n.dataset.uxScope) : [];
  }
  querySelector(selector) { return selector === ".tab-group-label" ? this.label : null; }
  insertBefore(node) { this.label = node; }
}
const nodes = {};
for (const id of ["localeToggle", "workflowUxStyle", "tabBody", "tabs", "runlist",
                  "preflightTask", "confirmPreflightStale", "unitDraft", "unitCommit",
                  "publishRelease", "publishMessage", "confirmRunStale"]) nodes[id] = new Element(id);
const document = new Element();
const $ = id => nodes[id];
const timers = [], observers = [], prompts = [];
document.createElement = () => new Element();
document.createTreeWalker = () => ({nextNode: () => null});
document.getElementById = $;
document.documentElement = {};
const env = vm.createContext({
  document, $, Element, Node: {TEXT_NODE: 3}, NodeFilter: {SHOW_TEXT: 4},
  MutationObserver: class { constructor(fn) { observers.push(fn); } observe() {} },
  CustomEvent: class { constructor(type) { this.type = type; } },
  navigator: {language: "zh"}, addEventListener: noop, setTimeout: fn => timers.push(fn),
  confirm: text => { prompts.push(text); return false; },
  selectedRun: "ours", activeTab: "review", detail: {}, runs: [], tasks: [], review: {selected: 0},
  currentPreflight: null, postApi: noop, renderTab: noop, renderTaskStatus: noop,
  renderRuns: noop, renderPreflight: noop, renderPipeline: noop, renderReview: noop,
  invalidatePreflight: noop, loadReviewQueue: noop, renderTabs: noop,
});
env.window = env;
for (const [, source] of html.matchAll(/<script>([\s\S]*?)<\/script>/g)) vm.runInContext(source, env);
const flush = () => { while (timers.length) timers.shift()(); };
const ux = env.LocalizerWorkflowUX, i18n = env.LocalizerI18n;
assert.equal(observers.length, 1);

function click(container, target) {
  const event = {type: "click", target, preventDefault() { this.cancelled = true; },
    stopImmediatePropagation() { this.stopped = true; }};
  container.dispatchEvent(event);
  return Boolean(event.cancelled && event.stopped);
}

// 225aa14, ef006eb, 6f5b0ce: delegated navigation and untouched operator input across locale cycles.
for (const locale of ["en-US", "zh-CN", "en-US"]) {
  const en = locale === "en-US";
  i18n.setLocale(locale);
  flush();
  const toggle = $("localeToggle");
  assert.equal(toggle.textContent, en ? "中文" : "EN");
  for (const parentElement of [toggle, $("tabs")]) {
    const target = {parentElement, nodeValue: "工作流"};
    parentElement.setAttribute("title", "工作流");
    observers[0]([{type: "characterData", target}, {type: "attributes", target: parentElement}]);
    const expected = en && parentElement !== toggle ? "Workflow" : "工作流";
    assert.equal(target.nodeValue, expected);
    assert.equal(parentElement.getAttribute("title"), expected);
  }
  assert.ok($("tabs").label, "workflow label must be translatable DOM text");
  assert.equal(i18n.translateText($("tabs").label.textContent), en ? "Workflow" : "工作流");
  assert.ok(document.querySelectorAll("[data-ux-scope]").length >= 6, "mutation controls have scopes");
  for (const node of document.querySelectorAll("[data-ux-scope]")) {
    const description = node.getAttribute("aria-description");
    assert.ok(description.startsWith(en ? "Affects" : "影响对象"), description);
    assert.equal(/\p{Script=Han}/u.test(description), !en, description);
  }
  $("tabBody").dispatchEvent({type: "input", target: {matches: () => true}});
  for (const [id, selector, key, current, other] of [
    ["tabs", "button[data-tab]", "tab", "review", "qa"],
    ["runlist", ".run[data-run]", "run", "ours", "other"],
    ["tabBody", "#reviewQueue .qitem[data-idx]", "idx", 0, 1],
  ]) {
    for (const value of [current, other, other]) {
      const target = {dataset: {[key]: value}, closest(s) { return s === selector ? this : null; }};
      const before = prompts.length;
      assert.equal(click($(id), target), value !== current);
      assert.equal(prompts.length - before, Number(value !== current));
      if (value !== current) assert.match(prompts.at(-1), en ? /uncommitted review/ : /未提交的审查/);
    }
  }
}

// 8df4c7a: validation may stop a mutation before it makes a request.
for (const id of ["unitCommit", "unitDraft", "preflightTask", "confirmPreflightStale"]) {
  for (let repeats = 1; repeats <= 4; repeats++) {
    assert.equal(click(document, $(id)), false);
    for (let j = 0; j < repeats; j++) assert.ok(click(document, $(id)));
    flush();
    assert.ok(!$(id).hasAttribute("aria-busy"));
  }
}

// 71627f2, 8eeb7a4, 4f11002: dynamic text retains payloads, even across injected catalogs.
for (const n of [1, 11, 999, 1000, 2147483647]) {
  env.currentPreflight = {stale_formal: {count: n}};
  env.detail = {task: {confirmation: {count: n}}};
  ux.refresh();
  const next = ux.workflowRecommendation({hasRun: false, staleCount: n});
  assert.equal(next.id, "resolve-stale");
  for (const source of [next.detail, $("confirmPreflightStale").textContent, $("confirmRunStale").textContent]) {
    const result = i18n.translateText(source);
    assert.ok(result.includes(String(n)) && !/\p{Script=Han}/u.test(result), result);
  }
}
env.activeTab = "artifact";
for (const runStatus of ["running", "waiting_confirmation", "queued"]) {
  for (const status of ["queued", "running"]) {
    for (const order of [0, 1, 2]) {
      const task_id = (123456789 + 1000 * order + runStatus.length * 10000).toString(16) + "-publish";
      env.tasks = [{kind: "publish", run_id: "other", task_id: "wrong", status},
                   {kind: "run", run_id: "ours", status: runStatus}];
      assert.equal(ux.workflowRecommendation(ux.snapshot()).id, "live");
      env.tasks.splice(order, 0, {kind: "publish", run_id: "ours", task_id, status});
      const state = ux.snapshot();
      assert.equal(ux.workflowRecommendation(state).id, "publish-running");
      assert.equal(ux.stepStates(state).find(([key]) => key === "publish")[2], "running");
      $("publishRelease").disabled = false;
      env.LocalizerWorkflowPublishUX.decorate();
      assert.equal($("publishRelease").disabled, true);
      const message = i18n.translateText($("publishMessage").textContent);
      assert.equal(message, `Publish task ${task_id.slice(0, 8)} is running; waiting for the run-scoped receipt.`);
    }
  }
}
