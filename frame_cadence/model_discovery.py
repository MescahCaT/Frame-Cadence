from .protocols import binding_endpoint
from .provider import ProviderError


PRICE_UNITS = {"request", "image", "second", "video", "generation", "megapixel"}


def normalize_models(payload, provider):
    """提取可导入的模型 ID，不推断能力或单价。"""
    from .catalog import validate_price

    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ProviderError("服务商未返回有效模型列表，请核对服务地址和接口支持")
    models = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            identity = binding_endpoint(provider, row.get("id"))
        except ValueError:
            continue
        if identity in models:
            continue
        price = None
        if isinstance(row.get("price"), dict):
            try:
                candidate = validate_price(row["price"])
                if candidate and candidate["unit"].lower().rstrip("s") in PRICE_UNITS:
                    price = candidate
            except ValueError:
                pass
        name = row.get("name") or row.get("display_name")
        models[identity] = {"id": identity, "name": name[:160] if isinstance(name, str) else identity,
                            "price": price}
    return sorted(models.values(), key=lambda model: model["id"].lower())
