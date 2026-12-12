from decimal import Decimal
from hashlib import sha256
import json
import time
from uuid import UUID, uuid4

from .config import FAL_QUEUE, MAX_TEXT_LENGTH, MODEL_BY_ID, PROMPT_LIMITS, default_price, quote
from .provider import ProviderError, https_url
from .references import normalize_references, reference_params
from .results import save_outputs
from .store import decode, encode, now

CLAIMS = {"queued": "submitting", "remote": "polling", "ready": "downloading"}
SNAPSHOT_NODE_FIELDS = ("id", "label", "account_id", "account_label", "endpoint", "platform", "provider")
HISTORY_FIELDS = ("snapshot", "remote", "media", "outputs", "actual")
ACKNOWLEDGED_UNKNOWN = "用户已确认解除本地阻塞；远端是否受理仍未知，未取消远端任务。再次运行可能产生重复费用。"


def input_revision(snapshot, prompt):
    """实际生成输入的摘要，不含价格、凭据和输出路径。"""
    content = {"model": snapshot["model"], "endpoint": snapshot["endpoint"],
               "node": {key: snapshot["node"].get(key) for key in ("id", "provider", "endpoint")},
               "params": snapshot["params"] | {"prompt": prompt},
               "references": snapshot.get("references", []), "binding_options": snapshot.get("binding_options", {})}
    return sha256(json.dumps(content, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")).hexdigest()


class Tasks:
    def __init__(self, store, catalog, download):
        self.store = store
        self.catalog = catalog
        self.download = download
        self.reference_directory = store.path.parent / "references"

    def prepare(self, data):
        model = MODEL_BY_ID.get(data.get("model"))
        if model is None:
            raise ValueError("请选择模型")
        node = self.catalog.node(data.get("node"))
        binding = node["bindings"].get(model["id"])
        if not binding:
            raise ValueError("所选模型已删除或未配置，请重新选择模型连接")
        if not (node["enabled"] and node["account_enabled"]):
            raise ValueError("此节点不支持所选模型或已停用")
        supplied = data.get("params", {})
        if not isinstance(supplied, dict) or not set(supplied) <= model["fields"].keys():
            raise ValueError("模型参数无效")
        params = dict(model.get("fixed", {}))
        for name, field in model["fields"].items():
            value = supplied.get(name, field["default"])
            if not any(type(value) is type(option) and value == option for option in field["options"]):
                if model.get("provider") == "muse" and name == "duration":
                    raise ValueError("Muse 视频时长仅支持 3 至 10 秒，请重新选择")
                raise ValueError(f'{field["label"]}超出支持范围')
            params[name] = value
        if model["kind"] == "text":
            system = data.get("system", "")
            if not isinstance(system, str) or len(system) > MAX_TEXT_LENGTH:
                raise ValueError(f"系统提示词最多支持 {MAX_TEXT_LENGTH} 字")
            params["system"] = system.strip()
            messages = data.get("messages", [])
            if not isinstance(messages, list) or len(messages) > 100:
                raise ValueError("对话历史最多支持 100 条消息")
            if any(not isinstance(message, dict) or message.get("role") not in ("user", "assistant") or
                   not isinstance(message.get("content"), str) or not message["content"].strip()
                   for message in messages):
                raise ValueError("对话历史须包含有效的用户或助手消息")
            if sum(len(message["content"]) for message in messages) > MAX_TEXT_LENGTH:
                raise ValueError(f"对话历史最多支持 {MAX_TEXT_LENGTH} 字，请开始新对话")
            if messages:
                params["messages"] = [{"role": message["role"], "content": message["content"]} for message in messages]
        references = normalize_references(self.reference_directory, data.get("references", []), model)
        if references and model["id"] == "openai-chat":
            adapter = self.catalog.adapter(node)
            if hasattr(adapter, "validate_references"):
                try:
                    adapter.validate_references(node, binding["endpoint"], references)
                except ProviderError as error:
                    raise ValueError(str(error)) from error
        if not references and (reference_field := model.get("reference")):
            reference = data.get("reference")
            if reference:
                https_url(reference)
                if len(reference) > 4000:
                    raise ValueError("参考图片地址过长")
                params[reference_field] = reference
        override = binding["price"]
        price = (override | {"source": "configured"} if override
                 else default_price(model, node, binding["endpoint"], params))
        official_flux = (model["id"] == "flux" and node["endpoint"] == FAL_QUEUE
                         and binding["endpoint"] == model["endpoint"])
        settings = self.catalog.get_settings()
        snapshot = {
            "version": 1, "model": model["id"], "name": model["name"], "kind": model["kind"],
            "endpoint": binding["endpoint"], "node": {name: node[name] for name in SNAPSHOT_NODE_FIELDS},
            "params": params, "price": price,
            "estimate": quote(model["id"], params, price, round_megapixels=official_flux),
            "directory": settings["directory"], "filename": settings["filename"],
        }
        if binding.get("input"):
            snapshot["binding_options"] = binding["input"]
        if references:
            snapshot["references"] = references
        return snapshot

    def estimate(self, data):
        snapshot = self.prepare(data)
        count = data.get("count", 1)
        if type(count) is not int or not 1 <= count <= 100:
            raise ValueError("每批支持 1 至 100 条任务")
        estimate = snapshot["estimate"]
        total = None
        if estimate:
            total = estimate | {"amount": format(Decimal(estimate["amount"]) * count, "f")}
        return {"price": snapshot["price"], "total": total}

    def submit(self, data):
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.enqueue(db, data)

    def prepare_submission(self, data):
        """预检与入队共用校验，不提交生成请求。"""
        prompts = data.get("prompts")
        if not isinstance(prompts, list) or not 1 <= len(prompts) <= 100:
            raise ValueError("每批支持 1 至 100 条提示词")
        kind = MODEL_BY_ID.get(data.get("model"), {}).get("kind")
        limit = PROMPT_LIMITS.get(kind, MAX_TEXT_LENGTH)
        if any(not isinstance(value, str) or not value.strip() or len(value) > limit for value in prompts):
            raise ValueError(f"每条提示词须为 1 至 {limit} 字符")
        snapshot = self.prepare(data)
        model = MODEL_BY_ID[snapshot["model"]]
        references = snapshot.get("references", [])
        if model.get("reference") and model["reference"] not in snapshot["params"] and not any(
            item["kind"] == "image" for item in references
        ):
            raise ValueError("请添加参考图片")
        if model.get("reference_required") and not references:
            raise ValueError("请添加参考图片或视频")
        return snapshot, [prompt.strip() for prompt in prompts]

    def chat(self, data):
        """单轮消息复用任务队列，并返回可查询的任务标识。"""
        if (MODEL_BY_ID.get(data.get("model"), {}).get("kind") != "text" or
                not isinstance(data.get("prompts"), list) or len(data["prompts"]) != 1):
            raise ValueError("每次对话请发送一条消息")
        batch = self.submit(data)
        with self.store.session() as db:
            row = db.execute("SELECT id FROM attempts WHERE batch_id=? ORDER BY rowid LIMIT 1", (batch,)).fetchone()
        return {"batch": batch, "id": row["id"]}

    def enqueue(self, db, data, *, prepared=None):
        """在调用方事务内保存批次，不提交生成请求。"""
        request_id = data.get("request_id")
        try:
            batch = UUID(request_id).hex if request_id is not None else uuid4().hex
        except (ValueError, AttributeError) as error:
            raise ValueError("批次请求标识无效") from error
        created = now()
        if request_id is not None and db.execute("SELECT 1 FROM batches WHERE id=?", (batch,)).fetchone():
            return batch
        snapshot, prompts = prepared if prepared is not None else self.prepare_submission(data)
        db.execute("INSERT INTO batches VALUES (?,?,?)", (batch, created, snapshot["model"]))
        for prompt in prompts:
            item = snapshot | {"params": snapshot["params"] | {"prompt": prompt},
                               "input_revision": input_revision(snapshot, prompt)}
            self.insert(db, batch, item)
        return batch

    @staticmethod
    def insert(db, batch, snapshot, previous=None):
        identity = uuid4().hex
        stamp = now()
        db.execute("""INSERT INTO attempts(id,batch_id,previous,created,updated,state,snapshot)
                      VALUES (?,?,?,?,?,'queued',?)""",
                   (identity, batch, previous, stamp, stamp, encode(snapshot)))
        return identity

    @staticmethod
    def unpack(row):
        return dict(row) | {field: decode(row[field]) for field in HISTORY_FIELDS}

    def history(self, offset=0):
        if offset < 0:
            raise ValueError("任务记录页码无效")
        with self.store.session() as db:
            return [self.unpack(row) for row in db.execute(
                """SELECT * FROM attempts
                   WHERE batch_id IN (SELECT id FROM batches ORDER BY rowid DESC LIMIT 10 OFFSET ?)
                   ORDER BY created DESC, rowid DESC""", (offset,))]

    def attempt(self, identity):
        with self.store.session() as db:
            row = db.execute("SELECT * FROM attempts WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("任务不存在")
        return self.unpack(row)

    def latest_attempt(self, identity):
        with self.store.session() as db:
            row = db.execute("""
                WITH RECURSIVE chain AS (
                    SELECT *, 0 AS depth FROM attempts WHERE id=?
                    UNION ALL
                    SELECT attempts.*, chain.depth+1 FROM attempts
                    JOIN chain ON attempts.previous=chain.id
                )
                SELECT * FROM chain ORDER BY depth DESC LIMIT 1
            """, (identity,)).fetchone()
        if row is None:
            raise ValueError("任务不存在")
        result = self.unpack(row)
        result.pop("depth")
        return result

    def update(self, identity, state, **values):
        with self.store.session() as db:
            changes = {"state": state, "updated": now(), "next": 0} | values
            assignments = ", ".join(f"{key}=?" for key in changes)
            db.execute(f"UPDATE attempts SET {assignments} WHERE id=?", (*changes.values(), identity))

    def action(self, identity, action):
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.action_in(db, identity, action)

    def action_in(self, db, identity, action):
        """Apply a task action within the caller's transaction."""
        if action == "acknowledge":
            row = db.execute("""
                WITH RECURSIVE chain AS (
                    SELECT *,rowid AS sequence,0 AS depth FROM attempts WHERE id=?
                    UNION ALL
                    SELECT attempts.*,attempts.rowid,chain.depth+1 FROM attempts
                    JOIN chain ON attempts.previous=chain.id
                )
                SELECT * FROM chain ORDER BY depth DESC,sequence DESC LIMIT 1
            """, (identity,)).fetchone()
            if row is None:
                raise ValueError("任务不存在")
            if row["state"] == "failed" and (row["error"] or "").startswith(ACKNOWLEDGED_UNKNOWN):
                return row["id"]
            if row["state"] != "unknown":
                raise ValueError("仅可确认受理待确认的最新任务，请刷新状态")
            error = ACKNOWLEDGED_UNKNOWN + ("\n原错误：" + row["error"] if row["error"] else "")
            db.execute("UPDATE attempts SET state='failed',error=?,updated=? WHERE id=?",
                       (error, now(), row["id"]))
            return row["id"]
        row = db.execute("SELECT * FROM attempts WHERE id=?", (identity,)).fetchone()
        if not row:
            raise ValueError("任务不存在")
        if action == "cancel" and row["state"] == "queued":
            state = "cancelled"
        elif action == "download" and row["state"] == "download_failed":
            state = "ready"
        elif action == "poll" and row["state"] == "poll_failed":
            state = "remote"
        elif ((action == "retry" and row["state"] in ("failed", "cancelled"))
              or (action == "resubmit" and row["state"] == "unknown")):
            if db.execute("SELECT 1 FROM attempts WHERE previous=?", (identity,)).fetchone():
                raise ValueError("此任务已有重试记录")
            return self.insert(db, row["batch_id"], decode(row["snapshot"]), identity)
        else:
            raise ValueError("当前任务状态不支持该操作")
        db.execute("UPDATE attempts SET state=?, updated=?, next=0, failures=0, error=NULL WHERE id=?",
                   (state, now(), identity))
        return identity

    def retry(self, identity):
        return self.action(identity, "retry")

    def refresh_actual(self, identity):
        item = self.attempt(identity)
        if not item["remote"]:
            raise ValueError("该任务没有可查询的服务商任务 ID")
        snapshot = item["snapshot"]
        value = self.catalog.adapter(snapshot["node"]).cost(snapshot, item["remote"], item["created"])
        if value is not None:
            with self.store.session() as db:
                db.execute("UPDATE attempts SET actual=? WHERE id=?", (encode(value), identity))
        return value

    def recover(self):
        with self.store.session() as db:
            db.execute("""UPDATE attempts SET state='unknown', updated=?, error=?
                          WHERE state='submitting'""", (now(), "提交期间应用中断，请到服务商核对受理和扣费"))
            db.execute("""UPDATE attempts SET state=CASE state WHEN 'polling' THEN 'remote' ELSE 'ready' END,
                          next=0,updated=? WHERE state IN ('polling','downloading')""", (now(),))

    def claim(self):
        settings = self.catalog.get_settings()
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                WITH active AS (
                    SELECT json_extract(snapshot, '$.kind') AS kind, COUNT(*) AS total
                    FROM attempts WHERE state IN ('submitting','remote','polling') GROUP BY kind
                )
                SELECT attempts.* FROM attempts
                LEFT JOIN active ON active.kind = json_extract(attempts.snapshot, '$.kind')
                WHERE attempts.next <= :now AND (
                    attempts.state IN ('remote','ready') OR (
                        attempts.state = 'queued' AND COALESCE(active.total, 0) <
                            CASE json_extract(attempts.snapshot, '$.kind')
                                WHEN 'image' THEN :image_concurrency
                                WHEN 'video' THEN :video_concurrency
                                WHEN 'text' THEN :text_concurrency
                            END
                    )
                )
                ORDER BY CASE attempts.state WHEN 'ready' THEN 0 WHEN 'remote' THEN 1 ELSE 2 END,
                         attempts.created, attempts.rowid LIMIT 1
            """, settings | {"now": time.time()}).fetchone()
            if row:
                claimed = self.unpack(row)
                claimed["state"] = CLAIMS[row["state"]]
                db.execute("UPDATE attempts SET state=?, updated=? WHERE id=?",
                           (claimed["state"], now(), claimed["id"]))
                return claimed
        return None

    def execute(self, item):
        identity, state = item["id"], item["state"]
        snapshot, remote = item["snapshot"], item["remote"]
        provider = self.catalog.adapter(snapshot["node"])
        try:
            if state == "submitting":
                if references := snapshot.get("references"):
                    try:
                        params = reference_params(self.reference_directory, references, MODEL_BY_ID[snapshot["model"]])
                    except (OSError, ValueError) as error:
                        raise ProviderError("无法读取参考素材，请检查本地文件") from error
                    snapshot = snapshot | {"params": snapshot["params"] | params}
                remote = (provider.submit(snapshot) if snapshot["node"].get("provider", "fal") == "fal"
                          else provider.submit(snapshot, identity))
                if snapshot["kind"] == "text":
                    self.update(identity, "done", remote=encode(remote), error=None, failures=0)
                elif isinstance(remote, dict) and remote.get("media"):
                    self.update(identity, "ready", remote=encode(remote), media=encode(remote["media"]),
                                error=None, failures=0)
                else:
                    self.update(identity, "remote", remote=encode(remote), error=None, failures=0)
            elif state == "polling":
                media = provider.poll(snapshot, remote)
                if media is None:
                    self.update(identity, "remote", next=time.time()+3, error=None, failures=0)
                else:
                    if isinstance(media, dict):
                        remote = remote | {"account": media["account"]}
                        media = media["media"]
                    self.update(identity, "ready", media=encode(media), remote=encode(remote), error=None, failures=0)
            elif state == "downloading":
                if self.download is save_outputs:
                    outputs = self.download(identity, snapshot, item["media"], getattr(provider, "open_media", None))
                else:
                    outputs = self.download(identity, snapshot, item["media"])
                self.update(identity, "done", outputs=encode(outputs), error=None, failures=0)
                cleanup = getattr(provider, "cleanup_media", None)
                if cleanup and self.download is save_outputs:
                    cleanup(item["media"])
                try:
                    self.refresh_actual(identity)
                except (ProviderError, OSError, ValueError, ArithmeticError):
                    pass
        except ProviderError as error:
            if state == "downloading":
                self.update(identity, "download_failed", error=str(error))
            elif (state == "submitting" and snapshot["node"].get("provider") == "muse"
                  and error.status == 429 and item["failures"] < 5):
                failures = item["failures"] + 1
                self.update(identity, "queued", error=str(error), failures=failures, next=time.time()+2**failures)
            elif state == "submitting":
                target = "unknown" if error.uncertain else "failed"
                self.update(identity, target, error=str(error))
            elif error.transient and item["failures"] < 5:
                failures = item["failures"] + 1
                self.update(identity, "remote", error=str(error), failures=failures, next=time.time()+2**failures)
            else:
                # A known remote ID can still be checked after a polling error.
                target = "failed" if error.terminal else "poll_failed"
                self.update(identity, target, error=str(error))
        except (OSError, ValueError, ArithmeticError, TypeError, AttributeError):
            targets = {"submitting": "unknown", "polling": "poll_failed", "downloading": "download_failed"}
            messages = {"submitting": "未能确认服务商受理状态", "polling": "无法读取服务商任务",
                        "downloading": "无法下载或保存成品，请检查网络和输出目录"}
            self.update(identity, targets[state], error=messages[state])

