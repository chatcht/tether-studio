"""OpenRouter vision labels for human vs flat."""
from __future__ import annotations

import urllib.request
import json
import re
import time
from datetime import datetime, timezone

from .config import CALL, DATA, MODEL_IDS, PORT, PROMPT, SAVED_PATH
from .http_util import http_json, openrouter_key
from .products import fetch_products, is_accessory, sized
from .state import _lock

_image_cache: dict[str, tuple[str, bytes]] = {}

def download_image(url: str) -> tuple[str, bytes]:
    target = sized(url, 1024)
    with _lock:
        hit = _image_cache.get(target)
    if hit:
        return hit
    req = urllib.request.Request(target, headers={"User-Agent": "tether-studio"})
    with urllib.request.urlopen(req, timeout=30) as res:
        mime = (res.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip() or "image/jpeg"
        blob = res.read(5_000_000)
    if not blob:
        raise RuntimeError("Image download was empty.")
    with _lock:
        _image_cache[target] = (mime, blob)
    return mime, blob

def parse_label(text: str) -> dict:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()
    obj = None
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.S)
        if match:
            try:
                obj = json.loads(match.group(0))
            except json.JSONDecodeError:
                obj = None
    if not isinstance(obj, dict):
        lowered = cleaned.lower()
        if "on_human" in lowered or "on-human" in lowered:
            return {"label": "on_human", "confidence": None, "note": cleaned[:240], "parsed": False}
        if re.search(r"\bflat\b", lowered):
            return {"label": "flat", "confidence": None, "note": cleaned[:240], "parsed": False}
        return {"label": "unclear", "confidence": None, "note": cleaned[:240], "parsed": False}

    raw = str(obj.get("label") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in {"on_human", "human", "on_model", "model", "worn", "person"}:
        label = "on_human"
    elif raw in {"flat", "flat_lay", "flatlay", "no_human", "product", "packshot", "still"}:
        label = "flat"
    else:
        label = "unclear"
    confidence = obj.get("confidence")
    try:
        confidence = max(0.0, min(1.0, float(confidence)))
    except (TypeError, ValueError):
        confidence = None
    note = str(obj.get("note") or "").strip()[:280]
    return {"label": label, "confidence": confidence, "note": note, "parsed": label != "unclear"}

def message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") in {None, "text", "output_text"}:
                parts.append(str(part.get("text") or part.get("content") or ""))
        return "\n".join(p for p in parts if p).strip()
    return ""

def answer_text(message: dict) -> str:
    text = message_text(message).strip()
    if text:
        return text
    reasoning = message.get("reasoning")
    if isinstance(reasoning, str):
        match = re.search(r"\{[^{}]*\"label\"[^{}]*\}", reasoning, re.S)
        if match:
            return match.group(0)
    return ""

def openrouter_chat(key: str, payload: dict, timeout: int = 120) -> tuple[int, dict, int]:
    started = time.time()
    status, body = http_json(
        "https://openrouter.ai/api/v1/chat/completions",
        payload=payload,
        headers={
            "Authorization": f"Bearer {key}",
                "HTTP-Referer": f"http://127.0.0.1:{PORT}",
                "X-Title": "Tether Studio",
            },
            timeout=timeout,
        )
    if not isinstance(body, dict):
        body = {"error": str(body)[:400]}
    return status, body, int((time.time() - started) * 1000)

def provider_error(body: dict, status: int) -> str:
    err = body.get("error")
    if isinstance(err, dict):
        meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
        raw = str(meta.get("raw") or "").strip()
        message = str(err.get("message") or "").strip()
        if raw:
            return raw
        if message:
            return message
    if isinstance(err, str) and err:
        return err
    return f"OpenRouter returned {status}."

def _stamp(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed

def needs_reclass(product: dict, saved: dict | None) -> bool:
    """True when Shopify updated the product after the last shot-type save."""
    if not saved or saved.get("label") not in {"on_human", "flat"}:
        return False
    updated = _stamp(str(product.get("updatedAt") or ""))
    classified = _stamp(str(saved.get("savedAt") or ""))
    if updated is None or classified is None:
        return False
    return updated > classified

def load_saved() -> dict:
    if not SAVED_PATH.is_file():
        return {}
    data = json.loads(SAVED_PATH.read_text())
    return data if isinstance(data, dict) else {}

def store_saved(items: list) -> dict:
    catalog = {p["id"]: p for p in fetch_products()}
    with _lock:
        current = load_saved()
        for item in items:
            if not isinstance(item, dict):
                continue
            product_id = str(item.get("productId") or "")
            label = item.get("label")
            product = catalog.get(product_id)
            if product is None or label not in {"on_human", "flat"}:
                continue
            current[product_id] = {
                "productId": product_id,
                "title": product["title"],
                "vendor": product["vendor"],
                "status": product["status"],
                "preview": product["preview"],
                "label": label,
                "confidence": item.get("confidence"),
                "note": str(item.get("note") or "")[:280],
                "model": str(item.get("model") or ""),
                "cost": item.get("cost"),
                "savedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        DATA.mkdir(exist_ok=True)
        SAVED_PATH.write_text(json.dumps(current, indent=2))
        return current

def classify(product_id: str, model_id: str) -> dict:
    if model_id not in MODEL_IDS:
        raise ValueError("That model is not in the picker.")
    key = openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter key is empty. Add it to .env")
    products = fetch_products()
    product = next((p for p in products if p["id"] == product_id), None)
    if product is None:
        raise ValueError("That product is not in the image set.")
    already = load_saved().get(product["id"])
    if already and already.get("label") in {"on_human", "flat"} and not needs_reclass(product, already):
        return {
            "productId": product["id"],
            "model": already.get("model") or model_id,
            "label": already["label"],
            "confidence": already.get("confidence"),
            "note": already.get("note") or "",
            "cost": 0,
            "ms": 0,
            "saved": True,
        }
    if is_accessory(product):
        raise ValueError("Accessories, socks, and shoes are not sent to the classifier.")

    import base64

    mime, blob = download_image(product["image"])
    data_url = f"data:{mime};base64,{base64.b64encode(blob).decode()}"
    spec = CALL[model_id]
    payload = {
        "model": model_id,
        "max_tokens": spec["max_tokens"],
        "modalities": ["text"],
        "reasoning": spec["reasoning"],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
    }
    if "temperature" in spec:
        payload["temperature"] = spec["temperature"]

    status, body, elapsed = openrouter_chat(key, payload)
    if status == 400:
        payload.pop("modalities", None)
        payload.pop("temperature", None)
        status, body, elapsed = openrouter_chat(key, payload)

    text = ""
    if status == 200 and body.get("choices"):
        text = answer_text(body["choices"][0].get("message") or {})
    if not text:
        payload["max_tokens"] = max(int(payload.get("max_tokens") or 500) * 4, 2000)
        payload.pop("modalities", None)
        status, body, retry_ms = openrouter_chat(key, payload)
        elapsed += retry_ms
        if status == 200 and body.get("choices"):
            text = answer_text(body["choices"][0].get("message") or {})
    if status != 200 or not body.get("choices"):
        raise RuntimeError(provider_error(body, status))
    if not text:
        raise RuntimeError("The model returned no text label.")
    parsed = parse_label(text)
    usage = body.get("usage") or {}
    cost = usage.get("cost")
    try:
        cost = float(cost) if cost is not None else None
    except (TypeError, ValueError):
        cost = None
    return {
        "productId": product["id"],
        "model": model_id,
        "label": parsed["label"],
        "confidence": parsed["confidence"],
        "note": parsed["note"],
        "cost": cost,
        "ms": elapsed,
    }

def parse_json_object(text: str) -> dict | None:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I | re.S).strip()
    try:
        obj = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.S)
        if not match:
            return None
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return obj if isinstance(obj, dict) else None
