from base64 import b64encode
from collections import Counter
from hashlib import sha256
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .provider import https_url

MIB = 1024 * 1024
MAX_FILE = 40 * MIB
MEDIA_TYPES = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "webp": "image/webp", "heic": "image/heic", "heif": "image/heif", "avif": "image/avif",
    "mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime",
    "webm": "video/webm", "3gp": "video/3gpp",
}


def save_reference(directory, stream, length, extension):
    if extension not in MEDIA_TYPES or not 0 < length <= MAX_FILE:
        raise ValueError("参考文件格式无效或超过 40 MiB")
    content = stream.read(length)
    if len(content) != length:
        raise ValueError("参考文件上传不完整")
    identity = f"{sha256(content).hexdigest()}.{extension}"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / identity
    if not path.exists():
        file = NamedTemporaryFile(dir=directory, delete=False)
        temporary = Path(file.name)
        try:
            with file:
                file.write(content)
            try:
                temporary.replace(path)
            except PermissionError:
                if not path.is_file():
                    raise
        finally:
            temporary.unlink(missing_ok=True)
    return identity


def reference_file(directory, identity, kind):
    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}\.[a-z0-9]{2,4}", identity):
        raise ValueError("参考文件标识无效")
    mime = MEDIA_TYPES.get(identity.split(".")[1], "")
    path = directory / identity
    if not mime.startswith(kind + "/") or not path.is_file():
        raise ValueError("参考文件不存在或类型不符")
    return path, mime


def normalize_references(directory, items, model):
    fields = model.get("references", {})
    if not isinstance(items, list) or len(items) > model.get("reference_limit", 0):
        raise ValueError("参考素材数量超出所选模型支持范围")
    result = []
    counts = Counter()
    total = 0
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("kind"), str) or item["kind"] not in fields:
            raise ValueError("所选模型不支持该参考素材类型")
        kind = item["kind"]
        role = item.get("role")
        if "role" in item and (kind != "image" or role not in ("reference_image", "first_frame", "last_frame")):
            raise ValueError("参考图片用途无效")
        if model.get("kind") == "video" and fields[kind] == "image_url" and role and role != "first_frame":
            raise ValueError("此模型仅支持首帧，请切换图片模式或选择参考生视频模型")
        counts[kind] += 1
        if counts[kind] > model.get("reference_kind_limits", {}).get(kind, model["reference_limit"]):
            raise ValueError(f"{'参考图' if kind == 'image' else '参考视频'}数量超出所选模型支持范围")
        if "file" in item:
            if kind in model.get("reference_url_only", []):
                raise ValueError("此模型的参考视频需要 HTTPS 地址")
            path, _ = reference_file(directory, item["file"], kind)
            size = path.stat().st_size
            if accept := model.get("reference_accept", {}).get(kind):
                if path.suffix not in accept.split(",") or size > 10 * MIB:
                    raise ValueError("请选择不超过 10 MiB 的 PNG、JPEG 或 WebP 参考图")
            total += size
            name = item.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 255:
                raise ValueError("参考文件名无效")
            result.append({"kind": kind, "file": path.name, "name": name})
        else:
            if model.get("reference_local_only"):
                raise ValueError("此模型仅支持本地参考文件")
            url = item.get("url")
            https_url(url)
            if len(url) > 4000:
                raise ValueError("参考素材地址过长")
            result.append({"kind": kind, "url": url})
        if role:
            result[-1]["role"] = role
    if total > 100 * MIB:
        raise ValueError("本地参考文件合计最多 100 MiB")
    return result


def reference_params(directory, items, model):
    params = {}
    for item in items:
        kind = item["kind"]
        field = model["references"][kind]
        url = item.get("url")
        if "file" in item:
            path, mime = reference_file(directory, item["file"], kind)
            url = f"data:{mime};base64," + b64encode(path.read_bytes()).decode("ascii")
        if field == "chat_content":
            content_type = "image_url" if kind == "image" else "video_url"
            params.setdefault("reference_content", []).append({"type": content_type, content_type: {"url": url}})
        elif field == "image_url":
            params[field] = url
        else:
            value = {"url": url} if model.get("provider") == "muse" else url
            params.setdefault(field, []).append(value)
    return params
