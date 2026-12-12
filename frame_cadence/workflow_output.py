"""工作流每行末端结果的独立文件导出。"""
from hashlib import sha256
from dataclasses import dataclass
from pathlib import Path
import os
import re
import shutil
import stat
import tempfile

from .workflow_import import output_path


def _file_key(value):
    if not isinstance(value, str) or not value:
        raise ValueError("输出标识不能为空")
    return value if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) else sha256(value.encode()).hexdigest()[:32]


@dataclass
class StagedOutputs:
    directory: Path
    temporary: Path
    identity: tuple
    entries: list


def _signature(path):
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode):
        raise ValueError("输出必须是普通文件")
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _check_stage(staged):
    temporary = staged.temporary
    value = temporary.lstat()
    if (not stat.S_ISDIR(value.st_mode) or (value.st_dev, value.st_ino) != staged.identity
            or temporary.parent != staged.directory or temporary.resolve().parent != staged.directory
            or not temporary.name.startswith(".workflow-stage-")):
        raise ValueError("输出暂存目录已改变")


def cleanup_staged(staged):
    """只清理本次创建的暂存文件，不递归删除目录。"""
    _check_stage(staged)
    for name, _, _ in staged.entries:
        if Path(name).name != name:
            raise ValueError("输出暂存文件名无效")
        (staged.temporary / name).unlink(missing_ok=True)
    staged.temporary.rmdir()


def publish_staged(staged):
    """短发布阶段仅校验文件状态并无覆盖发布，不复制或计算摘要。"""
    _check_stage(staged)
    written, created = [], []
    try:
        for name, signature, existing in staged.entries:
            source, destination = staged.temporary / name, staged.directory / name
            if _signature(source) != signature:
                raise ValueError("输出暂存文件已改变")
            if existing is not None:
                if _signature(destination) != existing:
                    raise FileExistsError(f"输出文件在预检后已改变：{name}")
            else:
                if os.name == "nt":
                    os.rename(source, destination)
                else:
                    os.link(source, destination)
                created.append((destination, _signature(destination)))
            written.append(str(destination))
    except BaseException:
        for destination, signature in created:
            if destination.exists() and _signature(destination) == signature:
                destination.unlink()
        raise
    return written


def _digest(path):
    digest = sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.digest()


def _output_entries(graph, results, row_id):
    terminal = {node["id"] for node in graph["nodes"] if node["data"].get("mode") == "generate"}
    terminal -= {edge["source"] for edge in graph["edges"]}
    by_node = {item["node_id"]: item for item in results}
    if not terminal or not terminal.issubset(by_node):
        raise ValueError("末端生成节点结果尚未完整，不能导出")
    entries = []
    for node in graph["nodes"]:
        if node["id"] not in terminal:
            continue
        result = by_node[node["id"]]
        stem = _file_key(row_id) + "-" + _file_key(node["id"])
        if result["kind"] == "text":
            if not isinstance(result.get("text"), str):
                raise ValueError("末端文本结果无效")
            entries.append((stem + ".txt", result["text"].encode("utf-8"), None))
        elif result["kind"] in ("image", "video"):
            if not result.get("outputs"):
                raise ValueError("末端媒体结果缺失")
            for index, value in enumerate(result["outputs"], 1):
                source = Path(value)
                if not source.is_file() or not source.stat().st_size:
                    raise ValueError("末端媒体文件不存在或为空")
                extension = source.suffix.lower()
                if not re.fullmatch(r"\.[a-z0-9]{2,8}", extension):
                    raise ValueError("末端媒体扩展名无效")
                entries.append((f"{stem}-{index}{extension}", None, source))
        else:
            raise ValueError("末端结果类型无效")
    return entries


def stage_outputs(graph, results, output_directory, row_id):
    """事务外暂存末端输出，并校验已有同名文件内容。"""
    entries = _output_entries(graph, results, row_id)
    directory = Path(output_path(output_directory))
    directory.mkdir(parents=True, exist_ok=True)
    directory = directory.resolve()
    temporary = Path(tempfile.mkdtemp(prefix=".workflow-stage-", dir=directory))
    value = temporary.stat()
    staged = StagedOutputs(directory, temporary, (value.st_dev, value.st_ino), [])
    try:
        for name, content, source in entries:
            path = temporary / name
            staged.entries.append((name, None, None))
            with path.open("xb") as stream:
                if source is None:
                    stream.write(content)
                else:
                    with source.open("rb") as incoming:
                        shutil.copyfileobj(incoming, stream)
                stream.flush()
                os.fsync(stream.fileno())
            signature, digest = _signature(path), _digest(path)
            destination, existing = directory / name, None
            if destination.exists() or destination.is_symlink():
                existing = _signature(destination)
                if _digest(destination) != digest or _signature(destination) != existing:
                    raise FileExistsError(f"输出文件已存在且内容不同或已改变：{name}")
            staged.entries[-1] = (name, signature, existing)
    except BaseException:
        cleanup_staged(staged)
        raise
    return staged


def write_outputs(graph, results, output_directory, row_id):
    """仅导出末端生成节点；同名同内容复用，不同内容拒绝覆盖。"""
    staged = stage_outputs(graph, results, output_directory, row_id)
    try:
        return publish_staged(staged)
    finally:
        cleanup_staged(staged)
