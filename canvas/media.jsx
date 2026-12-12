import React, {useEffect, useRef, useState} from "react";
import {createPortal} from "react-dom";

export async function api(path, data) {
  const response = await fetch("/api/" + path, {method: "POST",
    headers: {"Content-Type": "application/json", "X-Cadence": "1"}, body: JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "操作失败");
  return result;
}

export function Modal({title, children, close, wide = false}) {
  const ref = useRef(null);
  useEffect(() => {
    const previous = document.activeElement;
    const element = ref.current;
    element.showModal();
    return () => {element.close(); previous?.focus();};
  }, []);
  return createPortal(<dialog ref={ref} className={"canvas-modal" + (wide ? " wide" : "")}
    aria-label={title} onCancel={event => {event.preventDefault(); close();}}
    onKeyDown={event => event.stopPropagation()}>
    <header><h2>{title}</h2><button type="button" onClick={close}>关闭</button></header>
    {children}
  </dialog>, document.body);
}

export function MediaPreview({kind, source, name, taskId, index = 0, onUse}) {
  const [failed, setFailed] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {setFailed(false); setError("");}, [source]);
  const media = full => kind === "image" ?
    <img src={source} alt={name || "图片"} draggable={false} onError={() => setFailed(true)} /> :
    <video src={source} aria-label={name || "视频"} controls preload={full ? "metadata" : "none"}
      onError={() => setFailed(true)} />;
  async function act(action) {
    setError("");
    try {await action();} catch (failure) {setError(failure.message);}
  }
  return <div className="media-result nodrag nopan">
    {failed ? <p className="card-error" role="alert">素材无法读取，文件可能已移动或格式不受支持。请替换素材或检查输出目录。</p> : media(false)}
    <div className="media-actions">
      <button type="button" disabled={failed} onClick={() => setExpanded(true)}>放大查看</button>
      <a href={source} download={name || (kind + "-" + (index + 1))}>下载</a>
      {taskId && <button type="button" onClick={() => act(() => api("folder", {id: taskId, index}))}>打开目录</button>}
      {onUse && <button type="button" onClick={() => act(onUse)}>转为固定输入</button>}
    </div>
    {error && <p role="alert" className="card-error">{error}</p>}
    {expanded && <Modal title={name || "查看素材"} close={() => setExpanded(false)} wide>{media(true)}</Modal>}
  </div>;
}

export function TextResult({text}) {
  const [message, setMessage] = useState("");
  async function copy() {
    try {await navigator.clipboard.writeText(text); setMessage("已复制");}
    catch {setMessage("复制失败，请选中文本手动复制");}
  }
  function download() {
    const url = URL.createObjectURL(new Blob([text], {type: "text/plain;charset=utf-8"}));
    const anchor = document.createElement("a");
    anchor.href = url; anchor.download = "生成结果.txt"; anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return <div className="media-actions nodrag nopan">
    <button type="button" onClick={copy}>复制文本</button><button type="button" onClick={download}>下载文本</button>
    <span role="status">{message}</span>
  </div>;
}

export function NodeHistory({canvasId, cardId, close, onUse}) {
  const [items, setItems] = useState([]);
  const [selected, setSelected] = useState([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    let active = true;
    api("canvas-node-history", {id: canvasId, card_id: cardId}).then(result => {
      if (active) {setItems(result.items); setLoading(false);}
    }).catch(failure => {if (active) {setError(failure.message); setLoading(false);}});
    return () => {active = false;};
  }, [canvasId, cardId]);
  return <Modal title="节点历次结果" close={close} wide>
    {loading && <p role="status">正在读取历史…</p>}
    {error && <p role="alert" className="card-error">{error}</p>}
    {!loading && !items.length && <p>此节点还没有运行记录。</p>}
    <p className="help">勾选两条记录可并排比较当时的输入和结果。</p>
    <div className="history-list">{items.map(item => <label key={item.id}>
      <input type="checkbox" checked={selected.includes(item.id)} disabled={!selected.includes(item.id) && selected.length === 2}
        onChange={event => setSelected(event.target.checked ? [...selected, item.id] : selected.filter(id => id !== item.id))} />
      {item.created} · {item.model} · {item.state}
    </label>)}</div>
    <div className={selected.length === 2 ? "history-comparison" : "history-records"}>
      {(selected.length ? items.filter(item => selected.includes(item.id)) : items).map(item => <details key={item.id} open={!!selected.length}>
        <summary>{item.created} · {item.model} · {item.state}</summary>
        <label>当时的提示词<textarea readOnly value={item.prompt || ""} rows={5} /></label>
        {item.system && <label>系统指令<textarea readOnly value={item.system} rows={3} /></label>}
        <details><summary>当时的模型参数</summary><pre>{JSON.stringify(item.params, null, 2)}</pre></details>
        {item.error && <p className="card-error">{item.error}</p>}
        {item.text && <><label>文本结果<textarea readOnly value={item.text} rows={6} /></label><TextResult text={item.text} /></>}
        {(item.media || []).map((source, index) => <MediaPreview key={source} kind={item.kind || "image"}
          source={source} name={"历史结果 " + (index + 1)} taskId={item.id} index={index}
          onUse={onUse ? () => onUse(item.id, index) : undefined} />)}
      </details>)}
    </div>
  </Modal>;
}
