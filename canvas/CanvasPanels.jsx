import React, {useEffect, useRef, useState} from "react";

const runningStates = new Set(["queued", "running", "stopping"]);
const stateLabels = {queued: "排队中", running: "执行中", stopping: "正在停止后续执行", stopped: "已停止",
  done: "已完成", failed: "失败", unknown: "受理待确认", cancelled: "已取消"};
const actions = {run: "将运行", reuse: "复用结果", pending: "等待上游", error: "需修正"};

function recoveryHint(message) {
  if (/受理|待确认|unknown/.test(message)) return "先核对任务记录及供应商受理情况，再继续；不要重复提交。";
  if (/401|403|凭据|权限|令牌|API.?Key/i.test(message)) return "检查供应商凭据是否有效，以及该模型的调用权限。";
  if (/余额|额度|quota|credit|payment|402/i.test(message)) return "检查供应商余额与额度，补足后再恢复。";
  if (/网络|连接|超时|timeout|离线|503|502|504/i.test(message)) return "检查本地服务和网络；若提交结果未知，先核对任务记录。";
  if (/下载|文件|素材|不存在/.test(message)) return "检查素材或输出文件是否存在，下载失败可到任务记录重试下载。";
  return "按提示修正节点配置或输入，再检查运行计划。";
}

export async function canvasApi(path, data) {
  const response = await fetch("/api/" + path, {method: "POST",
    headers: {"Content-Type": "application/json", "X-Cadence": "1"}, body: JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error || "操作失败");
    error.status = response.status;
    error.issues = result.issues || [];
    throw error;
  }
  return result;
}

function downloadPackage(result) {
  const bytes = Uint8Array.from(atob(result.package), char => char.charCodeAt(0));
  const url = URL.createObjectURL(new Blob([bytes], {type: "application/zip"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = result.filename || "workflow.zip";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function packageData(file) {
  if (file.size > 100 * 1024 * 1024) throw new Error("工作流包最大 100 MiB");
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1]);
    reader.onerror = () => reject(new Error("无法读取工作流包"));
    reader.readAsDataURL(file);
  });
}

export function CanvasPanels({active, close, document, getDocument, nodes, focusNode, locked, execution,
  onDocument, onExecution, onPlan, editVersion, templatesRequested}) {
  const [busy, setBusy] = useState(false), [error, setError] = useState("");
  const [scope, setScope] = useState("all"), [target, setTarget] = useState("");
  const [reuse, setReuse] = useState(true), [plan, setPlan] = useState(null), [run, setRun] = useState(null);
  const [includeAssets, setIncludeAssets] = useState(true), [encoded, setEncoded] = useState("");
  const [inspection, setInspection] = useState(null), [mapping, setMapping] = useState({});
  const [templates, setTemplates] = useState([]), [description, setDescription] = useState("");
  const [versions, setVersions] = useState([]), [version, setVersion] = useState(null);
  const [versionLimit, setVersionLimit] = useState(30);
  const runIdentity = useRef(null);
  const pendingStart = useRef(null);
  const resumeIdentity = useRef(null);
  const [statusUnknown, setStatusUnknown] = useState(false);
  const errorBox = useRef(null);
  const statusEpoch = useRef(0);
  const observedExecution = useRef(execution);
  observedExecution.current = execution;
  const activeRun = !!run && runningStates.has(run.state);

  function updateRun(value) {
    const previous = observedExecution.current;
    if (previous?.run_id === value?.run_id && previous?.state === "stopped" && runningStates.has(value.state) &&
        (!value.updated || value.updated <= previous.updated)) return;
    statusEpoch.current += 1;
    setRun(value);
    onExecution(value);
  }

  async function perform(action) {
    setBusy(true); setError("");
    try {return await action();} catch (failure) {setError(failure.message); return null;}
    finally {setBusy(false);}
  }

  useEffect(() => {setPlan(null); onPlan([]);}, [editVersion, scope, target, reuse]);
  useEffect(() => {if (error) errorBox.current?.focus();}, [error]);
  useEffect(() => {
    let cancelled = false;
    if (document.revision) {
      onExecution({state: "checking"});
      canvasApi("canvas-execution", {id: document.id}).then(value => {
        if (cancelled) return;
        if (value.state === "idle") onExecution(null);
        else if (value.canvas_id === document.id) {
          if (runningStates.has(value.state) || value.state === "unknown") updateRun({...value, hydrated: true});
          else {setRun(value); onExecution(null);}
        } else throw new Error("运行记录与当前画布不匹配");
      }).catch(failure => {
        if (!cancelled) {setError(failure.message); setStatusUnknown(true); onExecution({state: "unconfirmed"});}
      });
    }
    return () => {cancelled = true;};
  }, [document.id]);
  useEffect(() => {
    if (!activeRun) return;
    let cancelled = false;
    const poll = async () => {
      const epoch = statusEpoch.current;
      try {
        const value = await canvasApi("canvas-execution", {run_id: run.run_id});
        if (!cancelled && epoch === statusEpoch.current) updateRun(value);
      } catch (failure) {if (!cancelled) setError(failure.message);}
    };
    const timer = setInterval(poll, 1500);
    return () => {cancelled = true; clearInterval(timer);};
  }, [run?.run_id, activeRun]);
  useEffect(() => {
    if (active === "templates") perform(async () => setTemplates((await canvasApi("canvas-templates", {})).items));
    if (active === "versions" && document.revision) perform(async () => {
      const result = await canvasApi("canvas-versions", {id: document.id});
      setVersions(result.items); setVersionLimit(result.limit ?? 30); setVersion(null);
    });
  }, [active, templatesRequested]);

  function executionPayload() {
    const selected = target || nodes.find(node => node.selected && node.data.mode === "generate")?.id ||
      nodes.find(node => node.data.mode === "generate")?.id;
    return {...getDocument(), scope, card_id: selected, reuse};
  }

  async function prepare() {
    const result = await perform(() => canvasApi("canvas-plan", executionPayload()));
    if (result) {setPlan(result); onPlan(result.node_ids || []); runIdentity.current = crypto.randomUUID();}
  }

  async function start() {
    if (!plan?.can_run && !pendingStart.current) return;
    const payload = pendingStart.current || {...executionPayload(),
      request_id: runIdentity.current || (runIdentity.current = crypto.randomUUID())};
    pendingStart.current = payload;
    onExecution({state: "starting"});
    setBusy(true); setError("");
    try {
      const result = await canvasApi("canvas-execute", payload);
      pendingStart.current = null; setPlan(null); updateRun(result);
    } catch (failure) {
      setError(failure.message);
      if (failure.status) {pendingStart.current = null; onExecution(null);}
      else onExecution({state: "unconfirmed"});
    } finally {setBusy(false);}
  }

  async function resume() {
    setBusy(true); setError("");
    onExecution({...run, state: "starting"});
    try {
      const payload = resumeIdentity.current || (resumeIdentity.current = {run_id: run.run_id,
        request_id: crypto.randomUUID(), graph: getDocument().graph});
      const result = await canvasApi("canvas-resume", payload);
      resumeIdentity.current = null;
      updateRun(result);
    } catch (failure) {
      setError(failure.message);
      if (failure.status) {resumeIdentity.current = null; onExecution(run);}
      else onExecution({...run, state: "unconfirmed"});
    } finally {setBusy(false);}
  }

  async function checkStatus() {
    const result = await perform(() => canvasApi("canvas-execution", {id: document.id}));
    if (!result) return;
    setStatusUnknown(false);
    if (result.state === "idle") onExecution(null);
    else if (result.canvas_id === document.id) {
      if (runningStates.has(result.state) || result.state === "unknown") updateRun({...result, hydrated: true});
      else {setRun(result); onExecution(null);}
    }
  }

  if (!active && statusUnknown) return <div className="canvas-run-summary" role="alert">
    尚未确认画布运行状态。<button type="button" disabled={busy} onClick={checkStatus}>重新核对运行状态</button></div>;
  if (!active) return null;

  const title = {run: "运行工作流", share: "导入与导出", templates: "工作流模板", versions: "历史版本"}[active];
  return <section className="canvas-work-panel" aria-label={title}>
    <header><h2>{title}</h2><button type="button" onClick={close}>关闭</button></header>
    {error && <div role="alert" tabIndex={-1} ref={errorBox} className="canvas-alert"><p>{error}</p>
      <p className="help">{recoveryHint(error)}</p></div>}
    {statusUnknown && <button type="button" disabled={busy} onClick={checkStatus}>重新核对运行状态</button>}
    {active === "run" && <>
      {activeRun && <p className="help">工作流正在执行。可运行无关的独立节点，或停止后续后开始新一批工作流。</p>}
      <div className="panel-controls">
        <label>运行范围<select value={scope} disabled={busy || activeRun} onChange={event => setScope(event.target.value)}>
          <option value="all">运行整图</option><option value="current">仅当前节点</option>
          <option value="until">运行到此处</option><option value="from">从此处继续</option>
        </select></label>
        {scope !== "all" && <label>目标节点<select value={target} disabled={busy || activeRun} onChange={event => setTarget(event.target.value)}>
          <option value="">当前选中的节点</option>{nodes.filter(node => node.data.mode === "generate").map(node =>
            <option key={node.id} value={node.id}>{node.data.title || node.type + " · " + node.id.slice(0, 6)}</option>)}
        </select></label>}
        <label className="panel-checkbox"><input type="checkbox" checked={reuse} disabled={busy || activeRun}
          onChange={event => setReuse(event.target.checked)} />复用未过期的已完成结果</label>
        <button type="button" disabled={busy || activeRun || locked || !nodes.length} onClick={prepare}>检查运行计划</button>
        <button type="button" className="primary" disabled={busy || activeRun || (!pendingStart.current && (locked || !plan?.can_run))}
          onClick={start}>{pendingStart.current ? "核对本次运行" : "确认运行"}</button>
      </div>
      {plan && <details className="workbench-plan"><summary>查看计划 · {plan.nodes.length} 个节点</summary>
        <p className="help">计划会保留已有结果。模型调用可能收费，请核对以下范围和费用后运行。</p>
        <div className="plan-nodes">{plan.nodes.map(node => <button type="button" key={node.id} onClick={() => focusNode(node.id)}>
          {node.title} · {actions[node.action] || node.action}{node.reason ? " · " + node.reason : ""}</button>)}</div>
        {(plan.errors ?? []).map((item, index) => <p key={index} className="card-error">
          <button type="button" onClick={() => focusNode(item.node_id)}>定位节点</button> {item.message}</p>)}
        <p>{(plan.estimates ?? []).map(item => `${item.amount} ${item.currency}`).join(" + ") || "暂无已知费用"}
          {plan.unknown_cost ? " · 部分费用未知" : ""}</p>
      </details>}
      {run && <div className="execution-status" aria-live="polite">
        <p><strong>{stateLabels[run.state] || run.state}</strong> · {run.progress?.completed ?? 0}/{run.progress?.total ?? 0}
          {run.elapsed_seconds != null && ` · ${Math.round(run.elapsed_seconds)} 秒`}</p>
        {run.current_node && <button type="button" onClick={() => focusNode(run.current_node)}>定位当前节点</button>}
        {run.error && <><p className="card-error">{run.error}</p><p className="help">{recoveryHint(run.error)}
          <a href="/#history" target="_blank" rel="noopener noreferrer">查看任务记录</a></p></>}
        <div className="panel-controls">
          {activeRun && <button type="button" disabled={busy || run.state === "stopping"} onClick={() => perform(async () =>
            updateRun(await canvasApi("canvas-stop", {run_id: run.run_id})))}>停止后续执行</button>}
          {["failed", "stopped", "cancelled", "unknown"].includes(run.state) && <button type="button"
            disabled={busy || (locked && !resumeIdentity.current)} onClick={resume}>
            {resumeIdentity.current ? "核对本次恢复" : run.state === "unknown" ? "核对后继续" : "从中断处恢复"}</button>}
        </div>
        <p className="help">停止后续会结束工作流编排；已提交任务继续在后台执行，结果会显示在原节点和任务记录中，不会自动重发。</p>
      </div>}
    </>}
    {active === "share" && <>
      <div className="panel-controls"><label className="panel-checkbox"><input type="checkbox" checked={includeAssets}
        onChange={event => setIncludeAssets(event.target.checked)} />包含参考素材</label>
        <button type="button" disabled={busy || locked} onClick={() => perform(async () =>
          downloadPackage(await canvasApi("canvas-export", {...getDocument(), include_assets: includeAssets})))}>导出 ZIP</button>
        <label>导入工作流包<input type="file" accept=".zip,application/zip" disabled={busy || locked}
          onChange={event => {
            const file = event.target.files[0]; event.target.value = "";
            if (file) perform(async () => {const value = await packageData(file); const result = await canvasApi("canvas-package-inspect", {package: value});
              setEncoded(value); setInspection(result); setMapping({});});
          }} /></label>
      </div>
      <p className="help">导出包含提示词与可选素材，请确认可以分享；不包含密钥、账号、运行记录或本机任务。导入创建新画布。</p>
      {inspection && <>
        <h3>{inspection.name} · {inspection.node_count} 个节点</h3>
        <p>{inspection.description}</p>
        <p>{inspection.assets?.length ?? 0} 份素材</p>
        {inspection.assets?.length > 0 && <ul>{inspection.assets.map((asset, index) =>
          <li key={asset.path || index}>{asset.name || asset.path} · {asset.kind} · {(asset.size / 1024).toFixed(1)} KiB</li>)}</ul>}
        {(inspection.warnings ?? []).map((warning, index) => <p className="help" key={index}>{warning}</p>)}
        {(inspection.requirements ?? []).map(item => <label key={item.id}>{item.title || item.kind} · {item.binding_model || item.model}
          <select value={mapping[item.id] || ""} onChange={event => setMapping({...mapping, [item.id]: event.target.value})}>
            <option value="">导入后配置</option>{item.candidates.map(candidate =>
              <option key={candidate.node} value={candidate.node}>{candidate.label}</option>)}
          </select></label>)}
        <button type="button" className="primary" disabled={busy || locked} onClick={() => perform(async () =>
          onDocument(await canvasApi("canvas-package-import", {package: encoded, mappings: mapping})))}>导入为新画布</button>
      </>}
    </>}
    {active === "templates" && <>
      <div className="panel-controls"><label>当前工作流说明<input value={description} maxLength={2000}
        placeholder="用途、需要填写的输入及预期结果" onChange={event => setDescription(event.target.value)} /></label>
        <button type="button" disabled={busy || locked || !nodes.length} onClick={() => perform(async () => {
          await canvasApi("canvas-template-save", {...getDocument(), description});
          setTemplates((await canvasApi("canvas-templates", {})).items);
        })}>保存为我的模板</button></div>
      <div className="template-list">{templates.map(item => <article key={item.id}>
        <h3>{item.name} <small>{item.source === "builtin" ? "内置" : "我的模板"}</small></h3><p>{item.description}</p>
        {item.inputs?.length > 0 && <p className="help">输入：{item.inputs.map(input => input.label || input.name).join("、")}</p>}
        <button type="button" disabled={busy || locked} onClick={() => perform(async () =>
          onDocument(await canvasApi("canvas-template-create", {template_id: item.id})))}>从模板创建</button>
      </article>)}</div>
      <p className="help">模板实例独立保存。创建后选择自己的模型连接，确认输入再运行；不会自动调用模型。</p>
    </>}
    {active === "versions" && <>
      {!document.revision && <p>先保存画布，再查看历史版本。</p>}
      <div className="panel-controls"><label>保留版本数<input type="number" min={1} max={100}
        value={versionLimit} onChange={event => setVersionLimit(Number(event.target.value))} /></label>
        <button type="button" disabled={busy || locked || !Number.isInteger(versionLimit) || versionLimit < 1 || versionLimit > 100}
          onClick={() => {
            if (window.confirm("更新保留数量会清理超出数量的旧版本，继续吗？")) perform(async () => {
              await canvasApi("canvas-version-limit", {limit: versionLimit});
              setVersions((await canvasApi("canvas-versions", {id: document.id})).items);
            });
          }}>保存保留数量</button></div>
      <div className="version-list">{versions.map(item => <button type="button" key={item.version} disabled={busy}
        onClick={() => perform(async () => setVersion(await canvasApi("canvas-versions", {id: document.id, version: item.version})))}>
        版本 {item.version} · {item.name} · {new Date(item.created).toLocaleString()} · {item.node_count} 节点
      </button>)}</div>
      {version && <>
        <p>版本 {version.version}：新增 {version.diff?.added_nodes?.length ?? version.diff?.added_nodes ?? 0} 个节点，
          删除 {version.diff?.removed_nodes?.length ?? version.diff?.removed_nodes ?? 0} 个节点，
          修改 {version.diff?.changed_nodes?.length ?? version.diff?.changed_nodes ?? 0} 个节点。
          {version.diff?.edges_changed ? "连线有变化。" : ""}{version.diff?.name_changed ? "名称有变化。" : ""}</p>
        <details><summary>查看版本内容：{version.name}</summary><pre>{JSON.stringify(version.graph, null, 2)}</pre></details>
        <button type="button" disabled={busy || locked} onClick={() => {
          if (window.confirm("恢复此版本？恢复前会保留当前服务器版本；当前未保存编辑将被替换。")) perform(async () =>
            onDocument(await canvasApi("canvas-restore", {id: document.id, revision: document.revision, version: version.version})));
        }}>恢复此版本</button>
      </>}
    </>}
  </section>;
}
