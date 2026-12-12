import React, {useEffect, useRef, useState} from "react";
import {createPortal} from "react-dom";
import {Handle, Position, useReactFlow} from "@xyflow/react";
import {api, MediaPreview, NodeHistory, TextResult} from "./media.jsx";
import {NodeWarning} from "./NodeWarning.jsx";
import {taskPending} from "./execution.js";

export const cards = {
  text: {title: "文本", icon: "T"},
  image: {title: "图片", icon: "▧", accept: ".jpg,.jpeg,.png,.gif,.webp,.heic,.heif,.avif"},
  video: {title: "视频", icon: "▷", accept: ".mp4,.m4v,.mov,.webm,.3gp"},
};

async function request(path, options) {
  const response = await fetch("/api/" + path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

function useTask(taskId, refresh) {
  const [task, setTask] = useState(null);
  const [error, setError] = useState("");
  useEffect(() => {
    setTask(null);
    setError("");
    if (!taskId) return;
    let active = true;
    let timer;
    const controller = new AbortController();
    async function poll() {
      try {
        const next = await request("task?id=" + encodeURIComponent(taskId), {signal: controller.signal});
        if (!active) return;
        setTask({requestTaskId: taskId, value: next});
        setError("");
        if (next.state === "done") return;
      } catch (error) {
        if (!active) return;
        setError("读取任务失败：" + error.message);
      }
      timer = setTimeout(poll, 2000);
    }
    poll();
    return () => {active = false; clearTimeout(timer); controller.abort();};
  }, [taskId, refresh]);
  return [task && task.requestTaskId === taskId ? task.value : null, error];
}

function InputPreview({preview}) {
  const result = preview?.result;
  if (preview?.error) return <p className="card-error" role="alert">{preview.error}</p>;
  if (!result) return null;
  const roles = {reference_image: "人物形象参考", first_frame: "首帧", last_frame: "尾帧"};
  return <section className="input-preview nodrag nopan" aria-label="提交内容预览">
    <p className="help">{result.model} · {result.provider} · {result.characters} / {result.limit} 字符</p>
    {result.system && <label>系统指令<textarea className="nowheel" readOnly rows={3} value={result.system} /></label>}
    <label>最终拼接提示词<textarea className="nowheel" readOnly rows={6} value={result.prompt} /></label>
    {result.references.length > 0 && <ol>{result.references.map((reference, index) =>
      <li key={index}>{reference.name || (reference.kind === "image" ? "图片" : "视频") + " " + (index + 1)}
        {reference.role && " · " + roles[reference.role]}</li>)}</ol>}
    <details><summary>模型参数</summary><pre>{JSON.stringify(result.params, null, 2)}</pre></details>
    {result.template_note && <p className="help">{result.template_note}</p>}
  </section>;
}

function TextEditor({label, value, limit, locked, onChange, onClose}) {
  const dialog = useRef(null);
  const editor = useRef(null);
  const [query, setQuery] = useState("");
  const [replacement, setReplacement] = useState("");
  const [notice, setNotice] = useState("");
  const matches = query ? value.split(query).length - 1 : 0;

  useEffect(() => {
    const previous = document.activeElement;
    const element = dialog.current;
    element.showModal();
    editor.current.focus();
    return () => {element.close(); previous?.focus();};
  }, []);

  function findNext() {
    if (!query) return;
    const start = value.indexOf(query, editor.current.selectionEnd);
    const index = start === -1 ? value.indexOf(query) : start;
    if (index === -1) {setNotice("未找到匹配内容"); return;}
    editor.current.focus();
    editor.current.setSelectionRange(index, index + query.length);
    setNotice("");
  }

  function replace(all) {
    if (!query || locked || !matches) return;
    const {selectionStart, selectionEnd} = editor.current;
    const index = value.slice(selectionStart, selectionEnd) === query ? selectionStart : value.indexOf(query);
    const next = all ? value.split(query).join(replacement) :
      value.slice(0, index) + replacement + value.slice(index + query.length);
    if (limit && next.length > limit) {setNotice("替换后超出字符上限，内容未修改"); return;}
    onChange(next);
    setNotice(all ? `已替换 ${matches} 处` : "已替换 1 处");
    if (!all) requestAnimationFrame(() => {
      editor.current?.focus();
      editor.current?.setSelectionRange(index + replacement.length, index + replacement.length);
    });
  }

  return createPortal(<dialog ref={dialog} className="canvas-text-editor nodrag nopan"
    aria-labelledby="canvas-text-editor-title" onCancel={event => {event.preventDefault(); onClose();}}
    onKeyDown={event => event.stopPropagation()}>
    <header><h2 id="canvas-text-editor-title">{label}</h2>
      <button type="button" onClick={onClose}>完成</button></header>
    <div className="text-editor-search">
      <label>查找<input value={query} onChange={event => {setQuery(event.target.value); setNotice("");}} /></label>
      <button type="button" disabled={!query} onClick={findNext}>下一处</button>
      <label>替换为<input value={replacement} disabled={locked} onChange={event => setReplacement(event.target.value)} /></label>
      <button type="button" disabled={!matches || locked} onClick={() => replace(false)}>替换</button>
      <button type="button" disabled={!matches || locked} onClick={() => replace(true)}>全部替换</button>
    </div>
    <textarea ref={editor} className="nowheel" aria-label={label + "大编辑器"} value={value} maxLength={limit}
      readOnly={locked} onChange={event => {onChange(event.target.value); setNotice("");}} />
    <footer><span>{value.length}{limit ? ` / ${limit}` : ""} 字符 · 修改即时保留</span>
      <span role="status">{notice || (query ? `找到 ${matches} 处` : "")}</span></footer>
  </dialog>, document.body);
}

export function Card({id, type, data}) {
  const flow = useReactFlow();
  const article = useRef(null);
  const spec = cards[type];
  const mode = data.mode ?? "input";
  const generate = mode === "generate";
  const imageMode = data.image_mode ?? "reference";
  const framePair = type === "image" && imageMode === "first_last_frame";
  const contract = data.contract;
  const [taskRefresh, setTaskRefresh] = useState(0);
  const [confirming, setConfirming] = useState(false);
  const [task, taskError] = useTask(data.task_id, taskRefresh);
  useEffect(() => {if (task) data.taskState?.(id, data.task_id, task);}, [id, data.task_id, task?.id, task?.state]);
  const [uploadError, setUploadError] = useState("");
  const [editingField, setEditingField] = useState(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [recoveryMessage, setRecoveryMessage] = useState("");
  const services = (data.services ?? []).filter(service => service.kind === type);
  const selected = services.find(service => service.node === data.node && service.model === data.model) ??
    (!data.model ? services.find(service => service.node === data.node) : null);
  const busy = taskPending(data.task_id, task && {task_id: data.task_id, state: task.state}, contract?.task_finished);
  const locked = data.locked || busy;
  const stale = data.stale || (task?.state === "done" && data.result_revision && data.preview?.result &&
    data.result_revision !== data.preview.result.input_revision);
  const status = data.executionStatus || (data.running ? contract?.editor_labels.submitting : stale ? contract?.editor_labels.stale :
    task ? contract?.task_labels[task.state] ?? task.state : data.task_id ? "读取任务…" :
      !selected ? contract?.editor_labels.unconfigured : "未运行");

  function update(fields) {
    data.update(id, fields);
  }

  async function useResult(taskId, index) {
    const fields = await api("canvas-result-input", {task_id: taskId, index});
    update({...fields, mode: "input", task_id: "", result_revision: "", url: undefined,
      ...(type === "image" ? {image_mode: "reference", end_file: undefined, end_name: undefined, end_url: undefined} : {})});
    setHistoryOpen(false);
  }

  function removeMedia(prefix) {
    update({[prefix + "file"]: undefined, [prefix + "name"]: undefined, [prefix + "url"]: undefined});
  }

  async function recoverTask(action) {
    try {
      await api("task", {id: data.task_id, action});
      setRecoveryMessage(action === "download" ? "已重新排队下载，不会重新生成。" : "已恢复查询，不会重新生成。");
    } catch (error) {setRecoveryMessage(error.message);}
  }

  async function acknowledgeTask() {
    if (!task || confirming || !window.confirm("确认已人工核对这次请求，并允许重新运行？\n旧请求可能已被服务商受理，确认不会取消旧请求；再次点击运行将重新提交，可能重复生成或收费。本次确认不会自动生成。")) return;
    setConfirming(true);
    setRecoveryMessage("");
    try {
      await api("task", {id: task.id, action: "acknowledge"});
      setTaskRefresh(value => value + 1);
      setRecoveryMessage("已记录人工确认，正在刷新任务状态；刷新完成后可手动运行当前节点。");
    } catch (error) {setRecoveryMessage(error.message);}
    finally {setConfirming(false);}
  }

  async function upload(event, prefix = "") {
    const file = event.target.files[0];
    event.target.value = "";
    if (!file) return;
    data.uploadStarted();
    setUploadError("");
    try {
      const extension = file.name.split(".").at(-1).toLowerCase();
      if (!spec.accept.split(",").includes("." + extension)) throw new Error("请选择支持的" + spec.title + "文件");
      const result = await request("reference?ext=" + encodeURIComponent(extension), {
        method: "POST", headers: {"X-Cadence": "1"}, body: file,
      });
      update({[prefix + "file"]: result.file, [prefix + "name"]: file.name, [prefix + "url"]: undefined});
    } catch (error) {
      setUploadError(error.message);
    } finally {
      data.uploadFinished();
    }
  }

  const roleClass = generate ? "role-ai" : type === "text" && data.role === "fixed" ? "role-fixed" :
    mode === "input" ? "role-input" : "";
  const textLabel = generate ? "提示词" : type === "text" ? "文本内容" : "素材备注";
  const textLimit = contract?.prompt_limits[generate ? type : "text"];
  const issues = data.issues || [];
  function locateIssue(field) {
    const control = article.current?.querySelector(`[data-field="${field}"]`) || article.current?.querySelector("input,textarea,select");
    if (!control) return;
    for (let parent = control.parentElement; parent && parent !== article.current; parent = parent.parentElement) {
      if (parent.tagName === "DETAILS") parent.open = true;
    }
    control.focus({preventScroll: true});
    control.scrollIntoView({block: "nearest", inline: "nearest"});
  }
  return <article ref={article} className={"canvas-card " + roleClass + (generate ? " generation-card" : "") + (stale ? " result-stale" : "")}>
    <Handle type="target" position={Position.Left} aria-label="输入连接点" />
    <div className="card-title" title={data.description || undefined}><span aria-hidden="true">{spec.icon}</span>
      <span className="card-name">{data.title || spec.title}</span>
      <NodeWarning title={data.title || data.input_label || spec.title} issues={issues} onLocate={locateIssue} />
      <button type="button" className="card-delete nodrag nopan" disabled={data.deleteLocked || busy}
        aria-label={"删除" + spec.title + "节点"} onClick={event => {
          event.stopPropagation();
          flow.deleteElements({nodes: [{id}]});
        }}>删除</button>
    </div>
    <div className="card-content">
      {data.group && <p className="node-group">分组：{data.group}</p>}
      <details className="node-description nodrag nopan"><summary>名称与说明</summary>
        <label>节点名称<input data-field="title" value={data.title ?? ""} maxLength={80} disabled={data.locked}
          placeholder={spec.title} onChange={event => update({title: event.target.value})} /></label>
        <label>节点说明<textarea data-field="description" className="nowheel" value={data.description ?? ""} maxLength={2000}
          rows={2} disabled={data.locked} placeholder="说明该节点的作用…"
          onChange={event => update({description: event.target.value})} /></label>
      </details>
      <div className="card-modes nodrag nopan" role="group" aria-label={spec.title + "模式"}>
        <button type="button" aria-pressed={!generate} disabled={locked} onClick={() => update({mode: "input"})}>
          {type === "text" ? "手动输入" : "导入素材"}</button>
        <button type="button" aria-pressed={generate} disabled={locked} onClick={() => update({mode: "generate"})}>AI 生成</button>
      </div>
      {!generate && <>
        {type === "image" && <label>图片模式<select data-field="image_mode" className="nodrag nopan" disabled={locked}
          value={imageMode} aria-describedby={id + "-image-help"}
          onChange={event => update({image_mode: event.target.value})}>
          <option value="reference">人物形象参考</option>
          <option value="first_frame">首帧</option>
          <option value="first_last_frame">首尾帧</option>
        </select></label>}
        {type === "image" && <p className="help" id={id + "-image-help"}>{imageMode === "reference" ?
          "仅参考人物身份与外观，不固定首帧构图。" : framePair ?
          "分别上传首帧和尾帧，约束视频的开始与结束画面。" : "将上传图片作为视频的第一帧。"}</p>}
        {type === "text" && <label>文本用途<select className="nodrag nopan" disabled={locked}
          value={data.role ?? "input"} onChange={event => update({role: event.target.value})}>
          <option value="fixed">固定提示词</option><option value="input">用户输入</option>
        </select></label>}
        {(type !== "text" || data.role !== "fixed") && <>
          <label>表单字段名<input data-field="input_name" aria-invalid={issues.some(item => item.field === "input_name") || undefined}
            className="nodrag nopan" type="text" pattern="[a-z][a-z0-9_]{0,39}"
            maxLength={40} required disabled={locked} value={data.input_name ?? "input_" + id.slice(0, 8)}
            placeholder="例如 product_name" onChange={event => update({input_name: event.target.value})} /></label>
          <label>表单显示名称<input data-field="input_label" aria-invalid={issues.some(item => item.field === "input_label") || undefined}
            className="nodrag nopan" type="text" maxLength={80} required disabled={locked}
            value={data.input_label ?? data.input_name ?? "input_" + id.slice(0, 8)} placeholder="例如 商品名称"
            onChange={event => update({input_label: event.target.value})} /></label>
        </>}
      </>}
      {generate ? <>
        {!!data.inputSources?.length && <details className="nodrag nopan input-order"><summary>输入顺序（{data.inputSources.length}）</summary>
          <ol>{data.inputSources.map((source, index) => <li key={source.id}>
            <span>{source.title} · {source.kind}</span>
            <button type="button" disabled={locked || index === 0} aria-label={"上移输入 " + source.title}
              onClick={() => {
                const order = data.inputSources.map(item => item.id);
                [order[index - 1], order[index]] = [order[index], order[index - 1]];
                update({input_order: order});
              }}>↑</button>
            <button type="button" disabled={locked || index === data.inputSources.length - 1} aria-label={"下移输入 " + source.title}
              onClick={() => {
                const order = data.inputSources.map(item => item.id);
                [order[index + 1], order[index]] = [order[index], order[index + 1]];
                update({input_order: order});
              }}>↓</button>
          </li>)}</ol>
          <p className="help">上游按此顺序拼接，再追加当前提示词和图片用途。</p>
        </details>}
        {stale && <p className="stale-notice">输入或上游已变化，当前展示的是旧结果。重新运行前请检查输入。</p>}
        <label>供应商模型<select data-field="model" className="nodrag nopan" disabled={locked}
          value={selected ? selected.node + ":" + selected.model : ""} onChange={event => {
            const service = services.find(service => service.node + ":" + service.model === event.target.value);
            update({node: service?.node ?? "", model: service?.model ?? "", params: {}});
          }}>
          <option value="">选择已配置的{spec.title}模型</option>
          {services.map(service => <option key={service.node + ":" + service.model} value={service.node + ":" + service.model}>
            {service.label}
          </option>)}
        </select></label>
        <div className="language-links nodrag nopan">
          <a href="/#accounts" target="_blank" rel="noopener noreferrer">管理供应商</a>
          <button type="button" disabled={data.locked} onClick={data.refreshServices}>刷新列表</button>
        </div>
        {selected && Object.keys(selected.fields).length > 0 && <div className="generation-params">
          {Object.entries(selected.fields).map(([key, field]) => <label key={key}>{field.label}
            <select className="nodrag nopan" disabled={locked} value={JSON.stringify(data.params?.[key] ?? field.default)}
              onChange={event => update({params: {...data.params, [key]: JSON.parse(event.target.value)}})}>
              {!field.options.includes(data.params?.[key] ?? field.default) &&
                <option disabled value={JSON.stringify(data.params?.[key])}>
                  原值 {String(data.params?.[key])}（已不支持，请重选）
                </option>}
              {field.options.map(value => <option key={JSON.stringify(value)} value={JSON.stringify(value)}>
                {field.option_labels?.[String(value)] ?? String(value ?? "自动")}
              </option>)}
            </select>
          </label>)}
        </div>}
        {selected?.params_help && <p className="help">{selected.params_help}</p>}
        {type === "text" && <details><summary>系统提示词</summary>
          <textarea data-field="system" className="nodrag nopan nowheel" aria-label="系统提示词" rows={2} maxLength={contract?.prompt_limits.text}
            disabled={locked} value={data.system ?? ""} onChange={event => update({system: event.target.value})} />
          <div className="text-editor-actions nodrag nopan"><span>{(data.system ?? "").length} / {contract?.prompt_limits.text} 字符</span>
            <button type="button" disabled={locked} onClick={() => setEditingField("system")}>展开编辑</button></div>
        </details>}
        <label>提示词<textarea data-field="text" className="nodrag nopan nowheel" aria-label="提示词" rows={3} maxLength={contract?.prompt_limits[type]}
          disabled={locked} value={data.text} placeholder="填写要求，或连接上游文本节点…"
          onChange={event => update({text: event.target.value})} /></label>
        <div className="text-editor-actions nodrag nopan"><span>{data.text.length} / {textLimit} 字符</span>
          <button type="button" disabled={locked} onClick={() => setEditingField("text")}>展开编辑</button></div>
        <p className="help">{data.inputCount ? data.inputCount + " 个直接上游将作为输入。" : "可连接上游文本和参考素材。"}
          只运行当前节点，上游生成须先完成。</p>
        {type === "text" && <p className="help">可连接图片、视频和文字进行分析；实际支持的素材类型取决于所选模型与服务接口。</p>}
        <button type="button" className="nodrag nopan" disabled={data.locked || data.preview?.busy}
          onClick={() => data.previewInput(id)}>{data.preview?.busy ? "正在检查输入…" : "预览输入"}</button>
        <InputPreview preview={data.preview} />
        <div className="language-actions nodrag nopan">
          <button type="button" className="primary"
            disabled={!data.canRun || (!data.checking && (busy || !selected || (!data.text.trim() && !data.inputCount)))}
            onClick={() => data.run(id)}>{data.checking ? "核对本次运行" : "运行节点"}</button>
          {task?.state === "unknown" ? <button type="button" disabled={confirming || data.locked}
            onClick={acknowledgeTask}>{confirming ? "正在确认…" : "受理待确认"}</button> : <span role="status">{status}</span>}
        </div>
        {taskError && <p className="card-error" role="alert">{taskError}</p>}
        {task?.error && <p className="card-error" role="alert">{task.error}</p>}
        {task?.state === "download_failed" && <button className="nodrag nopan" type="button" disabled={data.locked}
          onClick={() => recoverTask("download")}>重试下载（不重新生成）</button>}
        {task?.state === "poll_failed" && <button className="nodrag nopan" type="button" disabled={data.locked}
          onClick={() => recoverTask("poll")}>恢复查询（不重新生成）</button>}
        {recoveryMessage && <p role="status" className="help">{recoveryMessage}</p>}
        {task?.state === "unknown" && <p className="help">核对服务商受理及扣费后，可点击“受理待确认”解除本地保护，再手动运行。</p>}
        {type === "text" && task?.remote?.text && <>
          <label>生成结果<textarea className="nodrag nopan nowheel language-output" readOnly rows={6} value={task.remote.text} /></label>
          <TextResult text={task.remote.text} />
          <p className="help">{task.remote.model} · Token：{task.remote.usage?.total_tokens ?? "未提供"}</p>
          {task.remote.finish_reason === "length" && <p className="help">回答达到长度限制，可能不完整。</p>}
        </>}
        {type !== "text" && task?.state === "done" && (task.outputs ?? []).map((_, index) =>
          <MediaPreview key={index} kind={type} name={spec.title + "生成结果 " + (index + 1)} taskId={task.id} index={index}
            onUse={!locked ? () => useResult(task.id, index) : undefined}
            source={"/api/asset?id=" + encodeURIComponent(task.id) + "&index=" + index} />)}
        {data.canvasId && <button type="button" className="nodrag nopan" onClick={() => setHistoryOpen(true)}>历次结果 / 对比</button>}
        {data.task_id && <a className="nodrag nopan" href="/#history" target="_blank" rel="noopener noreferrer">查看任务记录</a>}
      </> : <>
        {framePair && <button type="button" className="nodrag nopan" disabled={locked} onClick={() => update({
          file: data.end_file, name: data.end_name, url: data.end_url,
          end_file: data.file, end_name: data.name, end_url: data.url,
        })}>交换首尾帧</button>}
        {spec.accept && (framePair ? ["", "end_"] : [""]).map(prefix => {
          const file = data[prefix + "file"];
          const name = data[prefix + "name"];
          const label = type === "image" && imageMode !== "reference" ? (prefix ? "尾帧" : "首帧") : spec.title;
          return <div key={prefix}>
            {framePair && <strong>{label}</strong>}
            {file && <MediaPreview kind={type} name={label + "：" + name}
              source={"/api/canvas-media?kind=" + type + "&id=" + encodeURIComponent(file)} />}
            <div className="card-media">{name && <span title={name}>{name}</span>}
              <label className="media-picker nodrag nopan">{file ? "替换" + label : "选择" + label}
                <input type="file" accept={spec.accept} disabled={locked}
                  onChange={event => upload(event, prefix)} aria-label={"选择" + label} />
              </label>
              {(file || data[prefix + "url"]) && <button type="button" className="nodrag nopan" disabled={locked}
                onClick={() => removeMedia(prefix)}>移除{label}</button>}
            </div>
            {!file && data[prefix + "url"] && <p className="help">已绑定远程素材地址，运行时由供应商读取。</p>}
          </div>;
        })}
        <textarea data-field="text" className="nodrag nopan nowheel" aria-label={type === "text" ? "文本内容" : "素材备注"}
          disabled={locked} rows={type === "text" ? 4 : 2} maxLength={contract?.prompt_limits.text} value={data.text}
          placeholder={type === "text" ? "输入内容，连线可传给下游…" : "添加备注…"}
          onChange={event => update({text: event.target.value})} />
        <div className="text-editor-actions nodrag nopan"><span>{data.text.length} / {textLimit} 字符</span>
          <button type="button" disabled={locked} onClick={() => setEditingField("text")}>展开编辑</button></div>
        {uploadError && <p className="card-error" role="alert">{uploadError}</p>}
      </>}
    </div>
    {historyOpen && <NodeHistory canvasId={data.canvasId} cardId={id} close={() => setHistoryOpen(false)}
      onUse={type !== "text" && !locked ? useResult : undefined} />}
    <Handle type="source" position={Position.Right} aria-label="输出连接点" />
    {editingField && <TextEditor label={editingField === "system" ? "系统提示词" : textLabel}
      value={data[editingField] ?? ""} limit={editingField === "system" ? contract?.prompt_limits.text : textLimit}
      locked={locked} onChange={value => update({[editingField]: value})} onClose={() => setEditingField(null)} />}
  </article>;
}
