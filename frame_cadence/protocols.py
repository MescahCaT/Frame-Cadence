import re
from urllib.parse import urlsplit

from .config import PROTOCOL_BY_ID
from .muse import muse_base_url
from .provider import base_url, https_url

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
SERVICE_HOSTS = {urlsplit(profile["endpoint"]).hostname: name for name, profile in PROTOCOL_BY_ID.items()
                 if urlsplit(profile["endpoint"]).hostname not in LOCAL_HOSTS}
SERVICE_HOSTS["api.fal.ai"] = "fal"
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")
CHAT_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:+-]{0,249}")
REPLICATE_ID = re.compile(r"(?:[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+)(?::[a-f0-9]{64})?|[a-f0-9]{64}")
FAL_MODEL_ID = re.compile(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)+")


def detect_protocol(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value.strip())
        if url.scheme not in ("http", "https") or url.username is not None or not url.hostname:
            return None
        if url.hostname in LOCAL_HOSTS:
            return {18610: "muse", 8188: "comfyui"}.get(url.port)
        if re.fullmatch(r"ark\.[a-z0-9-]+\.volces\.com", url.hostname):
            return "ark"
        return SERVICE_HOSTS.get(url.hostname)
    except ValueError:
        return None


def node_endpoint(provider, value):
    if not isinstance(value, str):
        raise ValueError("请输入有效的 API 地址")
    value = value.strip()
    if provider == "fal":
        return base_url(value)
    if provider == "muse":
        return muse_base_url(value)
    url = urlsplit(value)
    if provider == "axeai" and url.hostname == "studio.axeai.top" and url.path.rstrip("/") == "/api-docs":
        return PROTOCOL_BY_ID[provider]["endpoint"]
    if (provider in ("comfyui", "openai_chat", "openai_images", "anthropic")
            and url.scheme == "http" and url.hostname in LOCAL_HOSTS
            and url.username is None and not any(char.isspace() for char in value)):
        if url.fragment:
            raise ValueError("API 地址不能包含片段")
    else:
        url = https_url(value)
    if url.query or url.port == 0:
        raise ValueError("API 地址不能包含查询参数或无效端口")
    path = url.path.rstrip("/")
    if provider == "openai_chat" and path.endswith("/chat/completions"):
        path = path.removesuffix("/chat/completions")
    if not path and provider not in ("comfyui", "openai_chat"):
        path = urlsplit(PROTOCOL_BY_ID[provider]["endpoint"]).path
    if ".." in path.split("/") or "\\" in path:
        raise ValueError("API 地址路径无效")
    return url._replace(path=path).geturl()


def binding_endpoint(provider, value):
    if provider == "comfyui":
        return "workflow"
    pattern = {"fal": FAL_MODEL_ID, "replicate": REPLICATE_ID,
               "openai_chat": CHAT_MODEL_ID, "openai_images": CHAT_MODEL_ID}.get(provider, MODEL_ID)
    if not isinstance(value, str) or not pattern.fullmatch(value) or ".." in value or len(value) > 250:
        raise ValueError("服务商模型 ID 格式无效")
    return value


def has_prompt(value):
    if isinstance(value, str):
        return "{{prompt}}" in value
    if isinstance(value, dict):
        return any(has_prompt(item) for item in value.values())
    if isinstance(value, list):
        return any(has_prompt(item) for item in value)
    return False


def binding_options(provider, options):
    if not isinstance(options, dict):
        raise ValueError("模型高级参数必须是 JSON 对象")
    if provider == "replicate":
        field = options.get("prompt_field", "prompt")
        if not isinstance(field, str) or not MODEL_ID.fullmatch(field) or not isinstance(options.get("input", {}), dict):
            raise ValueError("Replicate 需要有效的 input 与 prompt_field")
        return {"input": options.get("input", {}), "prompt_field": field}
    if provider == "comfyui":
        flow = options.get("workflow")
        if (not isinstance(flow, dict) or not flow or
                not all(isinstance(node, dict) and isinstance(node.get("class_type"), str)
                        and isinstance(node.get("inputs"), dict) for node in flow.values()) or
                not any(has_prompt(node["inputs"]) for node in flow.values())):
            raise ValueError("请导入包含 {{prompt}} 的 ComfyUI API 格式工作流")
        return {"workflow": flow}
    return {}
