from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlsplit

from .provider import ProviderError

WEB = Path(__file__).with_name("web")
STATIC = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}


def handler_for(app):
    catalog, tasks = app.catalog, app.tasks

    def asset(query):
        task = tasks.attempt(query["id"][0])
        index = int(query["index"][0])
        outputs = task["outputs"] or []
        if not 0 <= index < len(outputs):
            raise ValueError("成品不存在")
        path = Path(outputs[index])
        if not path.is_file():
            raise ValueError("本地成品已移动或删除")
        return path

    def show_folder(data):
        path = asset({"id": [data["id"]], "index": [data["index"]]})
        subprocess.Popen(["explorer.exe", "/select,", str(path)])
        return {}

    def job_action(data):
        return {"id": tasks.action(data["id"], data["action"])}

    actions = {
        "/api/account": lambda data: {"id": catalog.save_account(data)},
        "/api/node": lambda data: {"id": catalog.save_node(data)},
        "/api/muse": lambda data: {"id": catalog.save_muse(data)},
        "/api/balance": lambda data: catalog.refresh_balance(data["id"], data.get("account_id")),
        "/api/connection": lambda data: catalog.test_connection(data["id"]),
        "/api/settings": catalog.save_settings,
        "/api/estimate": tasks.estimate,
        "/api/submit": lambda data: {"batch": tasks.submit(data)},
        "/api/task": job_action,
        "/api/cost": lambda data: {"actual": tasks.refresh_actual(data["id"])},
        "/api/folder": show_folder,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def local(self):
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

        def headers_for(self, status, content_type, length):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.send_header("Referrer-Policy", "no-referrer")

        def json(self, data, status=200):
            body = json.dumps(data, ensure_ascii=False).encode()
            self.headers_for(status, "application/json; charset=utf-8", len(body))
            self.end_headers()
            self.wfile.write(body)

        def file(self, path):
            with path.open("rb") as file:
                size = os.fstat(file.fileno()).st_size
                first, last = 0, size - 1
                partial = self.headers.get("Range")
                if partial:
                    match = re.fullmatch(r"bytes=(\d{0,16})-(\d{0,16})", partial)
                    if match and (match[1] or match[2]):
                        if match[1]:
                            first = int(match[1])
                            last = min(last, int(match[2])) if match[2] else last
                        else:
                            first = max(0, size - int(match[2]))
                    if not match or not (match[1] or match[2]) or first > last:
                        self.headers_for(416, "application/octet-stream", 0)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return
                content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
                if content_type.startswith("text/") or path.suffix == ".js":
                    content_type += "; charset=utf-8"
                remaining = last - first + 1
                self.headers_for(206 if partial else 200, content_type, remaining)
                self.send_header("Accept-Ranges", "bytes")
                if partial:
                    self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
                self.end_headers()
                file.seek(first)
                while remaining and (chunk := file.read(min(remaining, 256 * 1024))):
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def do_GET(self):
            if not self.local():
                self.json({"error": "仅允许通过本地地址访问"}, 403)
                return
            url = urlsplit(self.path)
            try:
                if url.path in STATIC:
                    self.file(WEB / STATIC[url.path])
                elif url.path == "/api/state":
                    self.json(catalog.state())
                elif url.path == "/api/history":
                    offset = int(parse_qs(url.query).get("offset", ["0"])[0])
                    self.json(tasks.history(offset))
                elif url.path == "/api/asset":
                    self.file(asset(parse_qs(url.query)))
                else:
                    self.json({"error": "页面不存在"}, 404)
            except (KeyError, ValueError):
                self.json({"error": "成品不存在"}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if not self.local() or self.headers.get("Origin") != origin or self.headers.get("X-Cadence") != "1":
                self.json({"error": "请求来源无效"}, 403)
                return
            action = actions.get(self.path)
            if action is None:
                self.json({"error": "接口不存在"}, 404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2 * 1024 * 1024:
                    raise ValueError("请求大小无效")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("请求参数无效")
                self.json(action(data))
            except (ProviderError, ValueError) as error:
                self.json({"error": str(error)}, 400)
            except (KeyError, TypeError, ArithmeticError):
                self.json({"error": "请求参数或服务商响应无效"}, 400)
            except OSError:
                self.json({"error": "系统操作失败，请检查凭据管理器或本地目录"}, 503)

    return Handler


def create_server(app, port=0):
    return ThreadingHTTPServer(("127.0.0.1", port), handler_for(app))

