"""本机工作流批次预检与独立行执行。"""
from base64 import b64decode
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from .canvas_inputs import node_request

from .store import decode, encode, now

BATCH_RUNNING = ("queued", "running")
TASK_RUNNING = ("queued", "submitting", "remote", "polling", "ready", "downloading")


def local_id(value):
    if not isinstance(value, str) or len(value) != 32 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("批次或预检标识无效")
    return value


class WorkflowBatches:
    def _configuration(self, graph, db=None):
        result = {}
        for card in graph["nodes"]:
            if card["data"]["mode"] != "generate":
                continue
            if db is None:
                node = self.tasks.catalog.node(card["data"]["node"])
            else:
                raw = db.execute(self.tasks.catalog.node_query() + " WHERE n.id=?", (card["data"]["node"],)).fetchone()
                if raw is None:
                    raise ValueError("工作流模型连接已删除，请重新配置并预检")
                node = self.tasks.catalog.node_data(raw)
            model = card["data"]["model"]
            binding = node["bindings"].get(model)
            if not binding:
                raise ValueError("工作流模型已删除，请重新配置并预检")
            result[card["id"]] = {"node": {key: node[key] for key in ("id", "account_id", "endpoint", "provider", "enabled", "account_enabled")},
                                   "model": model, "binding": {key: value for key, value in binding.items() if key != "label"}}
        return result

    def template(self, data):
        from .workflow_import import make_template
        current = self._workflow(data.get("id"))
        filename, content = make_template(self.input_schema(decode(current["graph"])), data.get("format", "txt"))
        from base64 import b64encode
        return {"filename": filename, "content": b64encode(content).decode("ascii")}

    def preview_batch(self, data):
        from .workflow_import import parse_table, freeze_inputs, MAX_TABLE_BYTES
        current = self._workflow(data.get("id"))
        graph = decode(current["graph"])
        schema = self.input_schema(graph)
        content = data.get("content")
        if not isinstance(content, str) or len(content) > ((MAX_TABLE_BYTES + 2) // 3) * 4:
            raise ValueError("导入文件无效或超过 18 MiB")
        try:
            raw = b64decode(content, validate=True)
        except ValueError as error:
            raise ValueError("导入文件编码无效") from error
        rows, errors, cache = [], [], {}
        configuration = self._configuration(graph)
        try:
            parsed = parse_table(raw, data.get("filename", ""), schema, data.get("media_root", ""))
        except (ValueError, OSError) as error:
            return {"preview_id": None, "workflow_id": current["id"], "rows": [],
                    "errors": getattr(error, "issues", [{"message": str(error)}]), "can_run": False}
        for row in parsed:
            try:
                frozen = freeze_inputs([row], schema, self.tasks.reference_directory, cache=cache)[0]
                row_graph = self._batch_graph(graph, frozen["inputs"])
                plan = self.canvases.execution.plan({"graph": row_graph})
                if not plan["can_run"]:
                    raise ValueError(plan["errors"][0]["message"])
                rows.append(frozen | {"errors": []})
            except (ValueError, OSError) as error:
                issue = {"line": row.get("line"), "message": str(error)}
                errors.append(issue)
                rows.append(row | {"errors": [str(error)]})
        preview_id = None
        if rows and not errors:
            preview_id = uuid4().hex
            with self.store.session() as db:
                db.execute("INSERT INTO workflow_previews VALUES (?,?,?,?,?,?,?,?)",
                           (preview_id, current["id"], current["revision"], encode(graph),
                            sha256(raw).hexdigest(), encode(rows), encode(configuration), now()))
        return {"preview_id": preview_id, "workflow_id": current["id"], "revision": current["revision"],
                "rows": rows, "errors": errors, "can_run": bool(preview_id)}

    @staticmethod
    def _batch_graph(graph, inputs):
        graph = deepcopy(graph)
        for node in graph["nodes"]:
            fields = node["data"]
            if fields["mode"] == "generate":
                fields.pop("task_id", None)
                fields.pop("result_revision", None)
                continue
            if node["type"] == "text" and fields.get("role") != "input":
                continue
            name = fields["input_name"]
            if node["type"] == "text":
                fields["text"] = inputs[name]
                continue
            pairs = [(name, "")]
            if node["type"] == "image" and fields.get("image_mode") == "first_last_frame":
                pairs.append((name + "_end", "end_"))
                if bool(inputs[name]) != bool(inputs[name + "_end"]):
                    raise ValueError("首尾帧须同时填写，或同时留空")
            for input_name, prefix in pairs:
                media = inputs[input_name]
                fields.pop(prefix + "url", None)
                fields.pop(prefix + "file", None)
                fields.pop(prefix + "name", None)
                if not media:
                    graph["edges"] = [edge for edge in graph["edges"] if edge["source"] != node["id"]]
                    continue
                fields[prefix + "file"] = media["file"]
                fields[prefix + "name"] = media["name"]
        return graph

    def start_batch(self, data):
        try:
            request_id = UUID(data.get("request_id")).hex
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("request_id 须为 UUID") from error
        preview_id = local_id(data.get("preview_id"))
        concurrency = data.get("concurrency", 2)
        if type(concurrency) is not int or not 1 <= concurrency <= 10:
            raise ValueError("批次并发须为 1 至 10")
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            preview = db.execute("SELECT * FROM workflow_previews WHERE id=?", (preview_id,)).fetchone()
            if preview is None:
                raise ValueError("预检记录不存在，请重新导入预检")
            existing = db.execute("SELECT id,preview_id FROM workflow_batches WHERE workflow_id=? AND request_id=?",
                                  (preview["workflow_id"], request_id)).fetchone()
            if existing:
                if existing["preview_id"] != preview_id:
                    raise ValueError("运行请求已用于其他预检，请使用新的请求标识")
                return self.batch_status({"batch_id": existing["id"]})
            current = db.execute("SELECT revision,graph FROM workflows WHERE id=?", (preview["workflow_id"],)).fetchone()
            if current is None or current["revision"] != preview["revision"] or current["graph"] != preview["graph"]:
                raise ValueError("已发布工作流版本已改变，请重新预检")
            if self._configuration(decode(preview["graph"])) != decode(preview["configuration"]):
                raise ValueError("供应商模型配置已改变，请重新预检")
            batch_id, stamp = uuid4().hex, now()
            graph = decode(preview["graph"])
            db.execute("INSERT INTO workflow_batches VALUES (?,?,?,?,?,?,'queued',?,?)",
                       (batch_id, preview["workflow_id"], request_id, preview_id, preview["revision"], concurrency, stamp, stamp))
            for index, row in enumerate(decode(preview["rows"])):
                row_id = uuid5(NAMESPACE_URL, batch_id + ":" + str(index)).hex
                row_graph = self._batch_graph(graph, row["inputs"])
                db.execute("INSERT INTO workflow_batch_rows VALUES (?,?,?,?,?,?,'queued',?,'[]',NULL,?,?)",
                           (row_id, batch_id, row["line"], encode(row["inputs"]), row["output_directory"], encode(row_graph),
                            encode({"completed": 0, "total": sum(n["data"]["mode"] == "generate" for n in row_graph["nodes"])}), stamp, stamp))
        self._schedule_batch(batch_id)
        return self.batch_status({"batch_id": batch_id})

    def list_batches(self, identity):
        with self.store.session() as db:
            return [dict(row) for row in db.execute(
                "SELECT id AS batch_id,workflow_id,revision,concurrency,state,created,updated FROM workflow_batches "
                "WHERE workflow_id=? ORDER BY rowid DESC LIMIT 100", (local_id(identity),))]

    def batch_status(self, data):
        with self.store.session() as db:
            batch = db.execute("SELECT * FROM workflow_batches WHERE id=?", (local_id(data.get("batch_id")),)).fetchone()
            if batch is None:
                raise ValueError("工作流批次不存在")
            rows = []
            for row in db.execute("SELECT id,line,state,progress,result,error,output_directory,updated,graph FROM workflow_batch_rows "
                                  "WHERE batch_id=? ORDER BY line,id", (batch["id"],)):
                item = dict(row)
                for field in ("progress", "result"):
                    item[field] = decode(item[field])
                item["current"] = item["progress"].get("current")
                item.update(self._row_retry_info(db, item))
                item.pop("graph")
                rows.append(item)
        return dict(batch) | {"batch_id": batch["id"], "rows": rows,
                              "progress": {"completed": sum(row["state"] == "done" for row in rows), "total": len(rows)}}

    def batch_file(self, batch_id, row_id, index):
        with self.store.session() as db:
            row = db.execute("SELECT result,output_directory FROM workflow_batch_rows WHERE id=? AND batch_id=? AND state='done'",
                             (local_id(row_id), local_id(batch_id))).fetchone()
        if row is None or type(index) is not int:
            raise ValueError("工作流输出文件不存在")
        result = decode(row["result"])
        files = result.get("files", []) if isinstance(result, dict) else []
        if not 0 <= index < len(files):
            raise ValueError("工作流输出文件索引无效")
        path = Path(files[index])
        if path.is_symlink() or path.resolve().parent != Path(row["output_directory"]).resolve() or not path.is_file():
            raise ValueError("工作流输出文件不存在或已移动")
        return path

    def stop_batch(self, data):
        batch_id = local_id(data.get("batch_id"))
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM workflow_batches WHERE id=?", (batch_id,)).fetchone():
                raise ValueError("工作流批次不存在")
            db.execute("UPDATE workflow_batches SET state='stopped',updated=? WHERE id=? AND state IN ('queued','running')",
                       (now(), batch_id))
            db.execute("UPDATE workflow_batch_rows SET state='stopped',updated=? WHERE batch_id=? AND state IN ('queued','running')",
                       (now(), batch_id))
        return self.batch_status(data)

    def _batch_node_task(self, db, row_id, card):
        request_id = uuid5(NAMESPACE_URL, row_id + ":" + card["id"]).hex
        row = db.execute("""
            WITH RECURSIVE chain AS (
                SELECT *,0 AS depth FROM attempts WHERE batch_id=? AND previous IS NULL
                UNION ALL
                SELECT attempts.*,chain.depth+1 FROM attempts JOIN chain ON attempts.previous=chain.id
            ) SELECT * FROM chain ORDER BY depth DESC LIMIT 1
        """, (request_id,)).fetchone()
        return self.tasks.unpack(row) if row else None

    def _row_retry_info(self, db, row):
        graph = decode(row["graph"])
        tasks = [task for card in graph["nodes"] if card["data"]["mode"] == "generate"
                 if (task := self._batch_node_task(db, row["id"], card))]
        task = next((task for task in tasks if task["state"] != "done"), tasks[-1] if tasks else None)
        reason = ""
        if row["state"] not in ("failed", "unknown", "stopped"):
            reason = "此行正在运行或已完成"
        elif any(task["state"] == "unknown" for task in tasks):
            reason = "任务是否受理仍未知，请先在任务记录核对，不能直接重试"
        return {"task_id": task["id"] if task else None, "task_state": task["state"] if task else None,
                "can_retry": not reason, "retry_reason": reason}

    def retry_batch_row(self, data):
        batch_id, row_id = local_id(data.get("batch_id")), local_id(data.get("row_id"))
        try:
            request_id = UUID(data.get("request_id")).hex
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("request_id 须为 UUID") from error
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM workflow_batch_rows WHERE id=? AND batch_id=?", (row_id, batch_id)).fetchone()
            if row is None:
                raise ValueError("工作流批次行不存在")
            progress = decode(row["progress"])
            requests = progress.get("retry_requests", [])
            if request_id in requests:
                return self.batch_status({"batch_id": batch_id})
            info = self._row_retry_info(db, row)
            if not info["can_retry"]:
                raise ValueError(info["retry_reason"])
            progress.update(generation=progress.get("generation", 0) + 1, retry_requests=requests + [request_id])
            db.execute("UPDATE workflow_batch_rows SET state='queued',progress=?,error=NULL,updated=? WHERE id=?",
                       (encode(progress), now(), row_id))
            db.execute("UPDATE workflow_batches SET state='queued',updated=? WHERE id=?", (now(), batch_id))
        self._schedule_batch(batch_id)
        return self.batch_status({"batch_id": batch_id})

    def _schedule_batch(self, batch_id):
        with self.lock:
            if batch_id not in self.batch_active and not self.stop_event.is_set():
                self.batch_active.add(batch_id)
                self.batch_executor.submit(self._run_batch, batch_id)

    def _run_batch(self, batch_id):
        try:
            while not self.stop_event.is_set():
                scheduled = []
                with self.store.session() as db:
                    db.execute("BEGIN IMMEDIATE")
                    batch = db.execute("SELECT state,concurrency FROM workflow_batches WHERE id=?", (batch_id,)).fetchone()
                    if batch["state"] not in BATCH_RUNNING:
                        return
                    db.execute("UPDATE workflow_batches SET state='running',updated=? WHERE id=?", (now(), batch_id))
                    running = db.execute("SELECT COUNT(*) FROM workflow_batch_rows WHERE batch_id=? AND state='running'",
                                         (batch_id,)).fetchone()[0]
                    for row in db.execute("SELECT id,progress FROM workflow_batch_rows WHERE batch_id=? AND state='queued' "
                                          "ORDER BY line,id LIMIT ?", (batch_id, max(0, batch["concurrency"] - running))).fetchall():
                        db.execute("UPDATE workflow_batch_rows SET state='running',updated=? WHERE id=?", (now(), row["id"]))
                        scheduled.append((row["id"], decode(row["progress"]).get("generation", 0)))
                    states = [row[0] for row in db.execute("SELECT state FROM workflow_batch_rows WHERE batch_id=?", (batch_id,))]
                    if not any(state in BATCH_RUNNING for state in states):
                        state = "done" if all(state == "done" for state in states) else "unknown" if "unknown" in states else "failed"
                        db.execute("UPDATE workflow_batches SET state=?,updated=? WHERE id=?", (state, now(), batch_id))
                        return
                for row_id, generation in scheduled:
                    self.row_executor.submit(self._run_batch_row, row_id, generation)
                self.stop_event.wait(0.1)
        finally:
            if self.stop_event.is_set():
                with self.store.session() as db:
                    db.execute("UPDATE workflow_batches SET state='unknown',updated=? WHERE id=? AND state IN ('queued','running')",
                               (now(), batch_id))
            with self.lock:
                self.batch_active.discard(batch_id)
            if not self.stop_event.is_set():
                with self.store.session() as db:
                    pending = db.execute("SELECT 1 FROM workflow_batches WHERE id=? AND state IN ('queued','running')",
                                         (batch_id,)).fetchone()
                if pending:
                    self._schedule_batch(batch_id)

    @staticmethod
    def _row_active(db, row_id, generation):
        return db.execute("SELECT 1 FROM workflow_batch_rows r JOIN workflow_batches b ON b.id=r.batch_id "
                          "WHERE r.id=? AND r.state='running' AND b.state IN ('queued','running') "
                          "AND COALESCE(json_extract(r.progress,'$.generation'),0)=?", (row_id, generation)).fetchone()

    def _update_batch_row(self, row_id, generation, **values):
        values["updated"] = now()
        for field in ("graph", "progress", "result"):
            if field in values:
                values[field] = encode(values[field])
        assignments = ["progress=json_patch(progress,?)" if key == "progress" else key + "=?" for key in values]
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._row_active(db, row_id, generation):
                return False
            db.execute("UPDATE workflow_batch_rows SET " + ",".join(assignments) + " WHERE id=?", (*values.values(), row_id))
            return True

    def _prepare_batch_node(self, row_id, generation, graph, card, configuration):
        with self.store.session() as db:
            task = self._batch_node_task(db, row_id, card)
        prepared = None
        if task is None:
            request = node_request(graph, card, self.tasks)
            prepared = self.tasks.prepare_submission(request)
            expected, snapshot = configuration[card["id"]], prepared[0]
            if (any(snapshot["node"][key] != expected["node"][key] for key in ("id", "account_id", "endpoint", "provider"))
                    or snapshot["endpoint"] != expected["binding"]["endpoint"]):
                raise ValueError("供应商模型配置已改变，本行停止；请重新预检")
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._row_active(db, row_id, generation):
                return None
            task = self._batch_node_task(db, row_id, card)
            if task is None:
                if self._configuration({"nodes": [card]}, db)[card["id"]] != configuration[card["id"]]:
                    raise ValueError("供应商模型配置已改变，本行停止；请重新预检")
                request_id = uuid5(NAMESPACE_URL, row_id + ":" + card["id"]).hex
                self.tasks.enqueue(db, request | {"request_id": request_id}, prepared=prepared)
                task = self._batch_node_task(db, row_id, card)
                batch_id = db.execute("SELECT batch_id FROM workflow_batch_rows WHERE id=?", (row_id,)).fetchone()[0]
                snapshot = task["snapshot"] | {"workflow_batch_id": batch_id, "workflow_row_id": row_id,
                                               "workflow_node_id": card["id"]}
                db.execute("UPDATE attempts SET snapshot=? WHERE id=?", (encode(snapshot), task["id"]))
                task["snapshot"] = snapshot
            elif generation:
                action = {"failed": "retry", "cancelled": "retry", "poll_failed": "poll", "download_failed": "download"}.get(task["state"])
                if action:
                    self.tasks.action_in(db, task["id"], action)
                    task = self._batch_node_task(db, row_id, card)
            return task

    def _run_batch_row(self, row_id, generation=0):
        from .workflow_output import stage_outputs, publish_staged, cleanup_staged
        from .canvas_execution import ordered_nodes
        try:
            with self.store.session() as db:
                if not self._row_active(db, row_id, generation):
                    return
                row = dict(db.execute("SELECT * FROM workflow_batch_rows WHERE id=?", (row_id,)).fetchone())
                configuration = decode(db.execute("SELECT p.configuration FROM workflow_previews p "
                                                   "JOIN workflow_batches b ON b.preview_id=p.id WHERE b.id=?",
                                                   (row["batch_id"],)).fetchone()["configuration"])
            graph = decode(row["graph"])
            nodes, _, _, order = ordered_nodes(graph)
            cards = [nodes[key] for key in order if nodes[key]["data"]["mode"] == "generate"]
            results = []
            for index, card in enumerate(cards):
                if self.stop_event.is_set():
                    return
                task = self._prepare_batch_node(row_id, generation, graph, card, configuration)
                if task is None:
                    return
                card["data"].update(task_id=task["id"], result_revision=task["snapshot"]["input_revision"])
                progress = {"completed": index, "total": len(cards), "current": card["id"], "task_id": task["id"]}
                if not self._update_batch_row(row_id, generation, graph=graph, progress=progress):
                    return
                attempt = task
                while attempt["state"] in TASK_RUNNING and not self.stop_event.wait(0.1):
                    if not self._update_batch_row(row_id, generation, progress=progress):
                        return
                    attempt = self.tasks.latest_attempt(task["id"])
                if self.stop_event.is_set():
                    self._update_batch_row(row_id, generation, state="unknown", error="应用关闭，原任务保留且不会自动重发")
                    return
                if attempt["state"] != "done":
                    self._update_batch_row(row_id, generation, state="unknown" if attempt["state"] == "unknown" else "failed",
                                           error=attempt.get("error") or attempt["state"])
                    return
                card["data"].update(task_id=attempt["id"], result_revision=attempt["snapshot"]["input_revision"])
                results.append({"node_id": card["id"], "task_id": attempt["id"], "kind": attempt["snapshot"]["kind"],
                                "text": (attempt.get("remote") or {}).get("text", ""), "outputs": attempt.get("outputs") or []})
                if not self._update_batch_row(row_id, generation, graph=graph, result=results,
                                              progress={"completed": index + 1, "total": len(cards), "current": None,
                                                        "task_id": attempt["id"]}):
                    return
            staged = stage_outputs(graph, results, row["output_directory"], row_id)
            try:
                with self.store.session() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if not self._row_active(db, row_id, generation):
                        return
                    files = publish_staged(staged)
                    db.execute("UPDATE workflow_batch_rows SET state='done',result=?,updated=? WHERE id=?",
                               (encode({"outputs": results, "files": files}), now(), row_id))
            finally:
                cleanup_staged(staged)
        except Exception as error:
            self._update_batch_row(row_id, generation, state="failed", error=str(error)[:1000])
