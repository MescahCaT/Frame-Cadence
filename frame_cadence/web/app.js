"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const view = $("#view");
const dialog = $("#dialog");
const dialogContent = $("#dialog-content");
const notice = $("#notice");
const pages = {studio: "对话", workflows: "工作流", history: "任务记录", models: "模型中心",
               accounts: "供应商", settings: "本地设置"};
const kinds = {text: "对话", image: "图片", video: "视频"};
const referenceKinds = {image: "参考图", video: "参考视频"};
const referenceAccept = {image: ".jpg,.jpeg,.png,.gif,.webp,.heic,.heif,.avif",
                         video: ".mp4,.m4v,.mov,.webm,.3gp"};
const modelReferences = new Map();
const referenceLinks = new Map();
const uploadingReferences = new Set();
const labels = {
  queued: "排队中", submitting: "提交中", remote: "生成中", polling: "生成中",
  ready: "等待下载", downloading: "下载中", done: "已完成", failed: "生成失败",
  download_failed: "下载失败", poll_failed: "查询失败", cancelled: "已取消", unknown: "受理待确认",
};
let state;
let page;
let historyBusy = false;
let historyReload = false;
let historySnapshot = "";
let historyOffset = 0;
let historyLocatedTask = null;
let historyLocateRequest = 0;
let historyLocateTarget = null;
let mode = "text";
let submitting = false;

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, char =>
    ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[char]);
}

function money(value) {
  return value ? esc(value.amount) + " " + esc(value.currency) : "未提供";
}

function date(value) {
  return value ? new Date(value).toLocaleString("zh-CN", {hour12: false}) : "—";
}

function announce(message, error = false) {
  notice.textContent = message;
  notice.className = error ? "error" : "";
  notice.hidden = !message;
}

async function api(path, data) {
  const options = data === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json", "X-Cadence": "1"},
    body: JSON.stringify(data),
  };
  const response = await fetch("/api/" + path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error === "接口不存在" ?
    "本地服务尚未加载此接口，请关闭原启动窗口并重新运行 start.bat，再刷新页面。" : result.error);
  return result;
}

function heading(actions = "") {
  return '<header><h1>' + pages[page] + '</h1><div class="actions">' + actions + '</div></header>';
}

function button(text, action, id = "", primary = false) {
  return '<button type="button" class="' + (primary ? "primary" : "") + '" data-action="' +
    action + '" data-id="' + esc(id) + '">' + text + '</button>';
}

function option(value, text, current, extra = "") {
  return '<option value="' + esc(value) + '"' +
    (String(value) === String(current) ? " selected" : "") + extra + '>' + esc(text) + '</option>';
}

function input(name, label, value = "", extra = "") {
  return '<label>' + label + '<input name="' + name + '" value="' + esc(value) + '" ' + extra + '></label>';
}

function check(name, label, checked) {
  return '<label class="check"><input name="' + name + '" type="checkbox"' +
    (checked ? " checked" : "") + '>' + label + '</label>';
}

function currentModel() {
  return state.models.find(model => model.id === chatSession?.model) ?? state.models.find(model => model.kind === mode) ?? state.models[0];
}

function modelBindingKey(model, nodeId = chatSession?.node_id ?? "") {
  return JSON.stringify([nodeId, model.id]);
}

function studioNodes(model) {
  return state.nodes.filter(node => node.enabled && node.account_enabled && node.bindings[model.id]);
}

function nodeProtocol(id) {
  return state.protocols?.find(protocol => protocol.id === id);
}

function nodeLabel(node, model) {
  return [...new Set([node.account_label, node.bindings?.[model]?.label || node.label].filter(Boolean))].join(" / ");
}

function quotaRows(node) {
  if (!node.quota) return '<p class="help">读取账号池后可查看各账号额度。</p>';
  if (!node.quota.length) return '<p class="help">Muse 账号池为空。</p>';
  return '<ul class="quota-list">' + node.quota.map(account => {
    const quota = account.quota;
    const weekly = typeof quota?.weekly_used_pct === "number" ?
      "本周已用 " + esc(quota.weekly_used_pct) + "%" : "额度未提供";
    const detail = [
      quota?.plan, quota?.extra_left,
      quota?.weekly_reset && "重置 " + quota.weekly_reset,
      quota?.checked_at && "查询于 " + date(quota.checked_at * 1000),
    ].filter(Boolean).map(esc).join(" · ");
    return '<li><div><strong>' + esc(account.label) + '</strong><p class="help">' +
      (account.enabled ? "" : "已停用 · ") + weekly + '</p>' +
      (detail ? '<p class="help">' + detail + '</p>' : '') + '</div>' +
      button("刷新额度", "muse-quota", JSON.stringify([node.id, account.id])) + '</li>';
  }).join("") + '</ul>';
}

function museQuota(node, title = true) {
  return '<div class="section-head">' + (title ? '<h2>Muse 账号池额度</h2>' : '') +
    button("读取账号池", "balance", node.id) + '</div>' +
    '<p class="help">生成时由 Muse 从账号池分配账号。' +
    (node.quota_at ? ' 映序同步于 ' + esc(date(node.quota_at)) : '') + '</p>' + quotaRows(node) +
    (node.quota_error ? '<p class="help error">' + esc(node.quota_error) + '</p>' : '');
}

function referenceFields(model) {
  if (!model.references) return "";
  const key = modelBindingKey(model);
  const references = modelReferences.get(key) ?? [];
  const links = referenceLinks.get(key) ?? {};
  return '<div class="stack">' +
    Object.keys(model.references).map(kind => {
      const urlOnly = model.reference_url_only?.includes(kind);
      return '<div class="stack" role="group" aria-label="' + referenceKinds[kind] + '">' +
      '<div class="section-head"><strong>' + referenceKinds[kind] + '</strong>' +
      (urlOnly ? '' : button("选择文件", "choose-reference", kind)) + '</div>' +
      (urlOnly ? '' : '<input type="file" name="reference_file_' + kind + '" accept="' +
        esc(model.reference_accept?.[kind] ?? referenceAccept[kind]) + '"' +
        (model.reference_limit > 1 ? ' multiple' : '') + ' hidden>') +
      (model.reference_local_only ? '' :
        '<div class="section-head reference-link">' + input("reference_url_" + kind, referenceKinds[kind] + " HTTPS 地址", links[kind]) +
        button("添加链接", "add-reference", kind) + '</div>') +
      references.map((item, index) => item.kind === kind ?
        '<div class="row"><span class="help">' + esc(item.name ?? item.url) + '</span>' +
        button("移除", "remove-reference", index) + '</div>' : '').join("") + '</div>';
    }).join("") +
    '</div>';
}

function cacheDraft() {
  const form = $("#chat-form");
  if (form && chatSession) chatSession.draft = form.elements.message.value;
}

function studio() {
  return chatStudio();
}

function promptLines(text) {
  return text.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
}

function checkReferenceLimits(model, combined) {
  if (combined.length > model.reference_limit) {
    throw new Error("此模型最多添加 " + model.reference_limit + " 个参考素材");
  }
}

function addReferences(model, items, addedLink = "", key = modelBindingKey(model)) {
  const existing = modelReferences.get(key) ?? [];
  const combined = model.reference_limit === 1 ? items : existing.concat(items);
  checkReferenceLimits(model, combined);
  if (addedLink) {
    referenceLinks.set(key, {...referenceLinks.get(key), [addedLink]: ""});
  }
  for (const [kind, limit] of Object.entries(model.reference_kind_limits ?? {})) {
    if (combined.filter(item => item.kind === kind).length > limit) {
      throw new Error(referenceKinds[kind] + "最多添加 " + limit + " 个");
    }
  }
  modelReferences.set(key, combined);
  if (page === "studio" && modelBindingKey(currentModel()) === key) {
    cacheDraft();
    studio();
  }
}

async function uploadReferences(field) {
  const model = currentModel();
  const key = modelBindingKey(model);
  const kind = field.name.replace("reference_file_", "");
  const files = Array.from(field.files);
  field.value = "";
  if (!files.length || uploadingReferences.has(key)) return;
  const existing = model.reference_limit === 1 ? [] : modelReferences.get(key) ?? [];
  checkReferenceLimits(model, existing.concat(files.map(() => ({kind}))));
  uploadingReferences.add(key);
  announce("正在添加参考素材…");
  try {
    const items = [];
    for (const file of files) {
      const extension = file.name.split(".").pop().toLowerCase();
      const response = await fetch("/api/reference?ext=" + encodeURIComponent(extension), {
        method: "POST", headers: {"X-Cadence": "1"}, body: file,
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error);
      items.push({kind, file: result.file, name: file.name});
    }
    addReferences(model, items, "", key);
    announce("已添加 " + items.length + " 个参考素材");
  } finally {
    uploadingReferences.delete(key);
  }
}

function modelsPage() {
  view.innerHTML = heading() + '<div class="model-grid">' + state.models.map(model => {
    const nodes = studioNodes(model);
    const protocol = nodeProtocol(model.provider ?? "fal");
    return '<section class="panel stack"><div><small>' + kinds[model.kind] + '</small><h2>' +
      esc(model.name) + '</h2><p class="help">' +
      [protocol?.label, model.endpoint].filter(Boolean).map(esc).join(" · ") + '</p></div>' +
      '<div class="section-head"><span class="muted">' + nodes.length + ' 个可用节点</span>' +
      button("使用模型", "use-model", model.id) + '</div></section>';
  }).join("") + '</div>';
}

function openDialog(title, body) {
  dialog.classList.remove("supplier-dialog");
  dialogContent.innerHTML = '<header><h2 id="dialog-title">' + title + '</h2>' +
    button("关闭", "close") + '</header>' + body + '<p id="form-error" class="error" role="alert"></p>';
  dialog.showModal();
}

function settingsPage() {
  const config = state.settings;
  const themeFields = Object.entries({canvas: "页面背景", surface: "面板背景", accent: "强调色",
    user_bubble: "用户消息背景", assistant_text: "助手文字", fixed_node: "固定提示词节点",
    ai_node: "AI 输出节点", input_node: "用户输入节点"}).map(([key, label]) =>
    '<label class="theme-color">' + label + '<input type="color" name="theme_' + key + '" value="' +
    esc(config.theme[key]) + '"></label>').join("");
  view.innerHTML = heading() + '<form data-form="settings" class="panel">' +
    '<h2>主题颜色</h2><div class="actions">' + button("深色", "theme-preset", "dark") +
    button("浅色", "theme-preset", "light") + button("暖灰", "theme-preset", "warm") + '</div>' +
    '<details><summary>自定义颜色</summary><div class="fields theme-fields">' + themeFields + '</div></details>' +
    '<p class="help">颜色会即时预览，点击保存设置后保留。切换页面放弃未保存的颜色。</p>' +
    input("directory", "输出目录", config.directory, "required") +
    input("filename", "文件命名规则", config.filename, "required") +
    '<p class="help">可用变量 {model}、{task}、{index}。</p>' +
    '<details><summary>并发与性能</summary><div class="fields">' + Object.entries(kinds).map(([id, name]) =>
      input(id + "_concurrency", name + "并发数", config[id + "_concurrency"],
        'type="number" min="1" step="1" max="' + Number.MAX_SAFE_INTEGER + '" required')).join("") +
    '</div><p class="help">按生成类型统计整个工作台的进行中任务。多窗口场景可按实际容量调高。</p>' +
    '</details><div><button class="primary" type="submit">保存设置</button></div></form>';
}

function taskDetail(item) {
  const s = item.snapshot;
  const muse = s.node.provider === "muse";
  const actualCost = nodeProtocol(s.node.provider ?? "fal")?.actual_cost;
  const textResult = s.kind === "text" && item.remote?.text ?
    '<h3>模型回答</h3><pre>' + esc(item.remote.text) + '</pre><p class="help">' + esc(item.remote.model) +
    (item.remote.usage?.total_tokens !== undefined ? ' · 输入 ' + esc(item.remote.usage.prompt_tokens ?? "—") +
      ' / 输出 ' + esc(item.remote.usage.completion_tokens ?? "—") + ' / 合计 ' +
      esc(item.remote.usage.total_tokens) + ' Token' : ' · 服务未返回 Token 用量') + '</p>' +
    (item.remote.finish_reason === "length" ? '<p class="help">回答达到服务商长度限制，内容可能不完整。</p>' : '') : '';
  const assets = (item.outputs || []).map((file, index) => {
    const location = "/api/asset?id=" + encodeURIComponent(item.id) + "&amp;index=" + index;
    const media = s.kind === "video" ? '<video class="preview" controls preload="metadata" src="' +
      location + '"></video>' : '<img class="preview" alt="生成结果 ' + (index + 1) + '" src="' + location + '">';
    return '<div class="stack">' + media + '<p class="help">' + esc(file) + '</p>' +
      '<div class="actions">' + button("打开所在目录", "folder", item.id + "/" + index) + '</div></div>';
  }).join("");
  openDialog("任务详情", '<div class="stack"><div><strong>' + esc(s.name) + '</strong><p class="help">' +
    esc(nodeLabel(s.node, s.model)) + ' · ' + labels[item.state] + '</p></div>' +
    '<dl class="summary"><div><dt>服务商任务 ID</dt><dd>' + esc(item.remote?.request_id ?? "—") +
    '</dd></div>' + (muse ? '<div><dt>实际 Muse 账号</dt><dd>' + esc(item.remote?.account ?? "待返回") +
    '</dd></div><div><dt>任务实扣</dt><dd>服务未提供</dd></div>' :
    '<div><dt>预估费用</dt><dd>' + money(s.estimate) +
    '</dd></div><div><dt>实际费用</dt><dd>' + money(item.actual) + '</dd></div>') + '</dl>' +
    (item.error ? '<p class="error">' + esc(item.error) + '</p>' : '') +
    '<pre>' + esc(JSON.stringify(s.references ? {...s.params, references: s.references.map(
      item => ({kind: referenceKinds[item.kind], source: item.name ?? item.url}))} : s.params, null, 2)) +
    '</pre><div class="actions">' +
    button("复用参数", "reuse", item.id) +
    (item.remote && actualCost ? button("查询实扣", "cost", item.id) : "") + '</div>' + textResult + assets + '</div>');
}

let historyItems = [];
function taskRow(item) {
  const s = item.snapshot;
  const taskNode = s.node.provider === "muse" ?
    [s.node.bindings?.[s.model]?.label || s.node.label, item.remote?.account].filter(Boolean).join(" / ") : nodeLabel(s.node, s.model);
  const actions = {queued: ["取消", "cancel"], cancelled: ["重新排队", "retry"],
    failed: ["重试生成", "retry"], download_failed: ["重试下载", "download"],
    poll_failed: ["恢复查询", "poll"], unknown: ["重新提交", "resubmit"]};
  const action = actions[item.state];
  const retried = historyItems.some(other => other.previous === item.id);
  return '<div class="row" data-task-id="' + esc(item.id) + '"><div><strong>' + esc(s.params.prompt.slice(0, 100)) + '</strong>' +
    '<p class="help">' + esc(taskNode) + ' · ' +
    labels[item.state] + (item.actual ? ' · ' + money(item.actual) : '') +
    (retried ? ' · 已有重试记录' : '') + '</p></div><div class="actions">' +
    (action && !retried ? button(action[0], action[1], item.id) : "") +
    actionMenu(button("详情", "detail", item.id), "任务详情") + '</div></div>';
}

async function refreshHistory() {
  if (page !== "history") return;
  if (historyBusy) {
    historyReload = true;
    return;
  }
  historyBusy = true;
  try {
    const offset = historyOffset;
    const items = await api("history?offset=" + offset);
    if (page !== "history" || offset !== historyOffset) return;
    const snapshot = JSON.stringify(items);
    if (snapshot === historySnapshot) return;
    historySnapshot = snapshot;
    historyItems = historyLocatedTask && !items.some(item => item.id === historyLocatedTask.id) ? [...items, historyLocatedTask] : items;
    const list = $("#history-list");
    const opened = new Set([...list.querySelectorAll("details[open]")].map(group => group.dataset.batch));
    const batches = new Map();
    for (const item of items) {
      if (!batches.has(item.batch_id)) batches.set(item.batch_id, []);
      batches.get(item.batch_id).push(item);
    }
    $("#history-next").disabled = batches.size < 10;
    list.innerHTML = items.length ? [...batches].map(([id, batch], index) => {
      const current = batch.filter(item => !batch.some(other => other.previous === item.id));
      const done = current.filter(item => item.state === "done").length;
      return '<details class="batch" data-batch="' + esc(id) + '"' +
        (opened.has(id) || (!list.children.length && index === 0) ? " open" : "") +
        '><summary><strong>' + esc(batch[0].snapshot.name) + '</strong><span class="muted">' +
        esc(date(batch[0].created)) + ' · ' + done + '/' + current.length + ' 完成</span></summary>' +
        batch.map(taskRow).join("") + '</details>';
    }).join("") : '<p class="muted empty">还没有任务。<a href="#studio">前往工作台</a></p>';
  } catch (error) {
    if (page === "history") announce(error.message, true);
  } finally {
    historyBusy = false;
    if (historyReload) {
      historyReload = false;
      refreshHistory();
    }
  }
}

function render() {
  applyTheme(state?.settings?.theme, true);
  const [rawRoute, query] = location.hash.slice(1).split("?");
  const route = rawRoute.replace(/^\//, "");
  const legacyMode = new URLSearchParams(query || "").get("mode");
  if (route === "studio" && ["text", "image", "video"].includes(legacyMode)) {
    mode = legacyMode;
    history.replaceState(null, "", "#studio");
    loadChat().then(() => selectModel(state.models.find(model => model.kind === legacyMode)?.id));
  }
  page = Object.hasOwn(pages, route) ? route : "studio";
  const taskId = page === "history" ? new URLSearchParams(query || "").get("task") : null;
  const locateTask = taskId !== historyLocateTarget;
  if (locateTask) {
    historyLocateTarget = taskId;
    historyLocatedTask = null;
    historyLocateRequest += 1;
  }
  $("#content").dataset.view = page;
  for (const link of document.querySelectorAll("[data-page]")) {
    if (link.dataset.page === page) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (page === "studio") studio();
  if (page === "workflows") workflowsPage();
  if (page === "models") modelsPage();
  if (page === "accounts") suppliersPage();
  if (page === "settings") settingsPage();
  if (page === "history") {
    historySnapshot = "";
    view.innerHTML = heading(actionMenu(button("刷新", "history-refresh"), "任务操作")) +
      '<section class="panel" id="history-list" aria-label="任务批次"></section>' +
      '<div class="history-paging actions">' + button("较新批次", "history-prev") +
      button("较早批次", "history-next") + '</div>';
    $('[data-action="history-prev"]').disabled = historyOffset === 0;
    $('[data-action="history-next"]').id = "history-next";
    $("#history-next").disabled = true;
    refreshHistory();
    if (taskId && locateTask) locateHistoryTask(taskId, historyLocateRequest);
  }
}

async function locateHistoryTask(id, request) {
  if (!/^[a-f0-9]{32}$/.test(id)) {announce("任务标识无效", true); return;}
  announce("正在定位任务记录…");
  try {
    const task = await api("task?id=" + encodeURIComponent(id));
    if (page !== "history" || request !== historyLocateRequest) return;
    historyLocatedTask = task;
    historyItems = [...historyItems.filter(item => item.id !== task.id), task];
    announce("");
    taskDetail(task);
  } catch (error) {if (page === "history" && request === historyLocateRequest) announce(error.message, true);}
}

async function selectModel(id, task) {
  if (chatBusy) throw new Error("请等待当前消息提交完成");
  const model = state.models.find(item => item.id === id);
  if (!model) throw new Error("模型已不可用");
  if (!chatReady) await loadChat();
  if (!chatSession) chatSession = newChatDraft();
  cacheDraft();
  if (task) {
    if (chatSession.revision || chatSession.draft) await persistChat();
    chatSession = newChatDraft();
    chatSession.draft = task.snapshot.params.prompt;
    chatSession.system = task.snapshot.params.system ?? "";
    const key = modelBindingKey(model, task.snapshot.node.id);
    chatParameters.set(key, {...task.snapshot.params});
    modelReferences.set(key, task.snapshot.references ?? []);
  }
  mode = model.kind;
  chatSession.model = id;
  chatSession.node_id = task?.snapshot.node.id ?? studioNodes(model)[0]?.id ?? "";
  chatDraftVersion++;
  if (page === "studio") studio(); else location.hash = "studio";
}

async function clickAction(action, id) {
  if (action === "theme-preset") {
    const form = $('form[data-form="settings"]');
    const theme = themePresets[id];
    for (const [key, value] of Object.entries(theme)) form.elements["theme_" + key].value = value;
    applyTheme(theme);
    return;
  }
  if (action.startsWith("chat-")) return chatAction(action, id);
  if (action === "close") return dialog.close();
  if (action === "choose-reference") return $("#chat-form").elements["reference_file_" + id].click();
  if (action === "add-reference") {
    const model = currentModel();
    const field = $("#chat-form").elements["reference_url_" + id];
    const url = field.value.trim();
    let parsed;
    try { parsed = new URL(url); } catch { throw new Error("请输入有效的参考素材 HTTPS 地址"); }
    if (!/^https:\/\//i.test(url) || !parsed.hostname || parsed.username || parsed.password ||
        /[\s#]/.test(url) || url.length > 4000) {
      throw new Error("请输入有效的参考素材 HTTPS 地址");
    }
    return addReferences(model, [{kind: id, url}], id);
  }
  if (action === "remove-reference") {
    const model = currentModel();
    const key = modelBindingKey(model);
    modelReferences.set(key, modelReferences.get(key).filter((_, index) => index !== Number(id)));
    cacheDraft();
    return studio();
  }
  if (action.startsWith("supplier-")) return supplierAction(action, id);
  if (action.startsWith("workflow-")) return workflowPageAction(action, id);
  if (action === "use-model") return selectModel(id);
  if (action === "mode") return selectModel(state.models.find(model => model.kind === id)?.id);
  if (action === "history-refresh") return refreshHistory();
  if (action === "history-prev" || action === "history-next") {
    historyOffset = Math.max(0, historyOffset + (action === "history-prev" ? -10 : 10));
    render();
    return;
  }
  const item = historyItems.find(task => task.id === id);
  if (action === "detail") return taskDetail(item);
  if (action === "reuse") {
    dialog.close();
    return selectModel(item.snapshot.model, item);
  }
  if (action === "connection") {
    const result = await api("connection", {id});
    return announce(result.message);
  }
  if (action === "balance" || action === "muse-quota") {
    const [nodeId, accountId] = action === "muse-quota" ? JSON.parse(id) : [id, null];
    const result = await api("balance", {id: nodeId, account_id: accountId});
    state = await api("state");
    if (page === "studio") {
      cacheDraft();
      studio();
    }
    if (page === "accounts") suppliersPage();
    if (result.provider === "muse") {
      return announce(result.quota_error ?? (accountId ? "Muse 账号额度已刷新" : "已读取 Muse 账号池"),
        Boolean(result.quota_error));
    }
    return announce(result.balance_error ?? (result.balance ? "余额已刷新" : "服务商未提供余额"),
      Boolean(result.balance_error));
  }
  if (action === "folder") {
    const [identity, index] = id.split("/");
    return api("folder", {id: identity, index});
  }
  if (action === "cost") {
    const {actual} = await api("cost", {id});
    dialog.close();
    await refreshHistory();
    return announce(actual ? "实扣费用已更新" : "服务商暂未提供实扣费用");
  }
  if (action === "resubmit" && !window.confirm("请先在服务商后台核对受理和扣费。重新提交可能产生重复费用。继续提交？")) {
    return;
  }
  await api("task", {id, action});
  await refreshHistory();
}

async function submitForm(form) {
  if (form.id === "chat-form") return sendChat();
  const type = form.dataset.form;
  const values = type === "supplier" ? supplierValues(form) : Object.fromEntries(new FormData(form));
  if (form.dataset.id) values.id = form.dataset.id;
  if (type !== "settings") values.enabled = form.elements.enabled.checked;
  if (type === "settings") {
    values.theme = Object.fromEntries(Object.keys(state.settings.theme).map(key => [key, values["theme_" + key]]));
    for (const key of Object.keys(values.theme)) delete values["theme_" + key];
    for (const id of Object.keys(kinds)) values[id + "_concurrency"] = Number(values[id + "_concurrency"]);
  }
  await api(type, values);
  state = await api("state");
  if (dialog.open && dialog.contains(form)) dialog.close();
  announce("已保存");
  render();
}

document.addEventListener("click", async event => {
  const control = event.target.closest("button[data-action]");
  if (!control || control.disabled) return;
  control.disabled = true;
  try {
    await clickAction(control.dataset.action, control.dataset.id);
  } catch (error) {
    if (dialog.open) $("#form-error").textContent = error.message;
    else announce(error.message, true);
  } finally {
    control.disabled = false;
    if (page === "workflows") syncWorkflowControls();
  }
});

document.addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.target;
  const control = event.submitter;
  if (control?.disabled || form.dataset.saving === "true") return;
  form.dataset.saving = "true";
  if (control) control.disabled = true;
  if (dialog.contains(form)) $("#form-error").textContent = "";
  try {
    await submitForm(form);
  } catch (error) {
    if (dialog.open && dialog.contains(form)) $("#form-error").textContent = error.message;
    else announce(error.message, true);
  } finally {
    delete form.dataset.saving;
    if (control) control.disabled = false;
  }
});

document.addEventListener("input", event => {
  if (event.target.name?.startsWith("reference_url_")) {
    const model = currentModel();
    const kind = event.target.name.replace("reference_url_", "");
    const key = modelBindingKey(model);
    referenceLinks.set(key, {...referenceLinks.get(key), [kind]: event.target.value});
  }

});

document.addEventListener("change", event => {
  if (event.target.form?.dataset.form === "settings" && event.target.name?.startsWith("theme_")) {
    const theme = {...state.settings.theme};
    for (const key of Object.keys(theme)) theme[key] = event.target.form.elements["theme_" + key].value;
    applyTheme(theme);
    return;
  }
  if (event.target.form?.dataset.form === "supplier") return;
  if (event.target.form?.id !== "chat-form") return;
  if (event.target.name?.startsWith("reference_file_")) {
    return uploadReferences(event.target).catch(error => announce(error.message, true));
  }
});

$("#skip").addEventListener("click", event => {
  event.preventDefault();
  $("#content").focus();
});

window.addEventListener("hashchange", () => {
  cacheDraft();
  if (dialog.open) dialog.close();
  if (state) render();
});
setInterval(refreshHistory, 3000);
api("state").then(result => {
  if (!Array.isArray(result.suppliers) || !Array.isArray(result.supplier_presets)) {
    throw new Error("应用代码已更新，请关闭原启动窗口并重新运行 start.bat，然后刷新页面。");
  }
  if (typeof suppliersPage !== "function") {
    throw new Error("供应商页面脚本未能加载，请重新启动应用并刷新页面。");
  }
  if (!result.features?.supplier_models || !result.features?.conversation || typeof chatStudio !== "function") {
    throw new Error("应用代码已更新，请关闭原启动窗口并重新运行 start.bat，再刷新页面。");
  }
  if (!result.settings.theme) result.settings.theme = {...themePresets.dark};
  state = result;
  render();
}).catch(error => announce(error.message, true));

