"""Vision director. It returns a directive; it does not edit pixels."""
from __future__ import annotations

import base64

from . import schema
from .errors import PipelineError
from .raster import jpeg_preview

PROMPT = """You direct product-photo normalization for a fashion store.

Look at the photograph and the product metadata. Decide what is depicted and whether the framing should be standardized.

Return JSON only, with this shape:
{"classification":{"category":"apparel_bottoms","composition":"waist_down_model","image_role":"primary","has_person":true,"is_detail":false,"confidence":0.9},"background":{"type":"uniform_gray","preserve":true},"normalization":{"action":"resize_reposition","preset":"waist_down_model","target_height_fraction":0.86,"target_width_fraction":null,"horizontal_anchor":"center","vertical_anchor":"top","preserve_crop":true},"constraints":{"preserve_product_geometry":true,"preserve_product_color":true,"allow_subject_regeneration":false,"allow_outpainting":false},"requires_review":false}

category is one of: apparel_full, apparel_bottoms, apparel_tops, apparel_flat, bags, footwear, jewelry_small, jewelry_long, detail, editorial, other.
composition and preset are one of: full_body_model, waist_down_model, neck_down_tops, flat_garment, bag, footwear, ring_small_jewelry, necklace_long_jewelry, detail_macro, editorial_lifestyle, secondary_angle.
image_role is primary, secondary, detail, or editorial.
background.type is uniform_white, uniform_offwhite, uniform_gray, solid_color, gradient, textured_studio, environmental, or unknown.
action is resize_reposition, composite, generative_extend, preserve, or skip.

Rules:
- A full-body model, waist-down pants, neck-down top, flat garment, bag, shoe, ring, or necklace is a product photo and uses that preset.
- A close-up of a component, a macro, or a fabric detail is detail_macro. Preserve the framing. Do not invent the rest of the product.
- An environmental or styled lifestyle frame is editorial_lifestyle unless it is clearly a catalog product photo.
- A secondary angle of the same product keeps that product's composition.
- preserve_product_geometry and preserve_product_color are true.
- allow_subject_regeneration is false. Never ask to redraw the garment, the model, or the jewelry.
- allow_outpainting is true only when the background must be extended and it is not a uniform studio color.
- Use generative_extend only for missing background. Uniform white, off-white, and gray backgrounds stay geometric.
- If you are unsure, lower confidence and set requires_review to true.
"""


def classify_image(path, metadata: dict, settings: dict, chat, retries: int = 2, sleep=None) -> tuple[dict, float, int]:
    preview = jpeg_preview(path)
    data_url = "data:image/jpeg;base64," + base64.b64encode(preview).decode()
    prompt = PROMPT + "\n\nProduct metadata:\n" + _metadata_text(metadata)
    payload = _payload(settings["vision_model"], prompt, data_url)
    text, cost, elapsed = _call(chat, payload, retries, sleep)
    try:
        directive = schema.sanitize(_parse(text), settings)
    except PipelineError as first:
        repair = (
            prompt
            + "\n\nThe previous reply was rejected: "
            + str(first)
            + "\nReturn only the corrected JSON object."
        )
        text, more_cost, more_ms = _call(chat, _payload(settings["vision_model"], repair, data_url), 0, sleep)
        cost += more_cost
        elapsed += more_ms
        directive = schema.sanitize(_parse(text), settings)
    return directive, cost, elapsed


def _parse(text: str) -> dict:
    from ..classify import parse_json_object

    parsed = parse_json_object(text or "")
    if not isinstance(parsed, dict):
        raise PipelineError("invalid_json", "The model did not return JSON.")
    return parsed


def _metadata_text(metadata: dict) -> str:
    lines = []
    for label, key in (("Title", "title"), ("Vendor", "vendor"), ("Product type", "product_type")):
        value = str(metadata.get(key) or "").strip()
        if value:
            lines.append(f"{label}: {value}")
    index = metadata.get("image_index")
    count = metadata.get("image_count")
    if index and count:
        lines.append(f"Image {index} of {count}")
    if not lines:
        return "No product metadata was provided."
    return "\n".join(lines)


def _payload(model: str, prompt: str, data_url: str) -> dict:
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
    }
    if "gemini" in model:
        payload["max_tokens"] = 2500
        payload["reasoning"] = {"effort": "low"}
    elif model.startswith("qwen/"):
        payload["max_tokens"] = 1200
        payload["temperature"] = 0
        payload["reasoning"] = {"enabled": False}
    else:
        payload["max_tokens"] = 1200
        payload["temperature"] = 0
    return payload


def _call(chat, payload: dict, retries: int, sleep) -> tuple[str, float, int]:
    import time

    pause = sleep or time.sleep
    delay = 0.4
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            text, cost, elapsed = chat(payload)
            return str(text or ""), float(cost or 0), int(elapsed or 0)
        except PipelineError as err:
            last = err
            if err.code not in {"timeout", "rate_limit"} or attempt >= retries:
                raise
            pause(delay)
            delay *= 2
    raise last or PipelineError("timeout", "The vision model did not answer.")


def default_chat(payload: dict):
    from ..classify import answer_text, openrouter_chat, provider_error
    from ..http_util import openrouter_key

    key = openrouter_key()
    if not key:
        raise PipelineError("missing_key", "OpenRouter key is empty.")
    try:
        status, body, elapsed = openrouter_chat(key, payload, timeout=120)
    except Exception as err:
        raise PipelineError("timeout", "The vision model timed out.") from err
    if status == 429:
        raise PipelineError("rate_limit", provider_error(body, status))
    if status >= 500:
        raise PipelineError("timeout", provider_error(body, status))
    if status != 200 or not isinstance(body, dict):
        raise PipelineError("provider", provider_error(body if isinstance(body, dict) else {}, status))
    text = ""
    if body.get("choices"):
        text = answer_text(body["choices"][0].get("message") or {})
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    cost = 0.0
    for field in ("cost", "total_cost"):
        if usage.get(field) is not None:
            try:
                cost = float(usage[field])
            except (TypeError, ValueError):
                cost = 0.0
            break
    return text, cost, elapsed
