"""画布运行计划、持久化执行与安全续跑。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import sqlite3
import threading
from urllib.parse import quote
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from .canvas_inputs import node_request, validate_dependencies
from .canvases import active_canvas_tasks
from .config import MODEL_BY_ID, PROMPT_LIMITS
from .provider import ProviderError
from .store import decode, encode, now
from .tasks import input_revision

RUNNING = ("queued", "running", "stopping")
TASK_RUNNING = ("queued", "submitting", "remote", "polling", "ready", "downloading")
SCOPES = ("current", "until", "from", "all")


def ordered_nodes(graph):
    validate_dependencies(graph)
    nodes = {node["id"]: node for node in graph["nodes"]}
    parents = {key: [] for key in nodes}
    children = {key: [] for key in nodes}
    for edge in graph["edges"]:
        parents[edge["target"]].append(edge["source"])
        children[edge["source"]].append(edge["target"])
    remaining = {key: len(value) for key, value in parents.items()}
    ready = [key for key, count in remaining.items() if not count]
    order = []
    while ready:
        key = ready.pop(0)
        order.append(key)
        for child in children[key]:
            remaining[child] -= 1
            if remaining[child] == 0:
                ready.append(child)
    return nodes, parents, children, order


def reachable(start, links):
    found, pending = {start}, [start]
    while pending:
        for item in links[pending.pop()]:
            if item not in found:
                found.add(item)
                pending.append(item)
    return found


def run_identity(value):
    try:
        return UUID(value).hex
    except (ValueError, TypeError, AttributeError):
        raise ValueError("运行请求标识须为 UUID") from None


def graph_inputs(graph):
    ignored = {"title", "description", "group", "task_id", "result_revision"}
    return {"nodes": sorted((node["id"], node["type"], {key: value for key, value in node["data"].items()
                                                    if key not in ignored}) for node in graph["nodes"]),
            "edges": sorted((edge["source"], edge["target"]) for edge in graph["edges"])}


def protected_inputs(graph, node_ids):
    inputs = graph_inputs(graph)
    return {"nodes": [node for node in inputs["nodes"] if node[0] in node_ids],
            "edges": [edge for edge in inputs["edges"] if edge[1] in node_ids]}


def public_task(task, node_id=None):
    snapshot = task["snapshot"]
    params = dict(snapshot["params"])
    prompt, system = params.pop("prompt", ""), params.pop("system", "")
    return {"id": task["id"], "task_id": task["id"], "node_id": node_id,
            "created": task["created"], "state": task["state"], "model": snapshot["model"],
            "kind": snapshot["kind"], "prompt": prompt, "system": system, "params": params,
            "text": (task.get("remote") or {}).get("text", ""),
            "media": [f"/api/asset?id={quote(task['id'])}&index={index}" for index, _ in enumerate(task["outputs"] or [])],
            "error": task.get("error"), "input_revision": snapshot.get("input_revision", "")}


class CanvasExecution:
    def __init__(self, store, canvases, tasks):
        self.store, self.canvases, self.tasks = store, canvases, tasks
        self.executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="canvas")
        self.shutdown = threading.Event()
        with self.store.session() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS canvas_runs (
                    id TEXT PRIMARY KEY, canvas_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    scope TEXT NOT NULL, target TEXT, graph TEXT NOT NULL, plan TEXT NOT NULL,
                    state TEXT NOT NULL, progress TEXT NOT NULL, result TEXT NOT NULL,
                    error TEXT, stopped INTEGER NOT NULL DEFAULT 0, attempt INTEGER NOT NULL DEFAULT 0,
                    created TEXT NOT NULL, updated TEXT NOT NULL, UNIQUE(canvas_id, request_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS canvas_runs_active ON canvas_runs(canvas_id)
                    WHERE state IN ('queued','running','stopping');
                CREATE TABLE IF NOT EXISTS canvas_resume_requests (
                    run_id TEXT NOT NULL, request_id TEXT NOT NULL, PRIMARY KEY(run_id,request_id)
                );
            """)
            db.execute("UPDATE canvas_runs SET state='unknown',error=?,updated=? WHERE state IN ('queued','running','stopping')",
                       ("应用关闭时流程中断，请核对已提交任务后再继续", now()))

    def close(self):
        self.shutdown.set()
        self.executor.shutdown(wait=False, cancel_futures=True)

    def ensure_idle(self, db, canvas_id, exclude_run=None):
        if db.execute("SELECT 1 FROM canvas_runs WHERE canvas_id=? AND state IN ('queued','running','stopping') "
                      "AND id!=?", (canvas_id, exclude_run or "")).fetchone():
            raise ValueError("画布正在执行，请先等待完成或停止后续执行")
        if db.execute("SELECT 1 FROM workflow_runs r JOIN workflows w ON w.id=r.workflow_id "
                      "WHERE w.canvas_id=? AND r.state IN ('queued','running')", (canvas_id,)).fetchone():
            raise ValueError("画布的循环接口正在执行，请等待完成")

    def protected_nodes(self, db, canvas_id):
        row = db.execute("SELECT graph,plan FROM canvas_runs WHERE canvas_id=? "
                         "AND state IN ('queued','running','stopping')", (canvas_id,)).fetchone()
        if row is None:
            return set()
        graph, plan = decode(row["graph"]), decode(row["plan"])
        _, parents, _, _ = ordered_nodes(graph)
        return set().union(*(reachable(entry["id"], parents) for entry in plan["nodes"]))

    def guard_changes(self, db, canvas_id, graph, selected=None):
        if db.execute("SELECT 1 FROM workflow_runs r JOIN workflows w ON w.id=r.workflow_id "
                      "WHERE w.canvas_id=? AND r.state IN ('queued','running')", (canvas_id,)).fetchone():
            raise ValueError("画布的循环接口正在执行，请等待完成")
        protected = self.protected_nodes(db, canvas_id)
        if selected is not None:
            _, parents, _, _ = ordered_nodes(graph)
            if reachable(selected, parents) & active_canvas_tasks(db, canvas_id).keys():
                raise ValueError("此节点或其上游仍有进行中或待核对的任务")
        if not protected:
            return
        if selected is not None:
            _, parents, _, _ = ordered_nodes(graph)
            if reachable(selected, parents) & protected:
                raise ValueError("此节点或其上游正在参与画布执行，请等待完成或停止后续执行")
        stored = db.execute("SELECT graph FROM canvases WHERE id=?", (canvas_id,)).fetchone()
        if stored and protected_inputs(decode(stored["graph"]), protected) != protected_inputs(graph, protected):
            raise ValueError("运行中的节点及其上游输入不可修改或删除")

    def _statuses(self, graph):
        nodes, parents, _, order = ordered_nodes(graph)
        result = {}
        for key in order:
            card = nodes[key]
            if card["data"]["mode"] != "generate":
                result[key] = {"state": "input", "stale": False}
                continue
            entry = {"state": "unrun", "stale": False}
            task_id = card["data"].get("task_id")
            if task_id:
                try:
                    task = self.tasks.latest_attempt(task_id)
                    entry["state"] = task["state"]
                    if task["state"] == "done":
                        request = node_request(graph, card, self.tasks)
                        snapshot, prompts = self.tasks.prepare_submission(request)
                        entry["stale"] = (task["snapshot"].get("input_revision") != input_revision(snapshot, prompts[0]) or
                                          any(result[parent]["stale"] for parent in parents[key]))
                        if card["type"] != "text" and (not task["outputs"] or any(
                            not Path(path).is_file() for path in task["outputs"]
                        )):
                            entry.update(stale=True, reason="历史成品缺失，请重新生成")
                except (ValueError, OSError, KeyError, ProviderError) as error:
                    entry.update(stale=True, reason=str(error))
            result[key] = entry
        return result

    def assert_inputs_current(self, graph, card):
        parents = {edge["source"] for edge in graph["edges"] if edge["target"] == card["id"]}
        generated = [node for node in graph["nodes"] if node["id"] in parents and node["data"]["mode"] == "generate"]
        if not generated:
            return
        states = self._statuses(graph)
        for source in generated:
            state = states[source["id"]]
            if state["state"] != "done" or state["stale"]:
                title = source["data"].get("title") or source["type"]
                raise ValueError(f"上游节点「{title}」结果缺失或已过期，请先重新运行上游")

    def configuration_revision(self, card):
        fields = card["data"]
        service = self.tasks.catalog.node(fields.get("node", ""))
        model = fields.get("model") or next((name for name in service["bindings"]
                                             if MODEL_BY_ID[name]["kind"] == card["type"]), None)
        snapshot = self.tasks.prepare({"model": model, "node": fields.get("node", ""),
                                       "params": fields.get("params", {}), "system": fields.get("system", ""),
                                       "references": []})
        return input_revision(snapshot, "")

    def _pending_request(self, graph, card, pending):
        """验证已知输入；计划中的上游结果在实际执行前再次完整校验。"""
        reduced = deepcopy(graph)
        reduced["edges"] = [edge for edge in graph["edges"] if not (
            edge["target"] == card["id"] and edge["source"] in pending)]
        target = next(node for node in reduced["nodes"] if node["id"] == card["id"])
        if not target["data"]["text"].strip():
            target["data"]["text"] = "等待上游生成内容"
        request = node_request(reduced, target, self.tasks)
        snapshot = self.tasks.prepare(request)
        model = MODEL_BY_ID[snapshot["model"]]
        media = [node["type"] for node in graph["nodes"] if node["id"] in pending and node["type"] != "text"]
        refs = snapshot.get("references", [])
        if snapshot["kind"] == "text" and media:
            validate = getattr(self.tasks.catalog.adapter(snapshot["node"]), "validate_references", None)
            if validate is not None:
                validate(snapshot["node"], snapshot["endpoint"], refs + [{"kind": kind} for kind in media])
        for kind in media:
            if kind not in model.get("references", {}):
                raise ValueError("所选模型不支持上游生成的参考素材类型")
        if len(refs) + len(media) > model.get("reference_limit", 0):
            raise ValueError("参考素材数量超出所选模型支持范围")
        if model.get("reference") and not any(item["kind"] == "image" for item in refs) and "image" not in media:
            raise ValueError("请添加参考图片")
        if model.get("reference_required") and not refs and not media:
            raise ValueError("请添加参考图片或视频")
        if len(request["prompts"][0]) > PROMPT_LIMITS[card["type"]]:
            raise ValueError("已知提示词内容超过本地字符上限")
        return snapshot

    def plan(self, data):
        graph = self.canvases.graph(data["graph"])
        nodes, parents, children, order = ordered_nodes(graph)
        scope = data.get("scope", "all")
        if scope not in SCOPES:
            raise ValueError("运行范围无效")
        target = data.get("card_id")
        if scope != "all" and target not in nodes:
            raise ValueError("请先选择运行目标节点")
        selected = (set(nodes) if scope == "all" else {target} if scope == "current" else
                    reachable(target, parents if scope == "until" else children))
        selected = {key for key in selected if nodes[key]["data"]["mode"] == "generate"}
        states = self._statuses(graph)
        entries, errors, changed, estimates = [], [], set(), {}
        unknown_cost = False
        reuse = data.get("reuse", True)
        if type(reuse) is not bool:
            raise ValueError("复用选项无效")
        for key in order:
            if key not in selected:
                continue
            card, current = nodes[key], states[key]
            entry = {"id": key, "title": card["data"].get("title") or card["type"], "kind": card["type"], **current}
            try:
                entry["configuration_revision"] = self.configuration_revision(card)
            except (ValueError, OSError, KeyError, ProviderError) as error:
                entry.update(action="error", error=str(error), reason=str(error))
                errors.append({"node_id": key, "message": str(error)})
                entries.append(entry)
                changed.add(key)
                continue
            pending = {parent for parent in parents[key] if parent in changed}
            if current["state"] in TASK_RUNNING or current["state"] in ("unknown", "poll_failed", "download_failed"):
                entry.update(action="error", error="已有进行中或待核对的任务，请先在任务记录处理")
            elif reuse and current["state"] == "done" and not current["stale"] and not pending:
                entry.update(action="reuse", reason="复用输入未变化的已完成结果")
            else:
                try:
                    outside = [parent for parent in parents[key] if parent not in selected and
                               nodes[parent]["data"]["mode"] == "generate" and
                               (states[parent]["state"] != "done" or states[parent]["stale"])]
                    if outside:
                        raise ValueError("范围外上游结果缺失或已过期，请选择运行到此处或运行整图")
                    if pending:
                        snapshot = self._pending_request(graph, card, pending)
                        entry.update(action="pending", reason="等待所选上游生成，执行前重新校验实际输入")
                    else:
                        snapshot, _ = self.tasks.prepare_submission(node_request(graph, card, self.tasks))
                        entry.update(action="run", reason="生成新结果")
                    estimate = snapshot["estimate"]
                    entry["estimate"] = estimate
                    if estimate:
                        estimates[estimate["currency"]] = estimates.get(estimate["currency"], Decimal(0)) + Decimal(estimate["amount"])
                    else:
                        unknown_cost = True
                    changed.add(key)
                except (ValueError, OSError, KeyError, ProviderError) as error:
                    entry.update(action="error", error=str(error), reason=str(error))
                    changed.add(key)
            if entry.get("error"):
                errors.append({"node_id": key, "message": entry["error"]})
            entries.append(entry)
        if not entries:
            errors.append({"node_id": target, "message": "所选范围没有 AI 生成节点"})
        costs = [{"currency": currency, "amount": format(amount, "f")} for currency, amount in estimates.items()]
        return {"scope": scope, "node_ids": [item["id"] for item in entries], "nodes": entries,
                "by_node": {key: value for key, value in states.items()}, "errors": errors,
                "estimates": costs, "estimate": costs, "unknown_cost": unknown_cost, "can_run": not errors}

    def validate(self, data):
        result = self.plan(data | {"scope": "all"})
        for entry in result["nodes"]:
            result["by_node"][entry["id"]].update(entry)
        return result

    def start(self, data):
        request_id = run_identity(data.get("request_id"))
        canvas_id = data["id"]
        with self.store.session() as db:
            row = db.execute("SELECT id FROM canvas_runs WHERE canvas_id=? AND request_id=?", (canvas_id, request_id)).fetchone()
        if row:
            return self.status({"run_id": row["id"]})
        plan = self.plan(data)
        if not plan["can_run"]:
            raise ValueError(plan["errors"][0]["message"])
        graph = self.canvases.graph(data["graph"])
        run_id, stamp = uuid4().hex, now()
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM canvas_runs WHERE canvas_id=? AND request_id=?", (canvas_id, request_id)).fetchone()
            if row:
                return self.status({"run_id": row["id"]})
            self.ensure_idle(db, canvas_id)
            stored = db.execute("SELECT graph FROM canvases WHERE id=?", (canvas_id,)).fetchone()
            previous = decode(stored["graph"])["nodes"] if stored else []
            selected = set(plan["node_ids"])
            if selected & active_canvas_tasks(db, canvas_id).keys():
                raise ValueError("所选节点仍有进行中或待核对的任务，请先处理")
            task_ids = {card["data"].get("task_id") for card in [*graph["nodes"], *previous]
                        if card["id"] in selected}
            for task_id in task_ids - {None, ""}:
                if self.tasks.latest_attempt(task_id)["state"] not in ("done", "failed", "cancelled"):
                    raise ValueError("画布仍有关联任务进行中或待核对，请先处理")
            self.canvases.write(db, data | {"graph": graph, "checkpoint": False})
            db.execute("INSERT INTO canvas_runs(id,canvas_id,request_id,scope,target,graph,plan,state,progress,result,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,'queued',?,'[]',?,?)", (run_id, canvas_id, request_id, plan["scope"], data.get("card_id"),
                       encode(graph), encode(plan), encode({"completed": 0, "total": len(plan["nodes"])}), stamp, stamp))
        self.executor.submit(self._execute, run_id, 0)
        return self.status({"run_id": run_id})

    def _row(self, run_id):
        with self.store.session() as db:
            row = db.execute("SELECT * FROM canvas_runs WHERE id=?", (run_identity(run_id),)).fetchone()
        if row is None:
            raise ValueError("画布运行记录不存在")
        result = dict(row)
        for field in ("graph", "plan", "progress", "result"):
            result[field] = decode(result[field])
        return result

    def status(self, data):
        if not data.get("run_id") and data.get("id"):
            with self.store.session() as db:
                row = db.execute("SELECT id FROM canvas_runs WHERE canvas_id=? "
                                 "ORDER BY state IN ('queued','running','stopping') DESC,created DESC,rowid DESC LIMIT 1", (data["id"],)).fetchone()
            if row is None:
                return {"state": "idle", "run_id": None, "nodes": [], "result": []}
            data = data | {"run_id": row["id"]}
        row = self._row(data.get("run_id"))
        if data.get("id") and data["id"] != row["canvas_id"]:
            raise ValueError("画布与运行记录不匹配")
        with self.store.session() as db:
            canvas = db.execute("SELECT id,name,revision FROM canvases WHERE id=?", (row["canvas_id"],)).fetchone()
            protected = sorted(self.protected_nodes(db, row["canvas_id"]))
        end = datetime.now(timezone.utc) if row["state"] in RUNNING else datetime.fromisoformat(row["updated"])
        elapsed = max(0, int((end - datetime.fromisoformat(row["created"])).total_seconds()))
        return {"id": row["id"], "run_id": row["id"], "canvas_id": row["canvas_id"], "state": row["state"],
                "canvas": dict(canvas) if canvas else None,
                "scope": row["scope"], "progress": row["progress"], "current_node": row["progress"].get("current"),
                "nodes": row["plan"]["nodes"], "graph": row["graph"], "result": row["result"],
                "error": row["error"], "created": row["created"], "updated": row["updated"], "elapsed_seconds": elapsed,
                "protected_node_ids": protected}

    def stop(self, data):
        row = self._row(data.get("run_id"))
        if data.get("id") and data["id"] != row["canvas_id"]:
            raise ValueError("画布与运行记录不匹配")
        if row["state"] in RUNNING:
            with self.store.session() as db:
                db.execute("UPDATE canvas_runs SET stopped=1,state='stopped',updated=? WHERE id=? AND state IN ('queued','running','stopping')",
                           (now(), row["id"]))
        return self.status(data)

    def resume(self, data):
        row = self._row(data.get("run_id"))
        if data.get("id") and data["id"] != row["canvas_id"]:
            raise ValueError("画布与运行记录不匹配")
        request_id = run_identity(data["request_id"]) if data.get("request_id") else None
        if request_id:
            with self.store.session() as db:
                repeated = db.execute("SELECT 1 FROM canvas_resume_requests WHERE run_id=? AND request_id=?",
                                      (row["id"], request_id)).fetchone()
            if repeated:
                return self.status(data)
        if row["state"] not in ("failed", "stopped", "unknown"):
            raise ValueError("当前流程不支持继续运行")
        if "graph" in data and graph_inputs(self.canvases.graph(data["graph"])) != graph_inputs(row["graph"]):
            raise ValueError("画布输入或连线已改变，请重新检查运行计划，不继续旧快照")
        current = row["progress"].get("task_id")
        if current and self.tasks.latest_attempt(current)["state"] not in ("done", "failed", "cancelled"):
            raise ValueError("已有任务受理待确认或仍在执行，请先核对任务记录，不能自动重发")
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            self.ensure_idle(db, row["canvas_id"], row["id"])
            current_canvas = db.execute("SELECT graph FROM canvases WHERE id=?", (row["canvas_id"],)).fetchone()
            if current_canvas is None:
                raise ValueError("画布已删除，不能恢复此流程")
            if graph_inputs(self.canvases.graph(decode(current_canvas["graph"]))) != graph_inputs(row["graph"]):
                raise ValueError("画布输入或连线已改变，请重新检查运行计划，不继续旧快照")
            nodes = {node["id"]: node for node in row["graph"]["nodes"]}
            stored_nodes = {node["id"]: node for node in decode(current_canvas["graph"])["nodes"]}
            remaining = row["plan"]["nodes"][row["progress"]["completed"]:]
            if {entry["id"] for entry in remaining} & active_canvas_tasks(db, row["canvas_id"]).keys():
                raise ValueError("剩余节点已有进行中或待核对的任务，不能重复恢复")
            for entry in remaining:
                if stored_nodes[entry["id"]]["data"].get("task_id") != nodes[entry["id"]]["data"].get("task_id"):
                    raise ValueError("剩余节点已由另一批任务更新，请重新检查运行计划")
                if entry.get("configuration_revision") != self.configuration_revision(nodes[entry["id"]]):
                    raise ValueError("供应商连接或模型配置已改变，请重新检查运行计划")
            if request_id:
                inserted = db.execute("INSERT OR IGNORE INTO canvas_resume_requests VALUES (?,?)", (row["id"], request_id))
                if not inserted.rowcount:
                    return self.status(data)
            updated = db.execute("UPDATE canvas_runs SET state='queued',stopped=0,error=NULL,attempt=attempt+1,updated=? "
                                 "WHERE id=? AND state IN ('failed','stopped','unknown')", (now(), row["id"]))
            if not updated.rowcount:
                raise ValueError("流程已在其他窗口恢复")
        self.executor.submit(self._execute, row["id"], row["attempt"] + 1)
        return self.status(data)

    def _update(self, run_id, attempt, **values):
        values["updated"] = now()
        for field in ("graph", "progress", "result"):
            if field in values:
                values[field] = encode(values[field])
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,stopped,attempt FROM canvas_runs WHERE id=?", (run_id,)).fetchone()
            if row["attempt"] != attempt or row["state"] not in RUNNING:
                return False
            if row["stopped"]:
                db.execute("UPDATE canvas_runs SET state='stopped',updated=? WHERE id=?", (now(), run_id))
                return False
            db.execute("UPDATE canvas_runs SET " + ",".join(key + "=?" for key in values) + " WHERE id=?", (*values.values(), run_id))
            return True

    def _merge_task(self, db, run, card):
        row = db.execute("SELECT graph FROM canvases WHERE id=?", (run["canvas_id"],)).fetchone()
        if not row:
            return
        graph = decode(row["graph"])
        target = next((item for item in graph["nodes"] if item["id"] == card["id"]), None)
        if target:
            target["data"].update(task_id=card["data"]["task_id"], result_revision=card["data"]["result_revision"])
            db.execute("UPDATE canvases SET graph=?,revision=revision+1,updated=? WHERE id=?",
                       (encode(graph), now(), run["canvas_id"]))

    def _execute(self, run_id, attempt=None):
        try:
            run = self._row(run_id)
            if attempt is None:
                attempt = run["attempt"]
            if run["attempt"] != attempt or run["state"] not in RUNNING:
                return
            graph, plan, outputs = run["graph"], run["plan"], run["result"]
            nodes = {node["id"]: node for node in graph["nodes"]}
            completed = run["progress"]["completed"]
            resumed_task = run["progress"].get("task_id")
            for index, entry in enumerate(plan["nodes"]):
                if index < completed:
                    continue
                current = self._row(run_id)
                if current["attempt"] != attempt or current["state"] not in RUNNING:
                    return
                if self.shutdown.is_set():
                    self._update(run_id, attempt, state="unknown", error="应用关闭时流程中断，请核对任务记录后继续")
                    return
                if current["stopped"]:
                    self._update(run_id, attempt, state="stopped")
                    return
                card = nodes[entry["id"]]
                if not self._update(run_id, attempt, state="running", progress={"completed": index, "total": len(plan["nodes"]), "current": card["id"]}):
                    return
                previous = card["data"].get("task_id")
                task = self.tasks.latest_attempt(previous) if previous else None
                resumed_complete = (index == completed and current["attempt"] > 0 and task and
                                    previous == resumed_task and task["state"] == "done")
                if resumed_complete and task["id"] != previous:
                    card["data"].update(task_id=task["id"], result_revision=task["snapshot"].get("input_revision", ""))
                    with self.store.session() as db:
                        db.execute("BEGIN IMMEDIATE")
                        live = db.execute("SELECT stopped,state,attempt FROM canvas_runs WHERE id=?", (run_id,)).fetchone()
                        if live["stopped"] or live["attempt"] != attempt or live["state"] not in RUNNING:
                            return
                        self._merge_task(db, run, card)
                if entry["action"] != "reuse" and not resumed_complete:
                    request = node_request(graph, card, self.tasks)
                    prepared = self.tasks.prepare_submission(request)
                    batch_id = uuid5(NAMESPACE_URL, f"{run_id}:{current['attempt']}:{card['id']}").hex
                    stopped = False
                    with self.store.session() as db:
                        db.execute("BEGIN IMMEDIATE")
                        live = db.execute("SELECT stopped,state,attempt FROM canvas_runs WHERE id=?", (run_id,)).fetchone()
                        if live["stopped"] or live["attempt"] != attempt or live["state"] not in RUNNING:
                            stopped = True
                        else:
                            self.tasks.enqueue(db, request | {"request_id": batch_id}, prepared=prepared)
                            saved = db.execute("SELECT id,snapshot FROM attempts WHERE batch_id=?", (batch_id,)).fetchone()
                            snapshot = decode(saved["snapshot"])
                            snapshot.update(canvas_id=run["canvas_id"], canvas_node_id=card["id"])
                            db.execute("UPDATE attempts SET snapshot=? WHERE id=?", (encode(snapshot), saved["id"]))
                            card["data"].update(task_id=saved["id"], result_revision=snapshot["input_revision"])
                            self._merge_task(db, run, card)
                            progress = {"completed": index, "total": len(plan["nodes"]),
                                        "current": card["id"], "task_id": saved["id"]}
                            db.execute("UPDATE canvas_runs SET graph=?,progress=?,updated=? WHERE id=?",
                                       (encode(graph), encode(progress), now(), run_id))
                    if stopped:
                        self._update(run_id, attempt, state="stopped")
                        return
                    while True:
                        if self.shutdown.wait(0.15):
                            self._update(run_id, attempt, state="unknown", error="应用关闭时已有任务提交，请核对后继续")
                            return
                        live = self._row(run_id)
                        if live["attempt"] != attempt or live["state"] not in RUNNING:
                            return
                        if live["stopped"]:
                            self._update(run_id, attempt, state="stopped")
                            return
                        task = self.tasks.latest_attempt(saved["id"])
                        if task["state"] not in TASK_RUNNING:
                            break
                if task is None or task["state"] != "done":
                    error = (task.get("error") or task["state"]) if task else "结果不存在"
                    state = "unknown" if task and task["state"] == "unknown" else "failed"
                    self._update(run_id, attempt, state=state, error=f"{entry['title']}：{error}")
                    return
                outputs.append(public_task(task, card["id"]))
                if not self._update(run_id, attempt, graph=graph, result=outputs,
                                    progress={"completed": index + 1, "total": len(plan["nodes"])}):
                    return
            self._update(run_id, attempt, state="done", error=None)
        except (ValueError, OSError, KeyError, TypeError, sqlite3.Error) as error:
            if attempt is not None:
                self._update(run_id, attempt, state="failed", error=str(error)[:1000])

    def history(self, data):
        canvas = self.canvases.load(data["id"])
        card = next((node for node in canvas["graph"]["nodes"] if node["id"] == data.get("card_id")), None)
        if card is None:
            raise ValueError("节点不存在")
        with self.store.session() as db:
            rows = db.execute("""
                WITH RECURSIVE roots(id,previous) AS (
                    SELECT id,previous FROM attempts WHERE id=?
                    UNION ALL
                    SELECT a.id,a.previous FROM attempts a JOIN roots ON roots.previous=a.id
                ), family(id) AS (
                    SELECT id FROM roots
                    UNION
                    SELECT a.id FROM attempts a JOIN family ON a.previous=family.id
                )
                SELECT * FROM attempts WHERE (json_extract(snapshot,'$.canvas_id')=?
                    AND json_extract(snapshot,'$.canvas_node_id')=?) OR id IN (SELECT id FROM family)
                ORDER BY created DESC,rowid DESC LIMIT 50
                """, (card["data"].get("task_id", ""), data["id"], card["id"])).fetchall()
        return {"items": [public_task(self.tasks.unpack(row), card["id"]) for row in rows]}
