import React, {useEffect, useRef, useState} from "react";
import {createRoot} from "react-dom/client";
import {
  addEdge, Background, Controls, MiniMap, ReactFlow,
  applyEdgeChanges, applyNodeChanges, reconnectEdge,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import "./editor.css";

import {Card, cards} from "./card.jsx";
import {FloatingWorkbench} from "./FloatingWorkbench.jsx";
import {errorIssues, nodeIssues} from "./validation.js";
import {CanvasPanels, canvasApi} from "./CanvasPanels.jsx";
import {executionActive, mergeExecutionTasks, protectedNodes, taskPending, upstreamNodes} from "./execution.js";
import {alignNodes, arrangeNodes, canConnect, inputSources, nodeTitle} from "./layout.js";
import {copySelection, draftKey, isTextControl, normalizeInputOrder, pasteSelection, readDraft,
  recordHistory, serializeGraph, stepHistory} from "./editing.js";

const emptyGraph = {version: 1, nodes: [], edges: [], viewport: {x: 0, y: 0, zoom: 1}};
const newCanvas = () => ({id: crypto.randomUUID(), name: "未命名画布", revision: 0, graph: emptyGraph});

async function request(path, options) {
  const response = await fetch("/api/" + path, options);
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error);
    error.status = response.status;
    error.issues = result.issues || [];
    throw error;
  }
  return result;
}

const post = data => ({
  method: "POST", headers: {"Content-Type": "application/json", "X-Cadence": "1"},
  body: JSON.stringify(data),
});
const nodeTypes = {text: Card, image: Card, video: Card};
const edgeOptions = {type: "bezier"};
const controlsLabels = {
  "controls.ariaLabel": "画布视角",
  "controls.zoomIn.ariaLabel": "放大",
  "controls.zoomOut.ariaLabel": "缩小",
  "controls.fitView.ariaLabel": "适应视图",
  "minimap.ariaLabel": "画布小地图",
};
const cardWidth = 264;
const cardHeight = 180;
const cardGap = 40;

function cardPosition(flow, rect, nodes) {
  const start = flow.screenToFlowPosition({
    x: rect.x + rect.width * (rect.width >= 680 ? 0.34 : 0.5),
    y: rect.y + rect.height * 0.42,
  });
  const right = flow.screenToFlowPosition({x: rect.right - 20, y: rect.bottom}).x;
  const origin = {x: Math.round(start.x - cardWidth / 2), y: Math.round(start.y - cardHeight / 2)};
  const position = {...origin};
  while (nodes.some(node =>
    position.x < node.position.x + (node.measured?.width ?? cardWidth) + cardGap &&
    position.x + cardWidth + cardGap > node.position.x &&
    position.y < node.position.y + (node.measured?.height ?? cardHeight) + cardGap &&
    position.y + cardHeight + cardGap > node.position.y)) {
    position.x += cardWidth + cardGap;
    if (position.x + cardWidth > right) {
      position.x = origin.x;
      position.y += cardHeight + cardGap;
    }
  }
  return position;
}

function Editor({initial, list, open, onSaved, onCopied, onDeleted, loading, loadError, services, refreshServices, contract, clipboard}) {
  const [name, setName] = useState(initial.name);
  const [document, setDocument] = useState(initial);
  const documentRef = useRef(document);
  documentRef.current = document;
  const [nodes, setNodes] = useState(initial.graph.nodes);
  const [edges, setEdges] = useState(initial.graph.edges);
  const [dirty, setDirty] = useState(false);
  const [saveError, setSaveError] = useState("");
  const [saveFailed, setSaveFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [backgroundSaving, setBackgroundSaving] = useState(false);
  const [uploads, setUploads] = useState(0);
  const [running, setRunning] = useState("");
  const [uncertain, setUncertain] = useState("");
  const [workflow, setWorkflow] = useState(null);
  const [workflowOpen, setWorkflowOpen] = useState(false);
  const [workflowBusy, setWorkflowBusy] = useState(false);
  const [workflowError, setWorkflowError] = useState("");
  const [workflowRun, setWorkflowRun] = useState(null);
  const [workflowRunBusy, setWorkflowRunBusy] = useState(false);
  const [previews, setPreviews] = useState({});
  const [panel, setPanel] = useState(null);
  const [execution, setExecution] = useState(null);
  const executionRef = useRef(null);
  const [taskStates, setTaskStates] = useState({});
  const [validation, setValidation] = useState({by_node: {}});
  const [issues, setIssues] = useState([]);
  const validationFailure = useRef(false);
  const [plannedIds, setPlannedIds] = useState([]);
  const [search, setSearch] = useState("");
  const [snap, setSnap] = useState(true);
  const [groupName, setGroupName] = useState("");
  const [draft, setDraft] = useState(() => readDraft(initial.id));
  const [draftError, setDraftError] = useState("");
  const [savedAt, setSavedAt] = useState(null);
  const [clipboardReady, setClipboardReady] = useState(!!clipboard.current?.nodes.length);
  const [historyCount, setHistoryCount] = useState({past: 0, future: 0});
  const history = useRef({past: [], future: [], group: null, time: 0});
  const live = useRef({name: initial.name, nodes: initial.graph.nodes, edges: initial.graph.edges, viewport: initial.graph.viewport});
  const operation = useRef(false);
  const pendingRun = useRef(null);
  const [flow, setFlow] = useState(null);
  const pane = useRef(null);
  const changes = useRef(0);
  const viewport = useRef(initial.graph.viewport);
  const executionBusy = ["checking", "starting", "unconfirmed", "queued", "running", "stopping"].includes(execution?.state);
  const executionPending = ["checking", "starting", "unconfirmed"].includes(execution?.state);
  const locked = loading || (saving && !backgroundSaving) || uploads > 0 || !!running || !!uncertain || !!draft || workflowRunBusy || executionPending;
  const taskBusy = node => taskPending(node.data.task_id, taskStates[node.id], contract?.task_finished);
  const workflowProtectedIds = protectedNodes(execution, edges);
  const protectedIds = new Set([...workflowProtectedIds, ...nodes.filter(taskBusy).map(node => node.id)]);
  const undeletableIds = protectedIds;

  function receiveTaskState(id, taskId, task) {
    if (live.current.nodes.find(node => node.id === id)?.data.task_id !== taskId) return;
    setTaskStates(previous => previous[id]?.task_id === taskId && previous[id]?.state === task.state ? previous :
      {...previous, [id]: {task_id: taskId, state: task.state}});
  }

  function clearHistory() {
    history.current = {past: [], future: [], group: null, time: 0};
    setHistoryCount({past: 0, future: 0});
  }

  function snapshot() {
    const value = live.current;
    return {name: value.name, graph: serializeGraph(value.nodes, value.edges, value.viewport)};
  }

  function keepDraft(value = snapshot(), revision = document.revision) {
    try {
      localStorage.setItem(draftKey(document.id), JSON.stringify({id: document.id, revision,
        ...value, saved_at: Date.now()}));
      if (!document.revision) window.history.replaceState(null, "", "/canvas#" + document.id);
      setDraftError("");
    } catch {
      setDraftError("本地草稿保存失败，请手动保存画布后再离开。");
    }
  }

  function removeDraft(id = document.id) {
    try {localStorage.removeItem(draftKey(id));}
    catch {setDraftError("无法清理本地草稿。");}
  }

  function applySnapshot(value) {
    live.current = {name: value.name, nodes: value.graph.nodes, edges: value.graph.edges, viewport: value.graph.viewport};
    setName(value.name);
    setNodes(value.graph.nodes);
    setEdges(value.graph.edges);
    viewport.current = value.graph.viewport;
    flow?.setViewport(value.graph.viewport);
  }

  function changeEdit(next, group) {
    recordHistory(history.current, snapshot(), group);
    if (next.edges) next = {...next, nodes: normalizeInputOrder(next.nodes ?? live.current.nodes, next.edges)};
    live.current = {...live.current, ...next};
    if (next.name !== undefined) setName(next.name);
    if (next.nodes) setNodes(next.nodes);
    if (next.edges) setEdges(next.edges);
    if (next.viewport) viewport.current = next.viewport;
    setHistoryCount({past: history.current.past.length, future: history.current.future.length});
    edited();
    keepDraft();
  }

  function updateNode(id, fields) {
    if (protectedIds.has(id)) return;
    setIssues(existing => existing.filter(issue => issue.node_id !== id ||
      (issue.field && !Object.hasOwn(fields, issue.field))));
    changeEdit({nodes: live.current.nodes.map(node => node.id === id ? {...node, data: {...node.data, ...fields}} : node)},
      "input:" + id + ":" + Object.keys(fields).sort().join(","));
  }

  function focusNode(id) {
    const node = live.current.nodes.find(item => item.id === id);
    if (!node || !flow) return;
    const next = live.current.nodes.map(item => ({...item, selected: item.id === id}));
    live.current = {...live.current, nodes: next};
    setNodes(next);
    flow.fitView({nodes: [node], duration: 150, maxZoom: 1});
  }

  function reportError(error, nodeId) {
    setSaveError(error.message);
    const found = errorIssues(error, nodeId);
    if (found.length) setIssues(found);
    validationFailure.current = !!error.issues?.length;
  }

  function getDocument() {
    return {id: document.id, revision: documentRef.current.revision, name: name.trim(), graph: graphData()};
  }

  function receiveRevision(value) {
    const current = documentRef.current;
    if (value.revision <= current.revision) return;
    const next = {...current, revision: value.revision};
    documentRef.current = next;
    setDocument(next);
    onSaved(next);
  }

  function receiveDocument(value) {
    if (dirty) keepDraft();
    else removeDraft();
    if (value.id !== document.id) {onCopied(value); return;}
    applySnapshot(value);
    setDocument(value);
    setDirty(false);
    setSaveFailed(false);
    clearHistory();
    setPanel(null);
    onSaved(value);
  }

  function receiveExecution(value) {
    const previous = executionRef.current;
    if (previous?.run_id === value?.run_id && previous?.state === "stopped" && executionActive(value) &&
        (!value.updated || value.updated <= previous.updated)) return;
    executionRef.current = value;
    setExecution(value);
    if (!value) return;
    if (value.graph) {
      const next = mergeExecutionTasks(live.current.nodes, value);
      live.current = {...live.current, nodes: next};
      setNodes(next);
    }
    if (value.canvas?.revision) receiveRevision(value.canvas);
  }

  async function stopExecution() {
    try {receiveExecution(await canvasApi("canvas-stop", {run_id: execution.run_id}));}
    catch (error) {reportError(error);}
  }

  function setSelectedGroup(value) {
    if (locked) return;
    changeEdit({nodes: live.current.nodes.map(node => node.selected ?
      {...node, data: {...node.data, group: value.trim()}} : node)});
  }

  useEffect(() => {
    if (!nodes.length || loading || executionBusy) return;
    const version = changes.current;
    let cancelled = false;
    const timer = setTimeout(async () => {
      try {
        const result = await canvasApi("canvas-validate", getDocument());
        if (!cancelled && changes.current === version) {
          setValidation(result); setIssues([]);
          if (validationFailure.current) {
            validationFailure.current = false;
            setSaveError(""); setSaveFailed(false);
          }
        }
      } catch (error) {
        if (!cancelled && changes.current === version) {
          setValidation({by_node: {}});
          if (error.issues?.length) setIssues(error.issues);
        }
      }
    }, 600);
    return () => {cancelled = true; clearTimeout(timer);};
  }, [nodes, edges, services, loading, executionBusy]);

  function undo(redo = false) {
    if (locked || executionActive(execution) || undeletableIds.size || !flow) return;
    const value = stepHistory(history.current, snapshot(), redo);
    if (!value) return;
    applySnapshot(value);
    setHistoryCount({past: history.current.past.length, future: history.current.future.length});
    edited();
    keepDraft();
  }

  function copyNodes() {
    const value = copySelection(live.current.nodes, live.current.edges);
    if (!value.nodes.length) return;
    clipboard.current = value;
    setClipboardReady(true);
  }

  function pasteNodes() {
    if (locked || !flow || !clipboard.current?.nodes.length) return;
    const value = pasteSelection(clipboard.current, live.current.nodes);
    changeEdit({nodes: [...live.current.nodes.map(node => ({...node, selected: false})), ...value.nodes],
      edges: [...live.current.edges.map(edge => ({...edge, selected: false})), ...value.edges]});
    flow.fitView({nodes: value.nodes, duration: 150, maxZoom: flow.getZoom()});
  }

  useEffect(() => {
    if (!dirty || locked || saving || saveFailed || !flow || !name.trim()) return;
    const timer = setTimeout(() => save(false, true), 1200);
    return () => clearTimeout(timer);
  }, [dirty, nodes, edges, name, locked, saving, saveFailed, flow, historyCount, document.revision]);

  useEffect(() => {
    const keydown = event => {
      if (isTextControl(event.target) || event.target.closest?.("[role=dialog]")) return;
      if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
      const key = event.key.toLowerCase();
      if (key === "s") {event.preventDefault(); save();}
      if (key === "z") {event.preventDefault(); undo(event.shiftKey);}
      if (key === "y") {event.preventDefault(); undo(true);}
      if (key === "c" && !locked) {event.preventDefault(); copyNodes();}
      if (key === "v") {event.preventDefault(); pasteNodes();}
    };
    window.addEventListener("keydown", keydown);
    return () => window.removeEventListener("keydown", keydown);
  });

  useEffect(() => {
    if (!dirty && !saving && !uploads && !running && !uncertain) return;
    const warn = event => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty, saving, uploads, running, uncertain]);

  function edited() {
    changes.current += 1;
    setDirty(true);
    if (!saveFailed) setSaveError("");
    setPreviews({});
  }

  function addCard(type) {
    const rect = pane.current.getBoundingClientRect();
    const position = cardPosition(flow, rect, nodes);
    const id = crypto.randomUUID();
    changeEdit({nodes: [...live.current.nodes.map(node => ({...node, selected: false})), {
      id, type, position, data: {text: "", mode: "input", role: "input", input_name: "input_" + id.slice(0, 8),
        input_label: "输入 " + id.slice(0, 8), title: "", description: "", input_order: [], result_revision: ""},
      dragHandle: ".card-title", selected: true,
    }]});
    const bottom = flow.flowToScreenPosition({x: position.x, y: position.y + cardHeight}).y;
    if (bottom > rect.bottom - 20) {
      flow.setCenter(position.x + cardWidth / 2, position.y + cardHeight / 2, {zoom: flow.getZoom()});
    }
  }

  async function navigate(id) {
    if (locked) return;
    if (dirty && !(await save())) return;
    open(id);
  }

  function graphData() {
    return snapshot().graph;
  }

  async function preview(cardId) {
    if (!flow || locked) return;
    const version = changes.current;
    setPreviews(existing => ({...existing, [cardId]: {busy: true}}));
    try {
      const result = await request("canvas-preview", post({graph: graphData(), card_id: cardId}));
      if (changes.current === version) setPreviews(existing => ({...existing, [cardId]: {result}}));
    } catch (error) {
      if (changes.current === version) {
        setPreviews(existing => ({...existing, [cardId]: {error: error.message}}));
        setIssues(errorIssues(error, cardId));
      }
    }
  }

  async function run(cardId) {
    if (operation.current || loading || saving || uploads || (uncertain && uncertain !== cardId)) return;
    if ([...upstreamNodes([cardId], live.current.edges)].some(id => protectedIds.has(id))) {
      setSaveError("此节点与执行中的工作流共享输入，请等待或停止后续执行。");
      return;
    }
    if (!name.trim()) {setSaveError("请输入画布名称"); return;}
    operation.current = true;
    const originalChanges = pendingRun.current?.changes ?? changes.current;
    const payload = pendingRun.current?.payload ?? {
      id: document.id, revision: documentRef.current.revision, name: name.trim(), graph: graphData(),
      card_id: cardId, request_id: crypto.randomUUID(),
    };
    setRunning(cardId);
    setSaveError("");
    setSaveFailed(false);
    try {
      const {task_id, result_revision, ...saved} = await request("canvas-run", post(payload));
      const nextNodes = live.current.nodes.map(node => node.id === cardId ?
        {...node, data: {...node.data, task_id, result_revision}} : node);
      live.current = {...live.current, nodes: nextNodes};
      setNodes(nextNodes);
      setPreviews({});
      receiveRevision(saved);
      clearHistory();
      setSavedAt(Date.now());
      if (changes.current === originalChanges) {setDirty(false); removeDraft();}
      pendingRun.current = null;
      setUncertain("");
    } catch (error) {
      if (!error.status) {
        pendingRun.current = {payload, changes: originalChanges};
        setUncertain(cardId);
        setSaveError("提交状态未确认，请点击「核对本次运行」。将复用同一请求，不会重复入队。");
      } else {
        pendingRun.current = null;
        setUncertain("");
        reportError(error, cardId);
      }
    } finally {
      operation.current = false;
      setRunning("");
    }
  }

  async function save(copy = false, automatic = false) {
    if (!flow || locked || operation.current) return;
    if (!name.trim()) {
      setSaveError("请输入画布名称");
      return;
    }
    const originalChanges = changes.current;
    const graph = graphData();
    operation.current = true;
    setBackgroundSaving(automatic);
    setSaving(true);
    setSaveError("");
    setSaveFailed(false);
    try {
      const saved = await request(copy ? "canvas-copy" : "canvas", post({
        id: document.id, revision: documentRef.current.revision, name: name.trim(), graph, checkpoint: !automatic,
      }));
      if (copy) {
        onCopied(saved);
        return true;
      }
      receiveRevision(saved);
      setSavedAt(Date.now());
      if (changes.current === originalChanges) {
        setIssues([]);
        validationFailure.current = false;
        setName(saved.name);
        live.current = {...live.current, name: saved.name};
        setDirty(false);
        removeDraft();
      } else keepDraft(snapshot(), saved.revision);
      return true;
    } catch (error) {
      reportError(error);
      setSaveFailed(true);
      return false;
    } finally {
      operation.current = false;
      setSaving(false);
      setBackgroundSaving(false);
    }
  }

  async function deleteCanvas() {
    if (locked || operation.current || !document.revision) return;
    if (!window.confirm(`删除画布「${name}」？${dirty ? "当前未保存的修改也会丢弃。" : ""}历史任务和成品会保留。此操作不可撤销。`)) return;
    operation.current = true;
    setSaving(true);
    setSaveError("");
    try {
      await request("canvas-delete", post({id: document.id, revision: document.revision}));
      removeDraft();
      onDeleted(document.id);
    } catch (error) {setSaveError(error.message);}
    finally {operation.current = false; setSaving(false);}
  }

  function restoreDraft() {
    const value = draft;
    setDraft(null);
    applySnapshot(value);
    clearHistory();
    changes.current += 1;
    setDirty(true);
    if (value.revision !== document.revision) {
      setDocument({...document, revision: value.revision});
      setSaveFailed(true);
      setSaveError("本地草稿基于旧版本，已保留编辑。请另存为，避免覆盖其他窗口的更新。");
    }
    try {localStorage.removeItem(value.storage_key);}
    catch {setDraftError("无法清理已恢复的草稿。");}
    keepDraft(value, value.revision);
  }

  async function openWorkflow() {
    if (!document.revision) {
      setSaveError("请先保存画布，再创建循环接口");
      return;
    }
    if (dirty && !(await save())) return;
    setWorkflowBusy(true);
    setWorkflowError("");
    try {
      setWorkflow(await request("workflow?canvas_id=" + encodeURIComponent(document.id)));
      setWorkflowOpen(true);
    } catch (error) {setWorkflowError(error.message);}
    finally {setWorkflowBusy(false);}
  }

  async function workflowAction(action) {
    setWorkflowBusy(true);
    setWorkflowError("");
    try {
      if (action === "create") setWorkflow(await request("workflow-create", post({canvas_id: document.id})));
      if (action === "refresh") setWorkflow(await request("workflow-refresh", post({id: workflow.id})));
      if (action === "rotate") {
        if (!window.confirm("轮换后旧令牌会立即失效。继续吗？")) return;
        setWorkflow({...workflow, ...(await request("workflow-rotate", post({id: workflow.id})))});
      }
      if (action === "revoke") {
        if (!window.confirm("停用循环接口？现有令牌会失效，运行中的流程需要先结束。")) return;
        await request("workflow-revoke", post({id: workflow.id}));
        setWorkflow({enabled: false});
      }
    } catch (error) {setWorkflowError(error.message);}
    finally {setWorkflowBusy(false);}
  }

  function workflowExample() {
    const inputs = Object.fromEntries((workflow.inputs ?? []).map(field => [field.name,
      field.kind === "text" ? "要处理的内容" : {url: "https://example.com/reference.png"}]));
    return JSON.stringify({request_id: crypto.randomUUID(), inputs}, null, 2);
  }

  async function runWorkflowForm(event) {
    event.preventDefault();
    if (!workflow?.enabled || workflowRunBusy) return;
    setWorkflowRunBusy(true);
    setWorkflowError("");
    try {
      const form = event.currentTarget;
      const inputs = {};
      for (const field of workflow.inputs) {
        const control = form.elements["input_" + field.name];
        if (field.kind === "text") inputs[field.name] = control.value;
        else {
          const file = control.files[0];
          if (!file) throw new Error("请选择 " + field.label);
          if (file.size > 8 * 1024 * 1024) throw new Error("参考图最多 8 MiB");
          inputs[field.name] = {data_url: await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(reader.result);
            reader.onerror = () => reject(new Error("无法读取参考图"));
            reader.readAsDataURL(file);
          })};
        }
      }
      const run = await request("workflow-run", post({id: workflow.id, request_id: crypto.randomUUID(), inputs}));
      setWorkflowRun(run);
      while (true) {
        await new Promise(resolve => setTimeout(resolve, 1500));
        const result = await request("workflow-status", post({id: workflow.id, run_id: run.run_id}));
        setWorkflowRun(result);
        if (!["queued", "running"].includes(result.state)) break;
      }
    } catch (error) {setWorkflowError(error.message);}
    finally {setWorkflowRunBusy(false);}
  }

  const visibleNodes = nodes.map(node => ({...node, dragHandle: ".card-title",
    className: plannedIds.includes(node.id) ? "planned-node" : undefined,
    data: {...node.data, edited, update: updateNode, locked: locked || workflowProtectedIds.has(node.id),
      deleteLocked: locked || undeletableIds.has(node.id), taskState: receiveTaskState,
      services, refreshServices, run, contract, preview: previews[node.id],
      canvasId: document.id, inputSources: inputSources(node, nodes, edges),
      stale: validation.by_node?.[node.id]?.stale, checkError: validation.by_node?.[node.id]?.error,
      issues: nodeIssues(issues, node.id, validation.by_node?.[node.id]?.error),
      executionStatus: executionActive(execution) && workflowProtectedIds.has(node.id) ?
        (execution?.progress?.current === node.id ? "正在运行" : "工作流占用中") : "",
      previewInput: preview,
      inputCount: edges.filter(edge => edge.target === node.id).length,
      running: running === node.id, checking: uncertain === node.id,
      canRun: !loading && !saving && !uploads && !running && !executionPending &&
        ![...upstreamNodes([node.id], edges)].some(id => protectedIds.has(id)) && (!uncertain || uncertain === node.id),
      uploadStarted: () => setUploads(count => count + 1),
      uploadFinished: () => setUploads(count => count - 1)},
  }));
  const statusKey = running ? "submitting" : uncertain ? "unknown" : saving ? "saving" : uploads ? "uploading" :
    saveFailed ? "save_failed" : dirty ? "dirty" : document.revision ? "saved" : "new";
  const status = contract?.editor_labels[statusKey] ?? "";

  return <>
    <div className="canvas-header">
      <div className="canvas-document">
        <h1>画布</h1>
        <input aria-label="画布名称" value={name} disabled={locked} maxLength={120}
          onChange={event => changeEdit({name: event.target.value}, "name")} />
      </div>
      <div className="canvas-file-actions">
        <select aria-label="打开画布" value={document.revision ? document.id : ""}
          disabled={locked} onChange={event => navigate(event.target.value)}>
          <option value="" disabled>打开画布</option>
          {list.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
        <button type="button" disabled={locked} onClick={() => navigate("")}>新建</button>
      </div>
      <div className="canvas-save-actions">
        <span className="canvas-status" role="status">{status}{statusKey === "saved" && savedAt &&
          " · " + new Date(savedAt).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"})}</span>
        <button type="button" disabled={locked || saving || !flow} onClick={() => save(true)}>复制 / 另存为</button>
        <button type="button" disabled={locked || saving || !document.revision} onClick={deleteCanvas}>删除画布</button>
        <button type="button" className="primary" disabled={locked || saving || !flow} onClick={() => save()}>保存画布</button>

      </div>
    </div>
    {draft && <section className="canvas-draft" aria-label="恢复本地草稿">
      <p>发现「{draft.name}」的未保存草稿（{new Date(draft.saved_at).toLocaleString()}）。
        {draft.storage_key !== draftKey(document.id) && "来自另一编辑窗口。"}
        {draft.revision !== document.revision && "服务器版本已变化，恢复后请另存为。"}</p>
      <button type="button" disabled={loading} onClick={restoreDraft}>恢复草稿</button>
      <button type="button" disabled={loading} onClick={() => {
        try {localStorage.removeItem(draft.storage_key);} catch {setDraftError("无法清理本地草稿。");}
        setDraft(null);
      }}>放弃草稿</button>
    </section>}
    {draftError && <p className="canvas-alert" role="alert">{draftError}</p>}
    {workflowOpen && <section className="workflow-panel" aria-label="循环接口设置">
      <header><h2>循环接口 · {document.name}</h2><button type="button" onClick={() => setWorkflowOpen(false)}>关闭</button></header>
      {workflowError && <p className="canvas-alert" role="alert">{workflowError}</p>}
      {workflow?.enabled ? <>
        <p className="help">流程版本 {workflow.revision} · 令牌只在创建或轮换时显示。本接口仅允许本机程序调用。</p>
        <p>POST <code>/api/workflows/{workflow.id}/runs</code></p>
        <div className="actions">
          <button type="button" disabled={workflowBusy} onClick={() => workflowAction("refresh")}>更新为当前画布</button>
          <button type="button" disabled={workflowBusy} onClick={() => workflowAction("rotate")}>轮换令牌</button>
          <button type="button" disabled={workflowBusy} onClick={() => workflowAction("revoke")}>停用接口</button>
        </div>
        {workflow.token && <label>新令牌（请立即保存）<input type="password" readOnly value={workflow.token}
          onFocus={event => event.target.select()} /><button type="button" onClick={() => navigator.clipboard?.writeText(workflow.token)}>复制令牌</button></label>}
        <h3>输入字段</h3>
        <div className="workflow-fields">{workflow.inputs.map(field =>
          <p key={field.name}><strong>{field.label}</strong> · <code>{field.name}</code> · {field.kind === "text" ? "文字" : "参考图"}</p>)}</div>
        <p className="help">图片可提交 HTTPS URL 或 PNG/JPEG/WebP 的 data URL；固定提示词不会随每次输入变化。</p>
        <form className="workflow-form" onSubmit={runWorkflowForm}>
          <h3>手动运行</h3>
          <div className="fields">{workflow.inputs.map(field => field.kind === "text" ?
            <label key={field.name}>{field.label}<textarea name={"input_" + field.name} required maxLength={contract?.prompt_limits.text} rows={2} /></label> :
            <label key={field.name}>{field.label}<input name={"input_" + field.name} type="file" required accept="image/png,image/jpeg,image/webp" /></label>)}</div>
          <button type="submit" className="primary" disabled={workflowRunBusy}>{workflowRunBusy ? "流程运行中…" : "运行流程"}</button>
        </form>
        {workflowRun && <div className="workflow-run" aria-live="polite"><strong>{workflowRun.state}</strong>
          {workflowRun.progress && <span> · {workflowRun.progress.completed}/{workflowRun.progress.total}</span>}
          {workflowRun.error && <p role="alert" className="canvas-alert">{workflowRun.error}</p>}
          {workflowRun.result?.map(item => <div key={item.node_id}><strong>{item.kind}</strong>
            {item.text && <pre>{item.text}</pre>}
            {item.media?.map(url => <img key={url} src={url} alt="流程输出" />)}</div>)}</div>}
        <pre>{'Authorization: Bearer <令牌>\nContent-Type: application/json\n\nPOST http://127.0.0.1:48765/api/workflows/' +
          workflow.id + '/runs\n' + workflowExample() + '\n\nGET http://127.0.0.1:48765/api/workflows/' +
          workflow.id + '/runs/{run_id}'}</pre>
      </> : <>
        <p>红色固定提示词会保留，绿色文字和参考图将变成调用字段，蓝色 AI 节点按连线顺序运行。</p>
        <button type="button" className="primary" disabled={workflowBusy} onClick={() => workflowAction("create")}>启用循环接口</button>
      </>}
    </section>}
    {(saveError || loadError || issues.length > 0) && <div role="alert" className="canvas-alert">
      {saveError || loadError || "请检查标有黄色警告的节点。"}
      {issues.map((issue, index) => <button type="button" key={index} className="issue-locate"
        onClick={() => focusNode(issue.node_id)}>定位：{issue.node_title ||
          nodeTitle(nodes.find(node => node.id === issue.node_id) || {data: {}, type: "节点"})}</button>)}
    </div>}
    <div className="canvas-pane" ref={pane}>
      <FloatingWorkbench status={<div className="workbench-run-summary">
        <button type="button" disabled={loading || !!draft} onClick={() => setPanel(panel === "run" ? null : "run")}>
          {executionActive(execution) ? `执行中 · ${execution.progress?.completed ?? 0}/${execution.progress?.total ?? 0}` :
            execution?.state === "stopped" ? "编排已停止 · 后台任务保留" : "运行工作流"}
        </button>
        {executionActive(execution) && <button type="button" disabled={execution.state === "stopping"}
          onClick={stopExecution}>{execution.state === "stopping" ? "停止中…" : "停止后续"}</button>}
      </div>}>
        <CanvasPanels active={panel} close={() => setPanel(null)} document={document} getDocument={getDocument}
          execution={execution}
          nodes={nodes} focusNode={focusNode} locked={locked || saving} onDocument={receiveDocument}
          onExecution={receiveExecution} onPlan={setPlannedIds} editVersion={changes.current} />
      <div className="canvas-tools" role="group" aria-label="添加卡片">
        <h3>编辑</h3>
        <button type="button" disabled={locked || undeletableIds.size > 0 || !historyCount.past} onClick={() => undo()}>撤销</button>
        <button type="button" disabled={locked || undeletableIds.size > 0 || !historyCount.future} onClick={() => undo(true)}>重做</button>
        {Object.entries(cards).map(([type, spec]) =>
          <button key={type} type="button" disabled={!flow || locked} onClick={() => addCard(type)}>
            <span aria-hidden="true">{spec.icon}</span>{spec.title}
          </button>)}
        <button type="button" disabled={locked || !nodes.some(node => node.selected)} onClick={copyNodes}>复制节点</button>
        <button type="button" disabled={locked || !clipboardReady} onClick={pasteNodes}>粘贴</button>
        <button type="button" disabled={locked || !flow || ![...nodes, ...edges].some(item => item.selected)}
          onClick={() => flow.deleteElements({
            nodes: nodes.filter(node => node.selected), edges: edges.filter(edge => edge.selected),
          })}>删除所选</button>
      </div>

    <div className="canvas-navigation">
      <h3>查找与布局</h3>
      <label>查找节点<input value={search} onChange={event => setSearch(event.target.value)} placeholder="名称、说明、分组" /></label>
      <button type="button" disabled={!flow} onClick={() => flow.fitView({duration: 150})}>适应整图</button>
      <button type="button" disabled={!flow || !nodes.some(node => node.selected)} onClick={() =>
        flow.fitView({nodes: nodes.filter(node => node.selected), duration: 150, maxZoom: 1})}>聚焦选中</button>
      <details><summary>布局与分组</summary><div className="panel-controls">
        <button type="button" disabled={locked || !nodes.length} onClick={() => {
          changeEdit({nodes: arrangeNodes(live.current.nodes, live.current.edges)}); flow?.fitView({duration: 150});
        }}>自动排列</button>
        <button type="button" disabled={locked || nodes.filter(node => node.selected).length < 2}
          onClick={() => changeEdit({nodes: alignNodes(live.current.nodes, "left")})}>左对齐</button>
        <button type="button" disabled={locked || nodes.filter(node => node.selected).length < 2}
          onClick={() => changeEdit({nodes: alignNodes(live.current.nodes, "top")})}>顶对齐</button>
        <label className="panel-checkbox"><input type="checkbox" checked={snap} onChange={event => setSnap(event.target.checked)} />网格吸附</label>
        <label>分组名称<input value={groupName} maxLength={80} onChange={event => setGroupName(event.target.value)} /></label>
        <button type="button" disabled={locked || !groupName.trim() || !nodes.some(node => node.selected)} onClick={() => setSelectedGroup(groupName)}>选中节点加入分组</button>
        <button type="button" disabled={locked || !nodes.some(node => node.selected)} onClick={() => setSelectedGroup("")}>取消分组</button>
        {[...new Set(nodes.map(node => node.data.group).filter(Boolean))].map(group => <button type="button" key={group} onClick={() => {
          const grouped = nodes.filter(node => node.data.group === group); flow?.fitView({nodes: grouped, duration: 150, maxZoom: 1});
        }}>分组：{group}</button>)}
      </div></details>
      {search && <div className="canvas-search-results">{nodes.filter(node =>
        [nodeTitle(node), node.data.description, node.data.group].some(value => value?.toLowerCase().includes(search.toLowerCase())))
        .map(node => <button type="button" key={node.id} onClick={() => focusNode(node.id)}>{nodeTitle(node)}</button>)}</div>}
      <p className="help">拖动标题移动节点；Shift 多选；连接点传递输入；Ctrl+Z 撤销。连线可拖动端点改接。</p>
    </div>
        <section className="workbench-section workbench-files" aria-label="工作流管理">
          <h3>工作流</h3>
          <div className="workbench-action-grid">
        <button type="button" disabled={locked} onClick={() => setPanel(panel === "share" ? null : "share")}>导入 / 导出</button>
        <button type="button" disabled={locked} onClick={() => setPanel(panel === "templates" ? null : "templates")}>模板</button>
        <button type="button" disabled={locked || !document.revision} onClick={() => setPanel(panel === "versions" ? null : "versions")}>历史版本</button>
        <button type="button" disabled={locked || saving || !document.revision || workflowBusy} onClick={openWorkflow}>循环接口</button>
          </div>
        </section>
      </FloatingWorkbench>
      <ReactFlow aria-label="工作流画布" colorMode="dark" ariaLabelConfig={controlsLabels}
        nodes={visibleNodes} edges={edges} nodeTypes={nodeTypes} defaultEdgeOptions={edgeOptions}
        defaultViewport={initial.graph.viewport} minZoom={0.1} maxZoom={4}
        multiSelectionKeyCode="Shift"
        deleteKeyCode={locked ? null : ["Backspace", "Delete"]} onInit={setFlow}
        nodesDraggable={!locked} nodesConnectable={!locked}
        edgesReconnectable={!locked} snapToGrid={snap} snapGrid={[20, 20]}
        onBeforeDelete={({nodes: removed, edges: removedEdges}) => ({
          nodes: removed.filter(node => !undeletableIds.has(node.id)),
          edges: removedEdges.filter(edge => !protectedIds.has(edge.source) && !protectedIds.has(edge.target)),
        })}
        onNodeDragStart={() => {history.current.group = null;}}
        onNodeDragStop={() => {history.current.group = null;}}
        isValidConnection={connection => !protectedIds.has(connection.target) && canConnect(connection, live.current.nodes, live.current.edges)}
        onReconnect={(edge, connection) => {
          const remaining = live.current.edges.filter(item => item.id !== edge.id);
          if (!protectedIds.has(edge.source) && !protectedIds.has(edge.target) && !protectedIds.has(connection.target) &&
              canConnect(connection, live.current.nodes, remaining)) changeEdit({edges: reconnectEdge(edge, connection, live.current.edges)});
        }}
        onNodesChange={items => {
          items = items.filter(item => item.type !== "remove" || !undeletableIds.has(item.id));
          const next = applyNodeChanges(items, live.current.nodes);
          if (items.some(item => item.type === "remove" || (item.type === "position" && item.position))) {
            const removed = new Set(items.filter(item => item.type === "remove").map(item => item.id));
            changeEdit({nodes: next, edges: live.current.edges.filter(edge =>
              !removed.has(edge.source) && !removed.has(edge.target))},
              removed.size ? "delete" : "drag");
          } else {
            live.current = {...live.current, nodes: next};
            setNodes(next);
          }
        }}
        onEdgesChange={items => {
          items = items.filter(item => item.type !== "remove" || !live.current.edges.some(edge =>
            edge.id === item.id && (protectedIds.has(edge.source) || protectedIds.has(edge.target))));
          const next = applyEdgeChanges(items, live.current.edges);
          if (items.some(item => item.type === "remove")) changeEdit({edges: next}, "delete");
          else {live.current = {...live.current, edges: next}; setEdges(next);}
        }}
        onConnect={connection => {
          if (protectedIds.has(connection.target)) return;
          changeEdit({edges: addEdge(connection, live.current.edges)});
        }}
        onMoveEnd={(event, next) => {
          const previous = viewport.current;
          if (!event) {
            viewport.current = next;
            live.current = {...live.current, viewport: next};
            return;
          }
          if (previous.x !== next.x || previous.y !== next.y || previous.zoom !== next.zoom) changeEdit({viewport: next}, "viewport");
        }}>
        <Background gap={24} size={1} color="#344251" bgColor="#101721" />
        <Controls position="bottom-left" showInteractive={false} />
        <MiniMap position="bottom-right" nodeColor="#53738e" maskColor="#0d131bb3" pannable zoomable />
      </ReactFlow>
      {!nodes.length && <div className="canvas-empty">
        <p>从左上角添加卡片，拖动连接点来组织工作流。</p>
        <button type="button" disabled={locked} onClick={() => setPanel("templates")}>从示例模板开始</button>
      </div>}
    </div>
  </>;
}

function App() {
  const [current, setCurrent] = useState(null);
  const [list, setList] = useState([]);
  const [loading, setLoading] = useState(false);
  const [serverReady, setServerReady] = useState(false);
  const [error, setError] = useState("");
  const [services, setServices] = useState([]);
  const [contract, setContract] = useState(null);
  const clipboard = useRef(null);

  async function refreshServices() {
    try {
      const state = await request("state");
      if (state.features?.canvas_modes !== true || !state.features?.canvas_execution || !state.features?.canvas_packages || state.canvas_contract?.version !== 1) {
        throw new Error("服务端仍在运行旧版本。请关闭启动窗口，重新运行 start.bat，再刷新画布。");
      }
      setContract(state.canvas_contract);
      setServices(state.nodes.filter(node => node.enabled && node.account_enabled).flatMap(node =>
        Object.entries(node.bindings).map(([model, binding]) => {
          const spec = state.models.find(item => item.id === model);
          return {...spec, node: node.id, model,
            label: [...new Set([node.account_label, binding.label || node.label || binding.endpoint].filter(Boolean))].join(" / ")};
        })));
      setError("");
      setServerReady(true);
    } catch (error) {
      setServerReady(false);
      setError("读取模型服务失败：" + error.message);
    }
  }

  async function open(id, initial = false) {
    setLoading(true);
    setError("");
    try {
      const canvas = id ? await request("canvas?id=" + encodeURIComponent(id)) : newCanvas();
      setCurrent(canvas);
      history.replaceState(null, "", "/canvas" + (id ? "#" + id : ""));
    } catch (error) {
      const draft = id ? readDraft(id) : null;
      if (draft?.revision === 0 && error.status === 404) {
        setCurrent({...newCanvas(), id});
        history.replaceState(null, "", "/canvas#" + id);
      } else {
        setError(error.message);
        if (initial) setCurrent(newCanvas());
      }
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    refreshServices();
    async function init() {
      try {
        const state = await request("state");
        if (state.features?.canvas_modes !== true || !state.features?.canvas_execution || !state.features?.canvas_packages || state.canvas_contract?.version !== 1) {
          throw new Error("服务端仍在运行旧版本。请关闭启动窗口，重新运行 start.bat，再刷新画布。");
        }
        setContract(state.canvas_contract);
        setServerReady(true);
        const saved = await request("canvases");
        setList(saved);
        await open(location.hash.slice(1) || saved[0]?.id, true);
      } catch (error) {
        setServerReady(false);
        setError(error.message);
        setCurrent(newCanvas());
      }
    }
    init();
  }, []);

  if (!current) return <p>正在打开画布…</p>;
  return <Editor key={current.id} initial={current} list={list} open={open}
    loading={loading || !serverReady} loadError={error} services={services} contract={contract} clipboard={clipboard}
    onCopied={saved => {
      setList(existing => [saved, ...existing.filter(item => item.id !== saved.id)]);
      setCurrent(saved);
      history.replaceState(null, "", "/canvas#" + saved.id);
    }}
    onDeleted={id => {
      const remaining = list.filter(item => item.id !== id);
      setList(remaining);
      open(remaining[0]?.id ?? "");
    }}
    refreshServices={refreshServices} onSaved={saved => {
      setList(existing => [saved, ...existing.filter(item => item.id !== saved.id)]);
      history.replaceState(null, "", "/canvas#" + saved.id);
    }} />;
}

createRoot(document.getElementById("canvas-root")).render(<App />);
