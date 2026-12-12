import assert from "node:assert/strict";
import {alignNodes, arrangeNodes, canConnect, inputSources} from "./layout.js";

const nodes = [
  {id: "a", type: "text", data: {title: "Source", mode: "input"}, position: {x: 300, y: 100}, selected: true},
  {id: "b", type: "image", data: {mode: "generate"}, position: {x: 100, y: 80}, selected: true},
  {id: "c", type: "video", data: {mode: "generate", input_order: ["b", "a"]}, position: {x: 200, y: 200}},
];
const edges = [{source: "a", target: "b"}, {source: "a", target: "c"}, {source: "b", target: "c"}];
assert.equal(canConnect({source: "c", target: "a"}, nodes, edges), false);
assert.equal(canConnect({source: "a", target: "b"}, nodes, edges), false);
assert.equal(canConnect({source: "b", target: "a"}, nodes, []), false);
assert.equal(canConnect({source: "a", target: "b"}, nodes, []), true);
const analyzer = {id: "d", type: "text", data: {mode: "generate"}, position: {x: 600, y: 0}};
const multimodal = [...nodes, analyzer];
assert.equal(canConnect({source: "b", target: "d"}, multimodal, []), true);
assert.equal(canConnect({source: "c", target: "d"}, multimodal, []), true);
assert.equal(canConnect({source: "a", target: "d"}, multimodal, []), true);
assert.equal(canConnect({source: "c", target: "a"}, multimodal, []), false);
assert.equal(canConnect({source: "c", target: "d"}, multimodal, [{source: "d", target: "c"}]), false);
assert.equal(canConnect({source: "b", target: "d"}, multimodal, [{source: "b", target: "d"}]), false);
const arranged = arrangeNodes(nodes, edges);
assert.ok(arranged[0].position.x < arranged[1].position.x);
assert.ok(arranged[1].position.x < arranged[2].position.x);
assert.equal(nodes[0].position.x, 300);
assert.equal(alignNodes(nodes, "left")[0].position.x, 100);
assert.equal(alignNodes(nodes, "top")[0].position.y, 80);
assert.deepEqual(inputSources(nodes[2], nodes, edges).map(item => item.id), ["b", "a"]);
assert.equal(inputSources(nodes[2], nodes, edges)[1].title, "Source");
console.log("layout checks passed");
