"use strict";

function actionMenu(content, label = "更多操作") {
  return '<details class="action-menu"><summary title="' + esc(label) + '" aria-label="' + esc(label) +
    '"><span aria-hidden="true">⋯</span></summary><div class="action-menu-items">' + content + '</div></details>';
}

function placeActionMenu(menu) {
  const panel = menu.querySelector(".action-menu-items"), anchor = menu.querySelector("summary").getBoundingClientRect();
  const left = Math.max(8, Math.min(anchor.right - panel.offsetWidth, innerWidth - panel.offsetWidth - 8));
  const top = anchor.bottom + panel.offsetHeight + 8 <= innerHeight ? anchor.bottom + 4 : Math.max(8, anchor.top - panel.offsetHeight - 4);
  panel.style.left = left + "px"; panel.style.top = top + "px";
}
document.addEventListener("toggle", event => {
  const menu = event.target.closest?.(".action-menu");
  if (!menu?.open) return;
  document.querySelectorAll(".action-menu[open]").forEach(other => {if (other !== menu) other.open = false;});
  placeActionMenu(menu);
}, true);
document.addEventListener("click", event => {
  document.querySelectorAll(".action-menu[open]").forEach(menu => {
    if (!menu.contains(event.target) || event.target.closest("button,a")) menu.open = false;
  });
});
document.addEventListener("keydown", event => {
  if (event.key !== "Escape") return;
  const open = [...document.querySelectorAll(".action-menu[open]")];
  if (!open.length) return;
  event.preventDefault(); event.stopPropagation();
  open.at(-1).querySelector("summary").focus();
  open.forEach(menu => {menu.open = false;});
}, true);
const closeActionMenus = () => {
  document.querySelectorAll(".action-menu[open]").forEach(menu => {menu.open = false;});
};
window.addEventListener("resize", closeActionMenus);
window.addEventListener("scroll", event => {
  if (event.target.closest?.(".action-menu-items")) return;
  document.querySelectorAll(".action-menu[open]").forEach(placeActionMenu);
}, true);

const supplierCategories = {all: "全部", official: "模型厂商", platform: "第三方平台", local: "本地", custom: "自定义"};
let supplierCategory = "all";
let supplierDraft;
let supplierView = {sort: "newest", open: {text: true, image: false, video: false, other: false}};
try {supplierView = {...supplierView, ...JSON.parse(localStorage.getItem("cadence-supplier-view") || "{}")};} catch {}

function suppliersPage() {
  view.innerHTML = heading(button("添加供应商", "supplier-choose", "", true)) +
    '<p class="help supplier-intro">按模型用途查看供应商。同一供应商可出现在多个分组，管理时共用同一份配置。</p>' +
    '<div class="fields supplier-toolbar"><label>搜索供应商或模型<input id="supplier-filter" type="search" placeholder="输入名称或模型 ID"></label>' +
    '<label>排序<select id="supplier-sort">' + Object.entries({newest: "添加时间：最新在前", oldest: "添加时间：最早在前",
      name: "名称：A → Z", "name-desc": "名称：Z → A"}).map(([id, label]) => option(id, label, supplierView.sort)).join("") +
    '</select></label></div><p class="help">历史供应商未记录添加时间，按原有顺序排在新记录之后。</p>' +
    '<div id="supplier-groups" class="supplier-list"></div>';
  renderSupplierGroups();
}

function supplierBindings(node, kind) {
  return Object.entries(node.bindings).filter(([id]) =>
    !kind || state.models.find(model => model.id === id)?.kind === kind);
}

function supplierRow(supplier, connections, kind) {
      const active = connections.filter(node => node.enabled && supplier.enabled);
      const count = connections.reduce((total, node) => total + supplierBindings(node, kind).length, 0);
      return '<section class="supplier-item"><div class="section-head"><div><h3>' + esc(supplier.label) +
        '</h3><p class="help">' + count + ' 个模型 · ' + (supplier.enabled ? active.length + ' 个连接已启用' : '已停用') +
        (supplier.created ? ' · 添加于 ' + esc(date(supplier.created)) : '') + '</p></div>' +
        button("管理", "supplier-edit", supplier.id) + '</div>' +
        (connections.length ? '<details><summary>查看模型与连接</summary><div class="stack">' +
          connections.map(node => {
            const protocol = nodeProtocol(node.provider);
            const modelNames = supplierBindings(node, kind).map(([, binding]) =>
              (binding.label || node.label) + " · " + binding.endpoint).join(" / ");
            return '<div class="supplier-connection"><div><strong>' + esc(node.label) + '</strong><p class="help">' +
              esc(modelNames || '尚未配置模型，可在管理中添加') + (node.enabled ? '' : ' · 已停用') + '</p><p class="help">' + esc(node.endpoint) +
              '</p></div><div class="actions">' + actionMenu(button("测试连接", "connection", node.id) +
              (protocol?.balance && node.provider !== "muse" ? button("刷新余额", "balance", node.id) : ''), "连接操作") + '</div></div>' +
              (node.provider === "muse" ? '<details><summary>Muse 额度</summary><div class="stack">' +
                museQuota(node, false) + '</div></details>' : '') +
              (node.balance ? '<p class="help">余额 ' + money(node.balance) + '</p>' : '') +
              (node.balance_error ? '<p class="error">' + esc(node.balance_error) + '</p>' : '');
          }).join("") + '</div></details>' : '<p class="help">尚未添加模型连接。</p>') + '</section>';
}

function renderSupplierGroups() {
  const query = $("#supplier-filter").value.trim().toLowerCase();
  const originalOrder = new Map(state.suppliers.map((supplier, index) => [supplier.id, index]));
  const suppliers = [...state.suppliers].sort((a, b) => {
    if (supplierView.sort.startsWith("name")) {
      return a.label.localeCompare(b.label, "zh-CN", {numeric: true, sensitivity: "base"}) *
        (supplierView.sort === "name-desc" ? -1 : 1);
    }
    if (!!a.created !== !!b.created) return a.created ? -1 : 1;
    return (a.created && b.created ? (Date.parse(a.created) - Date.parse(b.created)) *
      (supplierView.sort === "oldest" ? 1 : -1) : 0) || originalOrder.get(a.id) - originalOrder.get(b.id);
  });
  $("#supplier-groups").innerHTML = Object.entries({text: "对话模型", image: "图片模型", video: "视频模型", other: "未配置模型"}).map(([kind, label]) => {
    const entries = suppliers.flatMap(supplier => {
      const connections = supplier.connections.filter(node => kind === "other" ?
        !Object.keys(node.bindings).length : supplierBindings(node, kind).length);
      if (!connections.length && (kind !== "other" || supplier.connections.length)) return [];
      const searchable = [supplier.label, ...connections.flatMap(node => [node.label,
        ...supplierBindings(node, kind).flatMap(([, binding]) => [binding.label, binding.endpoint])])].join(" ").toLowerCase();
      return searchable.includes(query) ? [{supplier, connections}] : [];
    });
    if (kind === "other" && !entries.length) return "";
    return '<details class="panel supplier-group" data-supplier-group="' + kind + '"' +
      (query || supplierView.open?.[kind] ? ' open' : '') + '><summary><strong>' + label + '</strong><span class="help">' +
      entries.length + ' 家供应商</span></summary><div class="supplier-group-body">' +
      (entries.length ? entries.map(({supplier, connections}) => supplierRow(supplier, connections, kind)).join("") :
        '<p class="help">' + (query ? '没有匹配的供应商。' : '尚未添加此类模型。') + '</p>') + '</div></details>';
  }).join("");
}

function saveSupplierView() {
  try {localStorage.setItem("cadence-supplier-view", JSON.stringify(supplierView));} catch {}
}

function chooseSupplier() {
  supplierCategory = "all";
  openDialog("添加供应商", '<div class="supplier-picker"><label>搜索供应商<input id="supplier-search" ' +
    'type="search" placeholder="搜索名称或网址，例如 DeepSeek、Kimi" autocomplete="off"></label>' +
    '<div class="supplier-picker-body"><nav class="supplier-categories" aria-label="供应商分类">' +
    Object.entries(supplierCategories).map(([id, name]) => '<button type="button" data-action="supplier-category" ' +
      'data-id="' + id + '" aria-pressed="' + (id === "all") + '">' + name + '</button>').join("") +
    '</nav><div id="supplier-presets" class="supplier-presets"></div></div></div>');
  dialog.classList.add("supplier-dialog");
  renderSupplierPresets();
  $("#supplier-search").focus();
}

function renderSupplierPresets() {
  const query = $("#supplier-search").value.trim().toLowerCase();
  const presets = state.supplier_presets.filter(preset =>
    (supplierCategory === "all" || preset.category === supplierCategory) &&
    [preset.name, preset.endpoint, preset.description].join(" ").toLowerCase().includes(query));
  $("#supplier-presets").innerHTML = presets.length ? presets.map(preset =>
    '<button type="button" class="supplier-preset" data-action="supplier-preset" data-id="' + esc(preset.id) + '">' +
    '<span class="supplier-mark" aria-hidden="true">' + esc(preset.name.slice(0, 1)) + '</span><span><strong>' +
    esc(preset.name) + '</strong><small>' + esc(preset.description) + '</small></span></button>').join("") :
    '<p class="help" role="status">没有匹配的供应商，可选择“自定义”。</p>';
}

function supplierModels() {
  const protocols = supplierDraft.protocols;
  const order = {text: 0, image: 1, video: 2};
  return state.models.filter(model => !protocols.length || protocols.includes(model.provider ?? "fal"))
    .sort((a, b) => order[a.kind] - order[b.kind]);
}

function supplierConnection(model, endpoint) {
  const binding = {endpoint: ["openai-chat", "openai-image", "anthropic-chat"].includes(model.id) ? "" : model.endpoint,
                   price: null};
  return {provider: model.provider ?? "fal", endpoint, label: "", enabled: true, bindings: {[model.id]: binding}};
}

function supplierKeyField(name, label) {
  return '<div class="supplier-key-field">' + input(name, label, "", 'type="password" autocomplete="new-password"') +
    '<button type="button" data-action="supplier-toggle-key" data-id="' + name +
    '" aria-pressed="false" aria-label="显示' + (name === "key" ? ' API Key' : '独立账单 Key') + '">显示</button></div>';
}

function editSupplier(id, presetId) {
  const existing = state.suppliers.find(supplier => supplier.id === id);
  const preset = state.supplier_presets.find(item => item.id === presetId) ?? state.supplier_presets[0];
  supplierDraft = {id: existing?.id, protocols: existing ? [] : preset.protocols,
                   connections: existing ? structuredClone(existing.connections) : []};
  if (!existing) {
    const model = supplierModels()[0];
    supplierDraft.connections.push(supplierConnection(model, preset.endpoint));
  }
  const base = existing?.connections[0]?.endpoint ?? preset.endpoint;
  openDialog(existing ? "管理供应商" : "添加 " + preset.name,
    '<form data-form="supplier" data-id="' + esc(existing?.id) + '">' +
    '<div class="fields">' + input("label", "供应商名称", existing?.label ?? (preset.id === "custom" ? "" : preset.name),
      "required maxlength=160") + input("endpoint", "默认服务地址", base, 'type="url" required placeholder="https://…/v1"') + '</div>' +
    supplierKeyField("key", existing ? "API Key（留空保留当前值）" : "API Key") +
    '<p class="help">同一供应商的模型共用此 Key。地址和调用方式已由预设填写，可在模型的高级设置中调整。</p>' +
    '<div class="section-head"><h3>模型</h3><div class="actions">' +
    button("获取模型", "supplier-fetch-models") + button("手动添加", "supplier-add-model") + '</div></div>' +
    '<section id="supplier-discovery" class="stack" hidden aria-label="选择模型"></section>' +
    '<div id="supplier-models" class="stack"></div>' +
    '<details><summary>供应商高级设置</summary><div class="stack">' +
    supplierKeyField("billing_key", "独立账单 Key（可选，留空保留当前值）") +
    check("enabled", "启用供应商", existing?.enabled ?? true) + '</div></details>' +
    '<div class="actions"><button class="primary" type="submit">保存供应商</button>' +
    button("取消", "close") +
    (existing ? actionMenu(button("复制供应商", "supplier-copy", existing.id) +
      button("删除供应商", "supplier-delete", existing.id), "供应商操作") : '') +
    (!existing ? button("返回选择", "supplier-choose") : '') + '</div>' +
    (existing ? '<p class="help">复制已保存配置；当前未保存修改不包含，复制后可独立修改名称、地址及模型。</p><div class="supplier-copy-result" role="status"></div>' : '') +
    '</form>');
  dialog.classList.add("supplier-dialog");
  supplierDraft.connections.forEach((connection, index) => appendSupplierModel(connection, index));
  supplierDraft.savedForm = JSON.stringify(supplierValues($('form[data-form="supplier"]')));
}

function appendSupplierModel(connection, index) {
  const form = $('form[data-form="supplier"]');
  const models = supplierModels();
  const ids = Object.keys(connection.bindings);
  const primary = ids[0];
  const customAddress = connection.endpoint !== form.elements.endpoint.value && !!connection.endpoint;
  const card = document.createElement("fieldset");
  card.className = "supplier-model stack";
  card.dataset.index = index;
  card.dataset.persistedModels = JSON.stringify(connection.id ? ids : []);
  card.innerHTML = '<div class="section-head">' + (connection.id ? '<strong>' + esc(connection.label) + ' · 连接</strong>' :
    '<label>模型类型<select name="template">' + models.map(model => option(model.id,
      kinds[model.kind] + ' · ' + model.name, primary)).join("") + '</select></label>') +
    (connection.id ? check("active", "启用", connection.enabled) : button("移除", "supplier-remove-model", index)) + '</div>' +
    '<p class="help">各模型按用途分别归入对话、图片或视频分组，共用此连接的地址与 Key。</p>' +
    (!ids.length ? '<p class="help supplier-empty-models">尚未配置模型，请使用“手动添加”或“获取模型”。</p>' : '') +
    ids.map(modelId => {
      const binding = connection.bindings[modelId];
      const model = state.models.find(item => item.id === modelId);
      return '<fieldset class="supplier-binding stack" data-model="' + esc(modelId) + '"><legend>' +
        esc(kinds[model.kind] + ' · ' + model.name) + '</legend><div class="actions">' +
        button("删除此模型", "supplier-delete-binding", JSON.stringify([index, modelId])) + '</div>' +
        input("binding_name_" + modelId, "显示名称（可选）",
        binding.label || "", 'maxlength="160" placeholder="' + esc(connection.label) + '"') +
        '<label>模型 ID' +
        '<input name="model_' + esc(modelId) + '" value="' + esc(binding.endpoint) + '"' +
        (connection.provider === "comfyui" ? ' readonly' : ' required') + ' placeholder="填写服务商提供的模型 ID"></label>' +
        '<details><summary>模型参数</summary>' +
        (["comfyui", "replicate"].includes(connection.provider) ?
          '<label>' + (connection.provider === "comfyui" ? 'API 工作流 JSON（含 {{prompt}}）' : '模型输入 JSON（可选）') +
          '<textarea class="node-json" name="options_' + esc(modelId) + '" rows="4">\n' +
          esc(binding.input ? JSON.stringify(binding.input, null, 2) : '') + '</textarea></label>' : '') +
        '<div class="fields">' + input("amount_" + modelId, "单价（可选）", binding.price?.amount, 'inputmode="decimal"') +
        input("unit_" + modelId, "计费单位", binding.price?.unit, 'placeholder="request / image / second"') +
        input("currency_" + modelId, "币种或积分", binding.price?.currency, 'placeholder="USD"') + '</div></details></fieldset>';
    }).join("") +
    '<details><summary>高级设置</summary><div class="stack">' +
    input("display_name", "共用显示名称（未单独命名时使用）", connection.label, "maxlength=160") +
    '<p class="help">调用方式：' + esc(nodeProtocol(connection.provider)?.label) + '</p>' +
    check("custom_address", "此模型使用独立服务地址", customAddress) +
    '<div class="supplier-custom-address"' + (customAddress ? '' : ' hidden') + '>' +
    input("model_address", "模型服务地址", connection.endpoint, 'type="url"' + (customAddress ? '' : ' disabled')) + '</div>' +
    (connection.provider === "fal" ? input("platform", "余额与账单地址（可选）", connection.platform ?? "", 'type="url"') : '') +
    '</div></details>';
  $("#supplier-models").append(card);
}

function supplierValues(form) {
  const connections = [...form.querySelectorAll(".supplier-model")].map(card => {
    const original = supplierDraft.connections[Number(card.dataset.index)];
    const fields = name => card.querySelector('[name="' + name + '"]');
    const bindings = {};
    for (const [modelId, binding] of Object.entries(original.bindings)) {
      const amount = fields("amount_" + modelId).value.trim();
      const value = {...binding, label: fields("binding_name_" + modelId).value.trim(), endpoint: fields("model_" + modelId).value.trim(),
        price: amount ? {amount, unit: fields("unit_" + modelId).value, currency: fields("currency_" + modelId).value} : null};
      if (fields("options_" + modelId)) {
        const raw = fields("options_" + modelId).value.trim();
        try {value.input = raw ? JSON.parse(raw) : {};} catch {
          card.querySelector("details").open = true;
          throw new Error("模型高级参数需要有效的 JSON 对象");
        }
      }
      bindings[modelId] = value;
    }
    const connection = {id: original.id, provider: original.provider, bindings,
      label: fields("display_name").value.trim() || Object.values(bindings).map(binding => binding.endpoint).join(" / "),
      enabled: fields("active")?.checked ?? true,
      endpoint: fields("custom_address").checked ? fields("model_address").value : form.elements.endpoint.value};
    if (fields("platform")?.value) connection.platform = fields("platform").value;
    return connection;
  });
  return {id: supplierDraft.id, label: form.elements.label.value, key: form.elements.key.value,
    billing_key: form.elements.billing_key.value, enabled: form.elements.enabled.checked, connections};
}

async function fetchSupplierModels() {
  if (!state.features?.supplier_models) throw new Error("应用代码已更新，请关闭原启动窗口并重新运行 start.bat，再刷新页面。当前后端尚未加载获取模型接口。");
  const form = $('form[data-form="supplier"]');
  const draft = supplierDraft;
  const panel = $("#supplier-discovery");
  const trigger = $('[data-action="supplier-fetch-models"]', form);
  const templates = supplierModels().filter(model =>
    ["openai_chat", "openai_images", "anthropic", "muse"].includes(model.provider));
  if (!templates.length) throw new Error("此供应商暂不支持获取模型，请手动添加");
  const template = templates.find(model => model.id === $(".supplier-model [name=template]", form)?.value) ?? templates[0];
  const endpoint = form.elements.endpoint.value;
  trigger.disabled = true;
  trigger.textContent = "获取中…";
  panel.hidden = false;
  panel.innerHTML = '<p class="help" role="status">正在获取模型…</p>';
  try {
    const result = await api("supplier-models", {id: draft.id, endpoint,
      key: form.elements.key.value, provider: template.provider});
    if (draft !== supplierDraft || !panel.isConnected) return;
    draft.discovered = result.models;
    draft.discoveryEndpoint = endpoint;
    draft.selected = new Set();
    panel.innerHTML = '<div class="section-head"><h3>选择模型</h3>' +
      button("收起", "supplier-discovery-close") + '</div>' +
      '<label>搜索模型<input id="supplier-model-search" type="search" placeholder="搜索模型名称或 ID"></label>' +
      '<label>添加为<select id="supplier-discovery-template">' + templates.map(model =>
        option(model.id, kinds[model.kind] + ' · ' + model.name, template.id)).join("") + '</select></label>' +
      '<div class="actions">' + button("全选搜索结果", "supplier-model-select-all") +
      button("清空选择", "supplier-model-select-none") +
      '<span id="supplier-model-count" class="help" role="status"></span></div>' +
      '<div id="supplier-discovered-models" class="discovered-models"></div>' +
      '<p class="help">模型列表不代表当前调用方式可用。价格仅在服务商明确提供且单位受支持时带入；其余可在高级设置填写。文本输入/输出 token 分别计费暂不支持。</p>' +
      '<div class="actions">' + button("添加所选模型", "supplier-model-apply", "", true) + '</div>';
    renderDiscoveredModels();
    $("#supplier-model-search").focus();
  } catch (error) {
    if (draft === supplierDraft && panel.isConnected) {
      panel.innerHTML = '<p class="error" role="alert">' + esc(error.message) + '。可调整地址或 Key 后重试，也可手动添加。</p>';
    }
  } finally {
    trigger.disabled = false;
    trigger.textContent = "获取模型";
  }
}

function discoveryContext() {
  const model = state.models.find(model => model.id === $("#supplier-discovery-template").value);
  const query = $("#supplier-model-search").value.trim().toLowerCase();
  const existing = new Set([...document.querySelectorAll(".supplier-model")].flatMap(card => {
    const original = supplierDraft.connections[Number(card.dataset.index)];
    return original.provider === model.provider ? [...card.querySelectorAll('input[name^="model_"]:not([name="model_address"])')].map(input => input.value.trim()) : [];
  }));
  return {model, existing, rows: supplierDraft.discovered.filter(row =>
    (row.id + " " + row.name).toLowerCase().includes(query))};
}

function renderDiscoveredModels() {
  const {rows, existing} = discoveryContext();
  $("#supplier-discovered-models").innerHTML = rows.length ? rows.map(row =>
    '<label class="check discovered-model"><input type="checkbox" data-discovered-id="' + esc(row.id) + '"' +
    (existing.has(row.id) ? ' disabled' : supplierDraft.selected.has(row.id) ? ' checked' : '') + '><span><strong>' +
    esc(row.id) + '</strong><small>' + (row.name !== row.id ? esc(row.name) + ' · ' : '') +
    (existing.has(row.id) ? '已添加' : row.price ? money(row.price) + ' / ' + esc(row.price.unit) : '价格未提供') +
    '</small></span></label>').join("") : '<p class="help" role="status">没有匹配模型，可更换搜索词或手动添加。</p>';
  updateDiscoveredSelection();
}

function updateDiscoveredSelection() {
  const {existing} = discoveryContext();
  const count = supplierDraft.discovered.filter(row => supplierDraft.selected.has(row.id) && !existing.has(row.id)).length;
  $("#supplier-model-count").textContent = '已选 ' + count + ' / 共 ' + supplierDraft.discovered.length;
  $('[data-action="supplier-model-apply"]').disabled = count === 0;
}

function applyDiscoveredModels() {
  const form = $('form[data-form="supplier"]');
  if (form.elements.endpoint.value !== supplierDraft.discoveryEndpoint) throw new Error("服务地址已变化，请重新获取模型");
  const {model, existing} = discoveryContext();
  const selected = supplierDraft.discovered.filter(row => supplierDraft.selected.has(row.id) && !existing.has(row.id));
  const cards = [...document.querySelectorAll(".supplier-model")];
  const blankCards = cards.filter(card => !supplierDraft.connections[Number(card.dataset.index)].id &&
    [...card.querySelectorAll('input[name^="model_"]:not([name="model_address"])')].every(input => !input.value.trim()));
  if (cards.length - blankCards.length + selected.length > 100) throw new Error("一个供应商最多添加 100 个模型连接，请减少选择");
  blankCards.forEach(card => card.remove());
  for (const row of selected) {
    const template = model.provider === "muse" ? supplierModels().find(item => item.endpoint === row.id) ?? model : model;
    const connection = supplierConnection(template, form.elements.endpoint.value);
    connection.label = row.name;
    connection.bindings[template.id] = {endpoint: row.id, price: row.price};
    supplierDraft.connections.push(connection);
    appendSupplierModel(connection, supplierDraft.connections.length - 1);
  }
  supplierDraft.selected.clear();
  renderDiscoveredModels();
  $("#supplier-discovery").hidden = true;
  announce("已加入 " + selected.length + " 个模型，请保存供应商");
}

function supplierAction(action, id) {
  if (action === "supplier-toggle-key") return toggleSupplierKey(id);
  if (action === "supplier-delete") return deleteSupplier(id);
  if (action === "supplier-copy") return copySupplier(id);
  if (action === "supplier-edit-copy") {
    const changed = JSON.stringify(supplierValues($('form[data-form="supplier"]'))) !== supplierDraft.savedForm;
    if (changed && !window.confirm("打开副本会离开当前编辑，未保存的修改将丢弃。继续吗？")) return;
    return editSupplier(id);
  }
  if (action === "supplier-delete-binding") return deleteSupplierBinding(id);
  if (action === "supplier-fetch-models") return fetchSupplierModels();
  if (action === "supplier-discovery-close") {$("#supplier-discovery").hidden = true; return;}
  if (action === "supplier-model-apply") return applyDiscoveredModels();
  if (action === "supplier-model-select-all" || action === "supplier-model-select-none") {
    if (action === "supplier-model-select-none") supplierDraft.selected.clear();
    else {
      const {rows, existing} = discoveryContext();
      rows.filter(row => !existing.has(row.id)).forEach(row => supplierDraft.selected.add(row.id));
    }
    return renderDiscoveredModels();
  }
  if (action === "supplier-choose") {if (dialog.open) dialog.close(); return chooseSupplier();}
  if (action === "supplier-preset") {dialog.close(); return editSupplier("", id);}
  if (action === "supplier-edit") return editSupplier(id);
  if (action === "supplier-category") {
    supplierCategory = id;
    for (const button of dialog.querySelectorAll('[data-action="supplier-category"]')) {
      button.setAttribute("aria-pressed", button.dataset.id === id);
    }
    return renderSupplierPresets();
  }
  if (action === "supplier-add-model") {
    const form = $('form[data-form="supplier"]');
    const model = supplierModels()[0];
    const connection = supplierConnection(model, form.elements.endpoint.value);
    supplierDraft.connections.push(connection);
    return appendSupplierModel(connection, supplierDraft.connections.length - 1);
  }
  if (action === "supplier-remove-model") {
    return dialog.querySelector('.supplier-model[data-index="' + Number(id) + '"]').remove();
  }
}

async function copySupplier(id) {
  const draft = supplierDraft;
  const result = await api("supplier-copy", {id});
  state = await api("state");
  if (supplierDraft !== draft) return;
  const copied = state.suppliers.find(supplier => supplier.id === result.id);
  $(".supplier-copy-result", dialog).innerHTML = '<p>已创建“' + esc(copied?.label || "供应商副本") +
    '”，当前未保存修改仍保留。</p>' + button("编辑副本", "supplier-edit-copy", result.id);
}

async function deleteSupplierBinding(value) {
  const [index, modelId] = JSON.parse(value);
  const connection = supplierDraft.connections[index];
  const card = dialog.querySelector('.supplier-model[data-index="' + index + '"]');
  const name = card.querySelector('[name="binding_name_' + modelId + '"]').value.trim() || connection.label;
  const model = state.models.find(item => item.id === modelId);
  if (!window.confirm('删除模型“' + name + '”（' + model.name + '）？\n仅删除此模型配置，保留供应商、其他模型、共用 Key 及历史任务。')) return;
  const persisted = JSON.parse(card.dataset.persistedModels);
  if (connection.id && persisted.includes(modelId)) {
    await api("supplier-model-delete", {node: connection.id, model: modelId});
    state = await api("state");
  }
  delete connection.bindings[modelId];
  card.dataset.persistedModels = JSON.stringify(persisted.filter(id => id !== modelId));
  card.querySelector('.supplier-binding[data-model="' + modelId + '"]').remove();
  if (!Object.keys(connection.bindings).length) {
    if (!connection.id) card.remove();
    else card.insertAdjacentHTML('beforeend', '<p class="help supplier-empty-models">尚未配置模型，请使用“手动添加”或“获取模型”。</p>');
  }
  announce("模型已删除，供应商及其他模型已保留");
}

async function deleteSupplier(id) {
  if (!state.features?.supplier_delete) throw new Error("请重启 catswitch 并刷新页面，以加载删除接口。");
  const supplier = state.suppliers.find(supplier => supplier.id === id);
  if (!supplier || !window.confirm('删除供应商“' + supplier.label + '”？\n将删除其所有模型连接和已保存的 Key；历史任务保留。')) return;
  await api("supplier-delete", {id});
  dialog.close();
  state = await api("state");
  render();
  announce("供应商已删除，历史任务已保留");
}

async function toggleSupplierKey(name) {
  const form = $('form[data-form="supplier"]');
  const field = form.elements[name];
  const control = form.querySelector('[data-action="supplier-toggle-key"][data-id="' + name + '"]');
  const show = field.type === "password";
  if (show && !field.value && supplierDraft.id) {
    if (!state.features?.supplier_secret) throw new Error("请重启 catswitch 并刷新页面，以加载密钥查看接口。");
    const result = await api("supplier-secret", {id: supplierDraft.id, field: name});
    if (!form.isConnected) return;
    if (!field.value) field.value = result.key;
    if (!field.value) throw new Error("此供应商尚未保存该密钥");
  }
  field.type = show ? "text" : "password";
  control.textContent = show ? "隐藏" : "显示";
  control.setAttribute("aria-pressed", String(show));
  control.setAttribute("aria-label", (show ? "隐藏" : "显示") + (name === "key" ? " API Key" : "独立账单 Key"));
}

document.addEventListener("input", event => {
  if (event.target.id === "supplier-filter") renderSupplierGroups();
  if (event.target.id === "supplier-search") renderSupplierPresets();
  if (event.target.id === "supplier-model-search") renderDiscoveredModels();
});

document.addEventListener("change", event => {
  if (event.target.id === "supplier-sort") {
    supplierView.sort = event.target.value;
    saveSupplierView();
    return renderSupplierGroups();
  }
  if (event.target.id === "supplier-discovery-template") {
    supplierDraft.selected.clear();
    return renderDiscoveredModels();
  }
  if (event.target.dataset.discoveredId) {
    const id = event.target.dataset.discoveredId;
    if (event.target.checked) supplierDraft.selected.add(id);
    else supplierDraft.selected.delete(id);
    return updateDiscoveredSelection();
  }
  const form = event.target.form;
  if (form?.dataset.form !== "supplier") return;
  const card = event.target.closest(".supplier-model");
  if (event.target.name === "custom_address") {
    $(".supplier-custom-address", card).hidden = !event.target.checked;
    $('[name="model_address"]', card).disabled = !event.target.checked;
  }
  if (event.target.name === "template") {
    const index = Number(card.dataset.index);
    const model = state.models.find(model => model.id === event.target.value);
    const connection = supplierConnection(model, form.elements.endpoint.value);
    if (nodeProtocol(model.provider).endpoint !== nodeProtocol(supplierDraft.connections[index].provider).endpoint &&
        form.elements.endpoint.value === nodeProtocol(supplierDraft.connections[index].provider).endpoint) {
      connection.endpoint = nodeProtocol(model.provider).endpoint;
    }
    supplierDraft.connections[index] = connection;
    const next = card.nextSibling;
    card.remove();
    appendSupplierModel(connection, index);
    if (next) $("#supplier-models").insertBefore($("#supplier-models").lastChild, next);
  }
});

document.addEventListener("toggle", event => {
  const kind = event.target.dataset.supplierGroup;
  if (!kind || $("#supplier-filter")?.value.trim()) return;
  supplierView.open = {...supplierView.open, [kind]: event.target.open};
  saveSupplierView();
}, true);

document.addEventListener("close", event => {
  const form = event.target.querySelector?.('form[data-form="supplier"]');
  if (!form) return;
  for (const name of ["key", "billing_key"]) {
    form.elements[name].value = "";
    form.elements[name].type = "password";
  }
}, true);
