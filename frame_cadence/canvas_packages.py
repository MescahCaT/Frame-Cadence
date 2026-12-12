from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
from uuid import NAMESPACE_URL, uuid4, uuid5
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile
from zlib import error as CompressionError

from .canvases import active_task, identity, version_limit
from .config import MODEL_BY_ID
from .references import MAX_FILE, MEDIA_TYPES, reference_file, save_reference
from .store import decode, encode, now

FORMAT = "catswitch.workflow"
VERSION = 1
MAX_PACKAGE = 100 * 1024 * 1024
MAX_MANIFEST = 2 * 1024 * 1024
MAX_ENTRIES = 1001
ASSET_PATH = re.compile(r"assets/([a-f0-9]{64}\.[a-z0-9]{2,4})")
NODE_FIELDS = {"text", "mode", "title", "description", "group", "input_order", "image_mode", "role",
               "input_name", "input_label", "system", "model", "params", "file", "name", "end_file", "end_name"}


def package_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")[:100]
    return (value or "workflow") + ".zip"


def portable_model(value):
    return (isinstance(value, str) and len(value) <= 200 and "://" not in value
            and not value.startswith(("/", "\\")) and "\\" not in value
            and not re.match(r"^[A-Za-z]:", value))


def package_bytes(data):
    value = data.get("package")
    if not isinstance(value, str) or len(value) > (MAX_PACKAGE + 2) // 3 * 4:
        raise ValueError("工作流包无效或超过 100 MiB")
    try:
        result = b64decode(value, validate=True)
    except ValueError:
        raise ValueError("工作流包不是有效的 Base64") from None
    if not result or len(result) > MAX_PACKAGE:
        raise ValueError("工作流包无效或超过 100 MiB")
    return result


def encode_package(document, assets):
    manifest = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(manifest) > MAX_MANIFEST or len(manifest) + sum(map(len, assets.values())) > MAX_PACKAGE:
        raise ValueError("工作流及素材合计超过 100 MiB 或配置超过 2 MiB")
    target = BytesIO()
    with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("workflow.json", manifest)
        for path, content in assets.items():
            archive.writestr(path, content)
    content = target.getvalue()
    if len(content) > MAX_PACKAGE:
        raise ValueError("工作流包超过 100 MiB")
    return content


def remap_graph(graph):
    graph = deepcopy(graph)
    ids = {node["id"]: str(uuid4()) for node in graph["nodes"]}
    for node in graph["nodes"]:
        node["id"] = ids[node["id"]]
        node["data"]["input_order"] = [ids[source] for source in node["data"].get("input_order", [])]
        node["data"].pop("task_id", None)
        node["data"]["result_revision"] = ""
    for edge in graph["edges"]:
        edge["source"], edge["target"] = ids[edge["source"]], ids[edge["target"]]
    return graph


class CanvasPackages:
    def __init__(self, store, canvases, tasks):
        self.store, self.canvases, self.tasks = store, canvases, tasks

    def _source(self, data):
        if "graph" in data:
            name = data.get("name", "未命名工作流")
            graph = self.canvases.graph(data["graph"])
        else:
            canvas = self.canvases.load(data.get("id"))
            name, graph = canvas["name"], canvas["graph"]
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
            raise ValueError("工作流名称须为 1 至 120 字")
        return name.strip(), graph

    def _portable(self, data, include_assets):
        name, graph = self._source(data)
        graph = deepcopy(graph)
        requirements, assets, manifest_assets = [], {}, {}
        description = data.get("description", "")
        if not isinstance(description, str) or len(description) > 2000:
            raise ValueError("工作流说明最多 2000 字")
        for node in graph["nodes"]:
            fields = node["data"]
            if fields["mode"] == "generate":
                provider, binding = MODEL_BY_ID.get(fields.get("model"), {}).get("provider", "fal"), ""
                if fields.get("node"):
                    try:
                        connection = self.tasks.catalog.node(fields["node"])
                    except ValueError:
                        connection = None
                    if connection:
                        provider = connection.get("provider", "fal")
                        binding = connection["bindings"].get(fields.get("model"), {}).get("endpoint", "")
                if not portable_model(binding):
                    binding = ""
                requirements.append({"id": node["id"], "title": fields.get("title") or node["type"],
                                     "kind": node["type"], "model": fields.get("model", ""),
                                     "provider": provider, "binding_model": binding})
            fields = {key: value for key, value in fields.items() if key in NODE_FIELDS}
            if fields.get("mode") == "generate":
                allowed = MODEL_BY_ID.get(fields.get("model"), {}).get("fields", {})
                fields["params"] = {key: value for key, value in fields.get("params", {}).items() if key in allowed}
            for prefix in ("", "end_"):
                file_id = fields.get(prefix + "file")
                if file_id and include_assets and node["type"] in ("image", "video") and fields["mode"] == "input":
                    path, _ = reference_file(self.canvases.reference_directory, file_id, node["type"])
                    if path.stat().st_size > MAX_FILE:
                        raise ValueError("单个参考素材超过 40 MiB")
                    content = path.read_bytes()
                    if not file_id.startswith(sha256(content).hexdigest() + "."):
                        raise ValueError("本地参考素材内容与标识不一致，请重新导入素材")
                    target = "assets/" + file_id
                    assets[target] = content
                    clean_name = PureWindowsPath(fields.get(prefix + "name", file_id)).name
                    fields[prefix + "name"] = clean_name
                    manifest_assets[target] = {"path": target, "name": clean_name, "size": len(content),
                                               "kind": node["type"], "sha256": sha256(content).hexdigest()}
                else:
                    fields.pop(prefix + "file", None)
                    fields.pop(prefix + "name", None)
            node["data"] = fields
        document = {"format": FORMAT, "format_version": VERSION, "name": name, "description": description,
                    "template_version": 1, "graph": graph, "requirements": requirements,
                    "assets": list(manifest_assets.values())}
        return document, assets

    def export(self, data):
        include_assets = data.get("include_assets", False)
        if type(include_assets) is not bool:
            raise ValueError("include_assets 须为布尔值")
        document, assets = self._portable(data, include_assets)
        content = encode_package(document, assets)
        return {"filename": package_name(document["name"]), "package": b64encode(content).decode("ascii"),
                "bytes": len(content), "asset_count": len(assets)}

    def _decode(self, content):
        try:
            with ZipFile(BytesIO(content)) as archive:
                entries = archive.infolist()
                names = [entry.filename for entry in entries]
                if (not entries or len(entries) > MAX_ENTRIES or len(names) != len(set(names))
                        or len({name.casefold() for name in names}) != len(names)):
                    raise ValueError("工作流包条目数量无效或路径重复")
                total = 0
                for entry in entries:
                    if entry.filename != "workflow.json" and not ASSET_PATH.fullmatch(entry.filename):
                        raise ValueError("工作流包包含不允许的路径")
                    if entry.flag_bits & 1 or (entry.external_attr >> 16) & 0o170000 == 0o120000:
                        raise ValueError("工作流包不能包含加密文件或符号链接")
                    maximum = MAX_MANIFEST if entry.filename == "workflow.json" else MAX_FILE
                    if not 0 < entry.file_size <= maximum:
                        raise ValueError("工作流配置或素材大小超限")
                    total += entry.file_size
                if total > MAX_PACKAGE or "workflow.json" not in names:
                    raise ValueError("工作流包缺少配置或解压后超过 100 MiB")
                document = json.loads(archive.read("workflow.json"))
                assets = {name: archive.read(name) for name in names if name != "workflow.json"}
        except (BadZipFile, KeyError, UnicodeError, json.JSONDecodeError, RuntimeError, OSError,
                NotImplementedError, CompressionError):
            raise ValueError("工作流包损坏或配置无法读取") from None
        return self._validate_document(document, assets)

    def _validate_document(self, document, assets):
        if not isinstance(document, dict) or document.get("format") != FORMAT:
            raise ValueError("不是 Cat Switch 工作流包")
        if type(document.get("format_version")) is not int or document["format_version"] != VERSION:
            raise ValueError("工作流包版本不受支持，请使用相同或更新版本的 Cat Switch")
        name, description = document.get("name"), document.get("description", "")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
            raise ValueError("工作流名称无效")
        if not isinstance(description, str) or len(description) > 2000:
            raise ValueError("工作流说明无效")
        template_version = document.get("template_version", 1)
        if type(template_version) is not int or not 1 <= template_version <= 2**31 - 1:
            raise ValueError("模板版本无效")
        graph = deepcopy(document.get("graph"))
        if (not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list)
                or not isinstance(graph.get("edges"), list) or len(graph["nodes"]) > 1000 or len(graph["edges"]) > 5000):
            raise ValueError("工作流图结构或节点数量无效")
        for node in graph["nodes"]:
            if not isinstance(node, dict) or not isinstance(node.get("data"), dict):
                raise ValueError("工作流节点无效")
            fields = node["data"]
            if set(fields) - NODE_FIELDS:
                raise ValueError("工作流包包含本机状态或不受支持的节点字段")
            if fields.get("mode") == "generate":
                fields["node"] = ""
                params = fields.get("params", {})
                allowed = MODEL_BY_ID.get(fields.get("model"), {}).get("fields", {})
                if not isinstance(params, dict) or set(params) - set(allowed):
                    raise ValueError("工作流包包含不支持的模型参数")
            for prefix in ("", "end_"):
                if prefix + "file" in fields:
                    value = fields[prefix + "file"]
                    if not isinstance(value, str) or "assets/" + value not in assets:
                        raise ValueError("工作流包缺少声明的参考素材")
        try:
            graph = self.canvases.graph(graph)
        except (KeyError, TypeError):
            raise ValueError("工作流图结构无效") from None
        manifest = document.get("assets", [])
        if not isinstance(manifest, list) or any(not isinstance(item, dict) for item in manifest):
            raise ValueError("工作流素材清单无效")
        if (len(manifest) != len(assets) or any(not isinstance(item.get("path"), str) for item in manifest)
                or {item["path"] for item in manifest} != set(assets)):
            raise ValueError("工作流素材清单与文件不一致")
        clean_assets = []
        for item in manifest:
            path = item["path"]
            match = ASSET_PATH.fullmatch(path)
            content = assets[path]
            digest = sha256(content).hexdigest()
            if (not match or item.get("sha256") != digest or not match[1].startswith(digest + ".")
                    or type(item.get("size")) is not int or item["size"] != len(content)):
                raise ValueError("参考素材哈希或大小不符")
            kind = MEDIA_TYPES.get(match[1].rsplit(".", 1)[-1], "").split("/")[0]
            if kind not in ("image", "video") or item.get("kind") != kind:
                raise ValueError("参考素材类型无效")
            label = item.get("name", match[1])
            if not isinstance(label, str) or not 1 <= len(label) <= 255:
                raise ValueError("参考素材名称无效")
            clean_assets.append({"path": path, "name": PureWindowsPath(label).name, "size": len(content),
                                 "kind": kind, "sha256": digest})
        ids = {node["id"]: node for node in graph["nodes"] if node["data"]["mode"] == "generate"}
        requirements = document.get("requirements", [])
        if not isinstance(requirements, list) or len(requirements) != len(ids):
            raise ValueError("工作流模型需求清单无效")
        clean_requirements, seen = [], set()
        for item in requirements:
            if not isinstance(item, dict) or item.get("id") not in ids or item["id"] in seen:
                raise ValueError("工作流模型需求清单无效")
            node = ids[item["id"]]
            if item.get("kind") != node["type"] or item.get("model", "") != node["data"].get("model", ""):
                raise ValueError("工作流模型需求与节点不符")
            seen.add(item["id"])
            provider, binding = item.get("provider", ""), item.get("binding_model", "")
            if not isinstance(provider, str) or len(provider) > 40 or not portable_model(binding):
                raise ValueError("工作流模型需求格式无效")
            clean_requirements.append({"id": node["id"], "title": node["data"].get("title") or node["type"],
                                       "kind": node["type"], "model": node["data"].get("model", ""),
                                       "provider": provider, "binding_model": binding})
        return ({"format": FORMAT, "format_version": VERSION, "name": name.strip(), "description": description,
                 "template_version": template_version, "graph": graph, "requirements": clean_requirements, "assets": clean_assets}, assets)

    def _preview(self, document):
        connections = self.tasks.catalog.nodes()
        requirements = []
        for item in document["requirements"]:
            candidates = [{"node": node["id"], "label": node["label"], "model": item["model"]}
                          for node in connections if node["enabled"] and node["account_enabled"]
                          and item["model"] in node["bindings"]]
            requirements.append(item | {"candidates": candidates})
        missing = []
        for node in document["graph"]["nodes"]:
            fields = node["data"]
            if fields["mode"] == "input" and node["type"] in ("image", "video"):
                prefixes = ("", "end_") if fields.get("image_mode") == "first_last_frame" else ("",)
                for prefix in prefixes:
                    if not fields.get(prefix + "file"):
                        missing.append((fields.get("title") or fields.get("input_label") or node["type"]) +
                                       ("：尾帧" if prefix else ""))
        warnings = ["导入创建新画布；模型连接需使用本机配置。"]
        if missing:
            warnings.append("需补充参考素材：" + "、".join(missing))
        return {"name": document["name"], "description": document["description"],
                "format_version": VERSION, "node_count": len(document["graph"]["nodes"]),
                "assets": document["assets"], "requirements": requirements, "warnings": warnings}

    def inspect(self, data):
        document, _ = self._decode(package_bytes(data))
        return self._preview(document)

    def _import(self, document, assets, data):
        graph = deepcopy(document["graph"])
        mappings = data.get("mappings", {})
        required_ids = {item["id"] for item in document["requirements"]}
        if not isinstance(mappings, dict) or set(mappings) - required_ids:
            raise ValueError("模型连接映射无效")
        for node in graph["nodes"]:
            fields = node["data"]
            if fields["mode"] != "generate":
                continue
            connection_id = mappings.get(node["id"], "")
            if not isinstance(connection_id, str) or (connection_id and not re.fullmatch(r"[a-f0-9]{32}", connection_id)):
                raise ValueError("模型连接映射无效")
            if connection_id:
                connection = self.tasks.catalog.node(connection_id)
                if (not connection["enabled"] or not connection["account_enabled"]
                        or fields.get("model") not in connection["bindings"]):
                    raise ValueError("选择的本机连接不支持工作流要求的模型")
            fields["node"] = connection_id
        name = data.get("name", document["name"])
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 120:
            raise ValueError("工作流名称须为 1 至 120 字")
        graph = self.canvases.graph(remap_graph(graph))
        saved_id = str(uuid4())
        for path, content in assets.items():
            file_id = PurePosixPath(path).name
            actual = save_reference(self.canvases.reference_directory, BytesIO(content), len(content),
                                    file_id.rsplit(".", 1)[-1])
            if actual != file_id:
                raise ValueError("参考素材标识无效")
        self.canvases.save({"id": saved_id, "name": name.strip(), "revision": 0, "graph": graph})
        return self.canvases.load(saved_id)

    def import_package(self, data):
        document, assets = self._decode(package_bytes(data))
        return self._import(document, assets, data)

    def templates(self, data=None):
        items = []
        for template_id, document in builtin_templates().items():
            items.append(self._template_item(template_id, document, "builtin"))
        with self.store.session() as db:
            rows = db.execute("SELECT id,package FROM canvas_templates ORDER BY updated DESC").fetchall()
        for row in rows:
            document, _ = self._decode(row["package"])
            items.append(self._template_item(row["id"], document, "user"))
        return {"items": items}

    def _template_item(self, template_id, document, source):
        inputs = []
        for node in document["graph"]["nodes"]:
            fields = node["data"]
            if fields["mode"] != "input" or (node["type"] == "text" and fields.get("role") != "input"):
                continue
            inputs.append({"name": fields.get("input_name"), "label": fields.get("input_label"), "kind": node["type"],
                           "required": True, "example": fields.get("text", "") if node["type"] == "text" else ""})
            if node["type"] == "image" and fields.get("image_mode") == "first_last_frame":
                inputs.append({"name": fields["input_name"] + "_end", "label": fields["input_label"] + "（尾帧）",
                               "kind": "image", "required": True, "example": ""})
        return {"id": template_id, "name": document["name"], "description": document["description"],
                "source": source, "template_version": document.get("template_version", 1), "inputs": inputs,
                "requirements": self._preview(document)["requirements"]}

    def save_template(self, data):
        include_assets = data.get("include_assets", False)
        if type(include_assets) is not bool:
            raise ValueError("include_assets 须为布尔值")
        document, assets = self._portable(data, include_assets)
        content = encode_package(document, assets)
        template_id = uuid4().hex
        with self.store.session() as db:
            db.execute("INSERT INTO canvas_templates VALUES (?,?,?,?,?)",
                       (template_id, document["name"], document["description"], content, now()))
        return self._template_item(template_id, document, "user")

    def create_template(self, data):
        template_id = data.get("template_id")
        document = builtin_templates().get(template_id)
        assets = {}
        if document is None:
            with self.store.session() as db:
                row = db.execute("SELECT package FROM canvas_templates WHERE id=?", (template_id,)).fetchone()
            if row is None:
                raise ValueError("模板不存在")
            document, assets = self._decode(row["package"])
        else:
            document, assets = self._validate_document(document, {})
        return self._import(document, assets, data)

    def versions(self, data):
        canvas_id = identity(data.get("id"))
        current = self.canvases.load(canvas_id)
        with self.store.session() as db:
            if "version" in data:
                row = db.execute("SELECT * FROM canvas_versions WHERE canvas_id=? AND id=?",
                                 (canvas_id, data["version"])).fetchone()
                if row is None:
                    raise ValueError("画布版本不存在")
                graph = self.canvases.graph(decode(row["graph"]))
                before = {node["id"]: node for node in graph["nodes"]}
                after = {node["id"]: node for node in current["graph"]["nodes"]}
                return {"version": row["id"], "name": row["name"], "created": row["created"], "graph": graph,
                        "diff": {"added_nodes": len(after.keys() - before.keys()),
                                 "removed_nodes": len(before.keys() - after.keys()),
                                 "changed_nodes": sum(before[key] != after[key] for key in before.keys() & after.keys()),
                                 "edges_changed": graph["edges"] != current["graph"]["edges"],
                                 "name_changed": row["name"] != current["name"]}}
            rows = db.execute("SELECT * FROM canvas_versions WHERE canvas_id=? ORDER BY id DESC", (canvas_id,)).fetchall()
            limit = version_limit(db)
        return {"limit": limit, "items": [{"version": row["id"], "revision": row["revision"], "name": row["name"],
                           "created": row["created"], "node_count": len(decode(row["graph"])["nodes"]),
                           "edge_count": len(decode(row["graph"])["edges"])} for row in rows]}

    def set_version_limit(self, data):
        limit = data.get("limit")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("历史版本保留数量须为 1 至 100")
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
            settings = decode(row["value"]) if row else {}
            settings["canvas_version_limit"] = limit
            db.execute("INSERT INTO settings(id,value) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                       (encode(settings),))
            for row in db.execute("SELECT id FROM canvases").fetchall():
                db.execute("DELETE FROM canvas_versions WHERE canvas_id=? AND id NOT IN "
                           "(SELECT id FROM canvas_versions WHERE canvas_id=? ORDER BY id DESC LIMIT ?)",
                           (row["id"], row["id"], limit))
        return {"limit": limit}

    def restore(self, data):
        canvas_id = identity(data.get("id"))
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            self.canvases.guard_idle(db, canvas_id)
            current = db.execute("SELECT * FROM canvases WHERE id=?", (canvas_id,)).fetchone()
            if current is None:
                raise ValueError("画布不存在")
            if type(data.get("revision")) is not int or data["revision"] != current["revision"]:
                raise ValueError("画布已在其他窗口更新，请重新打开后再恢复")
            for node in decode(current["graph"])["nodes"]:
                if node["data"].get("task_id") and active_task(db, node["data"]["task_id"]):
                    raise ValueError("画布仍有进行中或待核对的任务，不能恢复版本")
            row = db.execute("SELECT * FROM canvas_versions WHERE canvas_id=? AND id=?",
                             (canvas_id, data.get("version"))).fetchone()
            if row is None:
                raise ValueError("画布版本不存在")
            graph = self.canvases.graph(decode(row["graph"]))
            for node in graph["nodes"]:
                node["data"].pop("task_id", None)
                node["data"]["result_revision"] = ""
            self.canvases.checkpoint(db, canvas_id, current["revision"], current["name"], current["graph"])
            self.canvases.write(db, {"id": canvas_id, "revision": current["revision"], "name": row["name"], "graph": graph})
        return self.canvases.load(canvas_id)


def builtin_templates():
    templates = {}

    def build(key, name, description, inputs, model, prompt):
        nodes = []
        for index, (kind, label, text, image_mode) in enumerate(inputs):
            node_id = str(uuid5(NAMESPACE_URL, FORMAT + ":" + key + ":" + str(index)))
            fields = {"mode": "input", "text": text, "title": label, "input_name": "input_" + str(index + 1),
                      "input_label": label, "input_order": [], "role": "input"}
            if kind == "image":
                fields["image_mode"] = image_mode
            nodes.append({"id": node_id, "type": kind, "position": {"x": 80, "y": index * 300 + 80}, "data": fields})
        target_id = str(uuid5(NAMESPACE_URL, FORMAT + ":" + key + ":output"))
        kind = MODEL_BY_ID[model]["kind"]
        target = {"id": target_id, "type": kind, "position": {"x": 460, "y": 80},
                  "data": {"mode": "generate", "text": prompt, "title": "生成结果", "model": model,
                           "params": {}, "system": "", "input_order": [node["id"] for node in nodes]}}
        edges = [{"source": node["id"], "target": target_id} for node in nodes]
        nodes.append(target)
        templates[key] = {"format": FORMAT, "format_version": VERSION, "template_version": 1,
                          "name": name, "description": description, "assets": [],
                          "requirements": [{"id": target_id, "title": "生成结果", "kind": kind, "model": model,
                                            "provider": MODEL_BY_ID[model].get("provider", "fal"), "binding_model": ""}],
                          "graph": {"version": 1, "nodes": nodes, "edges": edges,
                                    "viewport": {"x": 0, "y": 0, "zoom": 0.85}}}

    build("text-rewrite", "文本改写", "填写原文，选择文本模型后运行。示例：将句子改写得简洁自然。",
          [("text", "原文", "今天我们正式推出了全新的工作流编辑功能。", None)], "openai-chat", "保留原意，改写为自然简洁的中文。")
    build("topic-image", "选题生成图片", "输入画面主题后由图片模型直接生成，适合作为第一张图的练习。",
          [("text", "画面主题", "清晨窗边的一杯热咖啡，柔和自然光，无文字。", None)], "openai-image", "根据描述生成图片。")
    topic = templates["topic-image"]
    source, target = topic["graph"]["nodes"]
    writer_id = str(uuid5(NAMESPACE_URL, FORMAT + ":topic-image:writer"))
    writer = {"id": writer_id, "type": "text", "position": {"x": 460, "y": 80},
              "data": {"mode": "generate", "text": "将主题扩写成清晰的画面提示词，描述主体、构图、光线；只输出提示词。",
                       "title": "画面提示词", "model": "openai-chat", "params": {}, "system": "",
                       "input_order": [source["id"]]}}
    target["position"]["x"] = 880
    target["data"]["input_order"] = [writer_id]
    topic["graph"]["nodes"] = [source, writer, target]
    topic["graph"]["edges"] = [{"source": source["id"], "target": writer_id},
                                 {"source": writer_id, "target": target["id"]}]
    topic["requirements"].append({"id": writer_id, "title": "画面提示词", "kind": "text", "model": "openai-chat",
                                  "provider": "openai_chat", "binding_model": ""})
    topic["description"] = "输入画面主题，先由文本模型扩写提示词，再由图片模型生成；需配置两个模型连接。"
    build("character-video", "人物参考视频", "上传人物参考图并填写场景。图片只约束人物身份与外观，不固定首帧。",
          [("image", "人物参考图", "", "reference"), ("text", "场景描述", "人物在窗边自然转身微笑。", None)],
          "muse-video", "使用人物参考图中的人物，按场景描述生成自然连贯的视频。")
    build("first-last-video", "首尾帧视频", "上传首帧和尾帧，填写动作描述；选择支持首尾帧的模型连接。",
          [("image", "首尾帧", "", "first_last_frame"), ("text", "动作描述", "从首帧自然过渡到尾帧，动作连贯。", None)],
          "muse-video", "严格遵循指定首帧和尾帧生成视频。")
    return templates
