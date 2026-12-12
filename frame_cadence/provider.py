from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from http.client import IncompleteRead, RemoteDisconnected
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import decimal_value


class ProviderError(Exception):
    def __init__(self, message, *, uncertain=False, transient=False, terminal=False, status=None):
        super().__init__(message)
        self.uncertain = uncertain
        self.transient = transient
        self.terminal = terminal
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_json(opener, request, timeout=30, *, max_bytes=4 * 1024 * 1024):
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ProviderError("服务商响应超过可读取大小限制", uncertain=True)
            result = json.loads(body, parse_float=Decimal)
        if isinstance(result, dict):
            return result
    except HTTPError as error:
        status = error.code
        error.close()
        transient = status in (408, 425, 429) or status >= 500
        uncertain = status in (408, 425, 409) or status >= 500 or 300 <= status < 400
        detail = "（网关等待上游响应超时）" if status == 504 else ""
        raise ProviderError(f"服务商返回 HTTP {status}{detail}", transient=transient,
                            uncertain=uncertain, status=status) from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ProviderError("服务商返回的内容不是有效 JSON，可能返回了错误页面或不兼容的响应格式", uncertain=True) from None
    except TimeoutError:
        raise ProviderError("等待服务商响应超时", uncertain=True, transient=True) from None
    except (IncompleteRead, RemoteDisconnected):
        raise ProviderError("服务商连接提前关闭，响应未完整接收", uncertain=True, transient=True) from None
    except URLError as error:
        detail = "等待服务商响应超时" if isinstance(error.reason, TimeoutError) else "无法连接服务商，请检查网络、代理或 TLS 连接"
        raise ProviderError(detail, uncertain=True, transient=True) from None
    except (OSError, ValueError):
        raise ProviderError("服务商连接中断或响应读取失败", uncertain=True, transient=True) from None
    raise ProviderError("服务商返回无法识别的响应", uncertain=True)


def https_url(value):
    if not isinstance(value, str) or any(char.isspace() for char in value):
        raise ValueError("请输入有效的 HTTPS 地址")
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise ValueError("请输入有效的 HTTPS 地址")
    return url


def base_url(value):
    url = https_url(value)
    if url.query or url.path not in ("", "/"):
        raise ValueError("接口地址只填写 HTTPS 域名和端口")
    return value.rstrip("/")


class FalProvider:
    def __init__(self, credentials):
        self.credentials = credentials
        self.http = build_opener(NoRedirect())

    def request(self, account, url, payload=None, *, billing=False):
        key = self.credentials.get(f"{account}/billing") if billing else None
        key = key or self.credentials.get(account)
        if not key:
            raise ProviderError("该账号缺少 API Key")
        headers = {"Authorization": f"Key {key}", "Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        return request_json(self.http, Request(url, data=data, headers=headers))

    def platform(self, node, path, **params):
        if not node["platform"]:
            raise ProviderError("此节点未配置余额和账单接口")
        url = node["platform"] + path + "?" + urlencode(params)
        billing = path in ("/v1/account/billing", "/v1/models/billing-events")
        return self.request(node["account_id"], url, billing=billing)

    def balance(self, node):
        credits = self.platform(node, "/v1/account/billing", expand="credits").get("credits")
        if not isinstance(credits, dict):
            return None
        amount = decimal_value(credits.get("current_balance"))
        currency = credits.get("currency")
        if amount is None or not currency:
            return None
        return {"amount": amount, "currency": currency}

    def price(self, node, endpoint):
        result = self.platform(node, "/v1/models/pricing", endpoint_id=endpoint)
        for price in result.get("prices") or []:
            if price.get("endpoint_id") == endpoint and price.get("unit") and price.get("currency"):
                amount = decimal_value(price.get("unit_price"))
                if amount is not None and Decimal(amount) >= 0:
                    return {"amount": amount, "unit": price["unit"], "currency": price["currency"]}
        return None

    def submit(self, snapshot):
        node = snapshot["node"]
        model = quote(snapshot["endpoint"], safe="/")
        data = self.request(node["account_id"], f'{node["endpoint"]}/{model}', snapshot["params"])
        remote = {field: data.get(field) for field in ("request_id", "status_url", "response_url")}
        if not all(isinstance(value, str) and value for value in remote.values()):
            raise ProviderError("服务商未返回完整任务凭据", uncertain=True)
        for field in ("status_url", "response_url"):
            try:
                url = https_url(remote[field])
                if url.netloc != https_url(node["endpoint"]).netloc:
                    raise ValueError
            except ValueError:
                raise ProviderError("服务商返回了与节点不匹配的查询地址", uncertain=True) from None
        return remote

    def poll(self, snapshot, remote):
        account = snapshot["node"]["account_id"]
        status = self.request(account, remote["status_url"])
        if status.get("status") in ("IN_QUEUE", "IN_PROGRESS"):
            return None
        if status.get("status") == "COMPLETED":
            if status.get("error") or status.get("error_type"):
                raise ProviderError("服务商生成失败", terminal=True)
            data = self.request(account, remote["response_url"])
            items = data.get("images") if snapshot["kind"] == "image" else [data.get("video")]
            if isinstance(items, list) and items and all(isinstance(item, dict) for item in items):
                try:
                    return [item["url"] for item in items if https_url(item["url"])]
                except (KeyError, ValueError):
                    pass
            raise ProviderError("服务商响应未包含可下载的成品")
        if status.get("status") in ("FAILED", "CANCELLED"):
            raise ProviderError("服务商任务失败或已取消", terminal=True)
        raise ProviderError("服务商返回无法识别的任务状态", transient=True)

    def cost(self, snapshot, remote, created):
        start = datetime.fromisoformat(created) - timedelta(minutes=2)
        end = min(start + timedelta(days=89), datetime.now(timezone.utc) + timedelta(minutes=1))
        reply = self.platform(snapshot["node"], "/v1/models/billing-events",
                              request_id=remote["request_id"], start=start.isoformat(), end=end.isoformat())
        events = [event for event in (reply.get("billing_events") or [])
                  if event.get("request_id") == remote["request_id"]]
        if not events:
            return None
        amounts = []
        for event in events:
            amount = decimal_value(event.get("cost_total"))
            if amount is not None:
                amounts.append(Decimal(amount))
            else:
                return None
        return {"amount": format(sum(amounts), "f"), "currency": "USD"}

