from decimal import Decimal
from pathlib import Path
import re
import threading
from uuid import uuid4

from .config import (
    DEFAULT_SETTINGS, FAL_PLATFORM, FAL_QUEUE, MAX_CONCURRENCY, MODELS, MODEL_BY_ID, MUSE_DEFAULT,
    MUSE_MODELS, decimal_value,
)
from .muse import muse_base_url
from .provider import ProviderError, base_url
from .store import decode, encode, now

MODEL_PATH = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)+")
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


class Catalog:
    def __init__(self, store, credentials, provider, muse):
        self.store = store
        self.credentials = credentials
        self.provider = provider
        self.muse = muse
        self.account_lock = threading.Lock()

    def accounts(self):
        with self.store.session() as db:
            return [dict(row) | {"balance": decode(row["balance"])} for row in db.execute("""
                SELECT * FROM accounts WHERE id NOT IN (SELECT account_id FROM nodes WHERE provider='muse')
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
        return self.muse if node.get("provider") == "muse" else self.provider

    def save_node(self, data):
        identity = data.get("id") or uuid4().hex
        label = required(data.get("label"), "节点名称")
        endpoint = base_url(data.get("endpoint", FAL_QUEUE))
        account = required(data.get("account_id"), "关联账号")
        default_platform = FAL_PLATFORM if endpoint == FAL_QUEUE else ""
        platform = data.get("platform", default_platform)
        platform = base_url(platform) if platform else ""
        bindings = data.get("bindings")
        if not isinstance(bindings, dict) or not bindings or any(
            model not in MODEL_BY_ID or MODEL_BY_ID[model].get("provider") == "muse" for model in bindings
        ):
            raise ValueError("至少绑定一个模型")
        normalized = {}
        for model, binding in bindings.items():
            binding = {"endpoint": binding} if isinstance(binding, str) else binding
            if not isinstance(binding, dict):
                raise ValueError("模型绑定格式无效")
            path = binding.get("endpoint", "")
            if not isinstance(path, str) or not MODEL_PATH.fullmatch(path) or ".." in path:
                raise ValueError("服务商模型 ID 格式无效")
            normalized[model] = {"endpoint": path, "price": validate_price(binding.get("price"))}
        enabled = int(bool(data.get("enabled", True)))
        with self.store.session() as db:
            if not db.execute("""SELECT 1 FROM accounts WHERE id=? AND id NOT IN
                                  (SELECT account_id FROM nodes WHERE provider='muse')""", (account,)).fetchone():
                raise ValueError("账号不存在")
            if data.get("id"):
                original = db.execute("SELECT account_id FROM nodes WHERE id=? AND provider='fal'",
                                      (identity,)).fetchone()
                if not original:
                    raise ValueError("API 节点不存在")
                if original["account_id"] != account:
                    raise ValueError("请新建节点以关联其他账号")
                db.execute("""UPDATE nodes SET label=?, enabled=?, endpoint=?, platform=?, bindings=? WHERE id=?""",
                           (label, enabled, endpoint, platform, encode(normalized), identity))
            else:
                db.execute("""INSERT INTO nodes(id,account_id,label,enabled,endpoint,platform,bindings)
                              VALUES (?,?,?,?,?,?,?)""",
                           (identity, account, label, enabled, endpoint, platform, encode(normalized)))
        return identity

    def save_muse(self, data):
        identity = data.get("id") or uuid4().hex
        label = required(data.get("label"), "节点名称")
        endpoint = muse_base_url(data.get("endpoint", MUSE_DEFAULT))
        key = data.get("key", "")
        validate_key(key)
        enabled = int(bool(data.get("enabled", True)))
        bindings = encode({model["id"]: {"endpoint": model["endpoint"], "price": None}
                           for model in MUSE_MODELS})
        with self.account_lock, self.store.session() as db:
            if data.get("id"):
                node = db.execute("SELECT account_id,endpoint FROM nodes WHERE id=? AND provider='muse'",
                                  (identity,)).fetchone()
                if node is None:
                    raise ValueError("Muse 节点不存在")
                if node["endpoint"] != endpoint:
                    raise ValueError("请为其他服务地址添加一个 Muse 节点")
                account = node["account_id"]
                db.execute("UPDATE accounts SET label=? WHERE id=?", (label, account))
                db.execute("UPDATE nodes SET label=?,enabled=? WHERE id=?", (label, enabled, identity))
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
                           (identity, account, label, enabled, endpoint, "", bindings))
            if key:
                self.credentials.set(account, key)
        return identity

    def refresh_balance(self, identity, account_id=None):
        node = self.node(identity)
        if node["provider"] == "muse":
            return self.refresh_muse_quota(identity, account_id)
        with self.account_lock:
            try:
                balance = self.provider.balance(node)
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
        binding = next(iter(node["bindings"].values()))
        price = self.provider.price(node, binding["endpoint"])
        return {"message": "服务商接口可访问，已查询模型价格" if price else "服务商接口可访问，价格未提供"}

    def get_settings(self):
        with self.store.session() as db:
            row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
        saved = decode(row["value"]) if row else {}
        return {key: saved.get(key, default) for key, default in DEFAULT_SETTINGS.items()}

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
        for key, label in (("image_concurrency", "生图"), ("video_concurrency", "视频")):
            value = data.get(key, current[key])
            if type(value) is not int or not 1 <= value <= MAX_CONCURRENCY:
                raise ValueError(f"{label}并发数须为有效的正整数")
            settings[key] = value
        with self.store.session() as db:
            db.execute("INSERT INTO settings VALUES (1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value",
                       (encode(settings),))
        return settings

    def state(self):
        return {"models": MODELS, "muse_default": MUSE_DEFAULT, "accounts": self.accounts(), "nodes": self.nodes(),
                "settings": self.get_settings()}

