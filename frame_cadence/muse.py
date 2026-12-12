from decimal import Decimal
import json
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from .provider import NoRedirect, ProviderError, https_url, request_json

TASK_PATHS = {"image": "/v1/images/tasks", "video": "/v1/videos"}
QUOTA_FIELDS = ("found", "plan", "weekly_used_pct", "weekly_reset", "extra_used_pct",
                "extra_left", "extra_expires", "checked_at")


def muse_base_url(value):
    """规范化本机 Muse 地址，允许控制台和 API 地址作输入。"""
    if not isinstance(value, str) or any(char.isspace() for char in value.strip()):
        raise ValueError("请输入有效的本机 Muse 地址")
    url = urlsplit(value.strip())
    if (url.scheme not in ("http", "https") or url.hostname not in ("127.0.0.1", "localhost", "::1")
            or url.username is not None or url.password is not None or url.query or url.fragment
            or url.path.rstrip("/") not in ("", "/admin", "/v1")):
        raise ValueError("Muse 服务地址必须指向本机，例如 http://127.0.0.1:18610")
    if url.port == 0:
        raise ValueError("Muse 服务端口无效")
    host = "[::1]" if url.hostname == "::1" else url.hostname
    port = f":{url.port}" if url.port is not None else ""
    return f"{url.scheme}://{host}{port}"


def media_url(base, value):
    if not isinstance(value, str) or not value:
        raise ValueError("Muse 未提供成品地址")
    url = urlsplit(urljoin(base + "/", value))
    if (url.scheme, url.netloc) == (urlsplit(base).scheme, urlsplit(base).netloc):
        if (url.path.startswith("/v1/media/") and not url.fragment
                and "/" not in url.path.removeprefix("/v1/media/")):
            return url.geturl()
        raise ValueError("Muse 本地成品地址无效")
    https_url(value)
    return value


def quota_data(value):
    if not isinstance(value, dict):
        return None
    return {key: float(item) if isinstance(item, Decimal) else item
            for key, item in value.items() if key in QUOTA_FIELDS
            and isinstance(item, (str, bool, int, float, Decimal))}


class MuseProvider:
    def __init__(self, credentials):
        self.credentials = credentials
        self.http = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, node, path, payload=None, *, identity=None, timeout=30):
        key = self.credentials.get(node["account_id"])
        if not key:
            raise ProviderError("该节点缺少 Muse 令牌")
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        if identity:
            headers["Idempotency-Key"] = identity
        request = Request(muse_base_url(node["endpoint"]) + path, data=data, headers=headers)
        return request_json(self.http, request, timeout)

    def models(self, node):
        data = self.request(node, "/v1/models").get("data")
        if not isinstance(data, list):
            raise ProviderError("Muse 未返回模型列表")
        return [model["id"] for model in data if isinstance(model, dict) and isinstance(model.get("id"), str)]

    def quota(self, node):
        accounts = self.request(node, "/admin/status").get("accounts")
        if not isinstance(accounts, list):
            raise ProviderError("Muse 未返回账号池")
        return [{"id": item["id"], "label": item.get("label") or item["id"],
                 "enabled": bool(item.get("enabled", True)), "quota": quota_data(item.get("quota"))}
                for item in accounts if isinstance(item, dict) and isinstance(item.get("id"), str)]

    def refresh_quota(self, node, account):
        result = self.request(node, f"/admin/accounts/{quote(account, safe='')}/quota", {}, timeout=90)
        return quota_data(result)

    def submit(self, snapshot, identity):
        kind = snapshot["kind"]
        payload = {"model": snapshot["endpoint"]} | snapshot["params"]
        if kind == "video":
            roles = [item.get("role") for item in snapshot.get("references", []) if item["kind"] == "image"]
            if any(role is not None for role in roles):
                try:
                    schema = self.request(snapshot["node"], "/openapi.json")
                except ProviderError as error:
                    raise ProviderError(f"未提交生成：无法确认 Muse 图片模式支持，{error}", status=error.status) from error
                fields = schema.get("components", {}).get("schemas", {}).get("VideoRequest", {}).get("properties", {})
                if "image_roles" not in fields:
                    raise ProviderError("Muse 服务尚未支持图片模式，请更新并重启 Muse 服务后重试")
                payload["image_roles"] = roles
        ratio = payload.get("aspect_ratio")
        if ratio is None:
            payload.pop("aspect_ratio", None)
        if kind == "image":
            payload["response_format"] = "url"
        elif ratio in ("3:4", "4:3", "1:1"):
            # Muse only uses 9:16 and 16:9 to select a video prompt format.
            payload["prompt"] += f"\n输出视频的画面比例为 {ratio}。"
        data = self.request(snapshot["node"], TASK_PATHS[kind], payload,
                            identity=identity if kind == "image" else None)
        remote_id = data.get("task_id") or data.get("id")
        if not isinstance(remote_id, str) or not remote_id:
            raise ProviderError("Muse 未返回任务 ID", uncertain=True)
        return {"request_id": remote_id}

    def poll(self, snapshot, remote):
        node = snapshot["node"]
        task_id = quote(remote["request_id"], safe="")
        data = self.request(node, f'{TASK_PATHS[snapshot["kind"]]}/{task_id}')
        status = data.get("status")
        if status in ("queued", "processing"):
            return None
        if status in ("failed", "cancelled"):
            error = data.get("error")
            message = error[:800] if isinstance(error, str) and error.strip() else "Muse 任务失败或已取消"
            raise ProviderError(message, terminal=True)
        if status != "completed":
            raise ProviderError("Muse 返回无法识别的任务状态", transient=True)
        if snapshot["kind"] == "image":
            urls = [item.get("url") for item in data.get("data") or [] if isinstance(item, dict)]
        else:
            video = data.get("video") or {}
            urls = [video.get("url")]
        if not any(urls):
            urls = [data.get("url")]
        try:
            media = [media_url(node["endpoint"], value) for value in urls if value]
        except ValueError as error:
            raise ProviderError(str(error)) from None
        if not media:
            raise ProviderError("Muse 成品地址未提供")
        account = data.get("account")
        return {"media": media, "account": account if isinstance(account, str) else None}

    def cost(self, snapshot, remote, created):
        return None

