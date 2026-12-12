from base64 import b64decode
from email.message import Message
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from urllib.response import addinfourl

from .config import decimal_value
from .provider import NoRedirect, ProviderError, https_url, request_json


WORKFLOW_PROMPT = "{{prompt}}"
CACHE_FORMATS = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}
RUNWAY_VERSION = "2024-11-06"
REPLICATE_VERSION = r"[a-fA-F0-9]{64}"
MIB = 1024**2


def task_reference(result, field):
    task_id = result.get(field)
    if not isinstance(task_id, str) or not task_id or len(task_id) > 400:
        raise ProviderError("服务商未返回任务 ID", uncertain=True)
    return {"request_id": task_id}


def result_status(status, pending, success, failed):
    if status in pending:
        return False
    if status == success:
        return True
    if status in failed:
        raise ProviderError("服务商任务失败或已取消", terminal=True)
    raise ProviderError("服务商返回无法识别的任务状态", transient=True)


def media_urls(values):
    if isinstance(values, str):
        values = [values]
    if isinstance(values, list) and values:
        try:
            return [value for value in values if https_url(value)]
        except ValueError:
            pass
    raise ProviderError("服务商未返回可下载的成品")


def replicate_urls(value):
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from replicate_urls(item)
    if isinstance(value, str) and value.startswith("https://"):
        yield value


def runway_ratio(ratio):
    return {"16:9": "1280:720", "9:16": "720:1280", "1:1": "960:960",
            "4:3": "1104:832", "3:4": "832:1104"}.get(ratio, ratio)


def replace_workflow_prompt(value, prompt):
    if isinstance(value, dict):
        return {key: replace_workflow_prompt(item, prompt) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_workflow_prompt(item, prompt) for item in value]
    if isinstance(value, str):
        return value.replace(WORKFLOW_PROMPT, prompt)
    return value


class BearerProvider:
    probe_path = None
    title = ""
    auth_required = True
    default_headers = {}

    def __init__(self, credentials, _data_directory):
        self.credentials = credentials
        self.http = build_opener(NoRedirect())
        self.local_http = build_opener(ProxyHandler({}), NoRedirect())

    def headers(self, node):
        key = self.credentials.get(node["account_id"])
        if self.auth_required and not key:
            raise ProviderError("该节点缺少 API Key")
        return self.default_headers | ({"Authorization": f"Bearer {key}"} if key else {})

    def opener(self, node):
        return (self.local_http if urlsplit(node["endpoint"]).hostname in ("127.0.0.1", "localhost", "::1")
                else self.http)

    def request(self, node, path, payload=None, *, extra_headers=None, timeout=30, max_bytes=4 * MIB):
        headers = self.headers(node) | {"Accept": "application/json"} | (extra_headers or {})
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, allow_nan=False).encode()
        request = Request(node["endpoint"] + path, data=body, headers=headers)
        return request_json(self.opener(node), request, timeout=timeout, max_bytes=max_bytes)

    def test_connection(self, node):
        self.request(node, self.probe_path)
        return f"{self.title} 连接成功"

    def balance(self, node):
        return None

    def price(self, node, endpoint):
        return None

    def cost(self, snapshot, remote, created):
        return None


class OpenAIChatProvider(BearerProvider):
    title = "语言模型"
    probe_path = "/models"

    def validate_references(self, node, model, references):
        if not references:
            return
        local = urlsplit(node["endpoint"]).hostname in ("127.0.0.1", "localhost", "::1")
        video = any(item["kind"] == "video" for item in references)
        if video and not local:
            raise ProviderError("未提交生成：视频分析仅支持已确认具备附件能力的本机 Muse")
        if not video and not (local and model.lower().startswith("muse")):
            return
        try:
            capabilities = self.request(node, "/capabilities").get("chat", {})
        except ProviderError as error:
            raise ProviderError(f"未提交生成：无法确认本机文本模型的附件能力，请更新并重启 Muse。{error}") from error
        for kind in {item["kind"] for item in references}:
            field = "images" if kind == "image" else "videos"
            if not isinstance(capabilities, dict) or capabilities.get(field) is not True:
                raise ProviderError("未提交生成：本机服务尚未支持该聊天附件，请更新并重启 Muse")
        limit = capabilities.get("reference_limit")
        if type(limit) is int and len(references) > limit:
            raise ProviderError(f"聊天附件最多支持 {limit} 个")

    def submit(self, snapshot, identity):
        params = snapshot["params"]
        self.validate_references(snapshot["node"], snapshot["endpoint"], snapshot.get("references", []))
        messages = []
        if params.get("system"):
            messages.append({"role": "system", "content": params["system"]})
        messages.extend(params.get("messages", []))
        content = ([{"type": "text", "text": params["prompt"]}, *params["reference_content"]]
                   if params.get("reference_content") else params["prompt"])
        messages.append({"role": "user", "content": content})
        result = self.request(snapshot["node"], "/chat/completions", {
            "model": snapshot["endpoint"], "messages": messages, "stream": False,
        }, timeout=180)
        choices = result.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError("语言模型未返回有效回答，请核对服务商记录", uncertain=True)
        choice = choices[0]
        message = choice.get("message")
        text = message.get("content") if isinstance(message, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("语言模型未返回文本，可能拒绝回答或要求调用工具；请核对服务商记录", uncertain=True)
        usage = result.get("usage")
        usage = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                 if isinstance(usage, dict) and type(usage.get(key)) is int and usage[key] >= 0}
        return {"request_id": result.get("id") if isinstance(result.get("id"), str) else identity,
                "text": text, "usage": usage,
                "model": result.get("model") if isinstance(result.get("model"), str) else snapshot["endpoint"],
                "finish_reason": choice.get("finish_reason") if isinstance(choice.get("finish_reason"), str) else ""}


class AnthropicProvider(BearerProvider):
    title = "Anthropic Claude"
    probe_path = "/models"
    default_headers = {"anthropic-version": "2026-10-21"}

    def submit(self, snapshot, identity):
        params = snapshot["params"]
        payload = {"model": snapshot["endpoint"], "max_tokens": 4096, "stream": False,
                   "messages": params.get("messages", []) + [{"role": "user", "content": params["prompt"]}]}
        if params.get("system"):
            payload["system"] = params["system"]
        result = self.request(snapshot["node"], "/messages", payload, timeout=180)
        content = result.get("content")
        text = "\n".join(block["text"] for block in content
                         if isinstance(block, dict) and block.get("type") == "text"
                         and isinstance(block.get("text"), str)) if isinstance(content, list) else ""
        if not text.strip():
            raise ProviderError("Claude 未返回文本回答，请核对服务商记录", uncertain=True)
        raw_usage = result.get("usage")
        usage = {target: raw_usage[source] for source, target in (
            ("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"))
            if isinstance(raw_usage, dict) and type(raw_usage.get(source)) is int and raw_usage[source] >= 0}
        if len(usage) == 2:
            usage["total_tokens"] = sum(usage.values())
        return {"request_id": result.get("id") if isinstance(result.get("id"), str) else identity,
                "text": text, "usage": usage,
                "model": result.get("model") if isinstance(result.get("model"), str) else snapshot["endpoint"],
                "finish_reason": "length" if result.get("stop_reason") == "max_tokens" else "stop"}


class OpenAIImagesProvider(BearerProvider):
    title = "OpenAI Images"
    probe_path = "/models"

    def __init__(self, credentials, data_directory):
        super().__init__(credentials, data_directory)
        self.cache = Path(data_directory) / "provider-media"

    def cache_path(self, identity):
        if not re.fullmatch(r"[a-f0-9]{32}-[1-9][0-9]*\.(?:png|jpeg|webp)", identity):
            raise ValueError("本地成品标识无效")
        return self.cache / identity

    def submit(self, snapshot, identity):
        payload = {"model": snapshot["endpoint"]} | snapshot["params"]
        if "num_images" in payload:
            payload["n"] = payload.pop("num_images")
        output_format = payload.get("output_format", "png")
        if output_format not in CACHE_FORMATS:
            raise ProviderError("此节点不支持所选输出格式")
        response = self.request(snapshot["node"], "/images/generations", payload, timeout=360, max_bytes=128 * MIB)
        items = response.get("data")
        if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
            raise ProviderError("OpenAI Images 未返回成品", uncertain=True)
        media = []
        try:
            for index, item in enumerate(items, 1):
                if isinstance(item.get("b64_json"), str) and item["b64_json"]:
                    path = self.cache_path(f"{identity}-{index}.{output_format}")
                    data = b64decode(item["b64_json"], validate=True)
                    if not data:
                        raise ValueError("成品文件为空")
                    self.cache.mkdir(parents=True, exist_ok=True)
                    with NamedTemporaryFile(dir=self.cache, suffix=".partial", delete=False) as file:
                        partial = Path(file.name)
                        try:
                            file.write(data)
                            file.close()
                            partial.replace(path)
                        finally:
                            partial.unlink(missing_ok=True)
                    media.append("cache:" + path.name)
                else:
                    media.extend(media_urls(item.get("url")))
        except (OSError, ValueError, ProviderError):
            self.cleanup_media(media)
            raise ProviderError("无法读取或保存 OpenAI Images 成品", uncertain=True) from None
        return {"request_id": identity, "media": media}

    def poll(self, snapshot, remote):
        return remote["media"]

    def open_media(self, snapshot, url, suffixes):
        if not url.startswith("cache:"):
            return None
        path = self.cache_path(url.removeprefix("cache:"))
        headers = Message()
        headers["Content-Type"] = CACHE_FORMATS[path.suffix[1:]]
        headers["Content-Length"] = str(path.stat().st_size)
        return addinfourl(path.open("rb"), headers, url)

    def cleanup_media(self, urls):
        for url in urls:
            if url.startswith("cache:"):
                try:
                    self.cache_path(url.removeprefix("cache:")).unlink(missing_ok=True)
                except OSError:
                    pass


class AxeAIProvider(BearerProvider):
    title = "AxeAI Studio Video"
    probe_path = "/models"
    default_headers = {"User-Agent": "Frame-Cadence/1.0"}

    def balance(self, node):
        data = self.request(node, "/balance")
        for field in ("balance", "points", "credits", "remaining"):
            value = data.get(field)
            if isinstance(value, dict):
                value = value.get("amount")
            try:
                amount = decimal_value(value)
            except ValueError:
                continue
            if amount is not None:
                return {"amount": amount, "currency": "积分"}
        raise ProviderError("AxeAI 未返回可读取的积分余额")

    def submit(self, snapshot, identity):
        payload = {"model": snapshot["endpoint"]} | snapshot["params"]
        images = payload.get("images", [])
        if len(images) > 4:
            raise ProviderError("AxeAI 每个任务最多支持 4 张参考图")
        for image in images:
            prefix, _, data = image.partition(",")
            if prefix not in ("data:image/png;base64", "data:image/jpeg;base64", "data:image/webp;base64"):
                raise ProviderError("AxeAI 参考图请选择本地 PNG、JPEG 或 WebP 文件")
            size = len(data) * 3 // 4 - (len(data) - len(data.rstrip("=")))
            if size > 10 * MIB:
                raise ProviderError("AxeAI 单张参考图最大支持 10 MiB")
        response = self.request(snapshot["node"], "/videos", payload,
                                extra_headers={"Idempotency-Key": identity})
        return task_reference(response, "task_id")

    def poll(self, snapshot, remote):
        node = snapshot["node"]
        path = "/videos/" + quote(remote["request_id"], safe="")
        data = self.request(node, path)
        if result_status(data.get("status"), ("queued", "running"), "succeeded", ("failed", "cancelled")):
            return [node["endpoint"] + path + "/content"]
        return None

    def open_media(self, snapshot, url, suffixes):
        node = snapshot["node"]
        prefix = node["endpoint"] + "/videos/"
        if not url.startswith(prefix) or not re.fullmatch(r"[^/?#]+/content", url.removeprefix(prefix)):
            raise ValueError("AxeAI 成品地址与节点不匹配")
        headers = self.headers(node) | {"Accept": ", ".join(suffixes)}
        return self.opener(node).open(Request(url, headers=headers), timeout=45)


class ReplicateProvider(BearerProvider):
    title = "Replicate"
    probe_path = "/account"

    def submit(self, snapshot, identity):
        options = snapshot.get("binding_options", {})
        model = snapshot["endpoint"]
        field = options.get("prompt_field", "prompt")
        inputs = options.get("input", {})
        if not isinstance(inputs, dict) or not isinstance(field, str) or not field.strip():
            raise ProviderError("Replicate 的 input 必须为 JSON 对象，prompt_field 必须为字段名")
        payload = {"input": inputs | {field: snapshot["params"]["prompt"]}}
        version = model.rsplit(":", 1)[-1]
        if re.fullmatch(REPLICATE_VERSION, version):
            path = "/predictions"
            payload["version"] = version
        elif re.fullmatch(r"[^/:]+/[^/:]+", model):
            path = f"/models/{quote(model, safe='/')}/predictions"
        else:
            raise ProviderError("Replicate 模型请填写 owner/model 或 64 位版本 ID")
        return task_reference(self.request(snapshot["node"], path, payload), "id")

    def poll(self, snapshot, remote):
        path = "/predictions/" + quote(remote["request_id"], safe="")
        data = self.request(snapshot["node"], path)
        if result_status(data.get("status"), ("starting", "processing"), "succeeded",
                         ("failed", "canceled", "cancelled", "aborted")):
            return media_urls(list(dict.fromkeys(replicate_urls(data.get("output")))))
        return None

    def open_media(self, snapshot, url, suffixes):
        node = snapshot["node"]
        origin = https_url(node["endpoint"])
        target = https_url(url)
        official_delivery = origin.hostname == "api.replicate.com" and (
            target.hostname == "replicate.delivery" or target.hostname.endswith(".replicate.delivery"))
        if target.netloc != origin.netloc and not official_delivery:
            return None
        headers = self.headers(node) | {"Accept": ", ".join(suffixes)}
        return self.opener(node).open(Request(url, headers=headers), timeout=45)


class RunwayProvider(BearerProvider):
    title = "Runway"
    probe_path = "/organization"
    default_headers = {"X-Runway-Version": RUNWAY_VERSION}

    def balance(self, node):
        data = self.request(node, self.probe_path)
        amount = decimal_value(data.get("creditBalance"))
        return {"amount": amount, "currency": "积分"} if amount is not None else None

    def submit(self, snapshot, identity):
        params = dict(snapshot["params"])
        payload = {"model": snapshot["endpoint"], "promptText": params.pop("prompt")} | params
        if "ratio" in payload:
            payload["ratio"] = runway_ratio(payload["ratio"])
        image = payload.pop("image_url", None)
        path = "/image_to_video" if snapshot["model"] == "runway-image" else "/text_to_video"
        if image:
            payload["promptImage"] = image
        if path == "/image_to_video" and not image:
            raise ProviderError("Runway 图生视频需要参考图")
        return task_reference(self.request(snapshot["node"], path, payload), "id")

    def poll(self, snapshot, remote):
        data = self.task(snapshot, remote)
        if result_status(data.get("status"), ("PENDING", "THROTTLED", "RUNNING"), "SUCCEEDED",
                         ("FAILED", "CANCELED", "CANCELLED")):
            return media_urls(data.get("output"))
        return None

    def task(self, snapshot, remote):
        path = "/tasks/" + quote(remote["request_id"], safe="")
        return self.request(snapshot["node"], path)

    def cost(self, snapshot, remote, created):
        cost = self.task(snapshot, remote).get("cost")
        amount = decimal_value(cost.get("credits")) if isinstance(cost, dict) else None
        return {"amount": amount, "currency": "积分"} if amount is not None else None


class ArkProvider(BearerProvider):
    title = "火山方舟 Seedance"
    probe_path = "/contents/generations/tasks?page_size=1"
    task_path = "/contents/generations/tasks"

    def submit(self, snapshot, identity):
        params = dict(snapshot["params"])
        content = [{"type": "text", "text": params.pop("prompt")}]
        images = params.pop("images", [])
        videos = params.pop("videos", [])
        if any(video.startswith("data:") for video in videos):
            raise ProviderError("方舟参考视频需要公网链接或素材 ID")
        image_role = "first_frame" if len(images) == 1 and not videos else "reference_image"
        image_refs = [item for item in snapshot.get("references", []) if item["kind"] == "image"]
        for index, url in enumerate(images):
            role = image_refs[index].get("role", image_role) if index < len(image_refs) else image_role
            content.append({"type": "image_url", "image_url": {"url": url}, "role": role})
        content.extend({"type": "video_url", "video_url": {"url": url}, "role": "reference_video"} for url in videos)
        if "aspect_ratio" in params:
            params["ratio"] = params.pop("aspect_ratio")
        payload = {"model": snapshot["endpoint"], "content": content} | params
        return task_reference(self.request(snapshot["node"], self.task_path, payload), "id")

    def poll(self, snapshot, remote):
        path = self.task_path + "/" + quote(remote["request_id"], safe="")
        data = self.request(snapshot["node"], path)
        if result_status(data.get("status"), ("queued", "running"), "succeeded",
                         ("failed", "cancelled", "canceled", "expired")):
            content = data.get("content")
            return media_urls(content.get("video_url") if isinstance(content, dict) else None)
        return None


class ComfyUIProvider(BearerProvider):
    title = "ComfyUI"
    probe_path = "/system_stats"
    auth_required = False

    def submit(self, snapshot, identity):
        workflow = snapshot.get("binding_options", {}).get("workflow")
        if not isinstance(workflow, dict) or WORKFLOW_PROMPT not in json.dumps(workflow):
            raise ProviderError("请选择包含 {{prompt}} 的 ComfyUI API 格式工作流")
        graph = replace_workflow_prompt(workflow, snapshot["params"]["prompt"])
        data = self.request(snapshot["node"], "/prompt", {"prompt": graph, "client_id": identity})
        return task_reference(data, "prompt_id")

    def poll(self, snapshot, remote):
        node = snapshot["node"]
        task_id = remote["request_id"]
        data = self.request(node, "/history/" + quote(task_id, safe="")).get(task_id)
        if data is None:
            return None
        status = data.get("status") or {}
        if status.get("status_str") == "error":
            raise ProviderError("ComfyUI 工作流执行失败", terminal=True)
        outputs = data.get("outputs") or {}
        media = []
        keys = ("images",) if snapshot["kind"] == "image" else ("videos", "gifs", "images")
        for result in outputs.values():
            for key in keys:
                for file in result.get(key, []):
                    filename = file.get("filename")
                    if not filename or file.get("type") == "input":
                        continue
                    if snapshot["kind"] == "video" and Path(filename).suffix.lower() not in (".mp4", ".webm", ".mov"):
                        continue
                    query = urlencode({"filename": filename, "subfolder": file.get("subfolder", ""),
                                       "type": file.get("type", "output")})
                    media.append(node["endpoint"] + "/view?" + query)
        if not media:
            raise ProviderError("ComfyUI 工作流未返回该类型的成品，请检查保存节点")
        return list(dict.fromkeys(media))

    def open_media(self, snapshot, url, suffixes):
        node = snapshot["node"]
        if not url.startswith(node["endpoint"] + "/view?"):
            raise ValueError("ComfyUI 成品地址与节点不匹配")
        headers = self.headers(node) | {"Accept": ", ".join(suffixes)}
        return self.opener(node).open(Request(url, headers=headers), timeout=45)


ADAPTERS = {
    "openai_chat": OpenAIChatProvider,
    "anthropic": AnthropicProvider,
    "openai_images": OpenAIImagesProvider,
    "axeai": AxeAIProvider,
    "replicate": ReplicateProvider,
    "runway": RunwayProvider,
    "ark": ArkProvider,
    "comfyui": ComfyUIProvider,
}
