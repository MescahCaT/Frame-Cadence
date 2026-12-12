import argparse
import logging
import msvcrt
from pathlib import Path
import threading
import webbrowser

from .app import Application
from .config import DEFAULT_DATA
from .scheduler import Scheduler
from .server import create_server


def main():
    parser = argparse.ArgumentParser(description="Frame Cadence 映序")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--port", type=int, default=48765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    args.data.mkdir(parents=True, exist_ok=True)
    with (args.data / "instance.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            parser.exit(1, "此数据目录的映序实例已运行。\n")
        app = Application(args.data)
        app.tasks.recover()
        app.workflows.recover()
        scheduler = Scheduler(app.tasks)
        worker = threading.Thread(target=scheduler.run, name="scheduler")
        try:
            server = create_server(app, args.port)
        except OSError:
            parser.exit(1, "无法启动本地服务，可用 --port 指定其他端口。\n")
        with server:
            url = f"http://127.0.0.1:{server.server_port}"
            print(f"Frame Cadence  ·  {url}", flush=True)
            worker.start()
            try:
                if not args.no_browser:
                    webbrowser.open(url)
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                app.canvas_execution.close()
                app.workflows.stop()
                scheduler.stop.set()
                worker.join()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()

