from decimal import Decimal
from pathlib import Path
import re
import threading
from uuid import uuid4
from urllib.parse import urlsplit

from .config import (
    CANVAS_CONTRACT, DEFAULT_SETTINGS, DEFAULT_THEME, FAL_PLATFORM, FAL_QUEUE, MAX_CONCURRENCY, MODELS, MODEL_BY_ID, MUSE_DEFAULT,
    MUSE_MODELS, PROTOCOLS, PROTOCOL_BY_ID, decimal_value,
)
from .muse import muse_base_url
from .provider import ProviderError, base_url
from .presets import SUPPLIER_PRESETS
from .protocols import binding_endpoint, binding_options, node_endpoint
from .store import decode, encode, now

FILE_TEMPLATE = re.compile(r"(?:[a-zA-Z0-9_-]|\{(?:model|task|index)\}){1,80}")


def required(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 160:
        raise ValueError(f"请填写有效的{label}")
    return value.strip()


def validate_price(price):
    if not price:
        return None
    if not isinstance(price, dict):
        raise ValueError("单价格式无效")
    amount = decimal_value(price.get("amount"))
    unit = required(price.get("unit"), "计费单位")
    currency = required(price.get("currency"), "货币或积分单位")
    if amount is None or Decimal(amount) < 0:
        raise ValueError("单价必须大于等于零")
    return {"amount": amount, "unit": unit, "currency": currency}


def validate_key(secret):
    if not isinstance(secret, str) or len(secret) > 1280 or any(not 33 <= ord(char) <= 126 for char in secret):
        raise ValueError("API Key 格式或长度无效")


def normalize_bindings(provider, bindings, *, allow_empty=False):
    if not isinstance(bindings, dict) or (not bindings and not allow_empty) or any(
        model not in MODEL_BY_ID or MODEL_BY_ID[model].get("provider", "fal") != provider
        for model in bindings
    ):
        raise ValueError("至少添加一个当前接口支持的模型")
    normalized = {}
    for model, binding in bindings.items():
        binding = {"endpoint": binding} if isinstance(binding, str) else binding
        if not isinstance(binding, dict):
            raise ValueError("模型配置格式无效")
        normalized[model] = {"endpoint": binding_endpoint(provider, binding.get("endpoint", "")),
                             "price": validate_price(binding.get("price"))}
        label = binding.get("label", "")
        if not isinstance(label, str) or len(label) > 160:
            raise ValueError("模型显示名称须为不超过 160 字的文本")
        if label.strip():
            normalized[model]["label"] = label.strip()
        options = binding_options(provider, binding.get("input", {}))
        if options:
            normalized[model]["input"] = options
    return normalized


class Catalog:
    def __init__(self, store, credentials, provider, muse, adapters=None):
        self.store = store
        self.credentials = credentials
        self.provider = provider
        self.muse = muse
        self.adapters = {"fal": provider, "muse": muse} | (adapters or {})
        self.account_lock = threading.Lock()

    def accounts(self):
        with self.store.session() as db:
            return [dict(row) | {"balance": decode(row["balance"])} for row in db.execute("""
                SELECT * FROM accounts WHERE id NOT IN (SELECT account_id FROM nodes WHERE provider!='fal')
                ORDER BY label, id
            """)]

    def save_account(self, data):
        identity = data.get("id") or uuid4().hex
        label = required(data.get("label"), "账号名称")
        key = data.get("key", "")
        billing_key = data.get("billing_key", "")
        for secret in (key, billing_key):
            validate_key(secret)
        enabled = int(bool(data.get("enabled", True)))
        with self.account_lock, self.store.session() as db:
            if data.get("id"):
                if not db.execute("SELECT 1 FROM accounts WHERE id=?", (identity,)).fetchone():
                    raise ValueError("账号不存在")
                db.execute("UPDATE accounts SET label=?, enabled=? WHERE id=?", (label, enabled, identity))
            else:
                if not key:
                    raise ValueError("请填写 API Key")
                db.execute("INSERT INTO accounts(id,label,enabled) VALUES (?,?,?)", (identity, label, enabled))
            if key or billing_key:
                db.execute("UPDATE accounts SET balance=NULL,balance_at=NULL,balance_error=NULL WHERE id=?",
                           (identity,))
            if billing_key:
                self.credentials.set(f"{identity}/billing", billing_key)
            if key:
                self.credentials.set(identity, key)
        return identity

    def nodes(self):
        with self.store.session() as db:
            return [self.node_data(row) for row in db.execute(self.node_query() + " ORDER BY n.label, n.id")]

    def node(self, identity):
        with self.store.session() as db:
            row = db.execute(self.node_query() + " WHERE n.id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("API 节点不存在")
        return self.node_data(row)

    @staticmethod
    def node_query():
        return """SELECT n.*,a.label AS account_label,a.enabled AS account_enabled,
                         a.balance,a.balance_at,a.balance_error
                  FROM nodes n JOIN accounts a ON a.id=n.account_id"""

    @staticmethod
    def node_data(row):
        return dict(row) | {"bindings": decode(row["bindings"]), "balance": decode(row["balance"]),
                            "quota": decode(row["quota"])}

    def adapter(self, node):
        return self.adapters[node.get("provider", "fal")]

    def save_node(self, data):
        provider = data.get("provider", "fal")
        if not isinstance(provider, str) or provider not in PROTOCOL_BY_ID:
            raise ValueError("请选择已支持的 API 协议")
        if provider == "muse":
            return self.save_muse(data)
        normalized = normalize_bindings(provider, data.get("bindings"), allow_empty=bool(data.get("id")))
        if provider == "fal":
            return self.save_fal_node(data, normalized)
        return self.save_protocol_node(data, provider, normalized)

    def suppliers(self):
        with self.store.session() as db:
            accounts = [dict(row) for row in db.execute("SELECT id,label,enabled,created FROM accounts ORDER BY rowid")]
        nodes = self.nodes()
        return [account | {"connections": [node for node in nodes if node["account_id"] == account["id"]]}
                for account in accounts]

    def copy_supplier(self, data):
        source = required(data.get("id"), "供应商标识")
        account = uuid4().hex
        copied_keys = []
        try:
            with self.account_lock, self.store.session() as db:
                db.execute("BEGIN IMMEDIATE")
                original = db.execute("SELECT label,enabled FROM accounts WHERE id=?", (source,)).fetchone()
                if original is None:
                    raise ValueError("供应商不存在")
                labels = {row["label"] for row in db.execute("SELECT label FROM accounts")}
                index = 1
                while True:
                    suffix = " 副本" + (f" {index}" if index > 1 else "")
                    label = original["label"][:160-len(suffix)] + suffix
                    if label not in labels:
                        break
                    index += 1
                db.execute("INSERT INTO accounts(id,label,enabled) VALUES (?,?,?)",
                           (account, label, original["enabled"]))
                for node in db.execute("SELECT * FROM nodes WHERE account_id=? ORDER BY rowid", (source,)).fetchall():
                    db.execute("INSERT INTO nodes(id,account_id,label,enabled,endpoint,platform,bindings,provider) "
                               "VALUES (?,?,?,?,?,?,?,?)", (uuid4().hex, account, node["label"], node["enabled"],
                               node["endpoint"], node["platform"], node["bindings"], node["provider"]))
                for suffix in ("", "/billing"):
                    secret = self.credentials.get(source + suffix)
                    if secret:
                        target = account + suffix
                        copied_keys.append(target)
                        self.credentials.set(target, secret)
        except Exception:
            for target in copied_keys:
                try:
                    self.credentials.delete(target)
                except OSError:
                    # FIXME: 系统凭据库恢复后需清理本次副本的残留凭据。
                    pass
            raise
        return {"id": account}

    def delete_supplier(self, identity):
        identity = required(identity, "供应商标识")
        with self.account_lock, self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM accounts WHERE id=?", (identity,)).fetchone():
                raise ValueError("供应商不存在")
            if db.execute("""SELECT 1 FROM attempts
                             WHERE json_extract(snapshot,'$.node.account_id')=?
                             AND state IN ('queued','submitting','remote','polling','ready','downloading',
                                           'poll_failed','download_failed') LIMIT 1""", (identity,)).fetchone():
                raise ValueError("此供应商仍有未完成或可恢复的任务，请先处理任务再删除")
            self.credentials.delete(identity + "/billing")
            self.credentials.delete(identity)
            db.execute("DELETE FROM nodes WHERE account_id=?", (identity,))
            db.execute("DELETE FROM accounts WHERE id=?", (identity,))
        return {"deleted": identity}

    @staticmethod
    def guard_binding_removal(db, identity, removed):
        for model in removed:
            task = db.execute("SELECT id,state FROM attempts WHERE json_extract(snapshot,'$.node.id')=? "
                              "AND json_extract(snapshot,'$.model')=? AND state NOT IN ('done','failed','cancelled') "
                              "AND NOT EXISTS (SELECT 1 FROM attempts child WHERE child.previous=attempts.id) LIMIT 1",
                              (identity, model)).fetchone()
            if task:
                name = MODEL_BY_ID[model]["name"]
                raise ValueError(f"模型「{name}」仍有{task['state']}任务，请先完成或核对任务状态后删除")
            if db.execute("SELECT 1 FROM canvas_runs r,json_each(r.graph,'$.nodes') n "
                          "WHERE r.state IN ('queued','running','stopping') "
                          "AND json_extract(n.value,'$.data.node')=? "
                          "AND json_extract(n.value,'$.data.model')=? "
                          "AND EXISTS (SELECT 1 FROM json_each(r.plan,'$.nodes') p "
                          "WHERE json_extract(p.value,'$.id')=json_extract(n.value,'$.id')) LIMIT 1",
                          (identity, model)).fetchone():
                raise ValueError(f"模型「{MODEL_BY_ID[model]['name']}」正在参与画布执行，请先停止后续执行")

    def delete_model(self, data):
        identity = required(data.get("node"), "模型连接标识")
        model = data.get("model")
        if not isinstance(model, str) or model not in MODEL_BY_ID:
            raise ValueError("请选择要删除的模型")
        with self.account_lock, self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT bindings FROM nodes WHERE id=?", (identity,)).fetchone()
            if row is None:
                raise ValueError("模型连接不存在")
            bindings = decode(row["bindings"])
            if model not in bindings:
                raise ValueError("此模型已删除或不属于该连接")
            self.guard_binding_removal(db, identity, [model])
            del bindings[model]
            db.execute("UPDATE nodes SET bindings=? WHERE id=?", (encode(bindings), identity))
        return {"node": identity, "model": model, "deleted": True}

    def supplier_secret(self, data):
        identity = required(data.get("id"), "供应商标识")
        field = data.get("field", "key")
        if field not in ("key", "billing_key"):
            raise ValueError("密钥类型无效")
        with self.account_lock, self.store.session() as db:
            if not db.execute("SELECT 1 FROM accounts WHERE id=?", (identity,)).fetchone():
                raise ValueError("供应商不存在")
            return {"key": self.credentials.get(identity + ("/billing" if field == "billing_key" else "")) or ""}

    def save_supplier(self, data):
        """一个供应商共用凭据，模型连接保留稳定 ID。"""
        account = data.get("id") or uuid4().hex
        label = required(data.get("label"), "供应商名称")
        key, billing_key = data.get("key", ""), data.get("billing_key", "")
        for secret in (key, billing_key):
            validate_key(secret)
        entries = data.get("connections")
        if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
            raise ValueError("请添加 1 至 100 个模型连接")
        connections, identities = [], set()
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("provider") not in PROTOCOL_BY_ID:
                raise ValueError("模型调用方式无效")
            provider = entry["provider"]
            identity = entry.get("id") or uuid4().hex
            if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{32}", identity) or identity in identities:
                raise ValueError("模型连接标识无效或重复")
            identities.add(identity)
            endpoint = node_endpoint(provider, entry.get("endpoint", PROTOCOL_BY_ID[provider]["endpoint"]))
            bindings = normalize_bindings(provider, entry.get("bindings"), allow_empty=bool(entry.get("id")))
            platform = entry.get("platform", FAL_PLATFORM if provider == "fal" and endpoint == FAL_QUEUE else "")
            platform = base_url(platform) if platform and provider == "fal" else ""
            connections.append({"id": identity, "provider": provider, "endpoint": endpoint,
                                "label": required(entry.get("label", label), "模型显示名称"),
                                "enabled": int(bool(entry.get("enabled", True))), "platform": platform,
                                "bindings": bindings, "existing": bool(entry.get("id"))})
        with self.account_lock, self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            original = db.execute("SELECT id FROM accounts WHERE id=?", (account,)).fetchone()
            if data.get("id") and original is None:
                raise ValueError("供应商不存在")
            for entry in connections:
                node = db.execute("SELECT account_id,provider,bindings FROM nodes WHERE id=?", (entry["id"],)).fetchone()
                if entry["existing"] and (node is None or node["account_id"] != account or
                                          node["provider"] != entry["provider"]):
                    raise ValueError("模型连接不存在、归属不符或调用方式已变更")
                if not entry["existing"] and node:
                    raise ValueError("模型连接标识已存在")
                if node:
                    self.guard_binding_removal(db, entry["id"], decode(node["bindings"]).keys() - entry["bindings"].keys())
            if any(PROTOCOL_BY_ID[entry["provider"]]["account"] != "none" for entry in connections):
                if not key and (not original or not self.credentials.get(account)):
                    raise ValueError("请填写 API Key")
            enabled = int(bool(data.get("enabled", True)))
            if original:
                db.execute("UPDATE accounts SET label=?,enabled=? WHERE id=?", (label, enabled, account))
            else:
                db.execute("INSERT INTO accounts(id,label,enabled) VALUES (?,?,?)", (account, label, enabled))
            for entry in connections:
                values = (entry["label"], entry["enabled"], entry["endpoint"], entry["platform"],
                          encode(entry["bindings"]))
                if entry["existing"]:
                    db.execute("""UPDATE nodes SET label=?,enabled=?,endpoint=?,platform=?,bindings=? WHERE id=?""",
                               (*values, entry["id"]))
                else:
                    db.execute("""INSERT INTO nodes(label,enabled,endpoint,platform,bindings,id,account_id,provider)
                                  VALUES (?,?,?,?,?,?,?,?)""", (*values, entry["id"], account, entry["provider"]))
            for secret, target in ((key, account), (billing_key, f"{account}/billing")):
                if secret:
                    self.credentials.set(target, secret)
            if key or billing_key:
                db.execute("UPDATE accounts SET balance=NULL,balance_at=NULL,balance_error=NULL WHERE id=?", (account,))
            if key:
                db.execute("UPDATE nodes SET quota=NULL,quota_at=NULL,quota_error=NULL WHERE account_id=?", (account,))
        return account

    def discover_models(self, data):
        """使用当前表单凭据只读获取模型，不保存配置。"""
        from .model_discovery import normalize_models
        from .new_providers import AnthropicProvider, OpenAIChatProvider

        provider = data.get("provider", "openai_chat")
        if provider not in ("openai_chat", "openai_images", "anthropic", "muse"):
            raise ValueError("此调用方式暂不支持获取模型，请手动添加")
        endpoint = node_endpoint(provider, data.get("endpoint"))
        key = data.get("key", "")
        validate_key(key)
        if not key and data.get("id"):
            supplier = next((item for item in self.suppliers() if item["id"] == data["id"]), None)
            if supplier is None:
                raise ValueError("供应商不存在")
            target = urlsplit(endpoint)
            if not any((urlsplit(node["endpoint"]).scheme, urlsplit(node["endpoint"]).netloc) ==
                       (target.scheme, target.netloc) for node in supplier["connections"]):
                raise ValueError("服务地址已更换，请重新填写 API Key 后获取模型")
            key = self.credentials.get(supplier["id"]) or ""
        if not key:
            raise ValueError("请填写 API Key")
        if provider == "muse":
            endpoint += "/v1"
        adapter = (AnthropicProvider if provider == "anthropic" else OpenAIChatProvider)({"discovery": key}, None)
        payload = adapter.request({"account_id": "discovery", "endpoint": endpoint}, "/models")
        return {"models": normalize_models(payload, provider)}

    def save_fal_node(self, data, bindings):
        identity = data.get("id") or uuid4().hex
        label = required(data.get("label"), "节点名称")
        endpoint = node_endpoint("fal", data.get("endpoint", FAL_QUEUE))
        account = required(data.get("account_id"), "关联账号")
        default_platform = FAL_PLATFORM if endpoint == FAL_QUEUE else ""
        platform = data.get("platform", default_platform)
        platform = base_url(platform) if platform else ""
        enabled = int(bool(data.get("enabled", True)))
        with self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""SELECT 1 FROM accounts WHERE id=? AND id NOT IN
                                  (SELECT account_id FROM nodes WHERE provider!='fal')""", (account,)).fetchone():
                raise ValueError("账号不存在")
            if data.get("id"):
                original = db.execute("SELECT account_id,bindings FROM nodes WHERE id=? AND provider='fal'",
                                      (identity,)).fetchone()
                if not original:
                    raise ValueError("API 节点不存在")
                if original["account_id"] != account:
                    raise ValueError("请新建节点以关联其他账号")
                self.guard_binding_removal(db, identity, decode(original["bindings"]).keys() - bindings.keys())
                db.execute("""UPDATE nodes SET label=?, enabled=?, endpoint=?, platform=?, bindings=? WHERE id=?""",
                           (label, enabled, endpoint, platform, encode(bindings), identity))
            else:
                db.execute("""INSERT INTO nodes(id,account_id,label,enabled,endpoint,platform,bindings)
                              VALUES (?,?,?,?,?,?,?)""",
                           (identity, account, label, enabled, endpoint, platform, encode(bindings)))
        return identity

    def save_protocol_node(self, data, provider, bindings):
        profile = PROTOCOL_BY_ID[provider]
        identity = data.get("id") or uuid4().hex
        label = required(data.get("label"), "节点名称")
        endpoint = node_endpoint(provider, data.get("endpoint", profile["endpoint"]))
        key = data.get("key", "") if profile["account"] == "key" else ""
        validate_key(key)
        enabled = int(bool(data.get("enabled", True)))
        with self.account_lock, self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if data.get("id"):
                node = db.execute("SELECT account_id,endpoint,bindings FROM nodes WHERE id=? AND provider=?",
                                  (identity, provider)).fetchone()
                if node is None:
                    raise ValueError("API 节点不存在或协议已变更")
                if node["endpoint"] != endpoint:
                    raise ValueError("请为其他 API 地址添加一个节点")
                self.guard_binding_removal(db, identity, decode(node["bindings"]).keys() - bindings.keys())
                account = node["account_id"]
                db.execute("UPDATE accounts SET label=? WHERE id=?", (label, account))
                db.execute("UPDATE nodes SET label=?, enabled=?, bindings=? WHERE id=?",
                           (label, enabled, encode(bindings), identity))
            else:
                if profile["account"] == "key" and not key:
                    raise ValueError("请填写 API Key")
                account = uuid4().hex
                db.execute("INSERT INTO accounts(id,label,enabled) VALUES (?,?,1)", (account, label))
                db.execute("""INSERT INTO nodes(id,account_id,label,enabled,endpoint,platform,bindings,provider)
                              VALUES (?,?,?,?,?,'',?,?)""",
                           (identity, account, label, enabled, endpoint, encode(bindings), provider))
            if key:
                self.credentials.set(account, key)
                db.execute("UPDATE accounts SET balance=NULL,balance_at=NULL,balance_error=NULL WHERE id=?",
                           (account,))
        return identity

    def save_muse(self, data):
        identity = data.get("id") or uuid4().hex
        label = required(data.get("label"), "节点名称")
        endpoint = muse_base_url(data.get("endpoint", MUSE_DEFAULT))
        key = data.get("key", "")
        validate_key(key)
        enabled = int(bool(data.get("enabled", True)))
        supplied = normalize_bindings("muse", data["bindings"], allow_empty=bool(data.get("id"))) if "bindings" in data else None
        bindings = {model["id"]: {"endpoint": model["endpoint"], "price": None} for model in MUSE_MODELS}
        with self.account_lock, self.store.session() as db:
            db.execute("BEGIN IMMEDIATE")
            if data.get("id"):
                node = db.execute("SELECT account_id,endpoint,bindings FROM nodes WHERE id=? AND provider='muse'",
                                  (identity,)).fetchone()
                if node is None:
                    raise ValueError("Muse 节点不存在")
                if node["endpoint"] != endpoint:
                    raise ValueError("请为其他服务地址添加一个 Muse 节点")
                bindings = decode(node["bindings"])
                for model, binding in (supplied or {}).items():
                    raw = data["bindings"][model]
                    if (not isinstance(raw, dict) or "label" not in raw) and bindings.get(model, {}).get("label"):
                        binding["label"] = bindings[model]["label"]
                    bindings[model] = binding
                account = node["account_id"]
                db.execute("UPDATE accounts SET label=? WHERE id=?", (label, account))
                db.execute("UPDATE nodes SET label=?,enabled=?,bindings=? WHERE id=?",
                           (label, enabled, encode(bindings), identity))
                if key:
                    db.execute("UPDATE nodes SET quota=NULL,quota_at=NULL,quota_error=NULL WHERE id=?",
                               (identity,))
            else:
                if not key:
                    raise ValueError("请填写 Muse 令牌")
                account = uuid4().hex
                db.execute("INSERT INTO accounts(id,label,enabled) VALUES (?,?,1)", (account, label))
                db.execute("""INSERT INTO nodes(id,account_id,label,enabled,endpoint,platform,bindings,provider)
                              VALUES (?,?,?,?,?,?,?,'muse')""",
                           (identity, account, label, enabled, endpoint, "", encode(bindings if supplied is None else supplied)))
            if key:
                self.credentials.set(account, key)
        return identity

    def refresh_balance(self, identity, account_id=None):
        node = self.node(identity)
        if node["provider"] == "muse":
            return self.refresh_muse_quota(identity, account_id)
        with self.account_lock:
            try:
                adapter = self.adapter(node)
                if not PROTOCOL_BY_ID[node["provider"]].get("balance"):
                    raise ProviderError("该协议未提供余额查询")
                balance = adapter.balance(node)
            except (ProviderError, ValueError, OSError) as error:
                with self.store.session() as db:
                    db.execute("UPDATE accounts SET balance_error=? WHERE id=?",
                               (str(error), node["account_id"]))
                return self.node(identity)
            with self.store.session() as db:
                db.execute("UPDATE accounts SET balance=?,balance_at=?,balance_error=NULL WHERE id=?",
                           (encode(balance), now(), node["account_id"]))
        return self.node(identity)

    def refresh_muse_quota(self, identity, account_id):
        with self.account_lock:
            node = self.node(identity)
            quota = node["quota"]
            try:
                if account_id is None:
                    quota = self.muse.quota(node)
                else:
                    entry = next((entry for entry in quota or [] if entry["id"] == account_id), None)
                    if entry is None:
                        raise ValueError("请先读取 Muse 账号池")
                    entry["quota"] = self.muse.refresh_quota(node, account_id)
            except (ProviderError, ValueError, OSError) as error:
                with self.store.session() as db:
                    db.execute("UPDATE nodes SET quota_error=? WHERE id=?", (str(error), identity))
            else:
                with self.store.session() as db:
                    db.execute("UPDATE nodes SET quota=?,quota_at=?,quota_error=NULL WHERE id=?",
                               (encode(quota), now(), identity))
        return self.node(identity)

    def test_connection(self, identity):
        node = self.node(identity)
        if node["provider"] == "muse":
            models = self.muse.models(node)
            available = [model for model in ("muse-image", "muse-video") if model in models]
            if not available:
                raise ProviderError("Muse 服务未提供生图或视频模型")
            return {"message": "Muse 连接成功 · " + " / ".join(available)}
        if node["provider"] != "fal":
            return {"message": self.adapter(node).test_connection(node)}
        binding = next(iter(node["bindings"].values()), None)
        if binding is None:
            raise ValueError("此连接尚未配置模型，请先添加模型后再测试")
        price = self.provider.price(node, binding["endpoint"])
        return {"message": "服务商接口可访问，已查询模型价格" if price else "服务商接口可访问，价格未提供"}

    def get_settings(self):
        with self.store.session() as db:
            row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
        saved = decode(row["value"]) if row else {}
        result = {key: saved.get(key, default) for key, default in DEFAULT_SETTINGS.items()}
        result["theme"] = DEFAULT_THEME | {key: value for key, value in saved.get("theme", {}).items()
                                          if key in DEFAULT_THEME}
        return result

    def save_settings(self, data):
        directory_value = data.get("directory")
        template = required(data.get("filename"), "文件命名规则")
        if not isinstance(directory_value, str) or not directory_value.strip() or "\x00" in directory_value:
            raise ValueError("请填写有效的输出目录")
        directory = Path(directory_value.strip()).expanduser()
        if not directory.is_absolute():
            raise ValueError("输出目录必须是绝对路径")
        if not FILE_TEMPLATE.fullmatch(template) or len(template.format(model="h3-image", task="x"*32, index=100)) > 180:
            raise ValueError("文件名支持英文字母、数字、横线、下划线和列出的变量")
        current = self.get_settings()
        settings = {"directory": str(directory), "filename": template}
        theme = data.get("theme", current["theme"])
        if (not isinstance(theme, dict) or set(theme) != set(DEFAULT_THEME) or
                any(not isinstance(value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", value)
                    for value in theme.values())):
            raise ValueError("主题颜色须为有效的六位十六进制颜色")
        settings["theme"] = {key: value.lower() for key, value in theme.items()}
        settings["canvas_version_limit"] = current["canvas_version_limit"]
        for key, label in (("image_concurrency", "生图"), ("video_concurrency", "视频"),
                           ("text_concurrency", "文本")):
            value = data.get(key, current[key])
            if type(value) is not int or not 1 <= value <= MAX_CONCURRENCY:
                raise ValueError(f"{label}并发数须为有效的正整数")
            settings[key] = value
        with self.store.session() as db:
            db.execute("INSERT INTO settings VALUES (1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                       (encode(settings),))
        return settings

    def state(self):
        models = [{"provider": "fal"} | model for model in MODELS]
        return {"models": models, "protocols": PROTOCOLS, "muse_default": MUSE_DEFAULT,
                "canvas_contract": CANVAS_CONTRACT,
                "features": {"canvas_modes": True, "supplier_models": True, "conversation": True,
                             "canvas_management": True,
                             "canvas_execution": True, "canvas_packages": True,
                             "canvas_complete": True,
                             "supplier_delete": True, "supplier_copy": True, "supplier_model_delete": True,
                             "supplier_secret": True, "conversation_history": True,
                             "workflow_api": True},
                "supplier_presets": SUPPLIER_PRESETS, "suppliers": self.suppliers(),
                "accounts": self.accounts(), "nodes": self.nodes(),
                "settings": self.get_settings()}

