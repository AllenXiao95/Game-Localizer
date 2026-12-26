/* Keep the review and local file selection outside the polling TM summary. */
(() => {
  "use strict";
  const root = document.getElementById("tmOnboarding");
  if (!root || !window.LocalizerDashboard) return;

  const labels = {
    blocked: "阻止入库", candidate: "可入库", conflict: "保留 TM 译文", protected: "已有受保护记录",
    covered: "已由 TM 覆盖", pending: "未提供译文", filtered: "按规则跳过",
  };
  const reasons = {
    stale_embedded: "原文已变更，旧译文仅供核对",
    duplicate_coordinate: "重复的资源键", unknown_coordinate: "当前资源中找不到此坐标",
    stale_source: "源文已变化", filtered_coordinate: "该坐标已被规则排除",
    fuzzy_translation: "Gettext 译文仍标记为模糊匹配", empty_source: "源文为空",
    invalid_control_character: "含无效控制字符", placeholder_mismatch: "占位符不匹配",
    placeholder_variant_residue: "占位符标记残留", untranslated: "译文与原文相同",
    glossary_violation: "违反已审核术语", source_language_residue: "存在源语言残留",
  };
  const batchSize = 40;
  let payload = {}, review = null, offset = 0, busy = false;
  const file = $("onboardFile"), filter = $("onboardFilter"), actor = $("onboardActor");
  const attest = $("onboardAttest"), apply = $("onboardApply"), inspect = $("onboardInspect");
  const template = $("onboardTemplate"), clear = $("onboardClear"), feedback = $("onboardMessage");
  const embedded = window.self !== window.top;
  if (embedded) template.textContent = "查看空白 Seed 模板";

  function clearTemplate() {
    $("onboardTemplateBox").hidden = true;
    $("onboardSeedText").value = "";
  }

  function controls() {
    inspect.disabled = file.disabled = clear.disabled = template.disabled = busy;
    apply.disabled = busy || !review?.can_apply || !attest.checked || !actor.value.trim();
    root.setAttribute("aria-busy", String(busy));
  }

  function reset(clearFile = true) {
    requests.delete("onboard");
    busy = false;
    review = null;
    payload = {};
    clearTemplate();
    if (clearFile) file.value = "";
    clear.hidden = !file.files?.length;
    feedback.textContent = actor.value = $("onboardBody").textContent = "";
    attest.checked = false;
    $("onboardResult").hidden = true;
    root.hidden = !dashboard.onboardingEnabled;
    dashboard.qualityEval?.reset();
    dashboard.tmAudit?.reset();
    $("onboardSource").textContent = [
      overview?.project?.id, selectedVariant, overview?.paths?.source?.path,
    ].filter(Boolean).join("  ·  ");
    controls();
  }

  function renderRows() {
    const rows = filter.value === "all" ? review.rows : review.rows.filter(r => r.status === filter.value);
    const visible = rows.slice(offset, offset + batchSize);
    $("onboardBody").innerHTML = visible.map(row => {
      const color = {blocked: "err", candidate: "ok", conflict: "warn", protected: "warn"}[row.status] || "";
      const details = (row.issues || []).map(code => esc(reasons[code] || code)).join(" · ");
      const existing = row.current_translation || row.embedded_translation;
      return `<tr>
        <td class="mono">${esc(row.logical_key)}<small>${esc(row.relative_path)} · ${esc(row.adapter_id)}</small></td>
        <td class="visible-text" data-i18n-raw>${esc(row.source_text)}${row.context ? `<small>${esc(row.context)}</small>` : ""}${row.current_source && row.current_source !== row.source_text ? `<small>→ ${esc(row.current_source)}</small>` : ""}</td>
        <td class="visible-text">${row.original_translation ? `<del data-i18n-raw>${esc(row.original_translation)}</del><br>` : ""}<span data-i18n-raw>${esc(row.translation || existing || "—")}</span>${existing && row.translation && existing !== row.translation ? `<small>${row.embedded_translation ? "资源内译文" : "TM"} · <span data-i18n-raw>${esc(existing)}</span></small>` : ""}</td>
        <td><span class="chip ${color}">${esc(labels[row.status])}</span>${details ? `<small>${details}</small>` : ""}
          <small class="mono">${esc(row.filter_rule || row.scope || "")}</small>
          ${dashboard.reuseDetail?.(row.decision) || ""}</td></tr>`;
    }).join("");
    $("onboardRows").scrollTop = 0;
    $("onboardPages").hidden = rows.length <= batchSize;
    $("onboardPage").textContent = `${offset + 1}–${offset + visible.length} / ${rows.length}`;
    $("onboardPrev").disabled = offset === 0;
    $("onboardNext").disabled = offset + batchSize >= rows.length;
  }

  function render(result) {
    clearTemplate();
    review = result;
    const {counts, plan} = review;
    $("onboardCoverage").innerHTML = dashboard.resourceCoverage(plan);
    offset = 0;
    actor.value = "";
    attest.checked = false;
    $("onboardSource").textContent = [
      review.project_id, review.variant, `${review.source_locale} → ${review.target_locale}`, review.source,
    ].filter(Boolean).join("  ·  ");
    $("onboardStats").innerHTML = [
      ["资源词条", plan.extracted_units], ["TM 命中", plan.tm_hits],
      ["资源内译文", plan.embedded_translations], ["计划待译", plan.pending_units],
      ["按规则跳过", plan.filtered_units],
    ].map(([title, value]) => `<div>${title}<strong>${num(value)}</strong></div>`).join("");
    $("onboardScope").innerHTML = Object.entries(plan.by_match_scope).map(([scope, count]) =>
      `<span class="chip mono">${esc(scope)} · ${num(count)}</span>`).join(" ");
    filter.innerHTML = `<option value="all">全部条目 (${num(review.total)})</option>` +
      Object.keys(labels).filter(key => counts[key]).map(key =>
        `<option value="${key}">${labels[key]} (${num(counts[key])})</option>`).join("");
    filter.value = counts.blocked ? "blocked" : counts.candidate ? "candidate" : "all";
    template.hidden = review.input !== "resources";
    $("onboardResult").hidden = false;
    $("onboardReview").hidden = !review.can_apply;
    $("onboardHint").textContent = counts.blocked
      ? "请先处理所有阻断项，再重新预检。空译文可留待后续翻译。"
      : review.can_apply ? "只新增可入库的坐标。保留已有 TM 记录，筛选范围不影响写入数量。"
      : "当前没有可新增的译文。待译缺口可通过正常翻译任务补齐。";
    apply.textContent = `确认写入 TM (${num(counts.candidate)})`;
    renderRows();
  }

  async function run(action) {
    if (busy || requests.has("variant") || !dashboard.onboardingEnabled) return;
    const current = latestRequest("onboard", root);
    busy = true;
    controls();
    message(feedback, "", "正在核对当前资源与 TM…");
    let receipt;
    try {
      if (action === "template") {
        const seed = await postApi("/api/tm/onboard/preview", {template: true, fingerprint: review.fingerprint});
        if (!current()) return;
        const json = JSON.stringify(seed, null, 2);
        if (embedded) {
          // The native launcher intentionally disallows iframe downloads.
          $("onboardTemplateBox").hidden = false;
          $("onboardSeedText").value = json;
          $("onboardSeedText").select();
          feedback.textContent = "";
          return;
        }
        const link = document.createElement("a");
        link.href = URL.createObjectURL(new Blob([json], {type: "application/json"}));
        link.download = "tm-seed.json";
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 10000);
        feedback.textContent = "";
        return;
      }
      if (action === "apply") {
        receipt = await postApi("/api/tm/onboard/apply", {
          ...payload, fingerprint: review.fingerprint, accepted_by: actor.value.trim(),
        });
        if (!current()) return;
        invalidatePreflight();
        dashboard.tmAudit?.reset();
        await refresh(null, false);
        if (!current()) return;
      } else {
        const upload = file.files?.[0];
        payload = {};
        if (upload) {
          if (upload.size > 8 * 1024 * 1024) throw new Error("Seed 超过 8 MiB，请改用命令行预检。");
          const text = await upload.text();
          if (!current()) return;
          payload = {seed: JSON.parse(text)};
        }
      }
      const result = await postApi("/api/tm/onboard/preview", payload);
      if (!current()) return;
      render(result);
      feedback.textContent = "";
    } catch (error) {
      if (!current()) return;
      review = null;
      $("onboardResult").hidden = true;
      message(feedback, "err", error.message);
    } finally {
      if (current()) {
        if (receipt) {
          const warning = feedback.textContent;
          message(feedback, "ok", `已写入 TM · ${num(receipt.written)}`);
          const evidence = document.createElement("span");
          evidence.className = "mono";
          evidence.textContent = [receipt.receipt_id, receipt.backup].filter(Boolean).join(" · ");
          feedback.append(" ", evidence, warning ? " · " + warning : "");
        }
        requests.delete("onboard");
        busy = false;
        controls();
      }
    }
  }

  file.addEventListener("change", () => reset(false));
  clear.addEventListener("click", () => reset());
  actor.addEventListener("input", controls);
  attest.addEventListener("change", controls);
  inspect.addEventListener("click", () => run("preview"));
  apply.addEventListener("click", () => { if (!apply.disabled) run("apply"); });
  template.addEventListener("click", () => run("template"));
  filter.addEventListener("change", () => { offset = 0; renderRows(); });
  $("onboardPrev").addEventListener("click", () => { offset -= batchSize; renderRows(); });
  $("onboardNext").addEventListener("click", () => { offset += batchSize; renderRows(); });
  dashboard.onboarding = {reset};
  reset();
})();
