"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const view = $("#view");
const dialog = $("#dialog");
const dialogContent = $("#dialog-content");
const notice = $("#notice");
const pages = {studio: "生成工作台", workflows: "工作流", history: "任务记录", models: "模型中心",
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
let estimateVersion = 0;
let historyBusy = false;
let historyReload = false;
let historySnapshot = "";
let historyOffset = 0;
let historyLocatedTask = null;
let historyLocateRequest = 0;
let historyLocateTarget = null;
let mode = "text";
let submitting = false;
const drafts = {image: {params: {}}, video: {params: {}}, text: {params: {}}};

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
  const draft = drafts[mode];
  const models = state.models.filter(model => model.kind === mode);
  return models.find(model => model.id === draft.model) ?? models[0];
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

function promptFields(draft) {
  if (!draft.importedPrompts) {
    return '<textarea id="prompts" name="prompts" required rows="4" placeholder="描述你想生成的画面" aria-describedby="prompt-help">\n' +
      esc(draft.text) + '</textarea><small id="prompt-help">支持直接粘贴，每行生成一条任务，空行会跳过。</small>';
  }
  return '<div class="prompt-list stack">' + draft.importedPrompts.map((prompt, index) =>
    '<label>提示词 ' + (index + 1) + '<textarea class="prompt-entry" name="prompts" rows="2">\n' +
    esc(prompt) + '</textarea></label>').join("") + '</div>';
}

function referenceFields(model) {
  if (!model.references) return "";
  const references = modelReferences.get(model.id) ?? [];
  const links = referenceLinks.get(model.id) ?? {};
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

function studioDetails(id, title, content, openSections) {
  return '<details class="studio-details" id="' + id + '"' + (openSections.has(id) ? " open" : "") +
    '><summary>' + title + '</summary><div class="detail-body stack">' + content + '</div></details>';
}

function studio() {
  $("#content").dataset.mode = mode;
  if (mode === "text") return chatStudio();
  const draft = drafts[mode];
  const model = currentModel();
  const models = state.models.filter(item => item.kind === mode);
  const nodes = studioNodes(model);
  const node = nodes.find(item => item.id === draft.node) ?? nodes[0];
  const fields = Object.entries(model.fields).map(([id, field]) =>
    '<label>' + esc(field.label) + '<select name="' + esc(id) + '">' +
    field.options.map(value => option(value, field.option_labels?.[value] ?? value,
      field.options.includes(draft.params[id]) ? draft.params[id] : field.default)).join("") +
    '</select></label>').join("");
  const openSections = new Set([...view.querySelectorAll(".studio-details[open]")].map(detail => detail.id));
  const references = modelReferences.get(model.id)?.length ?? 0;
  const referenceTitle = "参考素材" + (references ? " · " + references + " 个" : "");
  const modelFields = '<div class="fields studio-models"><label>模型<select name="model">' +
    models.map(item => option(item.id, item.name, model.id)).join("") +
    '</select></label><label>供应商模型<select name="node">' +
    (nodes.length ? nodes.map(item => option(item.id,
      nodeLabel(item, model.id) + (item.balance ? " · " +
      item.balance.amount + " " + item.balance.currency : ""), node?.id)).join("") :
      '<option value="">暂无可用节点</option>') + '</select></label></div>';
  const balance = node && nodeProtocol(node.provider)?.balance;
  const costs = node?.provider === "muse" ? museQuota(node) :
    (balance ? '<div class="section-head"><h2>账号与余额</h2>' + button("刷新余额", "balance", node.id) + '</div>' : '') +
    '<dl class="summary">' + (balance ? '<div><dt>账号余额</dt><dd>' + money(node.balance) + '</dd></div>' : '') +
    '<div><dt>单价</dt><dd id="unit-price">未提供</dd></div>' +
    '<div class="total"><dt>本批预估</dt><dd id="batch-price">—</dd></div></dl>' +
    (node?.balance_at ? '<p class="help">余额更新于 ' + esc(date(node.balance_at)) + '</p>' : '') +
    (node?.balance_error ? '<p class="help error">' + esc(node.balance_error) + '</p>' : '');
  view.innerHTML = '<div class="studio"><header class="studio-heading"><h1>' + pages.studio + '</h1>' +
    studioTabs() + '</header>' +
    '<form id="studio-form">' +
    '<div class="panel composer"><div class="section-head">' +
    (draft.importedPrompts ? '<strong>提示词</strong>' : '<label for="prompts">提示词</label>') +
    '<div class="actions prompt-actions">' + button("清空提示词", "clear-prompts") +
    button("导入 TXT", "import-prompts") + '</div></div>' +
    '<input name="prompt_file" type="file" accept=".txt,text/plain" hidden>' + promptFields(draft) +
    '<div class="composer-footer">' + modelFields +
    '<div class="actions studio-submit"><span id="prompt-count" class="muted"></span>' +
    '<button class="primary" type="submit"' + (node && !submitting ? "" : " disabled") +
    '>提交生成</button></div></div>' +
    (node ? '' : '<a class="node-setup" href="#accounts">' +
      (model.id === "h3-reference" ? "前往供应商添加模型" : "添加供应商") + '</a>') +
    '</div><div class="studio-options">' +
    (fields ? studioDetails("studio-params", "生成参数", '<div class="fields">' + fields + '</div>' +
      (model.params_help ? '<p class="help">' + esc(model.params_help) + '</p>' : ''), openSections) : '') +
    (model.references ? studioDetails("studio-references", referenceTitle, referenceFields(model), openSections) : '') +
    '</div></form>' +
    studioDetails("studio-costs", node?.provider === "muse" ? "账号池与输出" : "费用预估与输出",
      costs + '<div><h2>输出目录</h2><p class="help">' + esc(state.settings.directory) + '</p></div>', openSections) +
    '</div>';
  estimate();
}

function studioTabs() {
  return '<div class="segmented" role="group" aria-label="工作类型">' + Object.entries(kinds).map(([id, name]) =>
    '<button type="button" data-action="mode" data-id="' + id + '" aria-pressed="' +
    (id === mode) + '">' + name + '</button>').join("") + '</div>';
}

function promptValues(form) {
  return Array.from(form.querySelectorAll('textarea[name="prompts"]'), field => field.value);
}

function studioInput(values = promptValues($("#studio-form"))) {
  const form = $("#studio-form");
  const model = currentModel();
  return {
    model: model.id, node: form.elements.node.value,
    references: modelReferences.get(model.id) ?? [],
    prompts: drafts[mode].importedPrompts ?
      values.map(prompt => prompt.trim()).filter(Boolean) : promptLines(values[0]),
    params: Object.fromEntries(Object.entries(model.fields).map(([key, field]) =>
      [key, field.options[form.elements[key].selectedIndex]])),
  };
}

function promptLines(text) {
  return text.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
}

function checkReferenceLimits(model, combined) {
  if (combined.length > model.reference_limit) {
    throw new Error("此模型最多添加 " + model.reference_limit + " 个参考素材");
  }
}

function addReferences(model, items, addedLink = "") {
  const existing = modelReferences.get(model.id) ?? [];
  const combined = model.reference_limit === 1 ? items : existing.concat(items);
  checkReferenceLimits(model, combined);
  if (addedLink) {
    referenceLinks.set(model.id, {...referenceLinks.get(model.id), [addedLink]: ""});
  }
  for (const [kind, limit] of Object.entries(model.reference_kind_limits ?? {})) {
    if (combined.filter(item => item.kind === kind).length > limit) {
      throw new Error(referenceKinds[kind] + "最多添加 " + limit + " 个");
    }
  }
  modelReferences.set(model.id, combined);
  if (page === "studio" && currentModel().id === model.id) {
    cacheDraft();
    studio();
  }
}

async function uploadReferences(field) {
  const model = currentModel();
  const kind = field.name.replace("reference_file_", "");
  const files = Array.from(field.files);
  field.value = "";
  if (!files.length || uploadingReferences.has(model.id)) return;
  const existing = model.reference_limit === 1 ? [] : modelReferences.get(model.id) ?? [];
  checkReferenceLimits(model, existing.concat(files.map(() => ({kind}))));
  uploadingReferences.add(model.id);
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
    addReferences(model, items);
    announce("已添加 " + items.length + " 个参考素材");
  } finally {
    uploadingReferences.delete(model.id);
  }
}

async function importPrompts(input) {
  const file = input.files[0];
  const form = input.form;
  input.value = "";
  if (!file) return;
  let text;
  try {
    const bytes = new Uint8Array(await file.arrayBuffer());
    const encoding = bytes[0] === 0xff && bytes[1] === 0xfe ? "utf-16le" :
      bytes[0] === 0xfe && bytes[1] === 0xff ? "utf-16be" : "utf-8";
    text = new TextDecoder(encoding, {fatal: true}).decode(bytes);
  } catch {
    if (form.isConnected) announce("无法读取 TXT，请使用 UTF-8 或带 BOM 的 UTF-16 编码", true);
    return;
  }
  if (!form.isConnected) return;
  const prompts = promptLines(text);
  if (!prompts.length) return announce("TXT 中没有提示词", true);
  if (prompts.length > 100) return announce("每批最多导入 100 条提示词", true);
  cacheDraft();
  drafts[mode].importedPrompts = prompts;
  studio();
  announce("已导入 " + prompts.length + " 条提示词");
}

function cacheDraft() {
  const form = $("#studio-form");
  if (form) {
    const draft = drafts[mode];
    const values = promptValues(form);
    const {model, node, params} = studioInput(values);
    Object.assign(draft, {model, node, params});
    if (draft.importedPrompts) {
      draft.importedPrompts = values;
    } else {
      draft.text = values[0];
    }
  }
}

function clearPrompts(draft) {
  delete draft.importedPrompts;
  delete draft.text;
}

async function estimate() {
  const version = ++estimateVersion;
  const data = studioInput();
  $("#prompt-count").textContent = data.prompts.length + " 条任务";
  if (!data.node || !$("#batch-price")) return;
  if (data.prompts.length > 100) {
    $("#batch-price").textContent = "最多 100 条";
    return;
  }
  try {
    const result = await api("estimate", {...data, count: data.prompts.length || 1});
    if (version !== estimateVersion || page !== "studio") return;
    $("#batch-price").innerHTML = data.prompts.length ? money(result.total) : "—";
    const price = result.price;
    $("#unit-price").innerHTML = price ? money(price) + " / " + esc(price.unit) +
      (price.source === "public" ? "（公开参考价）" : "（节点配置价）") : "未提供";
  } catch (error) {
    if (version === estimateVersion && page === "studio") $("#batch-price").textContent = error.message;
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
    '<div class="fields theme-fields">' + themeFields + '</div>' +
    '<p class="help">颜色会即时预览，点击保存设置后保留。切换页面放弃未保存的颜色。</p>' +
    input("directory", "输出目录", config.directory, "required") +
    input("filename", "文件命名规则", config.filename, "required") +
    '<p class="help">可用变量 {model}、{task}、{index}。</p>' +
    '<div class="fields">' + Object.entries(kinds).map(([id, name]) =>
      input(id + "_concurrency", name + "并发数", config[id + "_concurrency"],
        'type="number" min="1" step="1" max="' + Number.MAX_SAFE_INTEGER + '" required')).join("") +
    '</div><p class="help">按生成类型统计整个工作台的进行中任务。多窗口场景可按实际容量调高。</p>' +
    '<div><button class="primary" type="submit">保存设置</button></div></form>';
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
    button("详情", "detail", item.id) + '</div></div>';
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
  ++estimateVersion;
  applyTheme(state?.settings?.theme, true);
  const [route, query] = location.hash.slice(1).split("?");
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
    view.innerHTML = heading(button("刷新", "history-refresh")) +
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
  const model = state.models.find(item => item.id === id);
  mode = model.kind;
  const draft = drafts[mode];
  Object.assign(draft, {model: id, params: {}});
  if (task) {
    draft.node = task.snapshot.node.id;
    draft.system = task.snapshot.params.system ?? "";
    draft.importedPrompts = [task.snapshot.params.prompt];
    const legacy = task.snapshot.params[model.reference];
    modelReferences.set(model.id, task.snapshot.references ?? (legacy ? [{kind: "image", url: legacy}] : []));
    referenceLinks.delete(model.id);
    for (const key of Object.keys(model.fields)) draft.params[key] = task.snapshot.params[key];
    if (model.kind === "text") {
      if (!chatReady) await loadChat();
      if (chatSession?.id || chatSession?.draft) await persistChat();
      chatSession = newChatDraft();
      Object.assign(chatSession, {model: id, node_id: draft.node, system: draft.system, draft: task.snapshot.params.prompt});
      chatDraftVersion = 1;
      chatSavedVersion = 0;
      await persistChat();
    }
  }
  if (page === "studio") studio();
  else location.hash = "studio";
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
  if (action === "import-prompts") return $("#studio-form").elements.prompt_file.click();
  if (action === "clear-prompts") {
    cacheDraft();
    clearPrompts(drafts[mode]);
    studio();
    $("#prompts").focus();
    return;
  }
  if (action === "choose-reference") return $("#studio-form").elements["reference_file_" + id].click();
  if (action === "add-reference") {
    const model = currentModel();
    const field = $("#studio-form").elements["reference_url_" + id];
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
    modelReferences.set(model.id, modelReferences.get(model.id).filter((_, index) => index !== Number(id)));
    cacheDraft();
    return studio();
  }
  if (action.startsWith("supplier-")) return supplierAction(action, id);
  if (action.startsWith("workflow-")) return workflowPageAction(action, id);
  if (action === "use-model") return selectModel(id);
  if (action === "mode") {
    cacheDraft();
    mode = id;
    return studio();
  }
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

async function submitBatch() {
  if (submitting) return;
  cacheDraft();
  const draft = drafts[mode];
  const submittedPrompts = JSON.stringify(draft.importedPrompts ?? draft.text);
  const data = studioInput();
  if (uploadingReferences.has(data.model)) throw new Error("请等待参考素材添加完成");
  if ([...$("#studio-form").querySelectorAll('input[name^="reference_url_"]')].some(field => field.value.trim())) {
    throw new Error("请先点击「添加链接」保存参考素材地址");
  }
  if (!data.prompts.length) throw new Error("请填写提示词");
  submitting = true;
  try {
    const bytes = new TextEncoder().encode(JSON.stringify(data));
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    const storageKey = "cadence-submit-" + Array.from(hash, byte =>
      byte.toString(16).padStart(2, "0")).join("");
    const requestId = localStorage.getItem(storageKey) ?? crypto.randomUUID();
    localStorage.setItem(storageKey, requestId);
    await api("submit", {...data, request_id: requestId});
    localStorage.removeItem(storageKey);
    announce("批次已加入队列");
    if (JSON.stringify(draft.importedPrompts ?? draft.text) === submittedPrompts) {
      clearPrompts(draft);
      if (page === "studio" && draft === drafts[mode]) {
        studio();
        historyOffset = 0;
        location.hash = "history";
      }
    }
  } finally {
    submitting = false;
    const button = $("#studio-form button[type=submit]");
    if (button) button.disabled = !$("#studio-form").elements.node.value;
  }
}

async function submitForm(form) {
  if (form.id === "chat-form") return sendChat();
  if (form.id === "studio-form") return submitBatch();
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
  if (event.target.name === "prompts") {
    cacheDraft();
    estimate();
  }
  if (event.target.name?.startsWith("reference_url_")) {
    const model = currentModel();
    const kind = event.target.name.replace("reference_url_", "");
    referenceLinks.set(model.id, {...referenceLinks.get(model.id), [kind]: event.target.value});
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
  if (event.target.form?.id !== "studio-form") return;
  if (event.target.name === "prompt_file") return importPrompts(event.target);
  if (event.target.name?.startsWith("reference_file_")) {
    return uploadReferences(event.target).catch(error => announce(error.message, true));
  }
  if (event.target.name === "model") {
    drafts[mode].model = event.target.value;
    drafts[mode].params = {};
    studio();
  } else {
    cacheDraft();
    if (event.target.name === "node") {
      studio();
      $("#studio-form").elements.node.focus();
    }
    else estimate();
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

