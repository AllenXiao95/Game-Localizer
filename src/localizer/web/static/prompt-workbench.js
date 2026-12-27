/* Project-level prompt drafts live in memory. Only the Python workbench can replay, score or decide. */
(() => {
  "use strict";
  const panel = document.getElementById("promptPanel");
  if (!panel || !window.LocalizerDashboard) return;
  const controls = $("promptControls"), status = $("promptMessage"), picker = $("promptFile");
  const editor = $("promptText"), reviewer = $("promptReviewer"), confirm = $("promptConfirm");
  const names = {prompt:"提示词", background:"背景", glossary:"术语表", rules:"规则"};
  const states = {unlocked:"尚未锁定", locked:"基线一致", drift:"材料已偏离基线",
    incomplete:"有未完成的决定", missing:"缺少基线", invalid:"基线损坏"};
  const findings = {
    invalid_utf8:"需要 UTF-8 文件", private_or_runtime_input:"含敏感信息或运行数据，请先在文件中移除",
    empty_prompt:"提示词为空", invalid_document:"文档无法解析", duplicate_key:"重复键",
    invalid_term:"术语字段无效", conflicting_term:"已审核术语冲突",
    invalid_or_duplicate_terms:"术语无效或重复", invalid_rules:"规则无效",
    rule_glossary_conflict:"规则和术语表不一致", duplicate_instruction:"重复指令",
    runtime_protocol_in_material:"协议由运行时组装", conflicting_output_protocol:"输出要求与运行时协议冲突",
    move_to_rules:"建议移入规则", move_to_glossary:"建议移入术语表",
    conflicting_instruction:"翻译指令冲突", glossary_conflict:"与术语表冲突", duplicate_glossary:"与术语表重复",
  };
  const inputNames = {cases:"评测用例", before:"变更前译文", after:"变更后译文"};
  const errors = {
    "Provide one safe style goal (1–500 characters).":"请填写单行风格目标，移除敏感信息。",
    "No translation units available for sampling.":"当前环境没有可抽样的翻译单元。",
    "Invalid proposal JSON.":"提案 JSON 无效。",
    "Invalid or stale proposal.":"提案无效或已过期，请重新生成。",
    "Stale proposal. Review the current bundle and propose again.":"材料已变化，请重新检查并生成提案。",
    "This proposal has already been rejected.":"此提案已被拒绝。",
    "Glossary protection refused the replacement.":"术语表保护已阻止替换，请保留人工审核的术语。",
    "Candidate bundle revision mismatch.":"候选集声明的材料版本不匹配。",
    "EvalCase locales do not match the project.":"用例的语言对与当前项目不一致。",
    "Invalid cases or candidates. Check the input files with quality-eval.":"用例或候选译文无效，请在离线翻译评测中核对文件。",
    "A patch contains locked reference material.":"检测到锁定集参考答案，已阻止评测。",
    "An explicit reviewer name is required.":"请填写有效的审核人姓名。",
    "Approval requires the exact passing review ID. Re-evaluate and review the comparison.":"审批与通过的评测不一致，请重新比较译文。",
  };
  const inputs = {};
  for (const [key, label] of Object.entries(inputNames)) {
    const field = document.createElement("div");
    if (key === "cases") field.className = "wide";
    const id = "prompt" + key[0].toUpperCase() + key.slice(1);
    field.innerHTML = `<div class="rowflex spread"><label for="${id}">${label}</label>
      <button type="button" class="secondary prompt-import">导入文件</button></div>
      <textarea id="${id}" rows="4" data-i18n-raw autocomplete="off" spellcheck="false" placeholder="JSON / JSONL"></textarea>`;
    $("promptInputs").append(field);
    inputs[key] = $(id);
    field.querySelector("button").onclick = () => choose(key, ".json,.jsonl", key === "cases");
    inputs[key].oninput = invalidate;
  }

  let enabled = false, busy = false, stale = false;
  let inventory, proposal, report, originals, initialDraft, draft, active, importing;
  const text = source => window.LocalizerI18n?.translateText(source) || source;
  const hasDraft = () => Boolean(proposal || dirty() || $("promptStyle").value.trim());
  const discard = () => window.confirm(text("放弃当前提示词草稿、提案和评测输入吗？"));
  const canSwitch = () => !busy && (!hasDraft() || discard());
  const successful = () => report?.gate_passed && report.proposal_id === proposal?.proposal_id;
  const currentInput = () => Object.fromEntries(Object.entries(inputs).map(([k, node]) => [k, node.value]));
  const dirty = () => draft && Object.keys(draft).some(k => draft[k] !== initialDraft[k]);

  function update() {
    panel.setAttribute("aria-busy", String(busy));
    controls.disabled = busy;
    $("promptReload").disabled = busy;
    $("promptGenerate").disabled = stale || !$("promptStyle").value.trim() || !$("promptSamples").validity.valid;
    $("promptPropose").disabled = stale || !dirty() || !Object.keys(draft).some(k => draft[k] !== originals[k]);
    $("promptCompare").disabled = stale || !Object.values(inputs).every(input => input.value.trim());
    $("promptRevise").disabled = stale;
    $("promptEdit").disabled = $("promptImport").disabled = stale;
    const reviewed = !stale && reviewer.value.trim() && confirm.checked && proposal && !draft;
    $("promptReject").disabled = !reviewed;
    $("promptAccept").disabled = !reviewed || !successful();
  }

  function notice(kind, value) {
    message(status, kind, value);
    if (value && !panel.hidden && status.getBoundingClientRect().top < 0) status.scrollIntoView({block:"center"});
  }

  async function perform(fn) {
    if (!enabled || busy || requests.has("variant")) return;
    const current = latestRequest("prompt", panel);
    busy = true;
    status.textContent = "";
    update();
    try {
      await fn(current);
    } catch (error) {
      if (!current()) return;
      invalidate();
      const invalid = /^Invalid proposal: (\w+) \/ (\w+)\.$/.exec(error.message);
      if (invalid && names[invalid[1]] && findings[invalid[2]]) {
        notice("err", names[invalid[1]] + " · " + findings[invalid[2]]);
      } else {
        notice("err", errors[error.message] || error.message);
      }
    } finally {
      if (current()) {
        busy = false;
        requests.delete("prompt");
        update();
      }
    }
  }

  function request(action, data) {
    return postApi("/api/prompt/" + action, {snapshot:inventory.snapshot, ...data});
  }

  function invalidate() {
    report = undefined;
    confirm.checked = false;
    $("promptOutcome").hidden = $("promptCopy").hidden = true;
    $("promptJSON").value = $("promptMetrics").textContent = $("promptChanges").textContent = "";
    update();
  }

  function clearInputs() {
    for (const input of Object.values(inputs)) input.value = "";
    invalidate();
  }

  function resetDraft() {
    proposal = originals = initialDraft = draft = active = importing = undefined;
    editor.value = reviewer.value = $("promptStyle").value = picker.value = "";
    $("promptSamples").value = "0";
    $("promptScaffold").open = $("promptManifestBox").open = false;
    $("promptSuite").value = "dev";
    $("promptDiff").textContent = $("promptNewFindings").textContent = "";
    $("promptEditor").hidden = $("promptPatch").hidden = $("promptDecision").hidden = $("promptEval").hidden = true;
    $("promptStart").hidden = $("promptCreate").hidden = false;
    clearInputs();
  }

  function displayFindings(node, items) {
    const locate = link => {
      if (typeof link === "object" && !Array.isArray(link))
        return `<span>${names[link.material]}</span> L${link.line}`;
      return `<span>术语表</span> #${[link].flat().map(n => n + 1).join(", ")}`;
    };
    node.innerHTML = items.map(item => `<div class="rowflex">
      <span class="chip ${item.severity === "error" ? "err" : "warn"}">${findings[item.code] || esc(item.code)}</span>
      <span>${names[item.material]}</span>${item.line ? " L" + item.line : ""}
      ${item.related != null ? "↔ " + locate(item.related) : ""}</div>`).join("") ||
      '<span class="chip ok">未发现材料问题</span>';
  }

  function displayInventory(result) {
    resetDraft();
    inventory = result;
    stale = false;
    const {bundle, baseline} = result;
    $("promptLocales").textContent = [bundle.source_locale + " → " + bundle.target_locale, result.variant].filter(Boolean).join(" · ");
    const state = baseline.status;
    message($("promptBaseline"), state === "locked" ? "ok" : state === "unlocked" ? "" : "warn", states[state]);
    const hint = $("promptBaselineHint");
    hint.hidden = state === "locked" || state === "unlocked";
    hint.textContent = state === "drift" ? "补丁以当前文件为准。接受会一并锁定已有改动，请核对全部材料。"
      : "请先核对本地备份和决定记录，再重新检查。";
    $("promptMaterials").innerHTML = Object.entries(names).map(([key, label]) => {
      const item = bundle.materials[key];
      const detail = item ? `<span class="mono" title="${item.sha256}">${item.bytes} B · ${item.sha256.slice(0,10)}</span>`
        : '<div class="muted">未配置</div>';
      return `<div><h3>${label}</h3>${detail}</div>`;
    }).join("");
    $("promptManifest").textContent = JSON.stringify({bundle,baseline}, null, 2);
    displayFindings($("promptFindings"), result.findings);
    $("promptCreate").hidden = !["locked","unlocked","drift"].includes(state) ||
      result.findings.some(f => ["private_or_runtime_input","invalid_utf8"].includes(f.code));
    controls.hidden = false;
  }

  function open() {
    if (inventory) return;
    perform(async current => {
      message(status, "", "正在检查提示词材料…");
      const result = await postApi("/api/prompt/inspect", {});
      if (!current()) return;
      displayInventory(result);
      status.textContent = "";
    });
  }

  function reset() {
    requests.delete("prompt");
    busy = stale = false;
    inventory = undefined;
    status.textContent = "";
    controls.hidden = true;
    resetDraft();
    if (!panel.hidden) open();
  }

  function configurationChanged() {
    if (!inventory && !busy) return;
    if (!hasDraft() && !busy) return reset();
    stale = true;
    invalidate();
    notice("warn", "项目配置已更改。请保留所需草稿并重新检查材料。");
  }

  function selectMaterial(key) {
    active = key;
    const tabs = $("promptTabs");
    for (const tab of tabs.children) {
      tab.setAttribute("aria-pressed", String(tab.dataset.key === key));
      tab.textContent = names[tab.dataset.key] + (draft[tab.dataset.key] !== originals[tab.dataset.key] ? " *" : "");
    }
    $("promptLabel").textContent = names[key];
    editor.value = draft[key];
    update();
  }

  function edit() {
    perform(async current => {
      const result = await request("materials", {proposal:proposal || null});
      if (!current()) return;
      originals = result.originals;
      initialDraft = {...originals, ...result.changes};
      draft = {...initialDraft};
      $("promptTabs").replaceChildren(...Object.keys(originals).map(key => {
        const tab = document.createElement("button");
        tab.type = "button";
        tab.dataset.key = key;
        tab.onclick = () => selectMaterial(key);
        return tab;
      }));
      $("promptStart").hidden = $("promptPatch").hidden = $("promptEval").hidden = $("promptDecision").hidden = true;
      $("promptEditor").hidden = $("promptCreate").hidden = false;
      selectMaterial(Object.keys(result.changes)[0] || "prompt");
      invalidate();
      editor.scrollIntoView({block:"center"});
    });
  }

  editor.oninput = () => {
    // Textareas normalize line endings. Preserve unedited bytes and the project's native newline.
    const source = originals[active];
    const newline = source.match(/\r\n|\r|\n/)?.[0] || "\n";
    draft[active] = editor.value === source.replace(/\r\n?/g, "\n") ? source : editor.value.replace(/\n/g, newline);
    const tab = $("promptTabs").querySelector('[aria-pressed="true"]');
    tab.textContent = names[active] + (draft[active] !== source ? " *" : "");
    update();
  };

  function showPatch(value) {
    if (proposal && proposal.proposed.revision !== value.proposed.revision && inputs.after.value) {
      if (!window.confirm(text("提案已变化。清空旧的变更后译文并继续吗？"))) return;
      inputs.after.value = "";
    }
    proposal = value;
    draft = originals = initialDraft = undefined;
    editor.value = $("promptStyle").value = reviewer.value = "";
    $("promptCreate").hidden = true;
    $("promptPatch").hidden = $("promptEval").hidden = $("promptDecision").hidden = false;
    invalidate();
    $("promptRevisions").textContent = value.source.revision.slice(0,16) + " → " + value.proposed.revision.slice(0,16);
    const lines = (list, kind, prefix) => list.length ? `<div class="${kind}"><pre>${esc(list.map(line =>
      prefix + " " + line.replace(/\r\n$|\r$|\n$/, end => end === "\r\n" ? " ␍␊" : end === "\r" ? " ␍" : " ␊")
    ).join("\n"))}</pre></div>` : "";
    $("promptDiff").innerHTML = Object.entries(value.patches).map(([name, edits]) => {
      const diff = edits.map(edit => `<div><small>L${edit.line} · −${edit.remove.length} +${edit.insert.length}</small></div>
        ${lines(edit.remove, "removed", "−")}${lines(edit.insert, "added", "+")}`).join("");
      return `<details open><summary>${names[name]} <span class="mono">${value.source.materials[name].sha256.slice(0,10)}
        → ${value.proposed.materials[name].sha256.slice(0,10)}</span></summary>
        <div class="scroll tall prompt-diff" data-i18n-raw>${diff}</div></details>`;
    }).join("");
    displayFindings($("promptNewFindings"), value.findings);
    $("promptPatchTitle").focus();
  }

  function propose(action, payload) {
    perform(async current => {
      const result = await request(action, payload);
      if (current()) showPatch(result);
    });
  }

  function evidence(result) {
    report = result;
    const {before, after, comparison, semantic} = result;
    const {delta} = comparison;
    const format = value => value == null ? "—" : Number(value.toPrecision(10)).toString();
    const row = (label, key, old, now) => {
      const diff = delta[key];
      return `<tr><td>${label}</td><td>${format(old)}</td><td>${format(now)}</td>
        <td>${diff > 0 ? "+" : ""}${format(diff)}</td></tr>`;
    };
    const metrics = {input_tokens:"输入 Token", output_tokens:"输出 Token", cost:"费用", cost_per_pass:"每个通过用例的费用",
      latency_ms:"累计请求耗时 (ms)", edit_ms:"编辑耗时 (ms)", requests:"请求数", retries:"重试次数"};
    const measured = Object.entries(metrics).filter(([key]) => before.metrics[key] != null || after.metrics[key] != null);
    $("promptMetrics").innerHTML = `<div class="scroll free"><table class="prompt-evidence">
      <thead><tr><th><span>用例</span> ${after.case_count}</th><th>变更前</th><th>变更后</th><th>差值</th></tr></thead>
      <tbody>${row("硬性失败","hard_failures",before.hard_failures,after.hard_failures)}
      ${row("通过用例","passed_cases",before.passed_cases,after.passed_cases)}
      ${row("失败检查","failures",before.failures,after.failures)}
      ${row("参考一致","reference_matches",before.references.matched,after.references.matched)}
      ${measured.map(([key, label]) => row(label,key,before.metrics[key],after.metrics[key])).join("")}</tbody>
      </table></div><p class="muted">${measured.length ? "横线表示未提供完整指标。语义提示不影响硬性检查。"
        : "候选集未提供完整的 Token、费用或耗时数据。语义提示不影响硬性检查。"}</p>`;
    const lists = [["仍未通过的硬性检查",result.failed_checks],["新增回归",comparison.regressions],["修复项",comparison.fixes],
      ["参考匹配减少",comparison.reference_losses],["参考匹配增加",comparison.reference_gains],
      ["新增语义提示",semantic?.new_flags],["消除语义提示",semantic?.cleared_flags]];
    $("promptChanges").innerHTML = lists.filter(([,items]) => items?.length).map(([label,items]) =>
      `<details><summary><span>${label}</span> · ${items.length}</summary><pre class="scroll short">${esc(items.join("\n"))}</pre></details>`
    ).join("") + `<p class="muted">${[before,after].some(x => x.origin === "supplied_by_operator")
      ? "有候选集未声明版本，请人工核实对应关系。" : "两个候选集声明的版本均已核对。"}</p>
      <div class="mono">${result.review_id}</div>`;
    message($("promptGate"), successful() ? "ok" : "err",
      successful() ? "评测通过，等待人工决定" : "评测未通过，不能接受");
    $("promptOutcome").hidden = false;
    $("promptGate").focus();
  }

  function evaluation() {
    return {proposal, suite:$("promptSuite").value, ...currentInput()};
  }

  function decide(accept) {
    if (!proposal || !reviewer.value.trim() || !confirm.checked || (accept && !successful())) return;
    perform(async current => {
      const data = {reviewer:reviewer.value.trim(), confirm:true, proposal};
      const result = accept
        ? await request("accept", {...data, ...evaluation(), review_id:report.review_id})
        : await request("reject", data);
      if (!current()) return;
      // TM onboarding verifies its own fingerprint. Keep unrelated seed and evaluation drafts.
      if (accept) invalidatePreflight();
      resetDraft();
      inventory = undefined;
      controls.hidden = true;
      const done = accept ? "已接受提案并锁定基线，请重新预检。" : "已拒绝提案，材料保持不变。";
      const receipt = result.baseline_id || result.proposal_id;
      notice("ok", done + " " + receipt.slice(0,16));
      try {
        const fresh = await postApi("/api/prompt/inspect", {});
        if (current()) displayInventory(fresh);
      } catch (_) {
        if (current()) notice("warn", done + " " + receipt.slice(0,16) + " · " + "请重新检查材料。");
      }
    });
  }

  function choose(key, accept, multiple = false) {
    if (busy) return;
    importing = key;
    picker.accept = accept;
    picker.multiple = multiple;
    picker.value = "";
    picker.click();
  }

  picker.onchange = () => {
    const files = [...picker.files], key = importing;
    picker.value = "";
    if (!files.length) return;
    perform(async current => {
      if (files.reduce((total, f) => total + f.size, 0) > 16 * 1024 * 1024)
        throw new Error("输入过大，请缩小到 16 MiB 以内。");
      if (files.length > 1 && files.some(f => !/\.jsonl$/i.test(f.name)))
        throw new Error("多选时请仅导入 JSONL 用例文件。");
      let content;
      try {
        const decoder = new TextDecoder("utf-8", {fatal:true, ignoreBOM:key === "material"});
        content = (await Promise.all(files.map(async f => decoder.decode(await f.arrayBuffer())))).join("\n");
      } catch (_) {
        throw new Error("请检查文件权限与 UTF-8 编码。");
      }
      if (!current()) return;
      if (key === "proposal") {
        const value = await request("review", {proposal:content});
        if (current()) showPatch(value);
      } else if (key === "material") {
        if (draft[active] !== initialDraft[active] && !window.confirm(text("替换当前材料的未保存编辑吗？"))) return;
        draft[active] = content;
        selectMaterial(active);
      } else {
        if (inputs[key].value.trim() && !window.confirm(text("替换已有评测输入吗？"))) return;
        inputs[key].value = content;
        invalidate();
      }
    });
  };

  function exportJSON(value, name) {
    if (!value) return;
    const content = JSON.stringify(value, null, 2);
    if (window.self !== window.top) {
      $("promptCopy").hidden = false;
      $("promptJSON").value = content;
      $("promptJSON").focus();
      $("promptJSON").select();
      return;
    }
    const url = URL.createObjectURL(new Blob([content], {type:"application/json"}));
    const link = document.createElement("a");
    link.href = url;
    link.download = name + ".json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }

  $("promptReload").onclick = () => { if (canSwitch()) reset(); };
  $("promptStyle").oninput = $("promptSamples").oninput = update;
  $("promptGenerate").onclick = () => propose("scaffold", {style:$("promptStyle").value, samples:$("promptSamples").valueAsNumber});
  $("promptEdit").onclick = $("promptRevise").onclick = edit;
  $("promptLoadText").onclick = () => choose("material", ["prompt","background"].includes(active) ? ".md,.txt" : ".yaml,.yml,.json");
  $("promptImport").onclick = () => choose("proposal", ".json");
  $("promptPropose").onclick = () => propose("propose", {materials:Object.fromEntries(Object.entries(draft).filter(
    ([key,value]) => value !== originals[key]))});
  $("promptCancel").onclick = () => {
    if (dirty() && !window.confirm(text("放弃本次材料编辑吗？"))) return;
    if (proposal) showPatch(proposal);
    else resetDraft();
  };
  $("promptExport").onclick = () => exportJSON(proposal, "prompt-proposal");
  $("promptReport").onclick = () => exportJSON(report, "prompt-comparison");
  $("promptSuite").onchange = invalidate;
  $("promptClear").onclick = clearInputs;
  $("promptCompare").onclick = () => perform(async current => {
    invalidate();
    const result = await request("evaluate", evaluation());
    if (current()) evidence(result);
  });
  reviewer.oninput = () => { confirm.checked = false; update(); };
  confirm.onchange = update;
  $("promptReject").onclick = () => decide(false);
  $("promptAccept").onclick = () => decide(true);
  window.addEventListener("beforeunload", event => {
    if (!hasDraft() && !busy) return;
    event.preventDefault();
    event.returnValue = "";
  });

  function init(writable) {
    enabled = writable;
    $("promptLink").hidden = !enabled;
    if (enabled && new URLSearchParams(location.search).get("view") === "prompt") showView("prompt");
  }
  dashboard.prompt = {init, open, reset, canSwitch, configurationChanged};
  if (overview && dashboard.onboardingEnabled !== undefined) init(dashboard.onboardingEnabled);
})();
