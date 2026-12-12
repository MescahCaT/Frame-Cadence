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
try {chatSidebarCollapsed = localStorage.getItem("cadence-chat-sidebar") === "1";} catch {}
const chatActiveStates = new Set(["queued", "submitting", "remote", "polling", "ready", "downloading"]);

function selectedConversation() {
  try {return localStorage.getItem("cadence-active-conversation");} catch {return null;}
}

function rememberConversation(id) {
  try {localStorage.setItem("cadence-active-conversation", id);} catch {}
}

async function loadChat() {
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
  const models = state.models.filter(model => model.kind === "text");
  const model = models.find(model => model.id === drafts.text.model) ?? models.find(model => studioNodes(model).length) ?? models[0];
  const nodes = studioNodes(model);
  return {id: crypto.randomUUID().replaceAll("-", ""), title: "新对话", model: model.id, node_id: nodes.find(node => node.id === drafts.text.node)?.id ?? nodes[0]?.id ?? "",
    system: "", draft: "", turns: [], revision: 0};
}

function currentChatBusy() {
  return chatBusy || chatSession?.turns.some(turn => chatActiveStates.has(turn.state));
}

function chatStudio() {
  if (!state.features?.conversation_history) {
    view.innerHTML = '<p class="error">应用代码已更新，请重启 catswitch 并刷新页面，以加载历史对话。</p>';
    return;
  }
  if (!chatReady) {
    view.innerHTML = '<p class="help" role="status">正在恢复对话…</p>';
    loadChat().then(() => {if (page === "studio" && mode === "text") chatStudio();}).catch(error => announce(error.message, true));
    return;
  }
  chatSession ??= newChatDraft();
  const models = state.models.filter(model => model.kind === "text");
  const model = models.find(model => model.id === chatSession.model) ?? models[0];
  const nodes = studioNodes(model);
  const node = nodes.find(node => node.id === chatSession.node_id);
  const busy = currentChatBusy();
  view.innerHTML = '<div class="chat-workspace' + (chatSidebarCollapsed ? ' chat-sidebar-collapsed' : '') + '"><aside id="chat-sidebar" class="chat-sidebar" aria-label="历史对话">' +
    '<div class="section-head"><h2>对话</h2>' + button("新对话", "chat-new") + '</div>' +
    '<label class="chat-search">搜索对话<input id="chat-search" type="search" value="' + esc(chatListQuery) + '" placeholder="搜索历史对话"></label>' +
    '<nav id="chat-history" aria-label="会话列表"></nav></aside><section class="chat-main">' +
    '<header class="chat-header"><div class="chat-title">' + button(chatSidebarCollapsed ? "显示记录" : "隐藏记录", "chat-sidebar-toggle") +
    '<span class="chat-new-shortcut">' + button("新对话", "chat-new") + '</span>' +
    '<h1>' + esc(chatSession.title) + '</h1>' +
    (chatSession.id ? button("重命名", "chat-rename") : '') + '</div>' + studioTabs() + '</header>' +
    '<form id="chat-form"><div class="fields chat-selectors"><label>模型<select name="model"' + (busy ? ' disabled' : '') + '>' +
    models.map(item => option(item.id, item.name, model.id)).join("") + '</select></label><label>供应商模型<select name="node"' +
    (busy ? ' disabled' : '') + '>' + (node ? '' : option("", "请选择可用的供应商模型", "")) +
    nodes.map(item => option(item.id, nodeLabel(item, model.id), chatSession.node_id)).join("") + '</select></label></div>' +
    '<div id="chat-messages" class="chat-messages" role="log" aria-label="对话消息" aria-live="polite" aria-relevant="additions"></div>' +
    '<div class="chat-bottom"><p id="chat-status" class="help" role="status"></p><p id="chat-error" class="error" role="alert"></p>' +
    '<div class="chat-composer"><label class="sr-only" for="chat-message">消息</label>' +
    '<textarea id="chat-message" name="message" required maxlength="20000" rows="2" placeholder="发送消息…"' +
    (busy ? ' disabled' : '') + '>\n' + esc(chatSession.draft) + '</textarea>' +
    '<div class="section-head"><div class="actions">' + button("导入 TXT", "chat-import") +
    '<input type="file" name="message_file" accept=".txt,text/plain" hidden>' +
    '<details class="chat-settings"><summary>对话设置</summary><label>系统指令<textarea name="chat_system" maxlength="20000" rows="3"' +
    (busy ? ' disabled' : '') + '>\n' + esc(chatSession.system) + '</textarea></label></details></div>' +
    '<button class="primary" type="submit"' + (!node || busy ? ' disabled' : '') + '>发送</button></div></div>' +
    '<div class="chat-footer"><span id="chat-save-status" role="status"></span><span>Ctrl / ⌘ + Enter 发送</span></div>' +
    (!node ? '<a href="#accounts">前往添加或选择对话模型</a>' : '') + '</div></form></section></div>';
  $('[data-action="chat-import"]').disabled = busy;
  const sidebarToggle = $('[data-action="chat-sidebar-toggle"]');
  sidebarToggle.setAttribute("aria-expanded", String(!chatSidebarCollapsed));
  sidebarToggle.setAttribute("aria-controls", "chat-sidebar");
  renderChatHistory();
  renderChatMessages();
}

function renderChatHistory() {
  const container = $("#chat-history");
  if (!container) return;
  const rows = chatHistory.filter(row => row.title.toLowerCase().includes(chatListQuery.toLowerCase()));
  container.innerHTML = rows.length ? rows.map(row => '<button type="button" data-action="chat-open" data-id="' + esc(row.id) +
    '"' + (row.id === chatSession?.id ? ' aria-current="page"' : '') + '><span>' + esc(row.title) +
    '</span><small>' + esc(date(row.updated)) + '</small></button>').join("") : '<p class="help">' +
    (chatListQuery ? '没有匹配的对话' : '发送消息后，对话会保存在这里') + '</p>';
}

function renderChatMessages() {
  const log = $("#chat-messages");
  if (!log) return;
  const legacy = (chatSession.history ?? []).map(message => '<article class="chat-message chat-' +
    (message.role === "assistant" ? 'assistant' : 'user') + '"><strong>' + (message.role === "assistant" ? '助手' : '你') +
    '</strong><div>' + esc(message.content) + '</div></article>').join("");
  log.innerHTML = chatSession.turns.length ? legacy + chatSession.turns.map(turn =>
    '<article class="chat-message chat-user"><strong>你</strong><div>' + esc(turn.prompt) + '</div></article>' +
    (turn.state === "done" && turn.answer ? '<article class="chat-message chat-assistant"><strong>助手</strong><div>' +
      esc(turn.answer) + '</div></article>' : '<article class="chat-message chat-task"><strong>' + esc(labels[turn.state] ?? turn.state) +
      '</strong><div class="' + (chatActiveStates.has(turn.state) ? 'help' : 'error') + '">' +
      esc(turn.error || (chatActiveStates.has(turn.state) ? '正在等待回答…' : '未获得回答，可在任务记录查看详情。')) +
      '</div></article>')).join("") :
    '<div class="chat-empty"><h2>有什么可以帮你？</h2><p class="help">选择模型，开始对话。历史会自动保存在本机。</p></div>';
  $("#chat-status").textContent = chatBusy ? "正在发送…" :
    chatSession.turns.some(turn => chatActiveStates.has(turn.state)) ? "等待模型回答，离开页面后仍会继续。" : '';
  $("#chat-save-status").textContent = chatSession.revision > 0 && chatSavedVersion === chatDraftVersion ? '已保存到本机' : '草稿会自动保存';
  log.scrollTop = log.scrollHeight;
}

function updateChatHistory(session) {
  chatHistory = [session, ...chatHistory.filter(row => row.id !== session.id)];
  renderChatHistory();
}

function persistChat() {
  clearTimeout(chatSaveTimer);
  const target = chatSession;
  if (!target) return Promise.resolve();
  const version = chatDraftVersion;
  const values = {model: target.model, node_id: target.node_id, system: target.system, draft: target.draft, title: target.title};
  const operation = chatWrite.catch(() => {}).then(async () => {
    if (target.revision > 0 && version === chatSavedVersion) return;
    const saved = await api("conversation", {...values, ...(target.id ? {id: target.id, revision: target.revision} : {})});
    target.id = saved.id;
    target.revision = saved.revision;
    if (target === chatSession) {
      chatSavedVersion = version;
      rememberConversation(saved.id);
      updateChatHistory(saved);
      if ($("#chat-save-status")) $("#chat-save-status").textContent = '已保存到本机';
    }
  });
  chatWrite = operation;
  return operation;
}

function scheduleChatSave() {
  chatDraftVersion++;
  clearTimeout(chatSaveTimer);
  chatSaveTimer = setTimeout(() => persistChat().catch(error => announce(error.message, true)), 350);
}

async function sendChat() {
  if (currentChatBusy()) return;
  const target = chatSession;
  const prompt = $("#chat-form").elements.message.value.trim();
  if (!prompt) throw new Error("请填写消息");
  if (!target.node_id) throw new Error("请选择供应商模型");
  target.draft = prompt;
  await persistChat();
  const signature = JSON.stringify([target.id, target.revision, prompt]);
  if (target.signature !== signature) {target.signature = signature; target.requestId = crypto.randomUUID();}
  chatBusy = true;
  chatStudio();
  try {
    await api("conversation-send", {id: target.id, revision: target.revision, prompt, request_id: target.requestId});
    const saved = await api("conversation?id=" + encodeURIComponent(target.id));
    if (chatSession === target) {
      chatSession = saved;
      chatDraftVersion = chatSavedVersion = 0;
      updateChatHistory(saved);
    }
  } catch (error) {
    if (chatSession === target && $("#chat-error")) $("#chat-error").textContent = error.message;
    throw error;
  } finally {
    chatBusy = false;
    if (page === "studio" && mode === "text") chatStudio();
  }
}

async function refreshConversations() {
  if (chatPolling || chatBusy || !chatReady || !chatSession?.id || !chatSession.turns.some(turn => chatActiveStates.has(turn.state))) return;
  chatPolling = true;
  const target = chatSession;
  try {
    const saved = await api("conversation?id=" + encodeURIComponent(target.id));
    if (target !== chatSession) return;
    const changed = JSON.stringify(saved.turns) !== JSON.stringify(target.turns);
    target.turns = saved.turns;
    if (changed && page === "studio" && mode === "text") chatStudio();
  } catch (error) {
    if ($("#chat-error")) $("#chat-error").textContent = '查询暂时失败：' + error.message;
  } finally {chatPolling = false;}
}

async function chatAction(action, id) {
  if (action === "chat-sidebar-toggle") {
    chatSidebarCollapsed = !chatSidebarCollapsed;
    try {localStorage.setItem("cadence-chat-sidebar", chatSidebarCollapsed ? "1" : "0");} catch {}
    $(".chat-workspace").classList.toggle("chat-sidebar-collapsed", chatSidebarCollapsed);
    const control = $('[data-action="chat-sidebar-toggle"]');
    control.textContent = chatSidebarCollapsed ? "显示记录" : "隐藏记录";
    control.setAttribute("aria-expanded", String(!chatSidebarCollapsed));
    return;
  }
  if (action === "chat-import") return $("#chat-form").elements.message_file.click();
  if (action === "chat-open" || action === "chat-new") {
    if (chatBusy) return;
    if (chatSession?.revision || chatSession?.draft || chatSession?.system) await persistChat();
    if (action === "chat-open") {
      chatSession = await api("conversation?id=" + encodeURIComponent(id));
      rememberConversation(id);
    } else {
      chatSession = newChatDraft();
    }
    chatDraftVersion = chatSavedVersion = 0;
    chatStudio();
    $("#chat-message").focus();
  }
  if (action === "chat-rename") {
    const title = window.prompt("对话名称", chatSession.title);
    if (title === null || !title.trim()) return;
    if (title.length > 80) throw new Error("对话名称最多支持 80 字");
    chatSession.title = title.trim();
    chatDraftVersion++;
    await persistChat();
    chatStudio();
  }
}

document.addEventListener("input", event => {
  if (event.target.id === "chat-search") {chatListQuery = event.target.value; renderChatHistory(); return;}
  if (event.target.form?.id !== "chat-form") return;
  if (event.target.name === "message") chatSession.draft = event.target.value;
  if (event.target.name === "chat_system") chatSession.system = event.target.value;
  scheduleChatSave();
});

document.addEventListener("change", async event => {
  if (event.target.form?.id !== "chat-form") return;
  try {
    if (event.target.name === "model" || event.target.name === "node") {
      if (event.target.name === "model") {
        chatSession.model = event.target.value;
        drafts.text.model = event.target.value;
        chatSession.node_id = studioNodes(state.models.find(model => model.id === event.target.value))[0]?.id ?? "";
      } else {
        chatSession.node_id = event.target.value;
        drafts.text.node = event.target.value;
      }
      chatDraftVersion++;
      await persistChat();
      chatStudio();
    }
    if (event.target.name === "message_file") {
      const file = event.target.files[0];
      event.target.value = "";
      if (!file) return;
      if (file.size > 80000) throw new Error("消息最多支持 20000 字");
      const target = chatSession;
      const bytes = new Uint8Array(await file.arrayBuffer());
      const encoding = bytes[0] === 0xff && bytes[1] === 0xfe ? "utf-16le" : bytes[0] === 0xfe && bytes[1] === 0xff ? "utf-16be" : "utf-8";
      const value = new TextDecoder(encoding, {fatal: true}).decode(bytes);
      if (!value.trim() || value.length > 20000) throw new Error("消息须为 1 至 20000 字");
      target.draft = value;
      if (target === chatSession) {scheduleChatSave(); chatStudio();}
    }
  } catch (error) {announce(error.message, true);}
});

document.addEventListener("click", async event => {
  const link = event.target.closest('a[href]');
  if (!chatReady || !chatSession || !link || event.ctrlKey || event.metaKey || event.button) return;
  if (chatSession.revision === 0 && !chatSession.draft && !chatSession.system) return;
  event.preventDefault();
  try {
    await persistChat();
    location.assign(link.href);
  } catch (error) {announce(error.message, true);}
}, true);

window.addEventListener("pagehide", () => {
  if (!chatSession || chatDraftVersion === chatSavedVersion) return;
  const body = {...chatSession};
  delete body.turns;
  rememberConversation(body.id);
  fetch("/api/conversation", {method: "POST", headers: {"Content-Type": "application/json", "X-Cadence": "1"},
    body: JSON.stringify(body), keepalive: true}).catch(() => {});
});

document.addEventListener("keydown", event => {
  if (event.target.id !== "chat-message" || !(event.ctrlKey || event.metaKey) || event.key !== "Enter" || event.isComposing) return;
  event.preventDefault();
  if (!event.target.disabled) event.target.form.requestSubmit();
});

setInterval(refreshConversations, 1500);
