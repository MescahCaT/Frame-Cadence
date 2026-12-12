from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import re
import secrets
import threading
import time
from urllib.parse import quote
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from .canvas_inputs import node_request, validate_dependencies
from .config import MAX_TEXT_LENGTH
from .provider import https_url
from .references import save_reference
from .store import decode, encode, now
from .workflow_batches import WorkflowBatches


MAX_IMAGE_BYTES = 8 * 1024 * 1024
DATA_IMAGE = re.compile(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)")


def workflow_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise ValueError("循环接口标识无效")
    return value


def workflow_request_id(value):
    try:
        return UUID(value).hex
    except (ValueError, TypeError, AttributeError):
        raise ValueError("request_id 须为 UUID，用于防止重复执行") from None


class Workflows(WorkflowBatches):
    """Saved canvases expose a local bearer-token API with asynchronous run status."""

    def __init__(self, store, canvases, tasks, credentials):
        self.store, self.canvases, self.tasks, self.credentials = store, canvases, tasks, credentials
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="workflow")
        self.lock = threading.Lock()
        self.active = set()
        self.batch_active = set()
        self.stop_event = threading.Event()
        self.batch_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="workflow-batch")
        self.row_executor = ThreadPoolExecutor(max_workers=10, thread_name_prefix="workflow-row")

    @staticmethod
    def input_schema(graph):
        values = []
        for node in graph["nodes"]:
            fields = node["data"]
            if fields["mode"] != "input" or (node["type"] == "text" and fields.get("role") != "input"):
                continue
            name, label = fields["input_name"], fields.get("input_label") or fields["input_name"]
            pair = node["type"] == "image" and fields.get("image_mode") == "first_last_frame"
            values.append({"name": name, "kind": node["type"], "label": label + "（首帧）" if pair else label})
            if pair:
                values.append({"name": name + "_end", "kind": "image", "label": label + "（尾帧）"})
        names = [field["name"] for field in values]
        if not values or len(names) != len(set(names)):
            raise ValueError("循环接口需要至少一个绿色输入节点，字段名不能重复")
        if not any(node["data"]["mode"] == "generate" for node in graph["nodes"]):
            raise ValueError("循环接口需要至少一个蓝色 AI 输出节点")
        validate_dependencies(graph)
        return values

    def _workflow(self, identity):
        with self.store.session() as db:
            row = db.execute("SELECT * FROM workflows WHERE id=?", (workflow_id(identity),)).fetchone()
        if row is None:
            raise ValueError("循环接口不存在或已停用")
        return dict(row)

    def list(self):
        with self.store.session() as db:
            return [{key: row[key] for key in ("id", "canvas_id", "name", "revision", "created", "updated")} |
                    {"inputs": self.input_schema(decode(row["graph"]))}
                    for row in db.execute("SELECT * FROM workflows ORDER BY updated DESC")]

    def get(self, canvas_id):
        if not isinstance(canvas_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", canvas_id):
            raise ValueError("画布标识无效")
        with self.store.session() as db:
            row = db.execute("SELECT * FROM workflows WHERE canvas_id=?", (canvas_id,)).fetchone()
        if row is None:
            return {"enabled": False}
        result = dict(row)
        result["inputs"] = self.input_schema(decode(row["graph"]))
        result.pop("graph")
        result["enabled"] = True
        return result

    def create(self, canvas_id):
        canvas = self.canvases.load(canvas_id)
        graph = self.canvases.graph(canvas["graph"])
        schema = self.input_schema(graph)
        token = secrets.token_urlsafe(32)
        identity = uuid4().hex
        stamp = now()
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM workflows WHERE canvas_id=?", (canvas_id,)).fetchone():
                raise ValueError("此画布已有循环接口，请轮换令牌或更新流程")
            db.execute("INSERT INTO workflows VALUES (?,?,?,?,?,?,?)",
                       (identity, canvas_id, canvas["name"], canvas["revision"], encode(graph), stamp, stamp))
            self.credentials.set("workflow-" + identity, token)
        return {"id": identity, "canvas_id": canvas_id, "name": canvas["name"], "revision": canvas["revision"],
                "inputs": schema, "token": token, "enabled": True}

    def refresh(self, identity):
        current = self._workflow(identity)
        canvas = self.canvases.load(current["canvas_id"])
        graph = self.canvases.graph(canvas["graph"])
        schema = self.input_schema(graph)
        with self.store.session() as db:
            db.execute("UPDATE workflows SET name=?,revision=?,graph=?,updated=? WHERE id=?",
                       (canvas["name"], canvas["revision"], encode(graph), now(), current["id"]))
        return {"id": current["id"], "canvas_id": canvas["id"], "name": canvas["name"],
                "revision": canvas["revision"], "inputs": schema, "enabled": True}

    def rotate(self, identity):
        current = self._workflow(identity)
        if self.has_active_runs(identity):
            raise ValueError("此循环接口仍有运行任务，请等待完成后再轮换令牌")
        token = secrets.token_urlsafe(32)
        self.credentials.set("workflow-" + current["id"], token)
        return {"id": current["id"], "token": token}

    def revoke(self, identity):
        current = self._workflow(identity)
        if self.has_active_runs(identity):
            raise ValueError("此循环接口仍有运行任务，请等待完成后再停用")
        self.credentials.delete("workflow-" + current["id"])
        with self.store.session() as db:
            db.execute("DELETE FROM workflow_runs WHERE workflow_id=?", (current["id"],))
            db.execute("DELETE FROM workflows WHERE id=?", (current["id"],))
        return {"disabled": current["id"]}

    def has_active_runs(self, identity):
        with self.store.session() as db:
            return bool(db.execute("SELECT 1 FROM workflow_runs WHERE workflow_id=? AND state IN ('queued','running') "
                                   "UNION ALL SELECT 1 FROM workflow_batches WHERE workflow_id=? AND state IN ('queued','running') LIMIT 1",
                                   (workflow_id(identity), workflow_id(identity))).fetchone())

    def recover(self):
        with self.store.session() as db:
            db.execute("UPDATE workflow_runs SET state='unknown',error=?,updated=? WHERE state IN ('queued','running')",
                       ("应用重启时流程状态中断；请核对关联任务后再决定是否重跑", now()))
            db.execute("UPDATE workflow_batch_rows SET state='unknown',error=?,updated=? WHERE state='running'",
                       ("应用重启，原任务保留且不会自动重新提交", now()))
            db.execute("UPDATE workflow_batch_rows SET state='stopped',updated=? WHERE state='queued'", (now(),))
            db.execute("UPDATE workflow_batches SET state='unknown',updated=? WHERE state IN ('queued','running')", (now(),))

    def authorize(self, identity, token):
        identity = workflow_id(identity)
        saved = self.credentials.get("workflow-" + identity) or ""
        if not saved or not isinstance(token, str) or not secrets.compare_digest(saved, token):
            raise PermissionError("循环接口令牌无效")
        return identity

    def _resolve_inputs(self, graph, values):
        schema = self.input_schema(graph)
        if not isinstance(values, dict) or set(values) != {field["name"] for field in schema}:
            raise ValueError("inputs 须准确包含所有绿色输入节点字段")
        nodes = {node["data"]["input_name"]: (node, "") for node in graph["nodes"]
                 if node["data"]["mode"] == "input" and
                 (node["type"] != "text" or node["data"].get("role") == "input")}
        nodes.update({node["data"]["input_name"] + "_end": (node, "end_") for node in graph["nodes"]
                      if node["type"] == "image" and node["data"]["mode"] == "input" and
                      node["data"].get("image_mode") == "first_last_frame"})
        for field in schema:
            (node, prefix), value = nodes[field["name"]], values[field["name"]]
            if node["type"] == "text":
                if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT_LENGTH:
                    raise ValueError(f"文字字段 {field['name']} 须为 1 至 {MAX_TEXT_LENGTH} 字")
                node["data"]["text"] = value
                continue
            if not isinstance(value, dict) or set(value) not in ({"url"}, {"data_url"}):
                raise ValueError(f"图片字段 {field['name']} 须包含 url 或 data_url")
            if "url" in value:
                url = value["url"]
                https_url(url)
                if len(url) > 4000:
                    raise ValueError("参考图 URL 过长")
                node["data"].pop(prefix + "file", None)
                node["data"].pop(prefix + "name", None)
                node["data"][prefix + "url"] = url
            else:
                if not isinstance(value["data_url"], str) or len(value["data_url"]) > 12 * 1024 * 1024:
                    raise ValueError("参考图 data URL 超过大小限制")
                match = DATA_IMAGE.fullmatch(value["data_url"] if isinstance(value["data_url"], str) else "")
                if not match:
                    raise ValueError(f"图片字段 {field['name']} 只支持 PNG、JPEG 或 WebP data URL")
                try:
                    binary = b64decode(match[2], validate=True)
                except ValueError:
                    raise ValueError(f"图片字段 {field['name']} 的 base64 无效") from None
                if not binary or len(binary) > MAX_IMAGE_BYTES:
                    raise ValueError(f"图片字段 {field['name']} 超过 8 MiB 限制")
                extension = {"png": "png", "jpeg": "jpg", "webp": "webp"}[match[1]]
                file_id = save_reference(self.tasks.reference_directory, BytesIO(binary), len(binary), extension)
                node["data"].update({prefix + "file": file_id, prefix + "name": field["label"] + "." + extension})
                node["data"].pop(prefix + "url", None)
        return graph

    def start(self, identity, data):
        identity = workflow_id(identity)
        request_id = workflow_request_id(data.get("request_id"))
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT id,state,progress FROM workflow_runs WHERE workflow_id=? AND request_id=?",
                                  (identity, request_id)).fetchone()
            if existing:
                return dict(run_id=existing["id"], state=existing["state"], progress=decode(existing["progress"]))
            row = db.execute("SELECT graph,canvas_id FROM workflows WHERE id=?", (identity,)).fetchone()
            if row is None:
                raise ValueError("循环接口不存在或已停用")
            self.canvases.guard_idle(db, row["canvas_id"])
            graph = self._resolve_inputs(decode(row["graph"]), data.get("inputs"))
            run_id = uuid4().hex
            stamp = now()
            db.execute("INSERT INTO workflow_runs VALUES (?,?,?,?,'queued',?,NULL,NULL,?,?)",
                       (run_id, identity, request_id, encode(graph), encode({"completed": 0, "total": 0}), stamp, stamp))
        with self.lock:
            if run_id not in self.active:
                self.active.add(run_id)
                self.executor.submit(self._execute, run_id)
        return {"run_id": run_id, "state": "queued", "status_url": f"/api/workflows/{identity}/runs/{run_id}"}

    def _update(self, run_id, state, *, progress=None, result=None, error=None):
        with self.store.session() as db:
            row = db.execute("SELECT progress,result,error FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
            values = {"state": state, "updated": now(),
                      "progress": encode(progress) if progress is not None else row["progress"],
                      "result": encode(result) if result is not None else row["result"],
                      "error": error}
            db.execute("UPDATE workflow_runs SET state=?,progress=?,result=?,error=?,updated=? WHERE id=?",
                       (values["state"], values["progress"], values["result"], values["error"], values["updated"], run_id))

    def _execute(self, run_id):
        try:
            with self.store.session() as db:
                row = db.execute("SELECT * FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
            graph = decode(row["graph"])
            incoming = {node["id"]: 0 for node in graph["nodes"]}
            children = {node_id: [] for node_id in incoming}
            for edge in graph["edges"]:
                incoming[edge["target"]] += 1
                children[edge["source"]].append(edge["target"])
            ready = [node_id for node_id, count in incoming.items() if count == 0]
            order = []
            while ready:
                node_id = ready.pop(0)
                order.append(node_id)
                for child in children[node_id]:
                    incoming[child] -= 1
                    if incoming[child] == 0:
                        ready.append(child)
            nodes = {node["id"]: node for node in graph["nodes"]}
            outputs = []
            ai_nodes = [nodes[node_id] for node_id in order if nodes[node_id]["data"]["mode"] == "generate"]
            self._update(run_id, "running", progress={"completed": 0, "total": len(ai_nodes)})
            for index, card in enumerate(ai_nodes, 1):
                fields = card["data"]
                request = node_request(graph, card, self.tasks)
                task_request = uuid5(NAMESPACE_URL, run_id + ":" + card["id"]).hex
                batch = self.tasks.submit(request | {"request_id": task_request})
                with self.store.session() as db:
                    attempt = db.execute("SELECT id,snapshot FROM attempts WHERE batch_id=?", (batch,)).fetchone()
                    workflow = db.execute("SELECT canvas_id FROM workflows WHERE id=?", (row["workflow_id"],)).fetchone()
                    snapshot = decode(attempt["snapshot"])
                    snapshot.update(canvas_id=workflow["canvas_id"], canvas_node_id=card["id"])
                    db.execute("UPDATE attempts SET snapshot=? WHERE id=?", (encode(snapshot), attempt["id"]))
                task_id = attempt["id"]
                fields["task_id"] = task_id
                fields["result_revision"] = decode(attempt["snapshot"])["input_revision"]
                self._update(run_id, "running", progress={"completed": index - 1, "total": len(ai_nodes),
                                                            "current": card["id"], "task_id": task_id})
                while True:
                    if self.stop_event.is_set():
                        self._update(run_id, "unknown", error="应用关闭时流程状态未确认，请核对任务记录后再决定是否重跑")
                        return
                    attempt = self.tasks.latest_attempt(task_id)
                    if attempt["state"] not in {"queued", "submitting", "remote", "polling", "ready", "downloading"}:
                        break
                    time.sleep(1)
                if attempt["state"] != "done":
                    raise RuntimeError(f"AI 节点 {index} {attempt['state']}：{attempt['error'] or '无结果；请先检查任务记录'}")
                entry = {"node_id": card["id"], "task_id": attempt["id"], "kind": attempt["snapshot"]["kind"]}
                if attempt["snapshot"]["kind"] == "text":
                    entry["text"] = (attempt["remote"] or {}).get("text", "")
                else:
                    entry["media"] = [f"/api/asset?id={quote(attempt['id'])}&index={i}"
                                       for i, _ in enumerate(attempt["outputs"] or [])]
                outputs.append(entry)
                self._update(run_id, "running", progress={"completed": index, "total": len(ai_nodes)})
            self._update(run_id, "done", progress={"completed": len(ai_nodes), "total": len(ai_nodes)}, result=outputs)
        except Exception as error:
            self._update(run_id, "failed", error=str(error)[:1000])
        finally:
            with self.lock:
                self.active.discard(run_id)

    def stop(self):
        self.stop_event.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
        self.batch_executor.shutdown(wait=False, cancel_futures=True)
        self.row_executor.shutdown(wait=False, cancel_futures=True)

    def status(self, identity, run_id):
        identity, run_id = workflow_id(identity), workflow_id(run_id)
        with self.store.session() as db:
            row = db.execute("SELECT id,state,progress,result,error,created,updated FROM workflow_runs "
                             "WHERE id=? AND workflow_id=?", (run_id, identity)).fetchone()
        if row is None:
            raise ValueError("循环任务不存在")
        result = dict(row)
        result["progress"] = decode(result["progress"])
        result["result"] = decode(result["result"])
        return result
