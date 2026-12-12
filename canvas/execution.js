const activeStates = new Set(["queued", "running", "stopping"]);

export function executionActive(execution) {
  return activeStates.has(execution?.state);
}

export function taskPending(taskId, status, finished) {
  return !!taskId && (!status || status.task_id !== taskId || !finished?.includes(status.state));
}

export function upstreamNodes(ids, edges) {
  const found = new Set(ids);
  const pending = [...found];
  while (pending.length) {
    const target = pending.pop();
    for (const edge of edges) if (edge.target === target && !found.has(edge.source)) {
      found.add(edge.source);
      pending.push(edge.source);
    }
  }
  return found;
}

export function protectedNodes(execution, edges) {
  if (!executionActive(execution)) return new Set();
  return new Set(execution.protected_node_ids ?? upstreamNodes((execution.nodes ?? []).map(node => node.id), edges));
}

export function mergeExecutionTasks(nodes, execution) {
  const ids = new Set((execution.nodes ?? []).map(node => node.id));
  const results = new Map((execution.graph?.nodes ?? []).filter(node => ids.has(node.id)).map(node => [node.id, node.data]));
  return nodes.map(node => {
    const result = results.get(node.id);
    return result?.task_id ? {...node, data: {...node.data, task_id: result.task_id, result_revision: result.result_revision}} : node;
  });
}
