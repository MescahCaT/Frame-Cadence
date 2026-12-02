from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path
import os

DEFAULT_DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "FrameCadence"
DEFAULT_SETTINGS = {"directory": str(Path.home() / "Videos" / "Frame Cadence"),
                    "filename": "{model}-{task}-{index}", "image_concurrency": 4, "video_concurrency": 6}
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
MUSE_VIDEO_DURATION = {"label": "目标时长（秒）", "default": 6, "options": list(range(3, 31))}
MUSE_IMAGE_HELP = "Muse 会将比例写入生成提示词，实际比例以成品为准。"
MUSE_VIDEO_HELP = "Muse 会将比例和目标时长写入生成提示词，实际比例和时长以成品为准。"
MUSE_VIDEO_FIELDS = {"aspect_ratio": MUSE_RATIO, "duration": MUSE_VIDEO_DURATION}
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
        "params_help": "视频比例随参考图片。",
    },
]
MUSE_MODELS = [
    {"id": "muse-image", "name": "Muse 文生图", "kind": "image",
     "endpoint": "muse-image", "fields": {"aspect_ratio": MUSE_RATIO}, "provider": "muse",
     "params_help": MUSE_IMAGE_HELP},
    {"id": "muse-video", "name": "Muse 文生视频", "kind": "video",
     "endpoint": "muse-video", "fields": MUSE_VIDEO_FIELDS, "provider": "muse",
     "params_help": MUSE_VIDEO_HELP},
    {"id": "muse-video-image", "name": "Muse 图生视频", "kind": "video",
     "endpoint": "muse-video", "fields": MUSE_VIDEO_FIELDS, "provider": "muse",
     "reference": "image_url", "params_help": MUSE_VIDEO_HELP},
]
MODELS += MUSE_MODELS
MODEL_BY_ID = {model["id"]: model for model in MODELS}


def default_price(model, node, endpoint, params):
    if model.get("provider", "fal") == "fal" and node["endpoint"] == FAL_QUEUE and endpoint == model["endpoint"]:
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

