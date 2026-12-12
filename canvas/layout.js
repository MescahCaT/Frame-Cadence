export const nodeTitle = node => node.data.title || ({text: "文本", image: "图片", video: "视频"}[node.type] ?? node.type);

export function canConnect(connection, nodes, edges) {
  const {source, target} = connection;
  if (!source || !target || source === target || edges.some(edge => edge.source === source && edge.target === target)) return false;
  const from = nodes.find(node => node.id === source);
  const to = nodes.find(node => node.id === target);
  if (!from || !to || (to.type === "text" && from.type !== "text" && to.data.mode !== "generate")) return false;
  const pending = [target], seen = new Set();
  while (pending.length) {
    const id = pending.pop();
    if (id === source) return false;
    if (seen.has(id)) continue;
    seen.add(id);
    pending.push(...edges.filter(edge => edge.source === id).map(edge => edge.target));
  }
  return true;
}

export function arrangeNodes(nodes, edges) {
  const indegree = new Map(nodes.map(node => [node.id, 0]));
  const level = new Map(nodes.map(node => [node.id, 0]));
  for (const edge of edges) if (indegree.has(edge.target)) indegree.set(edge.target, indegree.get(edge.target) + 1);
  const ready = nodes.filter(node => !indegree.get(node.id)).map(node => node.id);
  let cursor = 0;
  while (cursor < ready.length) {
    const id = ready[cursor++];
    for (const edge of edges.filter(edge => edge.source === id)) {
      level.set(edge.target, Math.max(level.get(edge.target) ?? 0, (level.get(id) ?? 0) + 1));
      indegree.set(edge.target, (indegree.get(edge.target) ?? 1) - 1);
      if (!indegree.get(edge.target)) ready.push(edge.target);
    }
  }
  const heights = new Map();
  return nodes.map(node => {
    const column = level.get(node.id) ?? 0;
    const y = heights.get(column) ?? 40;
    heights.set(column, y + (node.measured?.height ?? (node.data.mode === "generate" ? 650 : 450)) + 60);
    return {...node, position: {x: 40 + column * 430, y}};
  });
}

export function alignNodes(nodes, direction) {
  const selected = nodes.filter(node => node.selected);
  if (selected.length < 2) return nodes;
  const axis = direction === "left" ? "x" : "y";
  const value = Math.min(...selected.map(node => node.position[axis]));
  return nodes.map(node => node.selected ? {...node, position: {...node.position, [axis]: value}} : node);
}

export function inputSources(node, nodes, edges) {
  const incoming = edges.filter(edge => edge.target === node.id).map(edge => edge.source);
  const order = [...(node.data.input_order ?? []).filter(id => incoming.includes(id)),
    ...incoming.filter(id => !(node.data.input_order ?? []).includes(id))];
  return order.map(id => nodes.find(source => source.id === id)).filter(Boolean)
    .map(source => ({id: source.id, title: nodeTitle(source), kind: source.type}));
}
