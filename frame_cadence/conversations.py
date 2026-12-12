from uuid import UUID, uuid4

from .config import MAX_TEXT_LENGTH, MODEL_BY_ID, PROMPT_LIMITS
from .store import now

ACTIVE = {"queued", "submitting", "remote", "polling", "ready", "downloading"}


def identity(value):
    try:
        return UUID(value).hex
    except (ValueError, TypeError, AttributeError):
        raise ValueError("对话标识无效") from None


def text(value, label, limit=MAX_TEXT_LENGTH):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{label}最多支持 {limit} 字")
    return value


class Conversations:
    """会话只关联已有任务，生成与错误状态由任务队列维护。"""

    def __init__(self, store, tasks):
        self.store, self.tasks = store, tasks

    def list(self):
        with self.store.session() as db:
            return [dict(row) for row in db.execute("""
                SELECT id,title,model,node_id,created,updated,revision FROM conversations
                ORDER BY updated DESC, rowid DESC
            """)]

    @staticmethod
    def row(db, value):
        row = db.execute("SELECT * FROM conversations WHERE id=?", (identity(value),)).fetchone()
        if row is None:
            raise ValueError("对话不存在")
        return dict(row)

    @staticmethod
    def check_revision(row, data):
        if type(data.get("revision")) is not int or data["revision"] != row["revision"]:
            raise ValueError("对话已在其他窗口更新，请重新打开此对话后再操作")

    def turns(self, db, value):
        attempts = db.execute("SELECT attempt_id FROM conversation_turns WHERE conversation_id=? ORDER BY rowid",
                              (value,)).fetchall()
        return [self.tasks.latest_attempt(row["attempt_id"]) for row in attempts]

    def load(self, value):
        with self.store.session() as db:
            row = self.row(db, value)
            items = self.turns(db, row["id"])
        text_items = [item for item in items if item["snapshot"]["kind"] == "text"]
        return row | {"history": text_items[0]["snapshot"]["params"].get("messages", []) if text_items else [],
                      "turns": [{"task_id": item["id"], "prompt": item["snapshot"]["params"]["prompt"],
                                 "answer": (item["remote"] or {}).get("text", ""), "state": item["state"],
                                 "error": item["error"] or "", "created": item["created"],
                                 "model": item["snapshot"]["endpoint"], "model_id": item["snapshot"]["model"],
                                 "node_id": item["snapshot"]["node"]["id"], "kind": item["snapshot"]["kind"],
                                 "params": item["snapshot"]["params"],
                                 "references": item["snapshot"].get("references", []),
                                 "outputs": item["outputs"] or [], "batch_id": item["batch_id"],
                                 "actual": item["actual"], "estimate": item["snapshot"].get("estimate")}
                                for item in items]}

    def save(self, data):
        value = identity(data["id"]) if data.get("id") else uuid4().hex
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            original = db.execute("SELECT * FROM conversations WHERE id=?", (value,)).fetchone()
            row = dict(original) if original else {"model": "openai-chat", "node_id": "", "system": "",
                                                 "draft": "", "title": "新对话", "revision": 0}
            if original:
                self.check_revision(row, data)
            model, node = data.get("model", row["model"]), data.get("node_id", row["node_id"])
            if not isinstance(model, str) or model not in MODEL_BY_ID:
                raise ValueError("请选择模型")
            if not isinstance(node, str):
                raise ValueError("供应商模型无效")
            if node and (not original or node != row["node_id"] or model != row["model"]):
                selected = self.tasks.catalog.node(node)
                if model not in selected["bindings"]:
                    raise ValueError("供应商不支持此模型")
            title = text(data.get("title", row["title"]), "对话名称", 80).strip() or "新对话"
            system = text(data.get("system", row["system"]), "系统指令")
            draft = text(data.get("draft", row["draft"]), "消息")
            stamp = now()
            if original:
                db.execute("""UPDATE conversations SET title=?,model=?,node_id=?,system=?,draft=?,updated=?,
                              revision=revision+1 WHERE id=?""", (title, model, node, system, draft, stamp, value))
            else:
                db.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?,1)",
                           (value, title, model, node, system, draft, stamp, stamp))
        return self.load(value)

    def _existing_send(self, db, row, request_id):
        existing = db.execute("""SELECT t.conversation_id,a.id FROM attempts a
                                 LEFT JOIN conversation_turns t ON t.attempt_id=a.id
                                 WHERE a.batch_id=? AND a.previous IS NULL ORDER BY a.rowid""", (request_id,)).fetchall()
        if not existing:
            return None
        if any(item["conversation_id"] != row["id"] for item in existing):
            raise ValueError("请求标识已用于其他任务")
        return {"id": row["id"], "task_id": existing[0]["id"], "task_ids": [item["id"] for item in existing],
                "batch_id": request_id, "revision": row["revision"]}

    def _send_context(self, db, row, data):
        self.check_revision(row, data)
        if MODEL_BY_ID[row["model"]]["kind"] != "text":
            return []
        items = [item for item in self.turns(db, row["id"]) if item["snapshot"]["kind"] == "text"]
        if any(item["state"] in ACTIVE for item in items):
            raise ValueError("当前对话仍在等待回答，请稍后再发送")
        messages = list(items[0]["snapshot"]["params"].get("messages", [])) if items else []
        for item in items:
            answer = (item["remote"] or {}).get("text")
            if item["state"] == "done" and isinstance(answer, str) and answer.strip():
                messages.extend([{"role": "user", "content": item["snapshot"]["params"]["prompt"]},
                                 {"role": "assistant", "content": answer}])
        return messages

    def send(self, data):
        request_id = identity(data.get("request_id"))
        with self.store.session() as db:
            row = self.row(db, data.get("id"))
            if existing := self._existing_send(db, row, request_id):
                return existing
            messages = self._send_context(db, row, data)
        prompts = data.get("prompts", [data.get("prompt")])
        kind = MODEL_BY_ID[row["model"]]["kind"]
        if not isinstance(prompts, list) or not 1 <= len(prompts) <= (1 if kind == "text" else 100):
            raise ValueError("对话每次发送一条消息；图片和视频每批支持 1 至 100 条提示词")
        prompts = [text(prompt, "消息", PROMPT_LIMITS[kind]).strip() for prompt in prompts]
        if any(not prompt for prompt in prompts):
            raise ValueError("请填写消息")
        request = {"model": row["model"], "node": row["node_id"], "system": row["system"],
                   "messages": messages, "params": data.get("params", {}),
                   "references": data.get("references", []), "prompts": prompts, "request_id": request_id}
        prepared = self.tasks.prepare_submission(request)
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            current = self.row(db, row["id"])
            if existing := self._existing_send(db, current, request_id):
                return existing
            if self._send_context(db, current, data) != messages:
                raise ValueError("对话记录已更新，请重新发送")
            batch = self.tasks.enqueue(db, request, prepared=prepared)
            tasks = [item["id"] for item in db.execute("SELECT id FROM attempts WHERE batch_id=? ORDER BY rowid", (batch,))]
            db.executemany("INSERT INTO conversation_turns VALUES (?,?)", [(row["id"], task) for task in tasks])
            title = prompts[0][:40].replace("\n", " ") if row["title"] == "新对话" else row["title"]
            db.execute("UPDATE conversations SET title=?,draft='',updated=?,revision=revision+1 WHERE id=?",
                       (title, now(), row["id"]))
        return {"id": row["id"], "task_id": tasks[0], "task_ids": tasks, "batch_id": batch,
                "revision": row["revision"] + 1}
