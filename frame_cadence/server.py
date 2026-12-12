from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlsplit

from .protocols import detect_protocol
from .canvas_validation import CanvasValidationError
from .provider import ProviderError
from .references import save_reference

WEB = Path(__file__).with_name("web")
STATIC = {
    "/": "index.html", "/app.js": "app.js", "/suppliers.js": "suppliers.js", "/chat.js": "chat.js", "/theme.js": "theme.js", "/style.css": "style.css",
    "/canvas": "canvas.html", "/canvas-assets/canvas.js": "canvas-assets/canvas.js",
    "/canvas-assets/canvas.css": "canvas-assets/canvas.css",
    "/workflows.js": "workflows.js",
}


def handler_for(app):
    catalog, tasks, canvases = app.catalog, app.tasks, app.canvases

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

    def result_input(data):
        task = tasks.attempt(data["task_id"])
        if task["state"] != "done" or task["snapshot"]["kind"] not in ("image", "video"):
            raise ValueError("请选择已完成的图片或视频结果")
        index = data.get("index", 0)
        outputs = task.get("outputs") or []
        if type(index) is not int or not 0 <= index < len(outputs):
            raise ValueError("结果文件不存在")
        path = Path(outputs[index])
        with path.open("rb") as stream:
            identity = save_reference(tasks.reference_directory, stream, path.stat().st_size, path.suffix[1:].lower())
        return {"file": identity, "name": path.name}

    actions = {
        "/api/account": lambda data: {"id": catalog.save_account(data)},
        "/api/node": lambda data: {"id": catalog.save_node(data)},
        "/api/supplier": lambda data: {"id": catalog.save_supplier(data)},
        "/api/supplier-copy": catalog.copy_supplier,
        "/api/supplier-models": catalog.discover_models,
        "/api/supplier-delete": lambda data: catalog.delete_supplier(data.get("id")),
        "/api/supplier-model-delete": catalog.delete_model,
        "/api/supplier-secret": catalog.supplier_secret,
        "/api/protocol": lambda data: {"provider": detect_protocol(data.get("endpoint"))},
        "/api/muse": lambda data: {"id": catalog.save_muse(data)},
        "/api/balance": lambda data: catalog.refresh_balance(data["id"], data.get("account_id")),
        "/api/connection": lambda data: catalog.test_connection(data["id"]),
        "/api/settings": catalog.save_settings,
        "/api/estimate": tasks.estimate,
        "/api/submit": lambda data: {"batch": tasks.submit(data)},
        "/api/chat": tasks.chat,
        "/api/conversation": app.conversations.save,
        "/api/conversation-send": app.conversations.send,
        "/api/workflow-create": lambda data: app.workflows.create(data.get("canvas_id")),
        "/api/workflow-refresh": lambda data: app.workflows.refresh(data.get("id")),
        "/api/workflow-rotate": lambda data: app.workflows.rotate(data.get("id")),
        "/api/workflow-revoke": lambda data: app.workflows.revoke(data.get("id")),
        "/api/workflow-run": lambda data: app.workflows.start(data.get("id"), data),
        "/api/workflow-status": lambda data: app.workflows.status(data.get("id"), data.get("run_id")),
        "/api/workflow-template": app.workflows.template,
        "/api/workflow-batch-preview": app.workflows.preview_batch,
        "/api/workflow-batch-start": app.workflows.start_batch,
        "/api/workflow-batch-status": app.workflows.batch_status,
        "/api/workflow-batch-stop": app.workflows.stop_batch,
        "/api/workflow-batch-retry": app.workflows.retry_batch_row,
        "/api/task": job_action,
        "/api/cost": lambda data: {"actual": tasks.refresh_actual(data["id"])},
        "/api/folder": show_folder,
        "/api/canvas": canvases.save,
        "/api/canvas-copy": canvases.copy,
        "/api/canvas-delete": canvases.delete,
        "/api/canvas-run": lambda data: canvases.run(data, tasks),
        "/api/canvas-preview": lambda data: canvases.preview(data, tasks),
        "/api/canvas-result-input": result_input,
        "/api/canvas-plan": app.canvas_execution.plan,
        "/api/canvas-execute": app.canvas_execution.start,
        "/api/canvas-execution": app.canvas_execution.status,
        "/api/canvas-stop": app.canvas_execution.stop,
        "/api/canvas-resume": app.canvas_execution.resume,
        "/api/canvas-validate": app.canvas_execution.validate,
        "/api/canvas-node-history": app.canvas_execution.history,
        "/api/canvas-export": app.canvas_packages.export,
        "/api/canvas-package-inspect": app.canvas_packages.inspect,
        "/api/canvas-package-import": app.canvas_packages.import_package,
        "/api/canvas-templates": app.canvas_packages.templates,
        "/api/canvas-template-save": app.canvas_packages.save_template,
        "/api/canvas-template-create": app.canvas_packages.create_template,
        "/api/canvas-versions": app.canvas_packages.versions,
        "/api/canvas-version-limit": app.canvas_packages.set_version_limit,
        "/api/canvas-restore": app.canvas_packages.restore,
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

        def file(self, path, content_type=None):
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
                content_type = content_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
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
                elif url.path == "/api/task":
                    self.json(tasks.latest_attempt(parse_qs(url.query).get("id", [""])[0]))
                elif url.path == "/api/asset":
                    self.file(asset(parse_qs(url.query)))
                elif url.path == "/api/canvases":
                    self.json(canvases.list())
                elif url.path == "/api/conversations":
                    self.json(app.conversations.list())
                elif url.path == "/api/conversation":
                    self.json(app.conversations.load(parse_qs(url.query).get("id", [""])[0]))
                elif url.path == "/api/workflow":
                    self.json(app.workflows.get(parse_qs(url.query).get("canvas_id", [""])[0]))
                elif url.path == "/api/workflows":
                    self.json(app.workflows.list())
                elif url.path == "/api/workflow-batches":
                    self.json(app.workflows.list_batches(parse_qs(url.query).get("id", [""])[0]))
                elif url.path == "/api/workflow-batch-file":
                    query = parse_qs(url.query)
                    path = app.workflows.batch_file(query.get("batch_id", [""])[0], query.get("row_id", [""])[0],
                                                    int(query.get("index", ["-1"])[0]))
                    self.file(path)
                elif (match := re.fullmatch(r"/api/workflows/([a-f0-9]{32})/runs/([a-f0-9]{32})", url.path)):
                    token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    try:
                        app.workflows.authorize(match[1], token)
                        self.json(app.workflows.status(match[1], match[2]))
                    except PermissionError as error:
                        self.json({"error": str(error)}, 401)
                elif url.path == "/api/canvas":
                    self.json(canvases.load(parse_qs(url.query).get("id", [""])[0]))
                elif url.path == "/api/canvas-media":
                    query = parse_qs(url.query)
                    self.file(*canvases.media(query["id"][0], query["kind"][0]))
                else:
                    self.json({"error": "页面不存在"}, 404)
            except (KeyError, ValueError, FileNotFoundError):
                message = ("画布或素材不存在" if url.path.startswith("/api/canvas") else
                           "任务不存在" if url.path == "/api/task" else "成品不存在")
                self.json({"error": message}, 404)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            origin = f"http://127.0.0.1:{self.server.server_port}"
            workflow_match = re.fullmatch(r"/api/workflows/([a-f0-9]{32})/runs", urlsplit(self.path).path)
            if workflow_match:
                if not self.local():
                    self.json({"error": "循环接口仅允许本机调用"}, 403)
                    return
                try:
                    token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    identity = app.workflows.authorize(workflow_match[1], token)
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 16 * 1024 * 1024:
                        raise ValueError("请求大小无效，最大 16 MiB")
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise ValueError("请求参数须为 JSON 对象")
                    self.json(app.workflows.start(identity, data))
                except PermissionError as error:
                    self.json({"error": str(error)}, 401)
                except CanvasValidationError as error:
                    self.json({"error": str(error), "issues": error.issues}, 400)
                except (ValueError, TypeError) as error:
                    self.json({"error": str(error)}, 400)
                except OSError:
                    self.json({"error": "本地保存失败"}, 503)
                return
            if not self.local() or self.headers.get("Origin") != origin or self.headers.get("X-Cadence") != "1":
                self.json({"error": "请求来源无效"}, 403)
                return
            url = urlsplit(self.path)
            action = actions.get(self.path)
            if action is None and url.path != "/api/reference":
                self.json({"error": "接口不存在"}, 404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if url.path == "/api/reference":
                    extension = parse_qs(url.query).get("ext", [""])[0]
                    identity = save_reference(tasks.reference_directory, self.rfile, length, extension)
                    self.json({"file": identity})
                    return
                limit = (140 * 1024 * 1024 if url.path in ("/api/canvas-package-inspect", "/api/canvas-package-import")
                         else 26 * 1024 * 1024 if url.path == "/api/workflow-batch-preview"
                         else 16 * 1024 * 1024 if url.path == "/api/workflow-run" else 2 * 1024 * 1024)
                if not 0 < length <= limit:
                    raise ValueError("请求大小无效")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("请求参数无效")
                self.json(action(data))
            except CanvasValidationError as error:
                self.json({"error": str(error), "issues": error.issues}, 400)
            except (ProviderError, ValueError) as error:
                self.json({"error": str(error)}, 400)
            except (KeyError, TypeError, ArithmeticError):
                self.json({"error": "请求参数或服务商响应无效"}, 400)
            except OSError:
                self.json({"error": "系统操作失败，请检查凭据管理器或本地目录"}, 503)

    return Handler


def create_server(app, port=0):
    return ThreadingHTTPServer(("127.0.0.1", port), handler_for(app))

