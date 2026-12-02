from concurrent.futures import ThreadPoolExecutor
import logging
import threading

logger = logging.getLogger(__name__)
HTTP_WORKERS = 16


class Scheduler:
    def __init__(self, tasks):
        self.tasks = tasks
        self.stop = threading.Event()

    def run(self):
        with ThreadPoolExecutor(max_workers=HTTP_WORKERS) as executor:
            active = set()
            while not self.stop.is_set():
                finished = {job for job in active if job.done()}
                for job in finished:
                    if job.exception():
                        logger.error("任务执行线程出错，应用重启后按持久化状态恢复")
                active -= finished
                for _ in range(HTTP_WORKERS - len(active)):
                    item = self.tasks.claim()
                    if item is None:
                        break
                    active.add(executor.submit(self.tasks.execute, item))
                self.stop.wait(0.5)

