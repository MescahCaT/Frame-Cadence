"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const view = $("#view");
const dialog = $("#dialog");
const dialogContent = $("#dialog-content");
const notice = $("#notice");
const pages = {studio: "生成工作台", history: "任务记录", models: "模型中心",
               accounts: "API 账号与节点", settings: "本地设置"};
const kinds = {image: "生图", video: "视频"};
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
let mode = "image";
let submitting = false;
const drafts = {image: {params: {}}, video: {params: {}}};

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
  if (!response.ok) throw new Error(result.error);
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

function museQuota(node) {
  return '<div class="section-head"><h2>Muse 账号池额度</h2>' +
    button("读取账号池", "balance", node.id) + '</div>' +
    '<p class="help">生成时由 Muse 从账号池分配账号。' +
    (node.quota_at ? ' 映序同步于 ' + esc(date(node.quota_at)) : '') + '</p>' + quotaRows(node) +
    (node.quota_error ? '<p class="help error">' + esc(node.quota_error) + '</p>' : '');
}

function studio() {
  const draft = drafts[mode];
  const model = currentModel();
  const models = state.models.filter(item => item.kind === mode);
  const nodes = studioNodes(model);
  const node = nodes.find(item => item.id === draft.node) ?? nodes[0];
  const tabs = Object.entries(kinds).map(([id, name]) =>
    '<button type="button" data-action="mode" data-id="' + id + '" aria-pressed="' +
    (id === mode) + '">' + name + '</button>').join("");
  const fields = Object.entries(model.fields).map(([id, field]) =>
    '<label>' + esc(field.label) + '<select name="' + esc(id) + '">' +
    field.options.map(value => option(value, field.option_labels?.[value] ?? value,
      field.options.includes(draft.params[id]) ? draft.params[id] : field.default)).join("") +
    '</select></label>').join("");
  view.innerHTML = heading('<div class="segmented" aria-label="生成类型">' + tabs + '</div>') +
    '<div class="studio"><form id="studio-form" class="panel">' +
    '<div class="fields"><label>模型<select name="model">' +
    models.map(item => option(item.id, item.name, model.id)).join("") +
    '</select></label><label>API 节点<select name="node">' +
    (nodes.length ? nodes.map(item => option(item.id,
      (item.provider === "muse" ? item.label : item.label + " / " + item.account_label) + (item.balance ? " · " +
      item.balance.amount + " " + item.balance.currency : ""), node?.id)).join("") :
      '<option value="">暂无可用节点</option>') + '</select></label></div>' +
    '<div class="section-head"><label for="prompts">提示词</label>' +
    button("导入 TXT", "import-prompts") + '</div>' +
    '<input name="prompt_file" type="file" accept=".txt,text/plain" hidden>' +
    '<textarea id="prompts" name="prompts" required rows="8" aria-describedby="prompt-help">' +
    esc(draft.text) + '</textarea><small id="prompt-help">每行一条，空行会跳过。</small>' +
    (model.reference ? input("reference", "参考图片 HTTPS 地址", draft.reference, 'required type="url"') : '') +
    (fields ? '<fieldset><legend>整批参数</legend><div class="fields">' + fields + '</div>' +
    (model.params_help ? '<p class="help">' + esc(model.params_help) + '</p>' : '') +
    '</fieldset>' : '') + '<div class="section-head">' +
    (node ? '<span id="prompt-count" class="muted"></span>' :
      '<a href="#accounts">添加 API 账号与节点</a>') +
    '<button class="primary" type="submit"' + (node && !submitting ? "" : " disabled") +
    '>提交生成</button></div></form>' +
    '<aside class="panel stack">' + (node?.provider === "muse" ? museQuota(node) :
    '<div class="section-head"><h2>费用预估</h2>' +
    (node ? button("刷新余额", "balance", node.id) : "") + '</div>' +
    '<dl class="summary"><div><dt>账号余额</dt><dd>' + money(node?.balance) +
    '</dd></div><div><dt>单价</dt><dd id="unit-price">未提供</dd></div>' +
    '<div class="total"><dt>本批预估</dt><dd id="batch-price">—</dd></div></dl>' +
    (node?.balance_at ? '<p class="help">余额更新于 ' + esc(date(node.balance_at)) + '</p>' : '') +
    (node?.balance_error ? '<p class="help error">' + esc(node.balance_error) + '</p>' : '')) +
    '<div><h2>输出目录</h2><p class="help">' + esc(state.settings.directory) + '</p></div></aside></div>';
  estimate();
}

function studioInput() {
  const form = $("#studio-form");
  const model = currentModel();
  return {
    model: model.id, node: form.elements.node.value,
    reference: form.elements.reference?.value ?? "",
    prompts: promptLines(form.elements.prompts.value),
    params: Object.fromEntries(Object.entries(model.fields).map(([key, field]) =>
      [key, field.options[form.elements[key].selectedIndex]])),
  };
}

function promptLines(text) {
  return text.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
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
  form.elements.prompts.value = prompts.join("\n");
  cacheDraft();
  estimate();
  announce("已导入 " + prompts.length + " 条提示词");
}

function cacheDraft() {
  const form = $("#studio-form");
  if (form) {
    Object.assign(drafts[mode], studioInput(), {text: form.elements.prompts.value});
  }
}

async function estimate() {
  const version = ++estimateVersion;
  const data = studioInput();
  if (!data.node) return;
  $("#prompt-count").textContent = data.prompts.length + " 条任务";
  if (!$("#batch-price")) return;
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
    return '<section class="panel stack"><div><small>' + kinds[model.kind] + '</small><h2>' +
      esc(model.name) + '</h2><p class="help">' + esc(model.endpoint) + '</p></div>' +
      '<div class="section-head"><span class="muted">' + nodes.length + ' 个可用节点</span>' +
      button("使用模型", "use-model", model.id) + '</div></section>';
  }).join("") + '</div>';
}

function accountsPage() {
  const accountRows = state.accounts.map(account =>
    '<div class="row"><div><strong>' + esc(account.label) + '</strong><p class="help">' +
    (account.enabled ? "已启用" : "已停用") + ' · API Key ••••••••</p></div>' +
    '<div class="actions">' + button("编辑", "edit-account", account.id) + '</div></div>').join("");
  const museNodes = state.nodes.filter(node => node.provider === "muse");
  const nodeRows = state.nodes.filter(node => node.provider !== "muse").map(node =>
    '<div class="row"><div><strong>' + esc(node.label) + '</strong><p class="help">' +
    esc(node.account_label) + ' · ' + (node.enabled && node.account_enabled ? "已启用" : "已停用") +
    ' · ' + money(node.balance) + '</p><p class="help">' + esc(node.endpoint) + '</p></div>' +
    '<div class="actions">' + (node.platform ? button("测试报价接口", "connection", node.id) : "") +
    button("刷新余额", "balance", node.id) + button("编辑", "edit-node", node.id) + '</div></div>').join("");
  view.innerHTML = heading() +
    '<section class="panel stack"><div class="section-head"><h2>Muse 本地反代</h2>' +
    button("添加 Muse 节点", "edit-muse", "", true) + '</div>' +
    (museNodes.map(node => '<div class="muse-node stack"><div class="row"><div><strong>' +
      esc(node.label) + '</strong><p class="help">' + esc(node.endpoint) + ' · ' +
      (node.enabled ? '已启用' : '已停用') + '</p></div><div class="actions">' +
      button("测试连接", "connection", node.id) + button("编辑", "edit-muse", node.id) +
      '</div></div>' + museQuota(node) + '</div>').join("") ||
      '<p class="help">使用本机 muse2api 的服务地址和令牌接入。</p>') + '</section>' +
    '<section class="panel stack"><div class="section-head"><h2>账号</h2>' +
    button("添加账号", "edit-account", "", true) + '</div>' +
    (accountRows || '<p class="muted">添加账号并保存 API Key。</p>') + '</section>' +
    '<section class="panel stack"><div class="section-head"><h2>API 节点</h2>' +
    button("添加节点", "edit-node", "", true) + '</div>' +
    (nodeRows || '<p class="muted">把已保存的账号绑定到模型。</p>') + '</section>';
}

function openDialog(title, body) {
  dialogContent.innerHTML = '<header><h2 id="dialog-title">' + title + '</h2>' +
    button("关闭", "close") + '</header>' + body + '<p id="form-error" class="error" role="alert"></p>';
  dialog.showModal();
}

function editAccount(id) {
  const account = state.accounts.find(item => item.id === id);
  openDialog(account ? "编辑账号" : "添加账号",
    '<form data-form="account" data-id="' + esc(id) + '">' +
    input("label", "账号名称", account?.label, "required maxlength=160") +
    input("key", account ? "新 API Key（留空保留当前值）" : "API Key", "",
      'type="password" autocomplete="off" ' + (account ? "" : "required")) +
    input("billing_key", "账单 API Key（可选）", "", 'type="password" autocomplete="off"') +
    '<p class="help">留空保留已保存的账单 Key。未设置时，余额和费用使用生成 API Key 查询。</p>' +
    check("enabled", "启用账号", account?.enabled ?? true) +
    '<button class="primary" type="submit">保存账号</button></form>');
}

function editNode(id) {
  if (!state.accounts.length) {
    editAccount("");
    return;
  }
  const node = state.nodes.find(item => item.id === id);
  const bindings = state.models.filter(model => model.provider !== "muse").map(model => {
    const binding = node?.bindings[model.id];
    const price = binding?.price;
    return '<fieldset class="stack"><legend>' + esc(model.name) + '</legend>' +
      check(model.id + "_use", "绑定此模型", node ? Boolean(binding) : true) +
      input(model.id + "_endpoint", "服务商模型 ID", binding?.endpoint ?? model.endpoint) +
      '<div class="fields">' + input(model.id + "_amount", "自定义单价", price?.amount, 'inputmode="decimal"') +
      input(model.id + "_unit", "计费单位", price?.unit, 'placeholder="image / second"') +
      input(model.id + "_currency", "币种或积分", price?.currency, 'placeholder="USD"') +
      '</div></fieldset>';
  }).join("");
  openDialog(node ? "编辑节点" : "添加节点",
    '<form data-form="node" data-id="' + esc(id) + '">' +
    '<div class="fields">' + input("label", "节点名称", node?.label, "required") +
    '<label>关联账号<select name="account_id"' + (node ? " disabled" : "") + '>' +
    state.accounts.map(item => option(item.id, item.label, node?.account_id)).join("") +
    '</select></label></div>' +
    input("endpoint", "生成接口", node?.endpoint ?? "https://queue.fal.run", 'required type="url"') +
    input("platform", "余额与账单接口", node?.platform ?? "https://api.fal.ai", 'type="url"') +
    '<p class="help">使用 fal 队列协议。第三方节点请填写对应的接口地址。</p>' +
    check("enabled", "启用节点", node?.enabled ?? true) + bindings +
    '<button class="primary" type="submit">保存节点</button></form>');
}

function editMuse(id) {
  const node = state.nodes.find(item => item.id === id);
  openDialog(node ? "编辑 Muse 节点" : "添加 Muse 节点",
    '<form data-form="muse" data-id="' + esc(id) + '">' +
    input("label", "节点名称", node?.label ?? "Muse 本地反代", "required maxlength=160") +
    input("endpoint", "本地服务地址", node?.endpoint ?? state.muse_default,
      'required type="url"' + (node ? " readonly" : "")) +
    input("key", node ? "新 Muse 令牌（留空保留当前令牌）" : "Muse 令牌", "",
      'type="password" autocomplete="off" ' + (node ? "" : "required")) +
    '<p class="help">使用 muse2api 的 API Key。生成和查询账号池额度共用此令牌。</p>' +
    check("enabled", "启用节点", node?.enabled ?? true) +
    '<button class="primary" type="submit">保存节点</button></form>');
}

function settingsPage() {
  const config = state.settings;
  view.innerHTML = heading() + '<form data-form="settings" class="panel">' +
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
  const assets = (item.outputs || []).map((file, index) => {
    const location = "/api/asset?id=" + encodeURIComponent(item.id) + "&amp;index=" + index;
    const media = s.kind === "video" ? '<video class="preview" controls preload="metadata" src="' +
      location + '"></video>' : '<img class="preview" alt="生成结果 ' + (index + 1) + '" src="' + location + '">';
    return '<div class="stack">' + media + '<p class="help">' + esc(file) + '</p>' +
      '<div class="actions">' + button("打开所在目录", "folder", item.id + "/" + index) + '</div></div>';
  }).join("");
  openDialog("任务详情", '<div class="stack"><div><strong>' + esc(s.name) + '</strong><p class="help">' +
    esc(muse ? s.node.label : s.node.account_label + " / " + s.node.label) + ' · ' + labels[item.state] + '</p></div>' +
    '<dl class="summary"><div><dt>服务商任务 ID</dt><dd>' + esc(item.remote?.request_id ?? "—") +
    '</dd></div>' + (muse ? '<div><dt>实际 Muse 账号</dt><dd>' + esc(item.remote?.account ?? "待返回") +
    '</dd></div><div><dt>任务实扣</dt><dd>服务未提供</dd></div>' :
    '<div><dt>预估费用</dt><dd>' + money(s.estimate) +
    '</dd></div><div><dt>实际费用</dt><dd>' + money(item.actual) + '</dd></div>') + '</dl>' +
    (item.error ? '<p class="error">' + esc(item.error) + '</p>' : '') +
    '<pre>' + esc(JSON.stringify(s.params, null, 2)) + '</pre><div class="actions">' +
    button("复用参数", "reuse", item.id) +
    (item.remote && !muse ? button("查询实扣", "cost", item.id) : "") + '</div>' + assets + '</div>');
}

let historyItems = [];
function taskRow(item) {
  const s = item.snapshot;
  const nodeLabel = s.node.provider === "muse" ?
    [s.node.label, item.remote?.account].filter(Boolean).join(" / ") : s.node.account_label + " / " + s.node.label;
  const actions = {queued: ["取消", "cancel"], cancelled: ["重新排队", "retry"],
    failed: ["重试生成", "retry"], download_failed: ["重试下载", "download"],
    poll_failed: ["恢复查询", "poll"], unknown: ["重新提交", "resubmit"]};
  const action = actions[item.state];
  const retried = historyItems.some(other => other.previous === item.id);
  return '<div class="row"><div><strong>' + esc(s.params.prompt.slice(0, 100)) + '</strong>' +
    '<p class="help">' + esc(nodeLabel) + ' · ' +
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
    historyItems = items;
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
  page = Object.hasOwn(pages, location.hash.slice(1)) ? location.hash.slice(1) : "studio";
  for (const link of document.querySelectorAll("[data-page]")) {
    if (link.dataset.page === page) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  if (page === "studio") studio();
  if (page === "models") modelsPage();
  if (page === "accounts") accountsPage();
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
  }
}

function selectModel(id, task) {
  const model = state.models.find(item => item.id === id);
  mode = model.kind;
  const draft = drafts[mode];
  Object.assign(draft, {model: id, params: {}});
  if (task) {
    draft.node = task.snapshot.node.id;
    draft.text = task.snapshot.params.prompt;
    draft.reference = task.snapshot.params[model.reference] ?? "";
    for (const key of Object.keys(model.fields)) draft.params[key] = task.snapshot.params[key];
  }
  if (page === "studio") studio();
  else location.hash = "studio";
}

async function clickAction(action, id) {
  if (action === "close") return dialog.close();
  if (action === "import-prompts") return $("#studio-form").elements.prompt_file.click();
  if (action === "edit-account") return editAccount(id);
  if (action === "edit-node") return editNode(id);
  if (action === "edit-muse") return editMuse(id);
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
    if (page === "accounts") accountsPage();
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
  const data = studioInput();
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
    historyOffset = 0;
    location.hash = "history";
  } finally {
    submitting = false;
    const button = $("#studio-form button[type=submit]");
    if (button) button.disabled = !$("#studio-form").elements.node.value;
  }
}

async function submitForm(form) {
  if (form.id === "studio-form") return submitBatch();
  const values = Object.fromEntries(new FormData(form));
  if (form.dataset.id) values.id = form.dataset.id;
  const type = form.dataset.form;
  if (type !== "settings") values.enabled = form.elements.enabled.checked;
  if (type === "settings") {
    for (const id of Object.keys(kinds)) values[id + "_concurrency"] = Number(values[id + "_concurrency"]);
  }
  if (type === "node") {
    values.account_id = form.elements.account_id.value;
    values.bindings = {};
    for (const model of state.models.filter(item => item.provider !== "muse")) {
      const id = model.id;
      if (!form.elements[id + "_use"].checked) continue;
      const amount = values[id + "_amount"];
      values.bindings[id] = {endpoint: values[id + "_endpoint"], price: amount === "" ? null : {
        amount, unit: values[id + "_unit"], currency: values[id + "_currency"],
      }};
    }
  }
  await api(type, values);
  state = await api("state");
  if (dialog.open) dialog.close();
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
  }
});

document.addEventListener("submit", async event => {
  event.preventDefault();
  const control = event.submitter;
  if (control?.disabled) return;
  if (control) control.disabled = true;
  try {
    await submitForm(event.target);
  } catch (error) {
    if (dialog.open) $("#form-error").textContent = error.message;
    else announce(error.message, true);
  } finally {
    if (control) control.disabled = false;
  }
});

document.addEventListener("input", event => {
  if (event.target.name === "prompts") {
    cacheDraft();
    estimate();
  }
});

document.addEventListener("change", event => {
  if (event.target.form?.id !== "studio-form") return;
  if (event.target.name === "prompt_file") return importPrompts(event.target);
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
  state = result;
  render();
}).catch(error => announce(error.message, true));

