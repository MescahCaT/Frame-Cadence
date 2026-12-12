from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from .muse import media_url
from .provider import NoRedirect, https_url

IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
               "image/gif": ".gif", "image/avif": ".avif"}
VIDEO_TYPES = {"video/mp4": ".mp4", "video/webm": ".webm", "video/quicktime": ".mov"}
LOCAL_MEDIA = build_opener(ProxyHandler({}), NoRedirect())


def open_media(snapshot, url, suffixes):
    node = snapshot.get("node", {})
    request_headers = {"Accept": ", ".join(suffixes)}
    if node.get("provider") == "muse":
        url = media_url(node["endpoint"], url)
        if urlsplit(url).netloc == urlsplit(node["endpoint"]).netloc:
            return LOCAL_MEDIA.open(Request(url, headers=request_headers), timeout=45)
    https_url(url)
    response = urlopen(Request(url, headers=request_headers), timeout=45)
    try:
        https_url(response.geturl())
    except ValueError:
        response.close()
        raise
    return response


def save_outputs(identity, snapshot, urls, opener=None):
    """写入完整文件后再发布，按尝试与成品编号恢复下载。"""
    directory = Path(snapshot["directory"])
    directory.mkdir(parents=True, exist_ok=True)
    suffixes = IMAGE_TYPES if snapshot["kind"] == "image" else VIDEO_TYPES
    outputs = []
    for index, url in enumerate(urls, 1):
        template = snapshot["filename"]
        stem = template.format(model=snapshot["model"], task=identity, index=index)
        if "{task}" not in template:
            stem += "-" + identity
        if "{index}" not in template:
            stem += f"-{index}"
        response = opener(snapshot, url, suffixes) if opener else None
        with response or open_media(snapshot, url, suffixes) as response:
            extension = suffixes.get(response.headers.get_content_type())
            if not extension:
                raise OSError("成品格式与任务类型不符")
            destination = directory / (stem + extension)
            if destination.is_file():
                outputs.append(str(destination))
                continue
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".partial", delete=False) as file:
                partial = Path(file.name)
                try:
                    total = 0
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > 2 * 1024**3:
                            raise OSError("成品大小超过 2 GiB")
                        file.write(chunk)
                    if total == 0:
                        raise OSError("成品文件为空")
                    expected = response.headers.get("Content-Length")
                    if expected and total != int(expected):
                        raise OSError("成品下载不完整")
                    file.close()
                    partial.rename(destination)
                finally:
                    partial.unlink(missing_ok=True)
        outputs.append(str(destination))
    return outputs

