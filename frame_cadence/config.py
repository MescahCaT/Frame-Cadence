from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path
import os

DEFAULT_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FrameCadence"
DEFAULT_THEME = {"canvas": "#101318", "surface": "#1a1f27", "accent": "#c2d9ed",
                 "user_bubble": "#232b36", "assistant_text": "#eef2f6",
                 "fixed_node": "#f87171", "ai_node": "#38bdf8", "input_node": "#84cc16"}
DEFAULT_SETTINGS = {"directory": str(Path.home() / "Videos" / "Frame Cadence"),
                    "filename": "{model}-{task}-{index}", "image_concurrency": 4, "video_concurrency": 6,
                    "text_concurrency": 4, "canvas_version_limit": 30, "theme": DEFAULT_THEME}
MAX_TEXT_LENGTH = 20000
PROMPT_LIMITS = {"text": MAX_TEXT_LENGTH, "image": 8000, "video": 8000}
TASK_FINISHED = ("done", "failed", "cancelled")
TASK_LABELS = {
    "queued": "排队中", "submitting": "提交中", "remote": "生成中", "polling": "生成中",
    "ready": "等待下载", "downloading": "下载中", "done": "已完成", "failed": "生成失败",
    "cancelled": "已取消", "unknown": "受理待确认", "download_failed": "下载失败", "poll_failed": "查询失败",
}
CANVAS_CONTRACT = {
    "version": 1, "graph_version": 1,
    "workflow_format": {"format": "catswitch.workflow", "format_version": 1},
    "prompt_limits": PROMPT_LIMITS, "task_labels": TASK_LABELS, "task_finished": TASK_FINISHED,
    "editor_labels": {"new": "新画布", "dirty": "未保存", "saving": "正在保存…", "save_failed": "保存失败",
                      "saved": "已保存", "uploading": "正在导入素材…", "submitting": "正在提交…",
                      "unknown": "提交待核对", "unconfigured": "待配置", "stale": "结果已过期"},
}
IMAGE_MODES = ("reference", "first_frame", "first_last_frame")
IMAGE_ROLE_DESCRIPTIONS = {
    "reference_image": "人物形象参考：仅参考人物身份与外观，不将参考图固定为首帧或复制其构图",
    "first_frame": "首帧：严格作为视频的第一帧，保持该图片的主体、构图和场景",
    "last_frame": "尾帧：严格作为视频的最后一帧，使画面自然过渡到该图片的主体、构图和场景",
}
MAX_CONCURRENCY = 2**53 - 1
FAL_QUEUE = "https://queue.fal.run"
FAL_PLATFORM = "https://api.fal.ai"
MUSE_DEFAULT = "http://127.0.0.1:18610"
H3_RESOLUTION = {"label": "分辨率", "default": "768P", "options": ["480P", "768P", "1080P"]}
H3_DURATION = {"label": "时长（秒）", "default": 5, "options": list(range(3, 16))}
H3_DEFAULTS = {"prompt_expansion_mode": "disabled"}
RATIO_OPTIONS = ["9:16", "16:9", "3:4", "4:3", "1:1"]
FLUX_RATIOS = {
    "portrait_16_9": "9:16", "landscape_16_9": "16:9", "portrait_4_3": "3:4",
    "landscape_4_3": "4:3", "square_hd": "1:1",
}
H3_RATES = {"480P": "0.05", "768P": "0.08", "1080P": "0.16"}
MUSE_RATIO = {"label": "画面比例", "default": None, "options": [None, *RATIO_OPTIONS],
              "option_labels": {"null": "自动"}}
MUSE_VIDEO_DURATION = {"label": "目标时长（秒）", "default": 6, "options": list(range(3, 11))}
MUSE_IMAGE_HELP = "Muse 会将比例写入生成提示词，实际比例以成品为准。"
MUSE_VIDEO_HELP = "Muse 视频最长 10 秒，默认 6 秒；比例和目标时长会写入提示词，实际以成品为准。"
MUSE_VIDEO_FIELDS = {"aspect_ratio": MUSE_RATIO, "duration": MUSE_VIDEO_DURATION}
MUSE_REFERENCES = {"references": {"image": "images", "video": "videos"}, "reference_limit": 10}
MODELS = [
    {
        "id": "flux", "name": "FLUX.1 Schnell", "kind": "image",
        "endpoint": "fal-ai/flux/schnell",
        "fields": {
            "image_size": {"label": "画面比例", "default": "landscape_4_3",
                           "options": list(FLUX_RATIOS), "option_labels": FLUX_RATIOS},
            "num_images": {"label": "每条张数", "default": 1, "options": [1, 2, 3, 4]},
        },
    },
    {
        "id": "h3", "name": "MiniMax H3 Max", "kind": "video",
        "endpoint": "minimax/h3-max/text-to-video",
        "fields": {
            "resolution": H3_RESOLUTION,
            "aspect_ratio": {"label": "画面比例", "default": "16:9", "options": [*RATIO_OPTIONS, "21:9"]},
            "duration": H3_DURATION,
        },
        "fixed": H3_DEFAULTS,
    },
    {
        "id": "h3-image", "name": "MiniMax H3 Max 图生视频", "kind": "video",
        "endpoint": "minimax/h3-max/image-to-video",
        "fields": {"resolution": H3_RESOLUTION, "duration": H3_DURATION},
        "fixed": H3_DEFAULTS,
        "reference": "image_url",
        "references": {"image": "image_url"},
        "reference_limit": 1,
        "params_help": "视频比例随参考图片。",
    },
    {
        "id": "h3-reference", "name": "MiniMax H3 Max 参考生视频", "kind": "video",
        "endpoint": "minimax/h3-max/reference-to-video",
        "fields": {"resolution": H3_RESOLUTION, "duration": H3_DURATION},
        "fixed": H3_DEFAULTS,
        "references": {"image": "reference_image_urls", "video": "reference_video_urls"},
        "reference_limit": 12,
        "reference_kind_limits": {"image": 9, "video": 3},
        "reference_required": True,
        "params_help": "每段参考视频 2–15 秒，参考视频合计最多 15 秒。",
    },
]
MUSE_MODELS = [
    {"id": "muse-image", "name": "Muse 文生图", "kind": "image",
     "endpoint": "muse-image", "fields": {"aspect_ratio": MUSE_RATIO}, "provider": "muse",
     "params_help": MUSE_IMAGE_HELP, **MUSE_REFERENCES},
    {"id": "muse-video", "name": "Muse 文生视频", "kind": "video",
     "endpoint": "muse-video", "fields": MUSE_VIDEO_FIELDS, "provider": "muse",
     "params_help": MUSE_VIDEO_HELP, **MUSE_REFERENCES},
    {"id": "muse-video-image", "name": "Muse 图生视频", "kind": "video",
     "endpoint": "muse-video", "fields": MUSE_VIDEO_FIELDS, "provider": "muse",
     "reference": "image_url", "params_help": MUSE_VIDEO_HELP, **MUSE_REFERENCES},
]
MODELS += MUSE_MODELS

PROTOCOLS = [
    {"id": "fal", "label": "fal Queue", "endpoint": FAL_QUEUE, "account": "existing",
     "balance": True, "actual_cost": True, "help": "填写兼容 fal 队列的 HTTPS 域名和端口。"},
    {"id": "muse", "label": "Muse 本地反代", "endpoint": MUSE_DEFAULT, "account": "key",
     "balance": True, "help": "填写本机 muse2api 地址和令牌。"},
    {"id": "openai_chat", "label": "语言模型 · OpenAI 兼容", "endpoint": "https://api.openai.com/v1",
     "account": "key", "help": "填写兼容 Chat Completions 的 Base URL、API Key 和模型 ID，支持本机 HTTP 代理。"},
    {"id": "anthropic", "label": "Claude · Anthropic", "endpoint": "https://api.anthropic.com/v1",
     "account": "key", "help": "使用 Anthropic Messages 接口，填写 API Key 和 Claude 模型 ID。"},
    {"id": "openai_images", "label": "OpenAI Images", "endpoint": "https://api.openai.com/v1",
     "account": "key", "help": "使用兼容 OpenAI Images 的生图接口，模型 ID 可自定义。"},
    {"id": "axeai", "label": "AxeAI Studio Video", "endpoint": "https://studio.axeai.top/v1",
     "account": "key", "balance": True, "help": "使用 Studio API Key，支持文字和本地参考图片。"},
    {"id": "replicate", "label": "Replicate Predictions", "endpoint": "https://api.replicate.com/v1",
     "account": "key", "help": "模型填写 owner/name、owner/name:版本哈希或版本哈希。"},
    {"id": "runway", "label": "Runway Tasks", "endpoint": "https://api.dev.runwayml.com/v1",
     "account": "key", "balance": True, "actual_cost": True, "help": "按模型能力绑定文生视频或图生视频。"},
    {"id": "ark", "label": "火山方舟 Seedance", "endpoint": "https://ark.cn-beijing.volces.com/api/v3",
     "account": "key", "help": "填写方舟模型 ID 或推理接入点 ID。"},
    {"id": "comfyui", "label": "ComfyUI", "endpoint": "http://127.0.0.1:8188",
     "account": "none", "help": "绑定带有 {{prompt}} 占位符的 API 格式工作流。"},
]
PROTOCOL_BY_ID = {protocol["id"]: protocol for protocol in PROTOCOLS}

OPENAI_IMAGE_FIELDS = {
    "size": {"label": "尺寸", "default": "auto", "options": ["auto", "1024x1024", "1536x1024", "1024x1536"]},
    "quality": {"label": "质量", "default": "auto", "options": ["auto", "low", "medium", "high"]},
    "num_images": {"label": "每条张数", "default": 1, "options": [1, 2, 3, 4]},
}
AXEAI_VIDEO_FIELDS = {
    "ratio": {"label": "画面比例", "default": "9:16", "options": ["9:16", "16:9", "3:4", "4:3"]},
    "duration": {"label": "时长（秒）", "default": 5, "options": list(range(1, 11))},
    "resolution": {"label": "分辨率", "default": "720p", "options": ["720p"]},
}
RUNWAY_DURATION = {"label": "时长（秒）", "default": 5, "options": list(range(2, 11))}
RUNWAY_RATIO = {"label": "画面尺寸", "default": "1280:720", "options": ["1280:720", "720:1280"]}
RUNWAY_IMAGE_RATIO = RUNWAY_RATIO | {"options": [*RUNWAY_RATIO["options"], "1104:832", "960:960", "832:1104", "1584:672"]}
ARK_VIDEO_FIELDS = {
    "resolution": {"label": "分辨率", "default": "720p", "options": ["480p", "720p", "1080p"]},
    "ratio": {"label": "画面比例", "default": "adaptive", "options": ["adaptive", *RATIO_OPTIONS, "21:9"]},
    "duration": {"label": "时长（秒）", "default": 5, "options": list(range(4, 16))},
}
MODELS += [
    {"id": "openai-chat", "name": "通用语言模型", "kind": "text", "provider": "openai_chat",
     "endpoint": "", "fields": {}, "references": {"image": "chat_content", "video": "chat_content"},
     "reference_limit": 10,
     "params_help": "图片随文字发送，需所选模型支持视觉；视频分析仅支持已确认具备该能力的本机 Muse。"},
    {"id": "anthropic-chat", "name": "Claude 语言模型", "kind": "text", "provider": "anthropic",
     "endpoint": "", "fields": {}},
    {"id": "openai-image", "name": "OpenAI Images", "kind": "image", "provider": "openai_images",
     "endpoint": "gpt-image-2.5-flare", "fields": OPENAI_IMAGE_FIELDS},
    {"id": "axeai-video", "name": "AxeAI Studio 视频", "kind": "video", "provider": "axeai",
     "endpoint": "muse-video", "fields": AXEAI_VIDEO_FIELDS, "references": {"image": "images"},
     "reference_limit": 4, "reference_local_only": True, "reference_accept": {"image": ".png,.jpg,.jpeg,.webp"},
     "params_help": "最多 4 张本地 PNG、JPEG 或 WebP 参考图，单张不超过 10 MiB。"},
    {"id": "replicate-image", "name": "Replicate 生图", "kind": "image", "provider": "replicate",
     "endpoint": "", "fields": {}},
    {"id": "replicate-video", "name": "Replicate 视频", "kind": "video", "provider": "replicate",
     "endpoint": "", "fields": {}},
    {"id": "runway-text", "name": "Runway 文生视频", "kind": "video", "provider": "runway",
     "endpoint": "gen4.5", "fields": {"ratio": RUNWAY_RATIO, "duration": RUNWAY_DURATION}},
    {"id": "runway-image", "name": "Runway 图生视频", "kind": "video", "provider": "runway",
     "endpoint": "gen4.5", "fields": {"ratio": RUNWAY_IMAGE_RATIO, "duration": RUNWAY_DURATION},
     "reference": "image_url", "references": {"image": "image_url"}, "reference_limit": 1},
    {"id": "ark-video", "name": "方舟 Seedance 视频", "kind": "video", "provider": "ark",
     "endpoint": "", "fields": ARK_VIDEO_FIELDS, "references": {"image": "images", "video": "videos"},
     "reference_limit": 12, "reference_kind_limits": {"image": 9, "video": 3},
     "reference_url_only": ["video"],
     "params_help": "实际支持的时长、分辨率和参考素材类型由绑定的模型决定。"},
    {"id": "comfyui-image", "name": "ComfyUI 生图", "kind": "image", "provider": "comfyui",
     "endpoint": "workflow", "fields": {}},
    {"id": "comfyui-video", "name": "ComfyUI 视频", "kind": "video", "provider": "comfyui",
     "endpoint": "workflow", "fields": {}},
]
MODEL_BY_ID = {model["id"]: model for model in MODELS}


def default_price(model, node, endpoint, params):
    if model["id"] == "axeai-video" and node["endpoint"] == PROTOCOL_BY_ID["axeai"]["endpoint"] and endpoint in (
        "muse-video", "axeai-muse-video-private",
    ):
        return {"amount": "2", "unit": "video", "currency": "积分", "source": "public"}
    if model.get("provider", "fal") == "fal" and node["endpoint"] == FAL_QUEUE and endpoint == model["endpoint"]:
        if model["id"] == "h3-reference":
            return None
        if model["kind"] == "video":
            return {"amount": H3_RATES[params["resolution"]], "unit": "second", "currency": "USD",
                    "source": "public"}
        return {"amount": "0.003", "unit": "megapixel", "currency": "USD", "source": "public"}
    return None


def decimal_value(value):
    """保存币值为十进制字符串，缺失返回 None。"""
    if value is None or value == "":
        return None
    raw = str(value)
    if len(raw) > 80:
        raise ValueError("金额超出范围")
    try:
        amount = Decimal(raw)
    except InvalidOperation as error:
        raise ValueError("请输入有效金额") from error
    if not amount.is_finite() or abs(amount) > Decimal("1e12") or amount.as_tuple().exponent < -18:
        raise ValueError("金额超出范围")
    return format(amount, "f")


def quote(model, params, price, *, round_megapixels=False):
    """按服务商公布的计费单位估算单条任务费用。"""
    if not price:
        return None
    unit = price["unit"].lower().rstrip("s")
    quantities = {"image": params.get("num_images", 1), "second": params.get("duration", 1),
                  "video": 1, "request": 1, "generation": 1}
    if unit == "megapixel" and model == "flux":
        sizes = {"landscape_4_3": (1024, 768), "landscape_16_9": (1024, 576),
                 "square_hd": (1024, 1024), "portrait_4_3": (768, 1024),
                 "portrait_16_9": (576, 1024)}
        width, height = sizes[params["image_size"]]
        megapixels = Decimal(width * height) / 1_000_000
        if round_megapixels:
            megapixels = megapixels.to_integral_value(rounding=ROUND_CEILING)
        quantities[unit] = megapixels * params["num_images"]
    if unit not in quantities:
        return None
    return {"amount": format(Decimal(price["amount"]) * quantities[unit], "f"),
            "currency": price["currency"]}

