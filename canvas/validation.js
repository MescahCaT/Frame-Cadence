export function errorIssues(error, nodeId) {
  return error?.issues?.length ? error.issues : nodeId ? [{node_id: nodeId, field: "", message: error.message}] : [];
}

export function nodeIssues(issues, nodeId, checkError) {
  const result = issues.filter(issue => issue.node_id === nodeId);
  if (checkError && !result.some(issue => issue.message === checkError)) result.push({node_id: nodeId, field: "", message: checkError});
  return result;
}
