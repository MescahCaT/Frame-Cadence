from contextlib import contextmanager


class CanvasValidationError(ValueError):
    def __init__(self, issues):
        self.issues = issues
        first = issues[0]
        super().__init__(f"节点「{first['node_title']}」：{first['message']}" +
                         (f"（共 {len(issues)} 个节点需要检查）" if len(issues) > 1 else ""))


def issue_field(message):
    for words, field in (
        (("显示名称",), "input_label"), (("字段名",), "input_name"),
        (("系统提示词",), "system"), (("20000 字",), "text"),
        (("节点名称",), "title"), (("节点备注",), "description"), (("分组",), "group"),
        (("输入顺序",), "input_order"), (("图片模式",), "image_mode"),
        (("用途",), "role"), (("模型",), "model"), (("地址", "HTTPS"), "url"),
        (("素材",), "file"), (("坐标",), "position"),
    ):
        if any(word in message for word in words):
            return field
    return ""


@contextmanager
def collect_node_issue(issues, node):
    try:
        yield
    except ValueError as error:
        fields = node.get("data") if isinstance(node, dict) else None
        fields = fields if isinstance(fields, dict) else {}
        node_id = node.get("id", "") if isinstance(node, dict) else ""
        title = next((value for value in (fields.get("title"), fields.get("input_label"), fields.get("input_name"))
                      if isinstance(value, str) and value.strip()), None)
        kind = node.get("type") if isinstance(node, dict) else None
        title = title or {"text": "文本", "image": "图片", "video": "视频"}.get(kind, "节点")
        issues.append({"node_id": node_id, "node_title": title[:80],
                       "field": issue_field(str(error)), "message": str(error)})
