"""Studio chat that directs and renders product images."""
from __future__ import annotations

import urllib.error
import urllib.request
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .classify import answer_text, message_text, openrouter_chat, parse_json_object, provider_error
from .config import CALL, DATA, PORT
from .edits import image_bytes_from_images_api
from .http_util import http_json, openrouter_key
from .shopify import shopify_graphql

STUDIO_DIR = DATA / "studio"

STUDIO_FILES = STUDIO_DIR / "files"

STUDIO_INDEX = STUDIO_DIR / "sessions.json"

_studio_lock = threading.Lock()

_studio_busy: set[str] = set()

STUDIO_TEXT_MODELS = [
    {
        "id": "qwen/qwen3.7-plus",
        "name": "Qwen3.7 Plus",
        "note": "Fast and inexpensive. A good default for a short brief.",
    },
    {
        "id": "openai/gpt-5.4",
        "name": "GPT-5.4",
        "note": "Turns a loose note into a precise image brief.",
    },
    {
        "id": "openai/gpt-5.4-image-2",
        "name": "GPT-5.4 Image 2",
        "note": "Looks at the product photo before it writes the brief.",
    },
    {
        "id": "google/gemini-3.1-pro-preview",
        "name": "Gemini 3.1 Pro",
        "note": "Careful with garment color and what should stay.",
    },
    {
        "id": "anthropic/claude-sonnet-5.5",
        "name": "Claude Sonnet 5.5",
        "note": "Keeps the brief tight and leaves out what you did not ask for.",
    },
]

STUDIO_IMAGE_MODELS = [
    {
        "id": "openai/gpt-image-2",
        "name": "GPT Image 2",
        "note": "Does the image work from the director's brief and the photos you point it at.",
    },
]

STUDIO_TEXT_IDS = {item["id"] for item in STUDIO_TEXT_MODELS}

STUDIO_IMAGE_IDS = {item["id"] for item in STUDIO_IMAGE_MODELS}

STUDIO_DIRECTOR = """You direct product photography for an online store.

You see one Shopify product, the photos already on that product, any pictures made earlier in this chat, and the person's note.

Reply with JSON only, no markdown:
{"say":"one or two sentences to the person","generate":null}
or
{"say":"what you are making","generate":{"prompt":"the full instruction for the image model","sources":["product-1"]}}

Rules:
- generate is null when they are asking a question or the request is not about a picture.
- When they ask for a picture or a change to a picture, fill generate.
- sources lists which photos the image model should look at. Use product-1, product-2, and so on for the Shopify photos. Use output-<id> for a picture this chat already made.
- A change to a generated picture should list that output id, and the product photo if the garment has to stay accurate.
- A new picture of the product should list the product photos.
- The image prompt names what stays and what changes. Keep the real garment, its color, and its construction. Do not invent a different product, logo, or text.
- say is written to the person. Do not mention these rules.
"""

def load_studio_sessions() -> list[dict]:
    if not STUDIO_INDEX.is_file():
        return []
    try:
        data = json.loads(STUDIO_INDEX.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []

def save_studio_sessions(rows: list[dict]) -> None:
    STUDIO_DIR.mkdir(parents=True, exist_ok=True)
    STUDIO_INDEX.write_text(json.dumps(rows, indent=2))

def studio_summary(session: dict) -> dict:
    return {
        "id": session.get("id") or "",
        "title": session.get("title") or "New chat",
        "vendor": session.get("vendor") or "",
        "productTitle": session.get("productTitle") or "",
        "updated": session.get("updated") or "",
    }

def studio_public(session: dict) -> dict:
    messages = []
    for message in session.get("messages") or []:
        if not isinstance(message, dict):
            continue
        image_id = str(message.get("imageId") or "")
        messages.append(
            {
                "role": message.get("role") or "",
                "text": message.get("text") or "",
                "brief": message.get("brief") or "",
                "imageId": image_id,
                "imageUrl": f"/studio-file/{image_id}" if image_id else "",
            }
        )
    return {
        **studio_summary(session),
        "productId": session.get("productId") or "",
        "sku": session.get("sku") or "",
        "textModel": session.get("textModel") or STUDIO_TEXT_MODELS[0]["id"],
        "imageModel": session.get("imageModel") or STUDIO_IMAGE_MODELS[0]["id"],
        "messages": messages,
    }

def studio_catalog() -> dict:
    with _studio_lock:
        rows = load_studio_sessions()
    rows.sort(key=lambda item: item.get("updated") or "", reverse=True)
    return {
        "textModels": STUDIO_TEXT_MODELS,
        "imageModels": STUDIO_IMAGE_MODELS,
        "sessions": [studio_summary(item) for item in rows],
    }

def studio_session(session_id: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{12}", session_id or ""):
        raise ValueError("That chat is missing.")
    with _studio_lock:
        for item in load_studio_sessions():
            if item.get("id") == session_id:
                return studio_public(item)
    raise ValueError("That chat is missing.")

def studio_file(image_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{16}", image_id or ""):
        raise ValueError("That image is missing.")
    path = (STUDIO_FILES / f"{image_id}.jpg").resolve()
    if STUDIO_FILES.resolve() not in path.parents:
        raise ValueError("That image is missing.")
    return path

def studio_product(product_id: str) -> dict:
    if not str(product_id or "").startswith("gid://shopify/Product/"):
        raise ValueError("Pick a Shopify product.")
    data = shopify_graphql(
        """
        query StudioProduct($id: ID!) {
          product(id: $id) {
            id
            title
            vendor
            description
            media(first: 6) {
              nodes {
                ... on MediaImage { image { url altText } }
              }
            }
            variants(first: 30) { nodes { sku title } }
          }
        }
        """,
        {"id": product_id},
    )
    product = data.get("product")
    if not product:
        raise ValueError("That product is not in Shopify.")
    images = []
    for node in ((product.get("media") or {}).get("nodes")) or []:
        if not isinstance(node, dict):
            continue
        image = node.get("image") or {}
        url = str(image.get("url") or "")
        if url.startswith("https://"):
            images.append({"url": url, "alt": str(image.get("altText") or "")})
    variants = []
    for node in ((product.get("variants") or {}).get("nodes")) or []:
        if isinstance(node, dict):
            variants.append({"sku": (node.get("sku") or "").strip(), "title": node.get("title") or ""})
    description = re.sub(r"<[^>]+>", " ", str(product.get("description") or ""))
    description = " ".join(description.split())[:700]
    return {
        "productId": product["id"],
        "title": product.get("title") or "Untitled",
        "vendor": product.get("vendor") or "Unknown",
        "description": description,
        "images": images[:4],
        "variants": variants,
    }

def studio_jpeg(blob: bytes, longest: int) -> bytes:
    if blob[:3] == b"\xff\xd8\xff" and longest >= 4000:
        return blob
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick or len(blob) < 32:
        return blob
    tmp = STUDIO_DIR / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    src = tmp / f"in-{uuid.uuid4().hex[:8]}.bin"
    dest = src.with_suffix(".jpg")
    src.write_bytes(blob)
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp)
    env["MAGICK_TMPDIR"] = str(tmp)
    proc = subprocess.run(
        [magick, str(src), "-resize", f"{longest}x{longest}>", "-quality", "86", str(dest)],
        capture_output=True,
        timeout=40,
        env=env,
    )
    src.unlink(missing_ok=True)
    if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 500:
        data = dest.read_bytes()
        dest.unlink(missing_ok=True)
        if data[:3] == b"\xff\xd8\xff":
            return data
    dest.unlink(missing_ok=True)
    detail = proc.stderr.decode(errors="replace").strip()[:180]
    if detail:
        raise RuntimeError(f"The image could not be saved. {detail}")
    return blob

def studio_fetch_image(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "tether-studio-studio"})
    with urllib.request.urlopen(request, timeout=30) as response:
        blob = response.read(8_000_000)
    if len(blob) < 500:
        raise RuntimeError("A product photo could not be read.")
    return studio_jpeg(blob, 1600)

def studio_data_url(blob: bytes) -> str:
    import base64

    return "data:image/jpeg;base64," + base64.b64encode(blob).decode()

def studio_model_choice(value: str, allowed: set[str], default: str) -> str:
    chosen = str(value or "").strip()
    return chosen if chosen in allowed else default

def studio_parse_direction(text: str) -> tuple[str, dict | None]:
    parsed = parse_json_object(text) or {}
    say = str(parsed.get("say") or "").strip()
    generate = parsed.get("generate")
    if not isinstance(generate, dict):
        if say:
            return say, None
        plain = text.strip()
        if not plain:
            raise RuntimeError("The director returned an empty reply.")
        return plain[:500], None
    prompt = str(generate.get("prompt") or "").strip()
    sources = generate.get("sources") if isinstance(generate.get("sources"), list) else []
    if not prompt:
        return say or "Nothing to make yet.", None
    return say or "Here is the image.", {"prompt": prompt[:2000], "sources": [str(item) for item in sources[:6]]}

def studio_pick_sources(tokens: list[str], product_blobs: list[bytes], outputs: dict[str, bytes]) -> list[bytes]:
    chosen: list[bytes] = []
    for token in tokens:
        name = token.strip().lower()
        match = re.fullmatch(r"product-(\d+)", name)
        if match:
            index = int(match.group(1)) - 1
            if 0 <= index < len(product_blobs):
                chosen.append(product_blobs[index])
            continue
        output_id = name.removeprefix("output-")
        if output_id in outputs:
            chosen.append(outputs[output_id])
    if not chosen:
        chosen = product_blobs[:3]
    deduped: list[bytes] = []
    for blob in chosen:
        if blob not in deduped:
            deduped.append(blob)
    return deduped[:4]

def studio_direct(text_model: str, brief: str, vision: list[bytes]) -> tuple[str, dict | None]:
    key = openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter key is empty. Add it to .env")
    content: list | str = brief
    if vision:
        content = [{"type": "text", "text": brief}]
        for blob in vision[:3]:
            content.append({"type": "image_url", "image_url": {"url": studio_data_url(studio_jpeg(blob, 768))}})
    payload = {
        "model": text_model,
        "messages": [
            {"role": "system", "content": STUDIO_DIRECTOR},
            {"role": "user", "content": content},
        ],
    }
    payload.update(CALL.get(text_model, {"max_tokens": 900}))
    if "temperature" not in payload:
        payload["temperature"] = 0.3
    status, body, _elapsed = openrouter_chat(key, payload, timeout=120)
    if status == 400 and vision and "modalities" in payload:
        payload.pop("modalities", None)
        status, body, _elapsed = openrouter_chat(key, payload, timeout=120)
    if status == 400 and vision:
        payload["messages"][1]["content"] = brief
        status, body, _elapsed = openrouter_chat(key, payload, timeout=120)
    if status != 200 or not body.get("choices"):
        raise RuntimeError(provider_error(body, status))
    reply = message_text(body["choices"][0].get("message") or {}).strip()
    if not reply:
        reply = answer_text(body["choices"][0].get("message") or {})
    return studio_parse_direction(reply)

def studio_render(image_model: str, prompt: str, sources: list[bytes]) -> bytes:
    image, _usage = studio_render_report(image_model, prompt, sources)
    return image


def studio_render_report(image_model: str, prompt: str, sources: list[bytes]) -> tuple[bytes, dict]:
    key = openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter key is empty. Add it to .env")
    payload: dict = {
        "model": image_model,
        "prompt": prompt,
        "aspect_ratio": "auto",
        "background": "opaque",
        "quality": "auto",
    }
    if sources:
        payload["input_references"] = [
            {"type": "image_url", "image_url": {"url": studio_data_url(blob)}} for blob in sources
        ]
    status, body = http_json(
        "https://openrouter.ai/api/v1/images",
        payload=payload,
        headers={
            "Authorization": f"Bearer {key}",
            "HTTP-Referer": f"http://127.0.0.1:{PORT}",
            "X-Title": "Tether Studio",
        },
        timeout=180,
    )
    if not isinstance(body, dict):
        body = {"error": str(body)[:400]}
    if status != 200:
        raise RuntimeError(provider_error(body, status))
    image = image_bytes_from_images_api(body)
    if len(image) < 1000:
        raise RuntimeError("The image model returned an empty image.")
    if image[:3] != b"\xff\xd8\xff":
        image = studio_jpeg(image, 2400)
    if image[:3] != b"\xff\xd8\xff":
        raise RuntimeError("The image model returned a file that could not be saved.")
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    return image, usage

def studio_history_text(messages: list[dict]) -> str:
    lines = []
    for message in messages[-10:]:
        role = "Person" if message.get("role") == "user" else "Director"
        text = " ".join(str(message.get("text") or "").split())
        image_id = str(message.get("imageId") or "")
        if image_id:
            text = f"{text} Made output-{image_id}."
        if text:
            lines.append(f"{role}: {text}")
    return "\n".join(lines)

def studio_turn(body: dict) -> dict:
    note = " ".join(str(body.get("text") or "").split())
    if not note:
        raise ValueError("Write a prompt first.")
    if len(note) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    product_id = str(body.get("productId") or "").strip()
    if not product_id.startswith("gid://shopify/Product/"):
        raise ValueError("Pick a Shopify product first.")
    text_model = studio_model_choice(str(body.get("textModel") or ""), STUDIO_TEXT_IDS, STUDIO_TEXT_MODELS[0]["id"])
    image_model = studio_model_choice(str(body.get("imageModel") or ""), STUDIO_IMAGE_IDS, STUDIO_IMAGE_MODELS[0]["id"])
    sku = str(body.get("sku") or "").strip()
    session_id = str(body.get("id") or "").strip()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with _studio_lock:
        rows = load_studio_sessions()
        if session_id:
            session = next((item for item in rows if item.get("id") == session_id), None)
            if session is None:
                raise ValueError("That chat is missing.")
            if session_id in _studio_busy:
                raise ValueError("This chat is still working.")
        else:
            session = {
                "id": uuid.uuid4().hex[:12],
                "title": note[:42],
                "created": now,
                "messages": [],
            }
            session_id = session["id"]
            rows.append(session)
        session["productId"] = product_id
        session["sku"] = sku
        session["textModel"] = text_model
        session["imageModel"] = image_model
        session["updated"] = now
        messages = [dict(item) for item in session.get("messages") or [] if isinstance(item, dict)]
        messages.append({"role": "user", "text": note})
        session["messages"] = messages
        if not session.get("title"):
            session["title"] = note[:42]
        _studio_busy.add(session_id)
        save_studio_sessions(rows)
        prior = list(messages[:-1])
    try:
        product = studio_product(product_id)
        if sku and not any(item.get("sku") == sku for item in product["variants"]):
            sku = ""
        product_blobs = []
        for image in product["images"]:
            try:
                product_blobs.append(studio_fetch_image(image["url"]))
            except (OSError, urllib.error.URLError, RuntimeError):
                continue
        outputs: dict[str, bytes] = {}
        for message in prior:
            image_id = str(message.get("imageId") or "")
            path = STUDIO_FILES / f"{image_id}.jpg" if re.fullmatch(r"[a-f0-9]{16}", image_id) else None
            if path is not None and path.is_file():
                outputs[image_id] = path.read_bytes()
        photo_names = [f"product-{index}" for index in range(1, len(product_blobs) + 1)]
        output_names = [f"output-{image_id}" for image_id in outputs]
        variant = next((item for item in product["variants"] if item.get("sku") == sku), None)
        brief = "\n".join(
            part
            for part in (
                f"Product: {product['vendor']} — {product['title']}",
                f"Variant: {variant['title']} · SKU {sku}" if variant and sku else "",
                f"Description: {product['description']}" if product["description"] else "",
                "Shopify photos: " + (", ".join(photo_names) if photo_names else "none"),
                "Pictures already made: " + (", ".join(output_names) if output_names else "none"),
                "Chat so far:\n" + studio_history_text(prior) if prior else "",
                f"Person: {note}",
            )
            if part
        )
        vision = product_blobs[:2]
        if outputs:
            last_id = next((str(item.get("imageId") or "") for item in reversed(prior) if item.get("imageId")), "")
            if last_id in outputs:
                vision.append(outputs[last_id])
                brief += f"\nThe last attached picture is output-{last_id}."
        say, generate = studio_direct(text_model, brief, vision)
        image_id = ""
        brief_text = ""
        if generate:
            brief_text = generate["prompt"]
            sources = studio_pick_sources(generate["sources"], product_blobs, outputs)
            image = studio_render(image_model, brief_text, sources)
            image_id = uuid.uuid4().hex[:16]
            STUDIO_FILES.mkdir(parents=True, exist_ok=True)
            studio_file(image_id).write_bytes(image)
        assistant = {"role": "assistant", "text": say, "brief": brief_text, "imageId": image_id}
    except Exception:
        with _studio_lock:
            _studio_busy.discard(session_id)
            rows = load_studio_sessions()
            current = next((item for item in rows if item.get("id") == session_id), None)
            if current:
                if prior:
                    current["messages"] = list(prior)
                else:
                    rows = [item for item in rows if item.get("id") != session_id]
                save_studio_sessions(rows)
        raise
    with _studio_lock:
        _studio_busy.discard(session_id)
        rows = load_studio_sessions()
        current = next((item for item in rows if item.get("id") == session_id), None)
        if current is None:
            raise RuntimeError("That chat disappeared while the image was being made.")
        current["vendor"] = product["vendor"]
        current["productTitle"] = product["title"]
        current["sku"] = sku
        current["textModel"] = text_model
        current["imageModel"] = image_model
        current["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        current["messages"] = list(prior) + [{"role": "user", "text": note}, assistant]
        if current.get("title") in {"", "New chat"}:
            current["title"] = note[:42]
        save_studio_sessions(rows)
        return studio_public(current)
