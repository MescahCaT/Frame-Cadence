from math import isfinite
import re
from uuid import UUID, uuid4

from .canvas_inputs import node_request
from .canvas_validation import CanvasValidationError, collect_node_issue
from .config import DEFAULT_SETTINGS, IMAGE_MODES, MAX_TEXT_LENGTH, MODEL_BY_ID, PROMPT_LIMITS, TASK_FINISHED
from .provider import https_url
from .references import MEDIA_TYPES, reference_file
from .store import decode, encode, now
from .tasks import input_revision


def identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9-]{36}", value):
        raise ValueError("画布标识无效")
    return value


def coordinates(value, *keys):
    if not isinstance(value, dict):
        raise ValueError("画布坐标无效")
    result = {key: value.get(key) for key in keys}
    if not all(type(number) in (int, float) and isfinite(number) for number in result.values()):
        raise ValueError("画布坐标无效")
    return result


def active_task(db, task_id):
    row = db.execute("""
        WITH RECURSIVE children(id, state, depth) AS (
            SELECT id, state, 0 FROM attempts WHERE id=?
            UNION ALL
            SELECT attempts.id, attempts.state, children.depth+1 FROM attempts
            JOIN children ON attempts.previous=children.id
        )
        SELECT state FROM children ORDER BY depth DESC LIMIT 1
    """, (task_id,)).fetchone()
    return row and row["state"] not in TASK_FINISHED


def active_canvas_tasks(db, canvas_id):
    return {row["node_id"]: row["id"] for row in db.execute(
        "SELECT id,json_extract(snapshot,'$.canvas_node_id') AS node_id FROM attempts "
        "WHERE json_extract(snapshot,'$.canvas_id')=? AND state NOT IN ('done','failed','cancelled') "
        "AND NOT EXISTS (SELECT 1 FROM attempts child WHERE child.previous=attempts.id) "
        "ORDER BY rowid", (canvas_id,)) if row["node_id"]}


def version_limit(db):
    row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
    settings = decode(row["value"]) if row else {}
    return settings.get("canvas_version_limit", DEFAULT_SETTINGS["canvas_version_limit"])


class Canvases:
    def __init__(self, store, reference_directory):
        self.store = store
        self.reference_directory = reference_directory

    def guard_idle(self, db, canvas_id):
        execution = getattr(self, "execution", None)
        if execution is not None:
            execution.ensure_idle(db, canvas_id)

    @staticmethod
    def checkpoint(db, canvas_id, revision, name, graph):
        previous = db.execute("SELECT name,graph FROM canvas_versions WHERE canvas_id=? ORDER BY id DESC LIMIT 1",
                              (canvas_id,)).fetchone()
        if previous and previous["name"] == name and previous["graph"] == graph:
            return
        db.execute("INSERT INTO canvas_versions(canvas_id,revision,name,graph,created) VALUES (?,?,?,?,?)",
                   (canvas_id, revision, name, graph, now()))
        db.execute("DELETE FROM canvas_versions WHERE canvas_id=? AND id NOT IN "
                   "(SELECT id FROM canvas_versions WHERE canvas_id=? ORDER BY id DESC LIMIT ?)",
                   (canvas_id, canvas_id, version_limit(db)))

    def list(self):
        with self.store.session() as db:
            return [dict(row) for row in db.execute(
                "SELECT id, name FROM canvases ORDER BY updated DESC, rowid DESC"
            )]

    def load(self, canvas_id):
        with self.store.session() as db:
            row = db.execute("SELECT * FROM canvases WHERE id = ?", (identity(canvas_id),)).fetchone()
        if row is None:
            raise ValueError("画布不存在")
        return dict(id=row["id"], name=row["name"], revision=row["revision"], graph=self.graph(decode(row["graph"])))

    def media(self, file_id, kind):
        if kind not in ("image", "video"):
            raise ValueError("画布素材类型无效")
        return reference_file(self.reference_directory, file_id, kind)

    def graph(self, data):
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("画布格式无效")
        viewport = coordinates(data["viewport"], "x", "y", "zoom")
        if not 0.1 <= viewport["zoom"] <= 4:
            raise ValueError("画布缩放无效")
        if not isinstance(data.get("nodes"), list) or not isinstance(data.get("edges"), list):
            raise ValueError("卡片或连线格式无效")
        nodes, node_ids = [], set()
        input_names = set()
        issues = []
        for node in data["nodes"]:
            with collect_node_issue(issues, node):
                node_id = identity(node["id"])
                kind = node["type"]
                if node_id in node_ids or kind not in ("text", "image", "video", "llm"):
                    raise ValueError("卡片类型或标识无效")
                fields = node["data"]
                if not isinstance(fields, dict):
                    raise ValueError("卡片内容无效")
                text = fields.get("text", "")
                if not isinstance(text, str) or len(text) > MAX_TEXT_LENGTH:
                    raise ValueError("单张卡片最多支持 20000 字")
                mode = "generate" if kind == "llm" else fields.get("mode", "input")
                kind = "text" if kind == "llm" else kind
                if mode not in ("input", "generate"):
                    raise ValueError("节点模式无效")
                content = {"text": text, "mode": mode}
                for key, limit in (("title", 80), ("description", 2000), ("group", 80)):
                    value = fields.get(key, "")
                    if not isinstance(value, str) or len(value) > limit:
                        label = {"title": "名称", "description": "备注", "group": "分组"}[key]
                        raise ValueError(f"节点{label}最多支持 {limit} 字")
                    content[key] = value
                result_revision = fields.get("result_revision", "")
                if not isinstance(result_revision, str) or (result_revision and not re.fullmatch(r"[a-f0-9]{64}", result_revision)):
                    raise ValueError("节点结果版本无效")
                content["result_revision"] = result_revision
                input_order = fields.get("input_order", [])
                if not isinstance(input_order, list) or any(not isinstance(item, str) for item in input_order):
                    raise ValueError("节点输入顺序无效")
                if len(input_order) != len(set(input_order)):
                    raise ValueError("节点输入顺序不能重复")
                content["input_order"] = [identity(item) for item in input_order]
                if kind == "image":
                    image_mode = fields.get("image_mode", "reference")
                    if image_mode not in IMAGE_MODES:
                        raise ValueError("图片模式无效")
                    content["image_mode"] = image_mode
                if kind == "text" and mode == "input":
                    role = fields.get("role", "input")
                    input_name = fields.get("input_name", "input_" + node_id[:8])
                    if role not in ("fixed", "input"):
                        raise ValueError("文本节点用途无效")
                    if not isinstance(input_name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", input_name):
                        if role == "input":
                            raise ValueError("输入字段名须以小写英文字母开头，且仅含小写字母、数字和下划线")
                        input_name = "input_" + node_id[:8]
                    input_label = fields.get("input_label", input_name)
                    if not isinstance(input_label, str) or not 1 <= len(input_label.strip()) <= 80:
                        if role == "input":
                            raise ValueError("输入字段显示名称须为 1 至 80 字")
                        input_label = input_name
                    content.update(role=role, input_name=input_name, input_label=input_label.strip())
                elif kind in ("image", "video") and mode == "input":
                    input_name = fields.get("input_name", "input_" + node_id[:8])
                    if not isinstance(input_name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", input_name):
                        raise ValueError("输入字段名须以小写英文字母开头，且仅含小写字母、数字和下划线")
                    input_label = fields.get("input_label", input_name)
                    if not isinstance(input_label, str) or not 1 <= len(input_label.strip()) <= 80:
                        raise ValueError("输入字段显示名称须为 1 至 80 字")
                    content.update(input_name=input_name, input_label=input_label.strip())
                if mode == "input" and (kind != "text" or content.get("role") == "input"):
                    names = {content["input_name"]}
                    if kind == "image" and content["image_mode"] == "first_last_frame":
                        names.add(content["input_name"] + "_end")
                    if names & input_names:
                        raise ValueError("用户输入字段名不能重复")
                    input_names.update(names)
                if mode == "generate" or any(key in fields for key in ("node", "task_id", "model")):
                    system, service, task_id = (fields.get(key, "") for key in ("system", "node", "task_id"))
                    if not isinstance(system, str) or len(system) > MAX_TEXT_LENGTH:
                        raise ValueError("系统提示词最多支持 20000 字")
                    if any(not isinstance(value, str) or (value and not re.fullmatch(r"[a-f0-9]{32}", value))
                           for value in (service, task_id)):
                        raise ValueError("语言模型节点或任务标识无效")
                    content.update(system=system, node=service, task_id=task_id)
                    model, params = fields.get("model", ""), fields.get("params", {})
                    if not model and task_id:
                        with self.store.session() as db:
                            attempt = db.execute("SELECT snapshot FROM attempts WHERE id=?", (task_id,)).fetchone()
                        if attempt:
                            model = decode(attempt["snapshot"])["model"]
                    if model and (not isinstance(model, str) or model not in MODEL_BY_ID or MODEL_BY_ID[model]["kind"] != kind):
                        raise ValueError("模型类型与节点不符")
                    if not isinstance(model, str) or not isinstance(params, dict):
                        raise ValueError("节点模型参数无效")
                    content.update(model=model, params=params)
                if kind in ("image", "video"):
                    for prefix in (("", "end_") if kind == "image" else ("",)):
                        if prefix + "file" in fields:
                            file_id, name = fields[prefix + "file"], fields.get(prefix + "name")
                            if not isinstance(name, str) or not name.strip() or len(name) > 255:
                                raise ValueError("画布素材文件名无效")
                            if not isinstance(file_id, str) or not re.fullmatch(r"[a-f0-9]{64}\.[a-z0-9]{2,4}", file_id):
                                raise ValueError("画布素材标识无效")
                            if not MEDIA_TYPES.get(file_id.rsplit(".", 1)[1], "").startswith(kind + "/"):
                                raise ValueError("画布素材类型无效")
                            content.update({prefix + "file": file_id, prefix + "name": name})
                        if prefix + "url" in fields and mode == "input":
                            url = fields[prefix + "url"]
                            https_url(url)
                            if len(url) > 4000:
                                raise ValueError("输入素材地址过长")
                            content[prefix + "url"] = url
                nodes.append(dict(id=node_id, type=kind, position=coordinates(node["position"], "x", "y"),
                                  data=content))
                node_ids.add(node_id)
        if issues:
            raise CanvasValidationError(issues)
        edges, connections = [], set()
        for edge in data["edges"]:
            source, target = edge["source"], edge["target"]
            if source not in node_ids or target not in node_ids or source == target or (source, target) in connections:
                raise ValueError("画布连线无效")
            connections.add((source, target))
            edges.append(dict(id=f"{source}:{target}", source=source, target=target))
        for node in nodes:
            incoming = [edge["source"] for edge in edges if edge["target"] == node["id"]]
            explicit = [source for source in node["data"]["input_order"] if source in incoming]
            node["data"]["input_order"] = explicit + [source for source in incoming if source not in explicit]
        return dict(version=1, nodes=nodes, edges=edges, viewport=viewport)

    def save(self, data):
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.write(db, data)

    def copy(self, data):
        """复制当前编辑图，保留模型配置，移除本机任务关联。"""
        graph = self.graph(data["graph"])
        mapping = {node["id"]: str(uuid4()) for node in graph["nodes"]}
        for node in graph["nodes"]:
            node["id"] = mapping[node["id"]]
            fields = node["data"]
            fields["input_order"] = [mapping[source] for source in fields["input_order"]]
            fields.pop("task_id", None)
            fields["result_revision"] = ""
        for edge in graph["edges"]:
            edge["source"], edge["target"] = mapping[edge["source"]], mapping[edge["target"]]
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("请输入画布名称")
        saved = self.save({"id": str(uuid4()), "name": name.strip()[:117] + " 副本", "revision": 0, "graph": graph})
        return self.load(saved["id"])

    def delete(self, data):
        canvas_id, revision = identity(data["id"]), data.get("revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("画布版本无效")
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            self.guard_idle(db, canvas_id)
            row = db.execute("SELECT graph,revision FROM canvases WHERE id=?", (canvas_id,)).fetchone()
            if row is None:
                raise ValueError("画布不存在")
            if row["revision"] != revision:
                raise ValueError("画布已在其他窗口更新，请重新打开后再删除")
            if db.execute("SELECT 1 FROM workflows WHERE canvas_id=?", (canvas_id,)).fetchone():
                raise ValueError("请先在循环接口中停用此画布的接口，再删除画布")
            for node in decode(row["graph"])["nodes"]:
                task_id = node["data"].get("task_id")
                if task_id and active_task(db, task_id):
                    raise ValueError("画布仍有进行中或待核对的任务，请处理完成后再删除")
            db.execute("DELETE FROM canvases WHERE id=?", (canvas_id,))
        return {"id": canvas_id, "deleted": True}

    def write(self, db, data, task_node_id=None):
        canvas_id = identity(data["id"])
        if not isinstance(data.get("name"), str):
            raise ValueError("画布名称无效")
        name, revision = data["name"].strip(), data["revision"]
        if not 0 < len(name) <= 120 or type(revision) is not int or not 0 <= revision < 2**53:
            raise ValueError("画布名称或版本无效")
        if type(data.get("checkpoint", True)) is not bool:
            raise ValueError("保存版本选项无效")
        graph = self.graph(data["graph"])
        execution = getattr(self, "execution", None)
        if execution is not None:
            execution.guard_changes(db, canvas_id, graph)
        current = db.execute("SELECT graph FROM canvases WHERE id=?", (canvas_id,)).fetchone()
        previous = {node["id"]: node for node in decode(current["graph"])["nodes"]} if current else {}
        nodes = {node["id"]: node for node in graph["nodes"]}
        active = active_canvas_tasks(db, canvas_id)
        for node_id, node in previous.items():
            task_id = node["data"].get("task_id")
            if task_id and active_task(db, task_id):
                active.setdefault(node_id, task_id)
        if active.keys() - nodes.keys():
            raise ValueError("正在生成或待核对的节点不可删除")
        protected = execution.protected_nodes(db, canvas_id) if execution is not None else set()
        for node_id in (active.keys() | protected) - {task_node_id}:
            if node_id in nodes and node_id in previous:
                for field in ("task_id", "result_revision"):
                    if field in previous[node_id]["data"]:
                        nodes[node_id]["data"][field] = previous[node_id]["data"][field]
            if node_id in active:
                nodes[node_id]["data"]["task_id"] = active[node_id]
        graph = encode(graph)
        if revision == 0:
            result = db.execute(
                "INSERT INTO canvases VALUES (?, ?, ?, ?, 1) ON CONFLICT(id) DO NOTHING",
                (canvas_id, name, graph, now()),
            )
        else:
            result = db.execute(
                "UPDATE canvases SET name=?, graph=?, updated=?, revision=revision+1 WHERE id=? AND revision=?",
                (name, graph, now(), canvas_id, revision),
            )
        if result.rowcount != 1:
            raise ValueError("画布已在其他窗口更新。可另存为新画布，保留当前编辑。")
        if data.get("checkpoint", True):
            self.checkpoint(db, canvas_id, revision + 1, name, graph)
        return dict(id=canvas_id, name=name, revision=revision + 1)

    def run(self, data, tasks):
        """原子保存画布与任务关联，重复请求不重复入队。"""
        canvas_id, card_id = identity(data["id"]), identity(data["card_id"])
        try:
            batch_id = UUID(data["request_id"]).hex
        except (ValueError, AttributeError, TypeError) as error:
            raise ValueError("运行请求标识无效") from error
        graph = self.graph(data["graph"])
        card = next((node for node in graph["nodes"] if node["id"] == card_id
                     and node["data"]["mode"] == "generate"), None)
        if card is None:
            raise ValueError("请将节点切换为 AI 生成模式")
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            execution = getattr(self, "execution", None)
            stored = db.execute("SELECT * FROM canvases WHERE id=?", (canvas_id,)).fetchone()
            previous = next((node for node in decode(stored["graph"])["nodes"] if node["id"] == card_id),
                            None) if stored else None
            existing = db.execute("SELECT id FROM attempts WHERE batch_id=?", (batch_id,)).fetchone()
            if existing:
                if not previous or previous["data"].get("task_id") != existing["id"]:
                    raise ValueError("运行请求标识已被使用")
                return dict(id=canvas_id, name=stored["name"], revision=stored["revision"], task_id=existing["id"],
                            result_revision=previous["data"].get("result_revision", ""))
            if execution is not None:
                execution.guard_changes(db, canvas_id, graph, card_id)
            task_ids = {node["data"].get("task_id") for node in (card, previous) if node}
            if card_id in active_canvas_tasks(db, canvas_id):
                raise ValueError("此卡片已有进行中或受理待确认的任务，请先在任务记录核对状态")
            for task_id in task_ids - {None, ""}:
                if active_task(db, task_id):
                    raise ValueError("此卡片已有进行中或受理待确认的任务，请先在任务记录核对状态")
            execution = getattr(self, "execution", None)
            if execution is not None:
                execution.assert_inputs_current(graph, card)
            fields = card["data"]
            request = node_request(graph, card, tasks)
            tasks.enqueue(db, request | {"request_id": batch_id})
            fields["model"] = request["model"]
            attempt = db.execute("SELECT id,snapshot FROM attempts WHERE batch_id=?", (batch_id,)).fetchone()
            task_id = attempt["id"]
            snapshot = decode(attempt["snapshot"])
            snapshot.update(canvas_id=canvas_id, canvas_node_id=card_id)
            db.execute("UPDATE attempts SET snapshot=? WHERE id=?", (encode(snapshot), task_id))
            fields["result_revision"] = snapshot["input_revision"]
            fields["task_id"] = task_id
            saved = self.write(db, data | {"graph": graph}, task_node_id=card_id)
        return saved | {"task_id": task_id, "result_revision": fields["result_revision"]}

    def preview(self, data, tasks):
        graph = self.graph(data["graph"])
        card_id = identity(data["card_id"])
        card = next((node for node in graph["nodes"] if node["id"] == card_id), None)
        if card is None:
            raise ValueError("节点不存在")
        request = node_request(graph, card, tasks)
        snapshot, prompts = tasks.prepare_submission(request)
        params = dict(snapshot["params"])
        system = params.pop("system", "")
        provider = snapshot["node"].get("provider", "fal")
        note = ("此处为应用提交内容；Muse 会按图片角色、比例和时长追加生成模板。远端模板未在本次预览中查询。"
                if provider == "muse" else
                "图片/视频将和文字一起提交给文本模型；预检可能查询本机服务的附件能力，不会发起生成。"
                if card["type"] == "text" and snapshot.get("references") else
                "此处为应用提交内容；供应商可能进一步转换或扩写。")
        return {"card_id": card_id, "model": snapshot["model"], "provider": provider,
                "prompt": prompts[0], "system": system, "params": params,
                "references": snapshot.get("references", []), "characters": len(prompts[0]),
                "limit": PROMPT_LIMITS[card["type"]], "input_revision": input_revision(snapshot, prompts[0]),
                "template_note": note}
