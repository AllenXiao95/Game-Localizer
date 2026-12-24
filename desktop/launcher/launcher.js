"use strict";
const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;
const byId = id => document.getElementById(id);
const selector = byId("project");
const statusLine = byId("status");
const frame = byId("dashboard");
let refreshNumber = 0;
let previousLibrary = "";
let pendingProject = "", onboardingGeneration = null;

function render(session) {
  const { library, selected, state } = session;
  const ready = state === "ready";
  const busy = session.browsing || state === "starting";
  const projects = library?.projects || [];
  const signature = JSON.stringify(projects);
  if (signature !== previousLibrary) {
    const options = [new Option("选择游戏…", "")];
    for (const project of projects) {
      const folder = project.key.split(/[\\/]/).slice(0, -1).join("/");
      const label = folder ? project.name + " · " + folder : project.name;
      options.push(new Option(label, project.key));
    }
    selector.replaceChildren(...options);
    previousLibrary = signature;
  }
  selector.value = selected || "";
  byId("games").hidden = !projects.length;
  byId("root").hidden = !library;
  byId("root").textContent = library?.root || "";
  byId("refresh").hidden = !library;
  byId("newGame").hidden = !library;
  byId("newGame").disabled = busy;
  byId("chooseDirectory").textContent = library ? "更换根目录…" : "选择项目根目录…";
  byId("retry").hidden = state !== "error" || !selected;
  for (const id of ["choose", "chooseDirectory", "refresh", "project", "retry"]) byId(id).disabled = busy;

  document.body.classList.toggle("ready", ready);
  frame.hidden = !ready;
  if (ready) {
    if (pendingProject && !busy && frame.dataset.generation !== String(session.generation)
        && String(selected).replaceAll("\\", "/") === pendingProject) {
      onboardingGeneration = session.generation;
      pendingProject = "";
    }
    const view = onboardingGeneration === session.generation ? "?view=tm" : "";
    const url = "http://127.0.0.1:" + session.port + "/" + view + "#session=" + session.session_token;
    if (frame.getAttribute("src") !== url || frame.dataset.generation !== String(session.generation)) {
      frame.dataset.generation = String(session.generation);
      frame.src = url;
    }
  } else if (frame.hasAttribute("src")) {
    frame.removeAttribute("src");
  }
  const notices = [session.message, session.notice];
  if (session.browsing) notices.push("正在选择或读取项目…");
  else if (state === "starting") notices.push("正在切换项目并核对服务…");
  else if (library && !projects.length) notices.push("此目录及其子文件夹中没有找到 project.yaml。");
  if (library?.unreadable) notices.push("有 " + library.unreadable + " 个目录或文件无法读取。");
  statusLine.dataset.error = String(state === "error");
  statusLine.textContent = notices.filter(Boolean).join(" ");
}

async function sync() {
  const request = ++refreshNumber;
  const session = await invoke("session_status");
  if (request === refreshNumber) render(session);
}

async function command(name, args) {
  try {
    await invoke(name, args);
  } catch (err) {
    await sync();
    statusLine.dataset.error = "true";
    statusLine.textContent = String(err);
  }
}

byId("chooseDirectory").onclick = () => command("choose_directory");
byId("choose").onclick = () => command("choose_project");
byId("refresh").onclick = () => command("refresh_projects");
const dialog = byId("newGameDialog");
const form = byId("newGameForm");
const fieldset = byId("newGameFields");
const notice = byId("createStatus");
function locationHint() {
  const folder = byId("gameId").value.trim() || "游戏 ID";
  byId("projectLocation").textContent = byId("root").textContent + "\\" + folder + "\\project.yaml";
}
byId("newGame").onclick = () => {
  form.reset();
  notice.textContent = "";
  byId("gameJsonFields").hidden = true;
  byId("gameYamlFields").hidden = true;
  locationHint();
  dialog.showModal();
};
byId("gameId").oninput = locationHint;
byId("gameFormat").onchange = byId("yamlLayout").onchange = () => {
  byId("gameJsonFields").hidden = byId("gameFormat").value !== "paratranz_json";
  byId("gameYamlFields").hidden = byId("gameFormat").value !== "yaml";
  const layout = byId("yamlLayout").value;
  byId("yamlPair").hidden = layout !== "paired";
  byId("yamlArray").hidden = !["records", "mixed", "paired"].includes(layout);
  byId("yamlOutputField").hidden = layout === "paired";
  byId("yamlLocales").hidden = layout !== "multilingual";
  byId("yamlTip").textContent = layout === "paired"
    ? "按相同的相对路径和键配对。填写数组路径后仅处理该数组。已有译文须复核后入库。"
    : "请选择已解包的 UTF-8 YAML 本地化目录。已有译文须在翻译记忆库中复核后入库。";
};
byId("cancelCreate").onclick = () => dialog.close();
dialog.oncancel = event => { if (fieldset.disabled) event.preventDefault(); };
byId("browseSource").onclick = async () => {
  try {
    const source = await invoke("choose_source");
    if (source) byId("gameSource").value = source;
  } catch (err) {
    notice.dataset.error = "true";
    notice.textContent = String(err);
  }
};
form.onsubmit = async event => {
  event.preventDefault();
  if (fieldset.disabled) return;
  const value = id => byId(id).value.trim();
  const projectId = value("gameId");
  notice.dataset.error = "true";
  if (!/^[a-z0-9][a-z0-9_.-]{0,63}$/i.test(projectId) || projectId.endsWith(".")) {
    notice.textContent = "游戏 ID 以字母或数字开头，可使用英文句点、连字符和下划线。";
    return;
  }
  if (!value("gameSource") || !value("gameFrom") || !value("gameTo") ||
      value("gameFrom").toLowerCase() === value("gameTo").toLowerCase()) {
    notice.textContent = "请指定有效的资源目录和两种不同的语言。";
    return;
  }
  const format = value("gameFormat");
  const adapter = format === "keyed_source" ? "gettext" : format;
  const options = {};
  if (format === "keyed_source") options.gettext = {layout: "keyed_source"};
  if (adapter === "paratranz_json") {
    const fields = [value("gameKey"), value("gameOriginal"), value("gameTranslation")];
    if (fields.includes("") || new Set(fields).size !== 3) {
      notice.textContent = "请指定三个不同的 JSON 字段。";
      return;
    }
    options.paratranz_json = {key_field: fields[0], source_field: fields[1], translation_field: fields[2]};
  }
  if (adapter === "yaml") {
    const layout = value("yamlLayout");
    const yaml = options.yaml = {layout};
    if (layout === "paired") {
      const from = value("yamlFrom"), to = value("yamlTo");
      if (!from || !to || from === to) {
        notice.textContent = "请填写两个不同的相对语言目录。";
        return;
      }
      yaml.mapping = {source_directory: from, target_directory: to};
    }
    if (layout === "records" || layout === "mixed" || (layout === "paired" && value("yamlPath"))) {
      if (layout === "mixed" && (!value("yamlPath") || value("yamlPath") === "[*]")) {
        notice.textContent = "混合结构需要填写带名称的数组路径，例如 dialogues[*]。";
        return;
      }
      yaml.records = {path: value("yamlPath") || "[*]", key: value("yamlKey"), source: value("yamlText"),
        context: value("yamlContext").split(/[,，]/).map(x => x.trim()).filter(Boolean)};
      if (layout !== "paired" && value("yamlTranslation")) yaml.records.translation = value("yamlTranslation");
    }
    if (layout === "multilingual") {
      yaml.source_field = value("yamlSourceField") || value("gameFrom");
      yaml.translation_field = value("yamlTargetField") || value("gameTo");
    }
  }
  const spec = {
    project_id: projectId, name: value("gameName"), source: value("gameSource"),
    game_version: value("gameVersion"), source_locale: value("gameFrom"), target_locale: value("gameTo"),
    adapters: [adapter], adapter_options: options,
  };
  fieldset.disabled = true;
  notice.dataset.error = "false";
  notice.textContent = "正在只读扫描资源并检查翻译计划…";
  pendingProject = projectId + "/project.yaml";
  try {
    await invoke("create_project", {spec});
    dialog.close();
  } catch (err) {
    pendingProject = "";
    notice.dataset.error = "true";
    notice.textContent = String(err);
  } finally {
    fieldset.disabled = false;
  }
};
byId("retry").onclick = () => command("open_project", { key: selector.value });
selector.onchange = () => selector.value ? command("open_project", { key: selector.value }) : sync();
listen("session-updated", sync).then(sync).catch(err => { statusLine.textContent = String(err); });
