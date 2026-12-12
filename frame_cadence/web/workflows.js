"use strict";

const workflowPage = {items: [], selected: "", preview: null, payload: null, request: null, batch: null, busy: false, inputVersion: 0};
const workflowRetryRequests = new Map();
const workflowStateLabels = {queued: "排队中", running: "执行中", stopping: "停止中", stopped: "已停止",
  done: "已完成", failed: "失败", unknown: "待核对", cancelled: "已取消", pending: "等待执行"};

async function workflowsPage() {
  view.innerHTML = heading(actionMenu(button("刷新列表", "workflow-list"), "工作流操作")) +
    '<div class="workflow-page"><aside class="workflow-library" aria-label="已发布工作流"><p class="help">正在读取工作流…</p></aside>' +
    '<div class="workflow-detail"><p class="help">选择已发布的工作流，导入批次并预检。</p></div></div>';
  try {
    const result = await api("workflows");
    if (page !== "workflows") return;
    workflowPage.items = Array.isArray(result) ? result : result.items;
    if (!workflowPage.items.some(item => item.id === workflowPage.selected)) workflowPage.selected = workflowPage.items[0]?.id || "";
    renderWorkflowLibrary();
    renderWorkflowDetail();
  } catch (error) {if (page === "workflows") announce(error.message, true);}
}

function selectedWorkflow() {
  return workflowPage.items.find(item => item.id === workflowPage.selected);
}

function workflowFieldLabel(field, fields = []) {
  const label = String(field.label || "").trim() || field.name;
  return fields.filter(item => (String(item.label || "").trim() || item.name) === label).length > 1 ? label + " [" + field.name + "]" : label;
}

function renderWorkflowLibrary() {
  $(".workflow-library").innerHTML = '<h2>已发布工作流</h2><a href="/canvas">从画布发布工作流</a>' +
    (workflowPage.items.length ? workflowPage.items.map(item => '<button type="button" data-action="workflow-select" data-id="' +
      esc(item.id) + '" aria-pressed="' + (item.id === workflowPage.selected) + '"><strong>' + esc(item.name) +
      '</strong><small>版本 ' + esc(item.revision) + ' · ' + item.inputs.length + ' 个输入</small></button>').join("") :
      '<p class="help">尚未发布工作流。先在画布工作台中发布。</p>') + '<div id="workflow-exceptions"></div>';
}

function renderWorkflowDetail() {
  workflowPage.inputVersion += 1;
  const item = selectedWorkflow();
  const target = $(".workflow-detail");
  if (!item) {target.innerHTML = '<p>在左侧选择工作流，或从画布发布新的工作流。</p>'; return;}
  target.innerHTML = '<section class="panel workflow-overview"><header><div><h2>' + esc(item.name) +
    '</h2><p class="help">版本 ' + esc(item.revision) + '</p></div><div class="actions"><a href="/canvas#' + esc(item.canvas_id) + '">打开画布</a>' +
    actionMenu(button("更新为已保存画布", "workflow-update") + button("停用工作流", "workflow-disable"), "当前工作流操作") + '</div></header>' +
    '<details><summary>输入字段与接口</summary><ul>' + item.inputs.map(field => '<li>' + esc(workflowFieldLabel(field)) +
      ' <small><code>' + esc(field.name) + '</code> · ' + esc(field.kind) + '</small></li>').join("") + '</ul><p class="help">外部接口令牌仅在发布或轮换时显示。</p>' +
    button("轮换接口令牌", "workflow-token") + '<div class="workflow-token-result"></div></details></section>' +
    '<section class="panel workflow-import"><header><h2>导入批次</h2>' +
    actionMenu(button("下载 TXT 模板", "workflow-template", "txt") + button("下载 Excel 模板", "workflow-template", "xlsx"), "下载模板") + '</header>' +
    '<div class="fields"><label>批次文件<input id="workflow-file" type="file" accept=".txt,.xlsx"></label>' +
    '<label>素材根目录（可选）<input id="workflow-media-root" placeholder="D:\\素材；用于解析相对路径"></label>' +
    '<label>行间并发<input id="workflow-concurrency" type="number" min="1" max="10" value="2"></label></div>' +
    '<details class="inline-help"><summary>填写说明</summary><p class="help">TXT 使用 | 分隔，Excel 使用相同表头。最后一列 output-install 为输出目录，首条必填，之后留空继承；其他输入不继承。' +
    '素材可填公开 URL 或本机路径。每行按节点顺序运行，末端结果保存到该行目录。空行自动跳过。</p></details><div class="actions">' +
    button("检查批次", "workflow-preview") + button("启动批次", "workflow-start", "", true) + '</div>' +
    '<div id="workflow-preview" aria-live="polite"></div></section>' +
    '<section class="panel workflow-batches"><header><h2>批次与结果</h2>' + button("刷新批次", "workflow-batches") +
    '</header><div id="workflow-batch-list"></div><div id="workflow-batch" aria-live="polite"></div></section>';
  $('[data-action="workflow-start"]').disabled = true;
  workflowPage.preview = null; workflowPage.payload = null; workflowPage.request = null; workflowPage.batch = null;
  loadWorkflowBatches();
}

function syncWorkflowControls() {
  const start = $('[data-action="workflow-start"]');
  if (start) start.disabled = workflowPage.busy || !workflowPage.preview?.can_run || !workflowPage.preview?.rows?.length;
  document.querySelectorAll('#workflow-file, #workflow-media-root, #workflow-concurrency').forEach(control => {
    control.disabled = workflowPage.busy;
  });
}

async function workflowImportPayload() {
  const file = $("#workflow-file").files[0];
  if (!file) throw new Error("请选择 TXT 或 Excel 批次文件");
  if (file.size > 18 * 1024 * 1024) throw new Error("批次文件不能超过 18 MiB");
  const format = file.name.split(".").pop().toLowerCase();
  if (!["txt", "xlsx"].includes(format)) throw new Error("仅支持 TXT 和 .xlsx 文件");
  const content = await new Promise((resolve, reject) => {
    const reader = new FileReader(); reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
    reader.onerror = () => reject(new Error("无法读取 Excel 文件")); reader.readAsDataURL(file);
  });
  return {id: workflowPage.selected, filename: file.name, content, media_root: $("#workflow-media-root").value.trim()};
}

function workflowTable(headers, rows) {
  return '<div class="workflow-table-scroll"><table><thead><tr>' + headers.map(name => '<th scope="col">' + esc(name) + '</th>').join("") +
    '</tr></thead><tbody>' + rows.map(row => '<tr>' + row.map(cell => '<td>' + cell + '</td>').join("") + '</tr>').join("") + '</tbody></table></div>';
}

function renderWorkflowPreview(result) {
  const rows = result.rows || [], fields = selectedWorkflow().inputs;
  $("#workflow-preview").innerHTML = '<p class="help">共 ' + rows.length + ' 行 · ' + (result.errors?.length || 0) + ' 项错误</p>' +
    workflowTable(["文件行", ...fields.map(field => workflowFieldLabel(field, fields)), "output-install", "检查结果"], rows.map(row => [esc(row.line),
      ...fields.map(field => esc(typeof row.inputs?.[field.name] === "object" ? JSON.stringify(row.inputs[field.name]) : row.inputs?.[field.name])),
      esc(row.output_directory), esc((row.errors || []).map(error => error.message || error).join("；") || "通过")])) +
    (result.errors || []).map(error => '<p class="error">' + esc((error.line ? '第 ' + error.line + ' 行' : '') +
      (error.column ? ' · ' + error.column + ' 列' : '') + '：' + (error.message || error)) + '</p>').join("");
  $('[data-action="workflow-start"]').disabled = result.can_run === false || !!result.errors?.length || !rows.length;
}

async function loadWorkflowBatches() {
  const id = workflowPage.selected;
  const version = workflowPage.inputVersion;
  try {
    const result = await api("workflow-batches?id=" + encodeURIComponent(id));
    if (page !== "workflows" || id !== workflowPage.selected) return;
    const batches = Array.isArray(result) ? result : result.items;
    $("#workflow-batch-list").innerHTML = batches.map(batch => button(
      (workflowStateLabels[batch.state] || batch.state) + " · " + (batch.created || batch.batch_id || batch.id), "workflow-batch", batch.batch_id || batch.id)).join("") ||
      '<p class="help">尚无批次记录。</p>';
    const latest = batches.find(batch => (batch.batch_id || batch.id) === (workflowPage.batch?.batch_id || workflowPage.batch?.id)) || batches[0];
    if (latest && !workflowPage.batch) {
      const batch = await api("workflow-batch-status", {batch_id: latest.batch_id || latest.id});
      if (page === "workflows" && id === workflowPage.selected && version === workflowPage.inputVersion && !workflowPage.batch) renderWorkflowBatch(batch);
    }
  } catch (error) {if (page === "workflows") announce(error.message, true);}
}

function renderWorkflowBatch(batch) {
  workflowPage.batch = batch;
  const rows = batch.rows || [];
  const root = $("#workflow-batch"), batchId = batch.batch_id || batch.id;
  if (root.dataset.batch !== batchId) {
    root.dataset.batch = batchId;
    root.innerHTML = '<div class="workflow-batch-heading"></div><p class="help">停止后不再启动新行；已提交任务仍可能继续执行，请核对原任务记录。</p>' +
      workflowTable(["文件行", "状态", "进度", "输出目录", "结果 / 错误"], []);
  }
  const heading = '<div class="section-head"><strong>' + esc(workflowStateLabels[batch.state] || batch.state) + '</strong>' +
    (["queued", "running", "stopping"].includes(batch.state) ? button("停止后续行", "workflow-stop", batch.batch_id || batch.id) : '') + '</div>';
  const title = $(".workflow-batch-heading", root);
  if (title.innerHTML !== heading) preserveWorkflowView(title, () => {title.innerHTML = heading;});
  const body = $("tbody", root), existing = new Map([...body.children].map(row => [row.dataset.row, row]));
  for (const row of rows) {
    const key = row.id || String(row.line), previous = existing.get(key);
    const taskId = row.task_id || row.progress?.task_id;
    const cells = [esc(row.line),
      esc(workflowStateLabels[row.state] || row.state), esc(row.progress ? row.progress.completed + "/" + row.progress.total : "") +
        (taskId ? '<p><a href="/#history?task=' + encodeURIComponent(taskId) + '" target="_blank" rel="noopener noreferrer">查看当前任务记录</a></p><code>' + esc(taskId) + '</code>' : ''),
      esc(row.output_directory), renderWorkflowResults(row, batchId)].map(cell => '<td>' + cell + '</td>').join("");
    const element = previous || document.createElement("tr");
    element.dataset.row = key;
    if (element.dataset.content !== cells) preserveWorkflowView(element, () => {element.innerHTML = cells; element.dataset.content = cells;});
    if (!previous) body.append(element);
    existing.delete(key);
  }
  for (const element of existing.values()) element.remove();
  renderWorkflowExceptions(batch);
}

function preserveWorkflowView(root, update) {
  const scrolls = [...document.querySelectorAll('#workflow-batch .workflow-table-scroll')].map(element => {
    const anchor = [...element.querySelectorAll('tbody tr')].find(row => row.getBoundingClientRect().bottom > element.getBoundingClientRect().top);
    return [element, element.scrollLeft, element.scrollTop, anchor, anchor?.getBoundingClientRect().top];
  });
  const open = [...root.querySelectorAll('details')].map(element => element.open);
  const controls = [...root.querySelectorAll('a,button,input,select,textarea,summary')];
  const focused = controls.indexOf(document.activeElement);
  const position = [window.scrollX, window.scrollY];
  update();
  root.querySelectorAll('details').forEach((element, index) => {if (open[index] !== undefined) element.open = open[index];});
  if (focused >= 0) root.querySelectorAll('a,button,input,select,textarea,summary')[focused]?.focus({preventScroll: true});
  for (const [element, left, top, anchor, offset] of scrolls) {
    element.scrollLeft = left;
    element.scrollTop = top + (anchor?.isConnected ? anchor.getBoundingClientRect().top - offset : 0);
  }
  if (window.scrollX !== position[0] || window.scrollY !== position[1]) window.scrollTo(...position);
}

function renderWorkflowExceptions(batch) {
  const root = $("#workflow-exceptions");
  if (!root) return;
  const rows = (batch.rows || []).filter(row => ["failed", "unknown", "poll_failed", "download_failed"].includes(row.state) ||
    (row.state === "stopped" && row.error));
  const html = '<details' + (root.querySelector('details')?.open ?? rows.length > 0 ? ' open' : '') + '><summary>异常记录 · ' + rows.length + '</summary>' +
    (rows.length ? rows.map(row => '<article><strong>第 ' + esc(row.line) + ' 行 · ' + esc(workflowStateLabels[row.state] || row.state) + '</strong><p class="help">' +
      esc(row.error || "请先核对任务状态") + '</p><div class="actions">' +
      '<button type="button" data-action="workflow-row-retry" data-id="' + esc(row.id) + '"' +
      (row.can_retry ? '' : ' disabled') + ' title="' + esc(row.retry_reason || "按原批次输入重试本行") + '">重试</button>' +
      (row.task_id || row.progress?.task_id ? '<a href="/#history?task=' + encodeURIComponent(row.task_id || row.progress.task_id) + '" target="_blank" rel="noopener noreferrer">查看记录</a>' : '') +
      '</div></article>').join("") : '<p class="help">当前批次无异常。</p>') + '</details>';
  if (root.dataset.content !== html) preserveWorkflowView(root, () => {root.innerHTML = html; root.dataset.content = html;});
}

function renderWorkflowResults(row, batchId) {
  const results = Array.isArray(row.result) ? row.result : row.result?.outputs || [];
  return esc(row.error || "") + results.map(result =>
    (result.text ? '<details><summary>文本结果</summary><pre>' + esc(result.text) + '</pre></details>' : '') +
    (result.task_id && result.outputs?.length ? result.outputs.map((_, index) =>
      '<a target="_blank" rel="noopener noreferrer" href="/api/asset?id=' + encodeURIComponent(result.task_id) + '&amp;index=' + index + '">查看媒体 ' + (index + 1) + '</a>').join(" ") : '')).join("") +
    (row.result?.files || []).map((file, index) => '<p><a download href="/api/workflow-batch-file?batch_id=' +
      encodeURIComponent(batchId) + '&amp;row_id=' + encodeURIComponent(row.id) + '&amp;index=' + index + '">' +
      esc(file.split(/[\\/]/).pop()) + '</a></p><p class="help">已保存：' + esc(file) + '</p>').join("");
}

async function workflowPageAction(action, id) {
  if (workflowPage.busy) return;
  if (action === "workflow-select") {
    workflowPage.selected = id; workflowPage.preview = null; workflowPage.payload = null; workflowPage.request = null; workflowPage.batch = null;
    renderWorkflowLibrary(); renderWorkflowDetail(); return;
  }
  workflowPage.busy = true;
  syncWorkflowControls();
  try {
    if (action === "workflow-list") return await workflowsPage();
    if (action === "workflow-template") {
      const result = await api("workflow-template", {id: workflowPage.selected, format: id});
      const blob = new Blob([Uint8Array.from(atob(result.content), c => c.charCodeAt(0))],
        {type: id === "txt" ? "text/plain;charset=utf-8" : "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"});
      const url = URL.createObjectURL(blob), link = document.createElement("a"); link.href = url; link.download = result.filename; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    if (action === "workflow-update") {await api("workflow-refresh", {id: workflowPage.selected}); await workflowsPage();}
    if (action === "workflow-disable" && window.confirm("停用此工作流？运行中的批次须先停止并结束。")) {await api("workflow-revoke", {id: workflowPage.selected}); await workflowsPage();}
    if (action === "workflow-token" && window.confirm("轮换后旧接口令牌立即失效，继续吗？")) {
      const value = await api("workflow-rotate", {id: workflowPage.selected});
      $(".workflow-token-result").innerHTML = '<label>新令牌（请保存）<input type="password" readonly value="' + esc(value.token) + '"></label>';
    }
    if (action === "workflow-preview") {
      const version = workflowPage.inputVersion;
      workflowPage.preview = null; workflowPage.request = null;
      syncWorkflowControls();
      workflowPage.payload = await workflowImportPayload(); workflowPage.request = null;
      const result = await api("workflow-batch-preview", workflowPage.payload);
      if (version === workflowPage.inputVersion) {workflowPage.preview = result; renderWorkflowPreview(result);}
    }
    if (action === "workflow-start") {
      if (!workflowPage.payload || !workflowPage.preview || workflowPage.preview.can_run === false || workflowPage.preview.errors?.length) return;
      const concurrency = Number($("#workflow-concurrency").value);
      if (!Number.isInteger(concurrency) || concurrency < 1 || concurrency > 10) throw new Error("行间并发须为 1 至 10");
      workflowPage.request ||= {preview_id: workflowPage.preview.preview_id, concurrency, request_id: crypto.randomUUID()};
      const batch = await api("workflow-batch-start", workflowPage.request);
      workflowPage.request = null; workflowPage.preview = null; $('[data-action="workflow-start"]').disabled = true;
      renderWorkflowBatch(await api("workflow-batch-status", {batch_id: batch.batch_id || batch.id})); await loadWorkflowBatches();
    }
    if (action === "workflow-batches") await loadWorkflowBatches();
    if (action === "workflow-row-retry") {
      const batch = workflowPage.batch;
      const row = batch?.rows.find(row => row.id === id);
      if (!row?.can_retry) throw new Error(row?.retry_reason || "此行当前不可重试");
      const key = (batch.batch_id || batch.id) + ":" + id;
      if (!workflowRetryRequests.has(key)) workflowRetryRequests.set(key, {
        batch_id: batch.batch_id || batch.id, row_id: id, request_id: crypto.randomUUID(),
      });
      const next = await api("workflow-batch-retry", workflowRetryRequests.get(key));
      workflowRetryRequests.delete(key);
      renderWorkflowBatch(next);
    }
    if (action === "workflow-batch") renderWorkflowBatch(await api("workflow-batch-status", {batch_id: id}));
    if (action === "workflow-stop") {
      const current = workflowPage.batch;
      workflowPage.batch = null;
      try {renderWorkflowBatch(await api("workflow-batch-stop", {batch_id: id}));}
      catch (error) {workflowPage.batch = current; throw error;}
    }
  } catch (error) {announce(error.message, true);}
  finally {workflowPage.busy = false; syncWorkflowControls();}
}

document.addEventListener("change", event => {
  if (!["workflow-file", "workflow-media-root"].includes(event.target.id)) return;
  workflowPage.inputVersion += 1;
  workflowPage.preview = null; workflowPage.payload = null; workflowPage.request = null;
  if ($('[data-action="workflow-start"]')) $('[data-action="workflow-start"]').disabled = true;
});

document.addEventListener("input", event => {
  if (event.target.id !== "workflow-media-root") return;
  workflowPage.inputVersion += 1;
  workflowPage.preview = null; workflowPage.payload = null; workflowPage.request = null;
  syncWorkflowControls();
});

setInterval(async () => {
  const batch = workflowPage.batch;
  if (page !== "workflows" || !batch || !["queued", "running", "stopping"].includes(batch.state)) return;
  try {
    const next = await api("workflow-batch-status", {batch_id: batch.batch_id || batch.id});
    if (page === "workflows" && workflowPage.batch === batch) renderWorkflowBatch(next);
  } catch (error) {if (page === "workflows") announce(error.message, true);}
}, 1500);
