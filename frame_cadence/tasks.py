from decimal import Decimal
import time
from uuid import UUID, uuid4

from .config import FAL_QUEUE, MODEL_BY_ID, default_price, quote
from .provider import ProviderError, https_url
from .store import decode, encode, now

CLAIMS = {"queued": "submitting", "remote": "polling", "ready": "downloading"}
SNAPSHOT_NODE_FIELDS = ("id", "label", "account_id", "account_label", "endpoint", "platform", "provider")
HISTORY_FIELDS = ("snapshot", "remote", "media", "outputs", "actual")


class Tasks:
    def __init__(self, store, catalog, download):
        self.store = store
        self.catalog = catalog
        self.download = download

    def prepare(self, data):
        model = MODEL_BY_ID.get(data.get("model"))
        if model is None:
            raise ValueError("请选择模型")
        node = self.catalog.node(data.get("node"))
        binding = node["bindings"].get(model["id"])
        if not (node["enabled"] and node["account_enabled"] and binding):
            raise ValueError("此节点不支持所选模型或已停用")
        supplied = data.get("params", {})
        if not isinstance(supplied, dict) or not set(supplied) <= model["fields"].keys():
            raise ValueError("模型参数无效")
        params = dict(model.get("fixed", {}))
        for name, field in model["fields"].items():
            value = supplied.get(name, field["default"])
            if not any(type(value) is type(option) and value == option for option in field["options"]):
                raise ValueError(f'{field["label"]}超出支持范围')
            params[name] = value
        if reference_field := model.get("reference"):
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
        return {
            "version": 1, "model": model["id"], "name": model["name"], "kind": model["kind"],
            "endpoint": binding["endpoint"], "node": {name: node[name] for name in SNAPSHOT_NODE_FIELDS},
            "params": params, "price": price,
            "estimate": quote(model["id"], params, price, round_megapixels=official_flux),
            "directory": settings["directory"], "filename": settings["filename"],
        }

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
        request_id = data.get("request_id")
        try:
            batch = UUID(request_id).hex if request_id is not None else uuid4().hex
        except (ValueError, AttributeError) as error:
            raise ValueError("批次请求标识无效") from error
        prompts = data.get("prompts")
        if not isinstance(prompts, list) or not 1 <= len(prompts) <= 100:
            raise ValueError("每批支持 1 至 100 条提示词")
        if any(not isinstance(value, str) or not value.strip() or len(value) > 4000 for value in prompts):
            raise ValueError("每条提示词须为 1 至 4000 字符")
        created = now()
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if request_id is not None and db.execute("SELECT 1 FROM batches WHERE id=?", (batch,)).fetchone():
                return batch
            snapshot = self.prepare(data)
            reference = MODEL_BY_ID[snapshot["model"]].get("reference")
            if reference and reference not in snapshot["params"]:
                raise ValueError("请填写参考图片 HTTPS 地址")
            db.execute("INSERT INTO batches VALUES (?,?,?)", (batch, created, snapshot["model"]))
            for prompt in prompts:
                item = snapshot | {"params": snapshot["params"] | {"prompt": prompt.strip()}}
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

    def update(self, identity, state, **values):
        with self.store.session() as db:
            changes = {"state": state, "updated": now(), "next": 0} | values
            assignments = ", ".join(f"{key}=?" for key in changes)
            db.execute(f"UPDATE attempts SET {assignments} WHERE id=?", (*changes.values(), identity))

    def action(self, identity, action):
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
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
        muse = snapshot["node"].get("provider") == "muse"
        try:
            if state == "submitting":
                remote = provider.submit(snapshot, identity) if muse else provider.submit(snapshot)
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
                outputs = self.download(identity, snapshot, item["media"])
                self.update(identity, "done", outputs=encode(outputs), error=None, failures=0)
                try:
                    self.refresh_actual(identity)
                except (ProviderError, OSError, ValueError, ArithmeticError):
                    pass
        except ProviderError as error:
            if state == "submitting" and muse and error.status == 429 and item["failures"] < 5:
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

