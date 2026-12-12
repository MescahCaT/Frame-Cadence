import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";

const source = await readFile(new URL("./editing.js", import.meta.url), "utf8");
const {copySelection, normalizeInputOrder, pasteSelection, recordHistory, stepHistory, serializeGraph} =
  await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"));
const nodes = [
  {id: "a", type: "text", selected: true, position: {x: 0, y: 0}, data: {text: "A", input_name: "original"}},
  {id: "b", type: "image", selected: true, position: {x: 300, y: 0},
    data: {text: "", input_order: ["a"], task_id: "old-task", result_revision: "old-result"}},
];
const edges = [{source: "a", target: "b"}];
const copied = copySelection(nodes, edges);
const ids = ["new-a", "new-b"];
const pasted = pasteSelection(copied, nodes, 40, () => ids.shift());
assert.deepEqual(pasted.edges, [{id: "new-a:new-b", source: "new-a", target: "new-b"}]);
assert.deepEqual(pasted.nodes[1].data.input_order, ["new-a"]);
assert.equal(pasted.nodes[1].data.task_id, "");
assert.equal(pasted.nodes[1].data.result_revision, "");
assert.notEqual(pasted.nodes[0].data.input_name, "original");
assert.equal(pasted.nodes[0].position.x, 40);

const ordered = [...nodes, {id: "c", type: "text", position: {x: 0, y: 0}, data: {}}];
const connected = [{source: "a", target: "b"}, {source: "c", target: "b"}];
const first = normalizeInputOrder(ordered, connected);
assert.deepEqual(first[1].data.input_order, ["a", "c"]);
const disconnected = normalizeInputOrder(first, connected.slice(1));
const reconnected = normalizeInputOrder(disconnected, [connected[1], connected[0]]);
assert.deepEqual(reconnected[1].data.input_order, ["c", "a"]);

const history = {past: [], future: [], group: null, time: 0};
recordHistory(history, {name: "before"}, "typing", 100);
recordHistory(history, {name: "during"}, "typing", 300);
assert.equal(history.past.length, 1);
assert.deepEqual(stepHistory(history, {name: "after"}, false), {name: "before"});
assert.deepEqual(stepHistory(history, {name: "before"}, true), {name: "after"});
for (let i = 0; i < 60; i++) recordHistory(history, {name: String(i)}, null, i * 1000);
assert.equal(history.past.length, 50);
const serialized = serializeGraph([{...nodes[0], data: {...nodes[0].data, update() {}}}], [], {});
assert.equal(serialized.nodes[0].data.update, undefined);
console.log("Canvas editing checks passed");
