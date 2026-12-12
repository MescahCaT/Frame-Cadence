import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
const source = await readFile(new URL("./execution.js", import.meta.url), "utf8");
const {protectedNodes, taskPending, upstreamNodes, mergeExecutionTasks} = await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));
assert.equal(taskPending("root", {task_id: "root", id: "retry", state: "failed"}, ["done", "failed", "cancelled"]), false);
assert.equal(taskPending("new", {task_id: "root", state: "failed"}, ["done", "failed", "cancelled"]), true);
assert.equal(taskPending("root", {task_id: "root", state: "unknown"}, ["done", "failed", "cancelled"]), true);
const edges = [{source: "input", target: "running"}, {source: "other", target: "independent"}];
assert.deepEqual([...protectedNodes({state: "running", nodes: [{id: "running"}]}, edges)], ["running", "input"]);
assert.equal(protectedNodes({state: "stopped", protected_node_ids: ["running"]}, edges).size, 0);
assert.deepEqual([...protectedNodes({state: "running", protected_node_ids: ["running"]}, edges)], ["running"]);
assert.equal([...upstreamNodes(["independent"], edges)].some(id => id === "running"), false);
const nodes = [{id: "running", data: {text: "edited"}}, {id: "independent", data: {task_id: "new-task"}}];
const merged = mergeExecutionTasks(nodes, {nodes: [{id: "running"}], graph: {nodes: [
  {id: "running", data: {text: "old", task_id: "active-task", result_revision: "revision"}},
  {id: "independent", data: {task_id: "old-task"}},
]}});
assert.equal(merged[0].data.text, "edited");
assert.equal(merged[0].data.task_id, "active-task");
assert.equal(merged[1].data.task_id, "new-task");
console.log("Execution protection and task merge checks passed");
