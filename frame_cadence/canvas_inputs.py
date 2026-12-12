from collections import deque
from pathlib import Path

from .config import IMAGE_ROLE_DESCRIPTIONS, MODEL_BY_ID
from .references import save_reference


def uploaded_references(kind, fields):
    prefixes = ("", "end_") if kind == "image" and fields.get("image_mode") == "first_last_frame" else ("",)
    result = []
    for prefix in prefixes:
        if fields.get(prefix + "url"):
            result.append({"kind": kind, "url": fields[prefix + "url"]})
        elif fields.get(prefix + "file"):
            result.append({"kind": kind, "file": fields[prefix + "file"], "name": fields[prefix + "name"]})
        else:
            raise ValueError("请上传首帧和尾帧两张图片" if len(prefixes) == 2 else "上游素材节点尚未导入文件")
    return result


def image_instructions(references, fields, offset):
    mode = fields.get("image_mode", "reference")
    roles = ("first_frame", "last_frame") if mode == "first_last_frame" else (
        "first_frame" if mode == "first_frame" else "reference_image",)
    result = []
    for index, (reference, role) in enumerate(zip(references, roles), offset + 1):
        reference["role"] = role
        result.append(f"图片附件 {index} 为{IMAGE_ROLE_DESCRIPTIONS[role]}。")
    return result


def validate_dependencies(graph):
    incoming = {node["id"]: 0 for node in graph["nodes"]}
    children = {node: [] for node in incoming}
    for edge in graph["edges"]:
        incoming[edge["target"]] += 1
        children[edge["source"]].append(edge["target"])
    queue = deque(node for node, count in incoming.items() if count == 0)
    visited = 0
    while queue:
        node = queue.popleft()
        visited += 1
        for child in children[node]:
            incoming[child] -= 1
            if incoming[child] == 0:
                queue.append(child)
    if visited != len(incoming):
        raise ValueError("画布存在循环连线，请先解除循环再运行")


def upstream_inputs(graph, card, tasks):
    """只读取直接上游，不自动调用模型。"""
    validate_dependencies(graph)
    nodes = {node["id"]: node for node in graph["nodes"]}
    texts, references, instructions = [], [], []
    edges = [edge for edge in graph["edges"] if edge["target"] == card["id"]]
    order = {source: index for index, source in enumerate(card["data"].get("input_order", []))}
    edges.sort(key=lambda edge: order.get(edge["source"], len(order)))
    for edge in edges:
        source = nodes[edge["source"]]
        kind, fields = source["type"], source["data"]
        if fields["mode"] == "generate":
            task = tasks.latest_attempt(fields["task_id"])
            if task["state"] != "done":
                raise ValueError("上游生成节点尚未完成，请先运行并等待完成")
            if task["snapshot"]["kind"] != kind:
                raise ValueError("上游结果与节点类型不一致，请重新选择节点")
            if kind == "text":
                text = (task["remote"] or {}).get("text", "")
                if not text:
                    raise ValueError("上游节点没有文本结果")
                texts.append(text)
            else:
                if not task["outputs"]:
                    raise ValueError("上游节点没有已保存的媒体结果")
                for output in task["outputs"]:
                    path = Path(output)
                    try:
                        with path.open("rb") as stream:
                            file_id = save_reference(tasks.reference_directory, stream, path.stat().st_size,
                                                     path.suffix[1:].lower())
                    except OSError as error:
                        raise ValueError("上游成品已移动或无法读取，请重新生成或导入") from error
                    references.append({"kind": kind, "file": file_id, "name": path.name})
        elif kind == "text":
            if fields["text"].strip():
                texts.append(fields["text"].strip())
        else:
            uploaded = uploaded_references(kind, fields)
            if kind == "image" and card["type"] == "video":
                offset = sum(item["kind"] == "image" for item in references)
                instructions.extend(image_instructions(uploaded, fields, offset))
            references.extend(uploaded)
    if card["data"]["text"].strip():
        texts.append(card["data"]["text"].strip())
    if instructions:
        for role in ("first_frame", "last_frame"):
            if sum(item.get("role") == role for item in references) > 1:
                raise ValueError("每个视频节点只能连接一张首帧和一张尾帧")
        texts.append("仅使用本次上传的图片附件，严禁使用历史图片或其他图片。\n" + "\n".join(instructions))
    return "\n\n".join(texts), references


def node_request(graph, card, tasks):
    """画布预览、单节点和循环流程共用的提交输入。"""
    fields = card["data"]
    if fields["mode"] != "generate":
        raise ValueError("请将节点切换为 AI 生成模式")
    if not fields.get("node"):
        raise ValueError("请先配置节点的供应商模型")
    service = tasks.catalog.node(fields["node"])
    model = fields.get("model") or next((name for name in service["bindings"]
                                         if MODEL_BY_ID[name]["kind"] == card["type"]), None)
    if model not in service["bindings"] or MODEL_BY_ID[model]["kind"] != card["type"]:
        raise ValueError("所选模型已删除或与节点类型不符，请重新选择模型连接")
    prompt, references = upstream_inputs(graph, card, tasks)
    result = {"model": model, "node": fields["node"], "prompts": [prompt],
              "system": fields.get("system", ""), "params": fields.get("params", {}), "references": references}
    return result
