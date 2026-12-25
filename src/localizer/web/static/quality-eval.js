/* Offline quality checks and the shared, read-only TM policy comparison. */
(() => {
  "use strict";
  const root = document.getElementById("qualityEval");
  if (!root || !window.LocalizerDashboard) return;
  const reasons = {
    explicit_context: "显式语境相同", shared_path: "仅路径相同", dominant_variant: "多数译法一致", presentation_only: "仅排版不同",
    coordinate: "同坐标原文匹配", same_context: "语境一致", same_group: "同组同文",
    same_key: "文件变化，键相同", same_leaf: "同名末级键", context_shift: "语境不同",
    group_shift: "分组变化", missing_context: "语境证据不足", different_adapter: "资源格式不同",
    weak_context: "仅有弱关联", numbered_consensus: "同文件编号系列一致",
    legacy_siblings: "同组旧库多坐标一致",
    legacy_consensus: "仅旧库译文一致", reviewed_conflict: "已审核译文不一致", target_qa: "目标校验未通过",
    stale_embedded: "资源内译文已过期", unverified_pair: "配对译文待核对",
    rejected_embedded: "资源内译文未通过审核", embedded: "资源内译文", unmatched: "未命中", filtered: "已过滤",
  };
  const actions = {reuse: "复用", reference: "仅供人工参考", review: "需复核", blocked: "已阻止", translate: "待译", filtered: "已过滤"};
  function detail(item) {
    if (!item) return "";
    const previous = item.previous_key ? `<span class="mono" data-i18n-raw> ← ${esc(item.previous_file)} · ${esc(item.previous_key)}</span>` : "";
    return `<small><span>${esc(actions[item.action] || item.action)}</span> · <span>${esc(reasons[item.reason] || item.reason)}</span>${previous}</small>`;
  }
  dashboard.reuseDetail = detail;
  function projectReview(a) {
    const review = a.review, e = a.evidence;
    if (!review || !e) return "";
    return `<details><summary><span>整库复核</span> · <span>待核对</span> ${num(review.review_groups)} · <span>评分高于</span> ${num(review.threshold)}</summary>
      <div class="rowflex"><span>同语境异译组</span> ${num(review.same_context_groups)} · <span>未超过阈值</span> ${num(review.below_or_equal)}</div>
      <div class="rowflex"><span>已解析译文</span> ${num(review.checked)} · <span>同文异译原文</span> ${num(review.variable_sources)}
      · <span>结构证据</span> ${num(e.structural || 0)} · <span>弱证据</span> ${num(e.weak || 0)}</div>
      <small>仅统计当前资源范围。异译可能合理，请结合语境核对。</small>
      <ul>${review.examples.map(r => `<li><b>${num(r.confidence)} / 100</b> · <span>${esc(reasons[r.reason] || r.reason)}</span> · <span data-i18n-raw>${esc(r.previous_file)} · ${esc(r.previous_key)} ↔ ${esc(r.file)} · ${esc(r.key)}</span></li>`).join("")}</ul>
    </details>`;
  }
  dashboard.reuseSummary = (a) => {
    if (!a?.classic || !a?.contextual) return "";
    const line = (key, label) => `<div><strong>${label}</strong> ${a.policy === key ? '<span class="chip">当前方案</span>' : ""}
      <span>命中</span> ${num(a[key].hits)} · <span>待译</span> ${num(a[key].pending)}</div>`;
    const blocked = (a.actions.review || 0) + (a.actions.blocked || 0);
    return `<section class="resource-coverage note"><div class="rowflex">${line("classic","兼容策略")}${line("contextual","按语境复用")}</div>
      ${blocked ? `<div class="warn"><b>${num(blocked)}</b> <span>条需先复核。请在项目状态中接入已审核的当前坐标译文。</span></div>` : ""}
      ${projectReview(a)}
      ${a.examples.length ? `<details><summary>复用依据（最多 30 条）</summary><ul>${a.examples.map(item =>
        `<li><span class="mono" data-i18n-raw>${esc(item.file)} · ${esc(item.key)}</span> ${detail(item)}</li>`).join("")}</ul></details>` : ""}</section>`;
  };

  const inputs = ["evalCases", "evalCandidates", "evalBaseline"].map(id => $(id));
  const [cases, candidates, baseline] = inputs;
  const suite = $("evalSuite"), output = $("evalResults"), compare = $("evalCompare");
  const run = $("evalRun"), blind = $("evalBlind"), demo = $("evalDemo"), report = $("evalReport");
  const feedback = $("evalMessage");
  const validate = $("evalValidate"), picker = $("evalFile");
  const imports = [$("evalImportCases"), $("evalImportCandidates"), $("evalImportBaseline")];
  let sequence = 0;
  function busy(active) {
    run.disabled = blind.disabled = validate.disabled = active;
    demo.disabled = active || inputs.some(x => x.value.trim());
    imports.forEach((button, i) => { button.disabled = active || Boolean(inputs[i].value.trim()); });
  }
  function invalidate() {
    sequence++;
    feedback.textContent = compare.textContent = report.value = $("evalSummary").textContent = "";
    output.hidden = compare.hidden = true;
    root.querySelector(".taskgrid").hidden = false;
    $("evalHint").hidden = false;
    busy(false);
  }
  function reset() {
    root.hidden = !dashboard.onboardingEnabled;
    inputs.forEach(x => { x.value = ""; });
    suite.value = "dev";
    invalidate();
  }
  function read(field, allowReport) {
    const raw = field.value.trim();
    if (!raw) return null;
    let data;
    try { data = JSON.parse(raw); }
    catch { return raw.split(/\r?\n/).filter(x => x.trim()).map(line => JSON.parse(line)); }
    if (allowReport && data?.report_version) return data;
    return Array.isArray(data) ? data : [data];
  }
  imports.forEach((button, i) => button.onclick = () => {
    const id = sequence;
    picker.value = "";
    picker.multiple = i === 0;
    picker.onchange = async () => {
      const files = Array.from(picker.files);
      picker.value = "";
      if (id !== sequence || !files.length) return;
      busy(true);
      try {
        if (files.reduce((sum, file) => sum + file.size, 0) > 4 * 1024 * 1024) {
          throw new Error("评测请求最大为 4 MiB。");
        }
        const decoder = new TextDecoder("utf-8", {fatal:true});
        const docs = [];
        for (const file of files) {
          const text = decoder.decode(await file.arrayBuffer());
          if (id !== sequence) return;
          if (!text.trim() || (files.length > 1 && text.trimStart().startsWith("["))) {
            throw new Error("请选择非空文件。多选时只支持 JSONL。");
          }
          docs.push(text);
        }
        inputs[i].value = docs.join("\n");
        invalidate();
      } catch (error) {
        if (id !== sequence) return;
        feedback.textContent = error instanceof TypeError ? "请使用 UTF-8 编码的文件。" : error.message;
        busy(false);
      }
    };
    picker.click();
  });
  function example() {
    const base = {schema_version:1, source_locale:"en-US", target_locale:"zh-Hans", domain:"game-ui",
                  provenance:{kind:"synthetic", license:"GPL-3.0-or-later"}};
    const rows = [
      {...base, id:"ui.noun.001", source:"Save", context:{role:"menu noun",
       semantic_review:[{kind:"item",accept:["存档","存档文件"],avoid:["保存"]}]}, references:["存档"],
       assertions:[{name:"forbidden_renderings", severity:"hard", params:{tokens:["保存"]}}]},
      {...base, id:"ui.action.002", source:"Save", context:{role:"action",
       semantic_review:[{kind:"action",accept:["保存","储存"]}]}, references:["保存"],
       assertions:[{name:"required_tokens", severity:"hard", params:{tokens:["保存"]}}]},
      {...base, id:"ui.format.003", source_locale:"ja-JP", source:"{name} × 3",
       assertions:[{name:"placeholder_integrity", severity:"hard"},{name:"number_fidelity", severity:"hard"}]},
    ];
    const jsonl = list => list.map(row => JSON.stringify(row)).join("\n");
    const translations = texts => jsonl(rows.map((row,i) => ({case_id:row.id,text:texts[i]})));
    cases.value = jsonl(rows);
    candidates.value = translations(["存档","保存","{name} × 3"]);
    baseline.value = translations(["保存","保存","{name} × 2"]);
    suite.value = "dev";
    invalidate();
  }
  function semanticSummary(r) {
    if (!r?.covered_cases) return '<small>未声明语义判据</small>';
    const flags = r.checks.filter(c => c.needs_review);
    const diff = r.comparison;
    return `<div class="rowflex"><strong>语义复核</strong>
      <span>有判据</span> ${num(r.covered_cases)} · <span>未评</span> ${num(r.unchecked_cases)} ·
      <span>待核对</span> ${num(r.review_cases)} · <span>评分高于</span> ${num(r.threshold)} · <span>未超过阈值</span> ${num(r.below_or_equal)} · <span>可比术语组</span> ${num(r.comparable_groups)}
      ${diff ? `· <span>新增提示</span> ${num(diff.new_flags.length)} · <span>已消除</span> ${num(diff.cleared_flags.length)}` : ""}</div>
      ${flags.length ? `<details open><summary>语义提示</summary><ul data-i18n-raw>${flags.map(c =>
        `<li>${num(c.confidence)} / 100 · ${esc(c.case_id)} · ${esc(c.kind)} · ${esc(c.code)} ${esc(c.avoided.concat(c.matched).join(" / "))}</li>`).join("")}</ul></details>` : ""}`;
  }
  function usage(metrics, m) {
    const any = ["input_tokens","output_tokens","requests","retries","latency_ms","cost","edit_ms"]
      .some(k => metrics[k] != null);
    if (!any) return "";
    return `<div class="rowflex"><span>Token 入/出 <b>${m("input_tokens")} / ${m("output_tokens")}</b></span>
      <span>请求 <b>${m("requests")}</b></span><span>重试 <b>${m("retries")}</b></span><span>累计请求耗时 <b>${m("latency_ms")} ms</b></span>
      <span>费用 <b>${m("cost")}</b></span><span>每个通过用例的费用 <b>${m("cost_per_pass")}</b></span>
      <span>人工修订 <b>${m("edit_ms")} ms</b></span></div>`;
  }
  function comparisonSummary(diff) {
    if (!diff) return "";
    const change = key => {
      const n = diff.delta[key];
      if (n == null) return "—";
      return (n > 0 ? "+" : "") + esc(Number(n.toPrecision(9)));
    };
    return `<div class="eval-delta">
      <strong>相对基线的变化</strong>
      <div class="rowflex">
        <span>通过用例 <b>${change("passed_cases")}</b></span>
        <span>硬性失败 <b>${change("hard_failures")}</b></span>
        <span>参考一致 <b>${change("reference_matches")}</b></span>
      </div>
      ${usage(diff.delta,change)}
      <small>正值表示增加，横线表示缺少可比数据。</small></div>`;
  }
  function validationSummary(result) {
    feedback.innerHTML = `<div class="note rowflex"><strong class="ok">用例校验通过</strong>
      <span>用例</span> ${num(result.case_count)} · <span>检查项</span> ${num(result.assertion_count)}
      · <span>来源</span> <span data-i18n-raw>${esc(Object.keys(result.provenance_kinds).join(", "))}</span>
      · <span>评测集指纹</span> <span class="mono" data-i18n-raw>${esc(result.fingerprint.slice(0,12))}</span></div>`;
    busy(false);
  }
  function render(result) {
    const diff = result.comparison, metrics = result.metrics, votes = result.blind_review;
    const m = key => metrics[key] == null ? "—" : esc(metrics[key]);
    const failed = result.checks.filter(check => !check.passed);
    $("evalSummary").innerHTML = `<div class="note">
      <div class="rowflex"><strong class="${result.gate_passed ? "ok" : "err"}">${result.gate_passed ? "评测通过" : "评测未通过"}</strong>
      <span>通过用例 <b>${result.passed_cases} / ${result.case_count}</b></span>
      <span>参考一致 <b>${result.references.matched} / ${result.references.total}</b></span>
      ${diff ? `<span>新增失败 <b>${diff.regressions.length}</b></span><span>已修复 <b>${diff.fixes.length}</b></span>` : ""}</div>
      ${semanticSummary(result.semantic_review)}
      ${usage(metrics,m) || "<small>未提供完整的用量、耗时或费用数据。</small>"}
      ${comparisonSummary(diff)}
      ${votes ? `<div class="rowflex"><span>偏好候选 <b>${votes.candidate}</b></span><span>偏好基线 <b>${votes.baseline}</b></span>
        <span>相当 <b>${votes.tie}</b></span><span>均需修订 <b>${votes.revise}</b></span></div>` : ""}
      </div>${failed.length ? `<div class="scroll"><table><thead><tr><th>用例</th><th>检查项</th><th>失败原因</th></tr></thead>
      <tbody data-i18n-raw>${failed.map(c=>`<tr><td>${esc(c.case_id)}</td><td>${esc(c.assertion)}</td><td>${esc(c.code)}</td></tr>`).join("")}</tbody></table></div>` : ""}`;
    report.value = JSON.stringify(result, null, 2);
    compare.hidden = true;
    output.hidden = false;
    root.querySelector(".taskgrid").hidden = false;
    $("evalHint").hidden = false;
    busy(false);
  }
  function startReview(payload, result) {
    const lookup = arr => new Map(arr.map(x => [x.case_id,x.text]));
    const a = lookup(payload.candidates), b = lookup(payload.baseline);
    const votes = {candidate:0,baseline:0,tie:0,revise:0,rows:[]};
    const started = performance.now();
    let index = 0;
    function next() {
      const row = payload.cases[index], flip = Math.random() < 0.5;
      const pair = [a.get(row.id),b.get(row.id)];
      if (flip) pair.reverse();
      compare.innerHTML = `<div class="note"><b>${index+1} / ${payload.cases.length}</b>
        <p data-i18n-raw>${esc(row.source)} · ${esc(row.source_locale)} → ${esc(row.target_locale)}</p>
        <p data-i18n-raw>${row.context ? esc(JSON.stringify(row.context, (key, val) => key === "semantic_review" ? undefined : val)) : ""}</p>
        <div class="taskgrid">${pair.map((t,i) => `<button type="button" class="secondary" data-i18n-raw>${i?"B":"A"} · ${esc(t)}</button>`).join("")}</div>
        <div class="actions"><button class="secondary" type="button">相当</button><button class="secondary" type="button">均需修订</button>
        <button class="secondary" type="button">退出对比</button></div></div>`;
      compare.querySelectorAll("button").forEach((button,i) => button.onclick = () => {
        if (i === 4) return invalidate();
        const choice = i < 2 ? (Boolean(i) === flip ? "candidate" : "baseline") : (i === 2 ? "tie" : "revise");
        votes[choice]++;
        votes.rows.push({case_id:row.id,choice});
        if (++index < payload.cases.length) next();
        else render({...result, blind_review:{...votes,review_ms:Math.round(performance.now()-started)}});
      });
    }
    root.querySelector(".taskgrid").hidden = true;
    $("evalHint").hidden = true;
    compare.hidden = false;
    next();
  }
  async function evaluate(blinded, validateOnly = false) {
    invalidate();
    const id = sequence;
    busy(true);
    try {
      // Preserve duplicate members, number spelling and JSONL lines for the shared decoder.
      const payload = {suite:suite.value,cases:cases.value};
      if (validateOnly) payload.validate_only = true;
      else {
        payload.candidates = candidates.value;
        if (baseline.value.trim()) payload.baseline = baseline.value;
      }
      if (blinded && !baseline.value.trim()) throw new Error("匿名对比需要两组译文。");
      if (new Blob([JSON.stringify(payload)]).size > 4 * 1024 * 1024) throw new Error("评测请求最大为 4 MiB。");
      const result = await postApi("/api/quality/evaluate",payload);
      if (id !== sequence) return;
      if (validateOnly) return validationSummary(result);
      if (blinded) {
        const other = read(baseline,true);
        if (!Array.isArray(other)) throw new Error("匿名对比需要两组译文。");
        startReview({cases:read(cases), candidates:read(candidates), baseline:other},result);
      } else render(result);
    } catch (e) {
      if (id !== sequence) return;
      if (e.message === "Invalid baseline metrics" || e.message?.startsWith("Inconsistent baseline metric:")) {
        feedback.textContent = "基线指标缺失或与逐例结果不一致。请重新导出报告，或使用原始基线译文。";
      } else {
        feedback.textContent = e instanceof SyntaxError ? "请检查 JSON 或 JSONL 格式。" : e.message;
      }
      busy(false);
    }
  }
  inputs.forEach(field => field.addEventListener("input",invalidate));
  suite.onchange = invalidate;
  demo.onclick = example;
  $("evalClear").onclick = reset;
  run.onclick = () => evaluate(false);
  validate.onclick = () => evaluate(false,true);
  blind.onclick = () => evaluate(true);
  $("evalExport").onclick = () => {
    if (window.self !== window.top) {
      report.parentElement.open = true;
      report.select();
      feedback.textContent = "报告已选中，可复制保存。";
      return;
    }
    const url = URL.createObjectURL(new Blob([report.value],{type:"application/json"}));
    const link = document.createElement("a");
    link.href = url;
    link.download = "quality-eval.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  dashboard.qualityEval = {reset};
  reset();
})();
