/* An explicit maintenance snapshot. Keep results separate from the polling TM totals. */
(() => {
  "use strict";
  const root = document.getElementById("tmAudit");
  if (!root || !window.LocalizerDashboard) return;
  const run = $("tmAuditRun"), scope = $("tmAuditScope"), status = $("tmAuditMessage");
  const out = $("tmAuditResult"), filter = $("tmAuditFilter"), report = $("tmAuditReport");
  const labels = {
    store_missing: "尚未找到 TM 数据库",
    store_unreadable: "数据库无法读取或完整性检查失败",
    snapshot_unstable: "快照不稳定或日志无法确认",
    backup_failed: "无法验证临时备份",
    schema_mismatch: "缺少必要表或列定义不兼容",
    schema_unsupported: "不支持此数据库版本",
    history_unavailable: "此库缺少历史表",
    index_mismatch: "索引缺失或定义不匹配",
    authority_metadata_invalid: "权威切换记录不完整",
    project_not_found: "库中有其他项目的数据，当前项目没有记录",
    pending_review: "存在未完成的审核批次",
    row_invalid: "记录字段无效",
    coordinate_collision: "多条记录指向同一坐标和版本",
    identity_mismatch: "记录标识与坐标不符",
    source_fingerprint_mismatch: "原文与已存指纹不符",
    authority_conflict: "来源、审核或保护状态冲突",
    legacy_state_conflict: "旧库分类与复用状态冲突",
    unusable_formal: "正式记录缺少可复用的译文",
    unusable_shadow: "可复用的影子记录状态无效",
    missing_provenance: "来源证据不完整",
    debt_unavailable: "无法读取已配置的存量债基线",
    snapshot_incomplete: "资源覆盖不完整，未推断缺失坐标",
    stale_formal: "原文已变，未找到可复用的历史版本",
    unseen_coordinates: "已扫描文件中未见部分坐标",
    inspect_store: "请核对数据库位置和可用备份。",
    retry_snapshot: "请在写入完成后重新审计。",
    check_schema: "请核对数据库版本和迁移记录。",
    check_authority: "请核对来源、权限切换证据和锁定状态。",
    check_review: "请在审核历史中核对批次状态。",
    check_scope: "请核对项目、资源环境和筛选范围，保留未确认的记录。",
    check_migration: "请核对导入分类和隔离记录。",
    check_baseline: "请检查基线路径及版本。",
    check_provenance: "请核对导入记录或原始运行。",
    review_entry: "请核对记录、历史及原始证据。",
    review_drift: "请核对资源版本并重新预检，确认历史译文是否适用。",
  };
  const levels = {info:["提示",""], warning:["警告","warn"], error:["错误","err"]};
  const correlations = {complete:"资源核对完成", partial:"资源核对不完整", unavailable:"资源不可用",
    disabled:"仅检查 TM", not_checked:"未核对资源"};
  let data;

  function clear() {
    requests.delete("tm-audit");
    data = null;
    out.hidden = true;
    report.value = filter.value = "";
    $("tmAuditDetails").open = false;
    $("tmAuditRows").textContent = status.textContent = "";
    status.className = "";
    scope.disabled = run.disabled = false;
  }

  function reset() {
    clear();
    root.hidden = !dashboard.onboardingEnabled;
    $("tmAuditAll").hidden = !(overview?.project?.variants?.length > 1);
    scope.value = "active";
  }

  function findings() {
    if (!data) return;
    const rows = $("tmAuditRows");
    rows.innerHTML = data.findings.filter(f => !filter.value || f.severity === filter.value).map(f => {
      const [name, cls] = levels[f.severity];
      const identity = f.subject.stable_identity || f.finding_id;
      return `<details><summary>
        <span class="chip ${cls}">${name}</span> <span>${esc(labels[f.code] || f.code)}</span>
        <small class="mono">${esc(identity.slice(0,12))}…</small>
      </summary>
      <div class="note">${esc(labels[f.next_action] || f.next_action)}</div>
      <pre>${esc(JSON.stringify(f, null, 2))}</pre></details>`;
    }).join("") || `<div class="empty">${data.summary.findings ? "此级别没有发现" : "本次检查范围内未发现异常"}</div>`;
    rows.scrollTop = 0;
  }

  function display(result) {
    data = result;
    const s = result.summary, counts = s.findings_by_severity;
    const stats = [["正式记录",s.formal],["非正式记录",s.shadow],["历史版本",s.history],["已隔离",s.quarantined],
      ["旧库记录",s.legacy],["正式记录原文已变",s.stale_formal],["历史命中",s.history_hits],["未见坐标",s.unreachable]];
    $("tmAuditStats").innerHTML = stats.map(([label,value]) =>
      `<div><span>${label}</span><strong>${value == null ? "—" : num(value)}</strong></div>`).join("");
    const chips = Object.entries(levels).map(([key,[name,cls]]) =>
      `<span class="chip ${counts[key] ? cls : ""}"><span>${name}</span><b>${num(counts[key])}</b></span>`);
    if (result.storage.backup === "ok") chips.push('<span class="chip ok">临时备份可读</span>');
    chips.push(`<span class="chip">${esc(correlations[result.correlation.status])}</span>`);
    if (result.subject.variant) chips.push(`<span class="mono">${esc(result.subject.variant)}</span>`);
    if (stats.some(([,value]) => value == null)) chips.push('<span class="muted">横线表示未核实</span>');
    if (s.omitted_findings) chips.push(`<span class="muted"><span>仅展示样例，省略明细</span> ${num(s.omitted_findings)}</span>`);
    $("tmAuditOverview").innerHTML = chips.join("");
    report.value = JSON.stringify(result, null, 2);
    out.hidden = false;
    findings();
    status.textContent = "";
  }

  run.onclick = async () => {
    if (run.disabled || root.hidden || requests.has("variant")) return;
    clear();
    const current = latestRequest("tm-audit", root);
    run.disabled = scope.disabled = true;
    message(status, "", "正在核对 TM 快照…");
    try {
      const result = await postApi("/api/tm/audit", {scope:scope.value});
      if (current()) display(result);
    } catch (error) {
      if (current()) message(status, "err", error.message);
    } finally {
      if (current()) {
        run.disabled = scope.disabled = false;
        requests.delete("tm-audit");
      }
    }
  };
  scope.onchange = clear;
  filter.onchange = findings;
  $("tmAuditExport").onclick = () => {
    if (!data) return;
    if (window.self !== window.top) {
      $("tmAuditDetails").open = true;
      report.focus();
      report.select();
      message(status, "ok", "报告已选中，可复制保存。");
      return;
    }
    const url = URL.createObjectURL(new Blob([report.value], {type:"application/json"}));
    const link = document.createElement("a");
    link.href = url;
    link.download = "tm-audit.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  };
  dashboard.tmAudit = {reset};
  reset();
})();
