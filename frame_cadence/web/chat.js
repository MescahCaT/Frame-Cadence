"use strict";

let chatSession;
let chatHistory = [];
let chatReady = false;
let chatLoading;
let chatBusy = false;
let chatSaveTimer;
let chatDraftVersion = 0;
let chatSavedVersion = 0;
let chatWrite = Promise.resolve();
let chatPolling = false;
let chatListQuery = "";
let chatSidebarCollapsed = false;
let chatBatchMode = false;
const chatParameters = new Map();
try {chatSidebarCollapsed = localStorage.getItem("cadence-chat-sidebar") === "1";} catch {}
const chatActiveStates = new Set(["queued", "submitting", "remote", "polling", "ready", "downloading"]);

function selectedConversation() {
  try {return localStorage.getItem("cadence-active-conversation");} catch {return null;}
}

function rememberConversation(id) {
  try {localStorage.setItem("cadence-active-conversation", id);} catch {}
}

async function loadChat() {
  if (chatReady) return;
  if (chatLoading) return chatLoading;
  chatLoading = (async () => {
    chatHistory = await api("conversations");
    const selected = chatHistory.find(item => item.id === selectedConversation()) ?? chatHistory[0];
    if (selected) chatSession = await api("conversation?id=" + encodeURIComponent(selected.id));
    chatReady = true;
  })();
  try {await chatLoading;} finally {chatLoading = null;}
}

function newChatDraft() {
  const model = state.models.find(model => model.kind === mode && studioNodes(model).length) ?? state.models.find(model => studioNodes(model).length) ?? state.models[0];
  return {id: crypto.randomUUID().replaceAll("-", ""), title: "新对话", model: model?.id ?? "", node_id: model ? studioNodes(model)[0]?.id ?? "" : "",
    system: "", draft: "", turns: [], revision: 0};
}

function currentChatBusy() {
  return chatBusy || (currentModel()?.kind === "text" && chatSession?.turns.some(turn =>
    (turn.kind ?? "text") === "text" && chatActiveStates.has(turn.state)));
}

function chatIcon(label, action, icon) {
  return '<button type="button" class="chat-icon-button" data-action="' + action + '" title="' + label + '" aria-label="' + label + '"><span aria-hidden="true">' + icon + '</span></button>';
}

function chatModelOptions() {
  return state.models.flatMap(model => studioNodes(model).map(node => {
    const title = node.bindings[model.id].label || model.name;
    const provider = node.account_label || node.label;
    return option(JSON.stringify([node.id, model.id]), title + (provider && provider !== title ? " · " + provider : "") + " · " + kinds[model.kind], JSON.stringify([chatSession.node_id, chatSession.model]));
  })).join("");
}

function modelParameters(model) {
  const cached = chatParameters.get(modelBindingKey(model)) ?? {};
  return Object.fromEntries(Object.entries(model.fields ?? {}).map(([key, field]) =>
    [key, field.options.includes(cached[key]) ? cached[key] : field.default]));
}

function chatOptions(model) {
  const params = modelParameters(model);
  const fields = Object.entries(model.fields ?? {}).map(([id, field]) =>
    '<label>' + esc(field.label) + '<select name="param_' + esc(id) + '">' + field.options.map(value =>
      option(value, field.option_labels?.[value] ?? value, params[id])).join("") + '</select></label>').join("");
  return (fields ? '<details class="composer-options"><summary>生成参数</summary><div class="fields">' + fields + '</div></details>' : '') +
    (model.references ? '<details class="composer-options"><summary>添加参考素材</summary><div class="stack">' + referenceFields(model) + '</div></details>' : '') +
    '<details class="composer-options"><summary>系统指令</summary><textarea name="chat_system" rows="3" maxlength="20000" aria-label="系统指令">' + esc(chatSession.system) + '</textarea></details>';
}

function chatStudio() {
  if (!state.features?.conversation_history) {view.innerHTML = '<p class="error">请重新启动应用并刷新页面，以加载对话。</p>'; return;}
  if (!chatReady) {
    view.innerHTML = '<p class="help" role="status">正在恢复对话…</p>';
    loadChat().then(() => {if (page === "studio") chatStudio();}).catch(error => announce(error.message, true));
    return;
  }
  chatSession ??= newChatDraft();
  const model = currentModel();
  if (!model) {view.innerHTML = '<p class="help">请先添加可用模型。</p>'; return;}
  mode = model.kind;
  $("#content").dataset.mode = mode;
  const busy = currentChatBusy(), options = chatModelOptions();
  const attachments = modelReferences.get(modelBindingKey(model)) ?? [];
  const batch = chatBatchMode && mode !== "text";
  view.innerHTML = '<div class="chat-workspace' + (chatSidebarCollapsed ? ' chat-sidebar-collapsed' : '') + '"><aside id="chat-sidebar" class="chat-sidebar" aria-label="历史对话">' +
    '<label class="chat-search"><span class="sr-only">搜索对话</span><input id="chat-search" type="search" value="' + esc(chatListQuery) + '" placeholder="搜索对话"></label>' +
    '<nav id="chat-history" aria-label="会话列表"></nav></aside><section class="chat-main"><header class="chat-header"><div class="chat-title">' +
    chatIcon(chatSidebarCollapsed ? "显示历史" : "隐藏历史", "chat-sidebar-toggle", "☰") +
    chatIcon("新对话", "chat-new", "＋") + '<h1>' + esc(chatSession.title) + '</h1></div>' +
    actionMenu(button("重命名", "chat-rename"), "对话操作") + '</header>' +
    '<form id="chat-form"><div id="chat-messages" class="chat-messages" role="log" aria-label="对话消息" aria-live="polite" aria-relevant="additions"></div>' +
    '<div class="chat-bottom"><p id="chat-status" class="help" role="status"></p><p id="chat-error" class="error" role="alert"></p>' +
    '<div class="chat-composer"><div class="composer-attachments">' +
    (batch ? '<span class="help">批量生成 · 每行一条任务</span>' : '') + attachments.map((item, index) =>
      '<span class="attachment-chip">' + esc(item.name || referenceKinds[item.kind]) + button("×", "remove-reference", index) + '</span>').join("") + '</div>' +
    '<label class="sr-only" for="chat-message">消息</label><textarea id="chat-message" name="message" required rows="2" placeholder="' +
    (batch ? "每行填写一条提示词" : "描述你的想法…") + '"' + (busy ? ' disabled' : '') + '>' + esc(chatSession.draft) + '</textarea>' +
    '<div class="section-head"><label class="composer-model"><span class="sr-only">选择模型</span><select name="binding" aria-label="选择模型"' + (chatBusy ? ' disabled' : '') + '>' +
    (options ? option("", "选择模型", "", " disabled") + options : '<option value="">暂无可用模型</option>') + '</select></label>' +
    '<div class="actions">' + actionMenu(button("导入 TXT", "chat-import") + (mode !== "text" ? button(batch ? "退出批量生成" : "批量生成", "chat-batch") : '') + button("费用与输出", "chat-costs") + chatOptions(model), "输入选项") +
    '<button class="primary" type="submit"' + (!chatSession.node_id || busy ? ' disabled' : '') + '>发送</button></div></div>' +
    '<input type="file" name="message_file" accept=".txt,text/plain" hidden></div><div class="chat-footer"><span id="chat-save-status" role="status"></span>' +
    '<span>Ctrl / ⌘ + Enter 发送</span></div>' + (!options ? '<a href="#accounts">添加模型</a>' : '') + '</div></form></section></div>';
  const toggle = $('[data-action="chat-sidebar-toggle"]');
  toggle.setAttribute("aria-expanded", String(!chatSidebarCollapsed)); toggle.setAttribute("aria-controls", "chat-sidebar");
  if (chatBusy) view.querySelectorAll('.action-menu button, .action-menu input, .action-menu select, .action-menu textarea, [data-action="chat-new"], [data-action="remove-reference"]').forEach(control => {control.disabled = true;});
  renderChatHistory(); renderChatMessages(true);
}

function renderChatHistory() {
  const container = $("#chat-history");
  if (!container) return;
  const rows = chatHistory.filter(row => row.title.toLowerCase().includes(chatListQuery.toLowerCase()));
  container.innerHTML = rows.length ? rows.map(row => '<button type="button" data-action="chat-open" data-id="' + esc(row.id) + '"' +
    (row.id === chatSession?.id ? ' aria-current="page"' : '') + '><span>' + esc(row.title) + '</span><small>' + esc(date(row.updated)) + '</small></button>').join("") : '<p class="help">' +
    (chatListQuery ? '没有匹配的对话' : '对话自动保存在这里') + '</p>';
}

function chatTurnOutput(turn) {
  if (turn.kind === "image" || turn.kind === "video") return (turn.outputs ?? []).map((_, index) => {
    const url = '/api/asset?id=' + encodeURIComponent(turn.task_id) + '&amp;index=' + index;
    return turn.kind === "video" ? '<video class="chat-output" controls preload="metadata" src="' + url + '"></video>' : '<a href="' + url + '" target="_blank" rel="noopener noreferrer"><img class="chat-output" src="' + url + '" alt="生成图片 ' + (index + 1) + '" loading="lazy"></a>';
  }).join("");
  return turn.answer ? '<div>' + esc(turn.answer) + '</div>' : '';
}

function renderChatMessages(forceScroll = false) {
  const log = $("#chat-messages");
  if (!log) return;
  const follow = forceScroll || log.scrollHeight - log.clientHeight - log.scrollTop < 80;
  const oldTop = log.scrollTop;
  const legacy = (chatSession.history ?? []).map(message => '<article class="chat-message chat-' + (message.role === "assistant" ? 'assistant' : 'user') + '"><div>' + esc(message.content) + '</div></article>').join("");
  log.innerHTML = legacy + (chatSession.turns.length ? chatSession.turns.map(turn => {
    const output = chatTurnOutput(turn);
    return '<article class="chat-message chat-user"><div>' + esc(turn.prompt) + '</div>' + ((turn.references ?? []).length ? '<small>' + esc(turn.references.map(item => item.name || referenceKinds[item.kind]).join(" · ")) + '</small>' : '') + '</article>' +
      '<article class="chat-message chat-assistant">' + (output || '<div class="' + (chatActiveStates.has(turn.state) ? 'help' : turn.state === 'done' ? 'help' : 'error') + '">' + esc(turn.error || labels[turn.state] || turn.state) + '</div>') +
      '<a class="help" href="/#history?task=' + encodeURIComponent(turn.task_id) + '" target="_blank" rel="noopener noreferrer">查看任务记录</a></article>';
  }).join("") : '<p class="chat-empty help">选择模型，开始对话。</p>');
  $("#chat-status").textContent = chatBusy ? "正在发送…" : chatSession.turns.some(turn => chatActiveStates.has(turn.state)) ? "任务处理中，离开页面后仍会继续。" : '';
  $("#chat-save-status").textContent = chatSession.revision > 0 && chatSavedVersion === chatDraftVersion ? '已保存到本机' : '草稿会自动保存';
  const control = $('#chat-form button[type="submit"]'); if (control) control.disabled = !chatSession.node_id || currentChatBusy();
  const message = $('#chat-message'); if (message) message.disabled = currentChatBusy();
  log.scrollTop = follow ? log.scrollHeight : oldTop;
}

function updateChatHistory(session) {
  chatHistory = [session, ...chatHistory.filter(row => row.id !== session.id)]; renderChatHistory();
}

function persistChat() {
  clearTimeout(chatSaveTimer);
  const target = chatSession;
  if (!target) return Promise.resolve();
  const version = chatDraftVersion;
  const values = {model: target.model, node_id: target.node_id, system: target.system, draft: target.draft, title: target.title};
  const operation = chatWrite.catch(() => {}).then(async () => {
    if (target.revision > 0 && version === target.savedDraftVersion) return;
    const saved = await api("conversation", {...values, id: target.id, revision: target.revision});
    target.revision = saved.revision;
    target.savedDraftVersion = version;
    if (target === chatSession) {
      chatSavedVersion = version; rememberConversation(saved.id); updateChatHistory(saved);
      if ($("#chat-save-status")) $("#chat-save-status").textContent = '已保存到本机';
    }
  });
  chatWrite = operation; return operation;
}

function scheduleChatSave() {
  chatDraftVersion++; clearTimeout(chatSaveTimer);
  chatSaveTimer = setTimeout(() => persistChat().catch(error => announce(error.message, true)), 350);
}

async function sendChat() {
  if (currentChatBusy()) return;
  const target = chatSession, model = currentModel(), form = $("#chat-form");
  const prompt = form.elements.message.value.trim();
  if (!prompt) throw new Error("请填写消息");
  if (!target.node_id) throw new Error("请选择模型");
  if (uploadingReferences.has(modelBindingKey(model))) throw new Error("请等待参考素材添加完成");
  if ([...form.querySelectorAll('input[name^="reference_url_"]')].some(field => field.value.trim())) throw new Error("请先添加已填写的参考素材链接");
  const params = modelParameters(model);
  const references = modelReferences.get(modelBindingKey(model)) ?? [];
  const data = {prompt, params, references, ...(chatBatchMode && model.kind !== "text" ? {prompts: promptLines(prompt)} : {})};
  target.draft = prompt;
  const signature = JSON.stringify([target.id, target.model, target.node_id, target.system, data]);
  if (target.signature !== signature) {target.signature = signature; target.requestId = crypto.randomUUID();}
  chatBusy = true; chatStudio(); let failure = "";
  try {
    await persistChat();
    await api("conversation-send", {id: target.id, revision: target.revision, ...data, request_id: target.requestId});
    const saved = await api("conversation?id=" + encodeURIComponent(target.id));
    if (chatSession === target) {
      chatSession = saved; chatDraftVersion = chatSavedVersion = 0; updateChatHistory(saved);
    }
  } catch (error) {failure = error.message;}
  finally {chatBusy = false; if (page === "studio") {chatStudio(); $("#chat-error").textContent = failure;}}
}

async function refreshConversations() {
  if (chatPolling || chatBusy || !chatReady || !chatSession?.id || !chatSession.turns.some(turn => chatActiveStates.has(turn.state))) return;
  chatPolling = true; const target = chatSession;
  try {
    const saved = await api("conversation?id=" + encodeURIComponent(target.id));
    if (target !== chatSession) return;
    const changed = JSON.stringify(saved.turns) !== JSON.stringify(target.turns);
    target.turns = saved.turns;
    if (changed && page === "studio") renderChatMessages();
  } catch (error) {if ($("#chat-error")) $("#chat-error").textContent = '查询暂时失败：' + error.message;}
  finally {chatPolling = false;}
}

async function chatAction(action, id) {
  if (action === "chat-sidebar-toggle") {
    chatSidebarCollapsed = !chatSidebarCollapsed;
    try {localStorage.setItem("cadence-chat-sidebar", chatSidebarCollapsed ? "1" : "0");} catch {}
    $(".chat-workspace").classList.toggle("chat-sidebar-collapsed", chatSidebarCollapsed);
    const control = $('[data-action="chat-sidebar-toggle"]'), label = chatSidebarCollapsed ? "显示历史" : "隐藏历史";
    control.setAttribute("aria-label", label); control.title = label; control.setAttribute("aria-expanded", String(!chatSidebarCollapsed)); return;
  }
  if (chatBusy) return;
  if (action === "chat-costs") {
    const model = currentModel(), node = studioNodes(model).find(item => item.id === chatSession.node_id);
    if (!node) throw new Error("请选择模型");
    const count = chatBatchMode && model.kind !== "text" ? Math.max(1, promptLines(chatSession.draft).length) : 1;
    const result = await api("estimate", {model: model.id, node: node.id, params: modelParameters(model), count});
    openDialog("费用与输出", '<div class="stack">' + (node.provider === "muse" ? museQuota(node) : '') +
      '<p>本次预估：' + money(result.total) + '</p><p class="help">输出目录：' + esc(state.settings.directory) + '</p></div>');
    return;
  }
  if (action === "chat-import") return $("#chat-form").elements.message_file.click();
  if (action === "chat-batch") {cacheDraft(); chatBatchMode = !chatBatchMode; chatStudio(); return;}
  if (action === "chat-open" || action === "chat-new") {
    if (chatBusy) return;
    cacheDraft(); if (chatSession?.revision || chatSession?.draft || chatSession?.system) await persistChat();
    chatSession = action === "chat-open" ? await api("conversation?id=" + encodeURIComponent(id)) : newChatDraft();
    if (action === "chat-open") rememberConversation(id);
    chatBatchMode = false; chatDraftVersion = chatSavedVersion = 0; chatStudio(); $("#chat-message").focus();
  }
  if (action === "chat-rename") {
    const title = window.prompt("对话名称", chatSession.title);
    if (title === null || !title.trim()) return;
    if (title.length > 80) throw new Error("对话名称最多支持 80 字");
    chatSession.title = title.trim(); chatDraftVersion++; await persistChat(); chatStudio();
  }
}

document.addEventListener("input", event => {
  if (event.target.id === "chat-search") {chatListQuery = event.target.value; renderChatHistory(); return;}
  if (event.target.form?.id !== "chat-form") return;
  if (event.target.name === "message") {chatSession.draft = event.target.value; scheduleChatSave();}
  if (event.target.name === "chat_system") {chatSession.system = event.target.value; scheduleChatSave();}
});

document.addEventListener("change", async event => {
  if (event.target.form?.id !== "chat-form") return;
  try {
    if (event.target.name === "binding") {
      if (chatBusy) return;
      const [node, model] = JSON.parse(event.target.value);
      if (!studioNodes(state.models.find(item => item.id === model)).some(item => item.id === node)) throw new Error("模型连接已不可用");
      cacheDraft(); chatSession.model = model; chatSession.node_id = node; chatDraftVersion++;
      chatBusy = true; chatStudio();
      try {await persistChat();} finally {chatBusy = false; if (page === "studio") chatStudio();}
    }
    if (event.target.name.startsWith("param_")) {
      const model = currentModel();
      const key = event.target.name.slice(6);
      chatParameters.set(modelBindingKey(model), {...modelParameters(model), [key]: model.fields[key].options[event.target.selectedIndex]});
    }
    if (event.target.name === "message_file") {
      const file = event.target.files[0]; event.target.value = "";
      if (!file) return;
      const target = chatSession, bytes = new Uint8Array(await file.arrayBuffer());
      const encoding = bytes[0] === 0xff && bytes[1] === 0xfe ? "utf-16le" : bytes[0] === 0xfe && bytes[1] === 0xff ? "utf-16be" : "utf-8";
      const value = new TextDecoder(encoding, {fatal: true}).decode(bytes);
      if (!value.trim()) throw new Error("TXT 中没有内容");
      if (currentModel().kind === "text" && value.length > 20000) throw new Error("消息最多支持 20000 字");
      if (chatBatchMode && currentModel().kind !== "text" && promptLines(value).length > 100) throw new Error("每批最多 100 条提示词");
      target.draft = value;
      if (target === chatSession) {scheduleChatSave(); chatStudio();}
    }
  } catch (error) {announce(error.message, true);}
});

document.addEventListener("click", async event => {
  const link = event.target.closest('a[href]');
  if (!chatReady || !chatSession || !link || event.ctrlKey || event.metaKey || event.button || link.target === "_blank") return;
  if (chatSession.revision === 0 && !chatSession.draft && !chatSession.system) return;
  event.preventDefault();
  try {await persistChat(); location.assign(link.href);} catch (error) {announce(error.message, true);}
}, true);

window.addEventListener("pagehide", () => {
  if (!chatSession || chatDraftVersion === chatSavedVersion) return;
  const {id, revision, model, node_id, system, draft, title} = chatSession;
  rememberConversation(id);
  fetch("/api/conversation", {method: "POST", headers: {"Content-Type": "application/json", "X-Cadence": "1"},
    body: JSON.stringify({id, revision, model, node_id, system, draft, title}), keepalive: true}).catch(() => {});
});

document.addEventListener("keydown", event => {
  if (event.target.id !== "chat-message" || !(event.ctrlKey || event.metaKey) || event.key !== "Enter" || event.isComposing) return;
  event.preventDefault(); if (!event.target.disabled) event.target.form.requestSubmit();
});

setInterval(refreshConversations, 1500);
