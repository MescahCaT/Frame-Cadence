const fields = ["text", "file", "name", "system", "node", "task_id", "mode", "model", "params", "role",
  "input_name", "input_label", "url", "image_mode", "end_file", "end_name", "end_url", "title",
  "description", "input_order", "result_revision", "group"];

export function serializeGraph(nodes, edges, viewport) {
  return {version: 1,
    nodes: nodes.map(({id, type, position, data}) => ({id, type, position,
      data: Object.fromEntries(fields.filter(key => data[key] !== undefined).map(key => [key, data[key]]))})),
    edges: edges.map(({source, target}) => ({id: source + ":" + target, source, target})), viewport};
}

export function copySelection(nodes, edges) {
  const selected = nodes.filter(node => node.selected);
  const ids = new Set(selected.map(node => node.id));
  return serializeGraph(selected, edges.filter(edge => ids.has(edge.source) && ids.has(edge.target)), {x: 0, y: 0, zoom: 1});
}

export function pasteSelection(clipboard, current, offset = 40, randomId = () => crypto.randomUUID()) {
  const ids = new Map(clipboard.nodes.map(node => [node.id, randomId()]));
  const used = new Set(current.flatMap(node => [node.data.input_name,
    node.data.image_mode === "first_last_frame" ? node.data.input_name + "_end" : undefined]));
  const nodes = clipboard.nodes.map(node => {
    const id = ids.get(node.id);
    let inputName = "input_" + id.replaceAll("-", "").slice(0, 12);
    let suffix = 1;
    while (used.has(inputName) || used.has(inputName + "_end")) inputName = "input_" + id.slice(0, 8) + "_" + suffix++;
    used.add(inputName);
    used.add(inputName + "_end");
    const data = {...node.data, task_id: "", result_revision: "", input_name: inputName,
      input_order: (node.data.input_order ?? []).filter(source => ids.has(source)).map(source => ids.get(source))};
    return {id, type: node.type, data, position: {x: node.position.x + offset, y: node.position.y + offset}, selected: true};
  });
  const edges = clipboard.edges.map(edge => ({source: ids.get(edge.source), target: ids.get(edge.target)}));
  return {nodes, edges: edges.map(edge => ({...edge, id: edge.source + ":" + edge.target}))};
}

export function recordHistory(history, snapshot, group, now = Date.now()) {
  if (!group || history.group !== group || (group !== "drag" && now - history.time > 450)) {
    history.past.push(structuredClone(snapshot));
    if (history.past.length > 50) history.past.shift();
  }
  history.future = [];
  history.group = group;
  history.time = now;
}

export function stepHistory(history, snapshot, redo) {
  const from = redo ? history.future : history.past;
  const to = redo ? history.past : history.future;
  if (!from.length) return null;
  to.push(structuredClone(snapshot));
  history.group = null;
  return from.pop();
}

export function isTextControl(target) {
  return !!target?.closest?.("input, textarea, select, [contenteditable=true], [role=textbox]");
}

let session;
function draftSession() {
  if (session) return session;
  session = crypto.randomUUID();
  return session;
}

export const draftKey = id => "catswitch:canvas-draft:" + id + ":" + draftSession();

export function normalizeInputOrder(nodes, edges) {
  return nodes.map(node => {
    const incoming = edges.filter(edge => edge.target === node.id).map(edge => edge.source);
    const order = (node.data.input_order ?? []).filter(source => incoming.includes(source));
    return {...node, data: {...node.data, input_order: [...order, ...incoming.filter(source => !order.includes(source))]}};
  });
}

export function readDraft(id) {
  try {
    const prefix = "catswitch:canvas-draft:" + id;
    const drafts = Object.keys(localStorage).filter(key => key === prefix || key.startsWith(prefix + ":"))
      .flatMap(key => {
        try {
          const value = JSON.parse(localStorage.getItem(key));
          return value?.id === id && typeof value.name === "string" && value.graph?.version === 1 &&
            Array.isArray(value.graph.nodes) && Array.isArray(value.graph.edges) ? [{...value, storage_key: key}] : [];
        } catch {return [];}
      }).sort((a, b) => b.saved_at - a.saved_at);
    return drafts[0] ?? null;
  } catch {return null;}
}
