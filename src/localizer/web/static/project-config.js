/* The config form is intentionally independent from task presets and polling. */
(() => {
  "use strict";
  const panel = document.getElementById("configPanel");
  if (!panel || !window.LocalizerDashboard) return;
  const inputs = [...panel.querySelectorAll("[data-setting]")];
  const tabs = [...panel.querySelectorAll("[data-config-tab]")];
  const byKey = new Map(inputs.map(input => [input.dataset.setting, input]));
  const check = $("configCheck"), save = $("configSave"), reload = $("configReset");
  const feedback = $("configMessage"), preview = $("configPreview");
  let enabled = false, busy = false, loaded = null, checked = null;
  const tokenizer = $("configTokenizer"), retry = $("configTokenizerRetry");
  const download = $("configTokenizerDownload"), hint = $("configTokenizerHint");
  const revision = byKey.get("provider.tokenizer.revision");
  const offline = byKey.get("provider.tokenizer.local_files_only");
  const references = byKey.get("prompt.tm_references");
  let probeKey = "", probeTimer, lastTokenizer = "";
  const text = source => window.LocalizerI18n?.translateText(source) || source;

  function downloadControls() {
    const status = $("configTokenizerStatus").dataset.status;
    const pending = status === "downloading";
    const missing = status === "missing" || status === "download-error";
    const locked = loaded?.tokenizer_download_offline
      ? "当前处于离线模式，无法下载分词器。"
      : loaded?.fields["provider.tokenizer.local_files_only"]
        ? "请先将任务加载策略改为允许下载并保存配置。"
        : offline.value === "true" ? "请切换到允许下载的任务加载策略。" : "";
    download.hidden = !loaded || (!missing && !pending);
    download.disabled = busy || !missing || Boolean(locked);
    download.textContent = pending ? "下载并校验中…" : status === "download-error" ? "重试下载" : "下载分词器";
    hint.hidden = download.hidden || pending;
    hint.textContent = locked || "仅下载所选版本的分词器文件，完成后自动校验。";
  }

  function probeResult(status, source = "", detail = "") {
    const messages = {
      builtin: ["muted", "使用内置估算器，无需分词器缓存。"],
      checking: ["muted", "正在校验本地分词器…"],
      downloading: ["muted", "正在下载分词器，完成后将自动测试编码。"],
      "download-error": ["err", "分词器下载失败，请检查网络、仓库和缓存目录后重试。"],
      ready: ["ok", "本地分词器已成功加载并通过编码测试。"],
      missing: ["warn", "本地缓存缺失或不完整，请核对仓库 ID 和版本。"],
      invalid: ["err", "分词器无法加载或编码，请检查缓存文件。"],
      unavailable: ["warn", "无法检查分词器，请检查本地路径和分词器依赖。"],
      error: ["err", "检查失败，请核对分词器设置后重试。"],
    };
    const node = $("configTokenizerStatus");
    [node.className, node.textContent] = messages[status] || messages.error;
    if (detail) node.textContent = detail;
    node.dataset.status = status;
    retry.hidden = status === "builtin";
    retry.disabled = status === "checking" || status === "downloading";
    const path = source || (["missing", "downloading", "download-error"].includes(status)
      && (loaded?.paths.tokenizers || overview?.provider?.tokenizer?.cache_dir));
    $("configTokenizerSource").textContent = path || "";
    $("configTokenizerSource").hidden = !path;
    downloadControls();
  }

  function listTokenizers(ids) {
    $("configTokenizerOptions").replaceChildren(...ids.map(id => new Option(id, id)));
  }

  async function downloadTokenizer() {
    if (!loaded || busy || download.hidden || download.disabled || requests.has("variant")) return;
    const current = latestRequest("tokenizer", panel);
    busy = true;
    probeResult("downloading");
    controls();
    try {
      const result = await postApi("/api/config/tokenizer/download", {
        revision: loaded.revision, model: tokenizer.value.trim(),
        tokenizer_revision: revision.value.trim() || null,
      });
      if (!current()) return;
      listTokenizers(result.cached_tokenizers);
      // The server resolves the requested revision again and tests encoding
      // offline. A completed transfer alone is insufficient to mark it ready.
      if (result.status === "missing") {
        probeResult("download-error", "", "下载后仍缺少分词器文件，请核对仓库 ID 和版本。");
      } else {
        const verified = result.downloaded && result.status === "ready";
        probeResult(result.status, result.source, verified ? "分词器已下载，加载和编码测试通过。" : "");
      }
    } catch (error) {
      if (current()) probeResult("download-error", "", error.message);
    } finally {
      if (current()) {
        requests.delete("tokenizer");
        busy = false;
        controls();
      }
    }
  }

  // A service model ID never implies a tokenizer ID. Recheck the selected
  // tokenizer on model changes, while ignoring late responses from old edits.
  function probe(delay = 0, force = false) {
    if (!enabled) return;
    const actual = overview?.provider;
    const model = loaded ? tokenizer.value.trim() : actual?.tokenizer?.model || "";
    const rev = loaded ? revision.value.trim() : actual?.tokenizer?.revision || "";
    const apiModel = loaded ? byKey.get("provider.model").value.trim() : actual?.needs_setup ? "" : actual?.model;
    const key = JSON.stringify([selectedVariant, apiModel, model, rev]);
    if (!force && key === probeKey) return;
    probeKey = key;
    clearTimeout(probeTimer);
    requests.delete("tokenizer");
    if (!model) return probeResult("builtin");
    const current = latestRequest("tokenizer", panel);
    probeResult("checking");
    probeTimer = setTimeout(async () => {
      const query = new URLSearchParams({model, revision: rev});
      try {
        const result = await api("/api/config/tokenizer?" + query);
        if (current()) probeResult(result.status, result.source);
      } catch {
        if (current()) probeResult("error");
      } finally {
        if (current()) requests.delete("tokenizer");
      }
    }, delay);
  }

  function selectTab(tab) {
    for (const button of tabs) {
      const key = button.dataset.configTab;
      button.setAttribute("aria-pressed", String(key === tab));
      $("config-" + key).hidden = key !== tab;
    }
  }

  function changes() {
    const result = {};
    if (!loaded) return result;
    for (const input of inputs) {
      const key = input.dataset.setting;
      if (key.startsWith("prompt.reference_") && references.value !== "reviewed") continue;
      let value = input.value.trim();
      if (input.type === "number" && value) value = input.valueAsNumber;
      if (key === "provider.run_request_limit" && value === "") value = null;
      if (input === tokenizer || input === revision) value = value || null;
      if (input === offline) value = value === "true";
      if (key === "build.password_env" && byKey.get("build.encryption").value === "none") value = null;
      if (!value && (key === "build.archive_root" || key === "build.password_env")) value = null;
      if (value !== loaded.fields[key]) result[key] = value;
    }
    return result;
  }

  function controls() {
    downloadControls();
    const delta = changes();
    const dirty = Object.keys(delta).length;
    const encrypted = byKey.get("build.encryption").value === "aes256";
    $("configTokenizerOptionsPanel").hidden = !tokenizer.value.trim();
    $("configReferenceCount").hidden = $("configReferenceTokens").hidden = references?.value !== "reviewed";
    $("configPasswordLabel").hidden = !encrypted;
    byKey.get("build.password_env").required = encrypted;
    $("configFields").disabled = busy || !loaded;
    $("configDirty").textContent = dirty ? "尚未保存的更改" : "";
    $("configDirty").className = dirty ? "warn" : "muted";
    for (const input of inputs) input.toggleAttribute("data-edited", input.dataset.setting in delta);
    check.disabled = busy || !dirty;
    check.hidden = Boolean(checked);
    reload.disabled = busy;
    save.disabled = busy || !checked;
    save.hidden = preview.hidden = !checked;
    panel.setAttribute("aria-busy", String(busy));
  }

  function facts(id, items) {
    $(id).innerHTML = items.map(([label, value]) =>
      '<dt>' + label + '</dt><dd data-i18n-raw>' + esc(value || "—") + '</dd>').join("");
  }

  function populate(data, forceProbe = false) {
    loaded = data;
    checked = null;
    for (const input of inputs) input.value = data.fields[input.dataset.setting] ?? "";
    lastTokenizer = tokenizer.value;
    listTokenizers(data.cached_tokenizers);
    probe(0, forceProbe);
    message($("configStatus"), data.needs_setup ? "warn" : "ok",
      data.needs_setup ? "模型服务待设置" : "已设置服务地址和模型");
    const p = data.paths;
    facts("configContext", [
      ["游戏 ID", data.project_id], ["语言对", data.source_locale + " → " + data.target_locale],
      ["资源环境", data.variant || "—"], ["项目文件", p.config], ["SQLite TM", p.tm],
    ]);
    const formats = [["资源适配器", data.adapters.join(", ")]];
    if (data.yaml_layouts?.length) formats.push(["YAML 结构", data.yaml_layouts.join(", ")]);
    facts("configResources", [...formats, ["提示词模板", p.prompt]]);
    facts("configTmPaths", [["术语表", p.glossary], ["校验规则", p.rules], ["写入策略", data.commit_policy]]);
    facts("configOutputPaths", [["工作区", p.workspace], ["输出目录", p.output]]);
  }

  function reset() {
    requests.delete("settings");
    loaded = checked = null;
    busy = false;
    feedback.textContent = "";
    $("configBackup").hidden = true;
    $("configStatus").textContent = "";
    for (const input of inputs) input.value = "";
    for (const id of ["configContext","configResources","configTmPaths","configOutputPaths","configDelta"]) {
      $(id).textContent = "";
    }
    controls();
    probe(0, true);
    if (enabled && document.body.dataset.view === "config") open();
  }

  function canSwitch() {
    return !busy && (!Object.keys(changes()).length ||
      window.confirm(text("项目配置尚未保存。放弃这些更改吗？")));
  }

  async function open(force = false) {
    if (!enabled || busy || requests.has("variant") || (loaded && !force)) return;
    const current = latestRequest("settings", panel);
    const variant = selectedVariant;
    busy = true;
    controls();
    message(feedback, "", "正在读取项目配置…");
    try {
      const data = await api("/api/config", variant);
      if (!current() || data.variant !== selectedVariant) return;
      populate(data, force);
      $("configBackup").hidden = true;
      feedback.textContent = "";
    } catch (error) {
      if (current()) message(feedback, "err", "无法读取项目配置。文件已在外部修改时，请重新打开项目。");
    } finally {
      if (current()) {
        busy = false;
        requests.delete("settings");
        controls();
      }
    }
  }

  function showPreview(result, delta) {
    const display = (input, value) => {
      if (value == null || value === "") return "—";
      if (input.tagName !== "SELECT") return String(value);
      return [...input.options].find(option => option.value === value)?.textContent || value;
    };
    $("configDelta").innerHTML = Object.keys(delta).map(key => {
      const input = byKey.get(key);
      const before = display(input, loaded.fields[key]);
      const after = display(input, result.fields[key]);
      return '<div><span>' + esc(input.closest("label").firstChild.textContent.trim()) +
        '</span><s data-i18n-raw>' + esc(before) + '</s><span aria-hidden="true">→</span>' +
        '<strong data-i18n-raw>' + esc(after) + '</strong></div>';
    }).join("");
    const p = result.plan;
    $("configCoverage").innerHTML = dashboard.resourceCoverage?.(p) || "";
    $("configMetrics").innerHTML = p ?
      [["资源词条",p.total],["TM 命中",p.tm_hits],["资源内译文",p.embedded],
       ["计划待译",p.pending],["按规则跳过",p.filtered]].map(([label, value]) =>
        "<span>" + label + "<b>" + num(value) + "</b></span>").join("")
      : "当前资源无法预检，仍可保存模型和构建设置。";
    $("configWarning").hidden = !("provider.base_url" in delta || "provider.api_key_env" in delta);
    $("configTokenizerWarning").hidden = !(tokenizer.value.trim() && offline.value === "false"
      && Object.keys(delta).some(key => key.startsWith("provider.tokenizer.")));
  }

  function validateInputs(delta) {
    for (const key of Object.keys(delta)) {
      const input = byKey.get(key);
      if (!input.checkValidity()) {
        selectTab(input.closest("section").id.slice("config-".length));
        if (input.closest("details")) input.closest("details").open = true;
        input.reportValidity();
        return false;
      }
    }
    return true;
  }

  async function submit(apply) {
    if (!loaded || busy || requests.has("variant") || (apply && !checked)) return;
    const delta = changes();
    if (!Object.keys(delta).length || !validateInputs(delta)) return;
    const current = latestRequest("settings", panel);
    const payload = {revision: loaded.revision, changes: delta};
    if (apply) payload.preview_id = checked.preview_id;
    busy = true;
    controls();
    $("configBackup").hidden = true;
    message(feedback, "", apply ? "正在保存项目配置…" : "正在核对配置与翻译计划…");
    try {
      const result = await postApi(apply ? "/api/config/save" : "/api/config/validate", payload);
      if (!current()) return;
      if (!apply) {
        checked = result;
        showPreview(result, delta);
        feedback.textContent = "";
        controls();
        preview.focus({preventScroll: true});
        preview.scrollIntoView({block:"nearest"});
        return;
      }
      const previous = loaded;
      populate(result);
      invalidatePreflight();
      dashboard.prompt?.configurationChanged();
      // Keep explicit task overrides and presets, updating only inherited defaults.
      if (!$("taskProfile").value) {
        if ($("taskVersion").value === previous.fields["project.game_version"]) {
          $("taskVersion").value = result.fields["project.game_version"];
        }
        if ($("taskSource").value === previous.paths.source) $("taskSource").value = result.paths.source;
      }
      $("configBackup").textContent = result.backup;
      $("configBackup").hidden = false;
      message(feedback, "ok", "项目配置已生效。原配置已备份，请重新预检。");
      await refresh(null, false);
      if (current()) dashboard.onboarding?.reset();
    } catch (error) {
      if (!current()) return;
      checked = null;
      message(feedback, "err", error.message);
    } finally {
      if (current()) {
        busy = false;
        requests.delete("settings");
        controls();
      }
    }
  }

  function edit(event) {
    if (busy) return;
    if (event.target === tokenizer && tokenizer.value !== lastTokenizer) {
      lastTokenizer = tokenizer.value;
      revision.value = "";
      if (!tokenizer.value.trim()) offline.value = "false";
    }
    probe(400);
    checked = null;
    feedback.textContent = "";
    $("configBackup").hidden = true;
    controls();
  }
  function updatePrompt() {
    $("configPrompt").hidden = !enabled || !overview?.provider?.needs_setup;
  }
  function init(writable) {
    enabled = writable;
    $("configLink").hidden = !enabled;
    updatePrompt();
    probe();
    if (enabled && new URLSearchParams(location.search).get("view") === "config") showView("config");
  }

  $("configFields").addEventListener("input", edit);
  $("configFields").addEventListener("change", edit);
  retry.addEventListener("click", () => probe(0, true));
  download.addEventListener("click", downloadTokenizer);
  for (const tab of tabs) tab.addEventListener("click", () => selectTab(tab.dataset.configTab));
  $("setupProvider").addEventListener("click", () => { selectTab("provider"); showView("config"); });
  reload.addEventListener("click", () => { if (canSwitch()) open(true); });
  check.addEventListener("click", () => submit(false));
  save.addEventListener("click", () => submit(true));
  window.addEventListener("beforeunload", event => {
    if (!Object.keys(changes()).length) return;
    event.preventDefault();
    event.returnValue = "";
  });
  document.addEventListener("localizer:locale-changed", () => {
    if (checked) showPreview(checked, changes());
  });
  dashboard.settings = {init, open, reset, canSwitch, updatePrompt};
  if (overview && dashboard.onboardingEnabled !== undefined) init(dashboard.onboardingEnabled);
})();
