"""One face card, then any number of product photos.

The face card is the reference. Each product photo is the photograph that
gets edited. The prompt starts as a face swap and can be rewritten. Each
saved wording stays in the list under the prompt. Shopify products and
Find-page reads are both sources.
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from .config import DATA
from .edits import (
    ATTACH_EDIT_MUTATION,
    edit_input_jpeg,
    move_media_to_front,
    product_media_tail,
    shopify_user_message,
    write_crop_jpeg,
)
from .editorial import _stage
from .find import find_file
from .http_util import shopify_admin_product_url
from .pair import PAIR_MODEL, _edit_images, _edit_instruction, _shopify_bytes, pair_product
from .photos import clean_crop
from .shopify import shopify_graphql
from .studio import studio_render

FACE_DIR = DATA / "face"
PROMPT_PATH = DATA / "face-prompts.json"
FACE_PROMPT = "replace main product model face with reference model face"
_prompt_lock = threading.Lock()


def face_order(face: dict, main: dict) -> list[dict]:
    return [
        {**main, "role": "main"},
        {**face, "role": "reference"},
    ]


def _prompt_text(prompt: str) -> str:
    cleaned = str(prompt or "").strip()
    if not cleaned:
        cleaned = FACE_PROMPT
    if len(cleaned) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    return cleaned


def face_instruction(face: dict, main: dict, prompt: str = "") -> str:
    return _edit_instruction(face_order(face, main), _prompt_text(prompt))


def _read_prompts() -> list[dict]:
    try:
        raw = json.loads(PROMPT_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    rows = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        prompt_id = str(item.get("id") or "")
        if not text or not re.fullmatch(r"[a-f0-9]{16}", prompt_id):
            continue
        name = " ".join(str(item.get("name") or "").split())[:80]
        rows.append({"id": prompt_id, "name": name, "text": text[:4000]})
    return rows


def _write_prompts(rows: list[dict]) -> None:
    DATA.mkdir(exist_ok=True)
    PROMPT_PATH.write_text(json.dumps(rows, indent=2))


def face_prompts() -> list[dict]:
    with _prompt_lock:
        rows = _read_prompts()
        if rows:
            return rows
        seeded = [{"id": uuid.uuid4().hex[:16], "name": "", "text": FACE_PROMPT}]
        _write_prompts(seeded)
        return seeded


def save_face_prompt(text: str) -> list[dict]:
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("Write a prompt first.")
    if len(cleaned) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    with _prompt_lock:
        rows = _read_prompts()
        match = next((row for row in rows if row["text"] == cleaned), None)
        if match:
            rows = [match, *[row for row in rows if row["id"] != match["id"]]]
        else:
            rows.insert(0, {"id": uuid.uuid4().hex[:16], "name": "", "text": cleaned})
        rows = rows[:80]
        _write_prompts(rows)
        return rows


def rename_face_prompt(prompt_id: str, name: str) -> list[dict]:
    prompt_id = str(prompt_id or "").strip()
    cleaned = " ".join(str(name or "").split())
    if not re.fullmatch(r"[a-f0-9]{16}", prompt_id):
        raise ValueError("That prompt is missing.")
    if not cleaned:
        raise ValueError("Name the prompt.")
    if len(cleaned) > 80:
        raise ValueError("Keep the name under 80 characters.")
    with _prompt_lock:
        rows = _read_prompts()
        match = next((row for row in rows if row["id"] == prompt_id), None)
        if match is None:
            raise ValueError("That prompt is missing.")
        match["name"] = cleaned
        _write_prompts(rows)
        return rows


def delete_face_prompt(prompt_id: str) -> list[dict]:
    prompt_id = str(prompt_id or "").strip()
    if not re.fullmatch(r"[a-f0-9]{16}", prompt_id):
        raise ValueError("That prompt is missing.")
    with _prompt_lock:
        rows = [row for row in _read_prompts() if row["id"] != prompt_id]
        _write_prompts(rows)
        return rows


def _clean_item(item: object, label: str) -> dict:
    if not isinstance(item, dict):
        raise ValueError(f"Choose a {label}.")
    source = str(item.get("source") or "")
    if source == "shopify":
        product_id = str(item.get("productId") or "")
        if not product_id.startswith("gid://shopify/Product/"):
            raise ValueError(f"Choose a {label} from a Shopify product.")
        return {
            "source": "shopify",
            "productId": product_id,
            "index": item.get("index"),
            "url": str(item.get("url") or ""),
        }
    if source == "find":
        image_id = str(item.get("id") or "")
        if not re.fullmatch(r"[a-f0-9]{16}", image_id):
            raise ValueError(f"Choose a {label} from the library.")
        return {"source": "find", "id": image_id}
    raise ValueError(f"Choose a {label}.")


def _find_bytes(image_id: str) -> bytes:
    path = find_file(image_id, full=True)
    blob = edit_input_jpeg(path, None)
    if len(blob) < 1000:
        raise ValueError("That photo could not be read.")
    return blob


def _item_bytes(item: dict) -> bytes:
    if item["source"] == "shopify":
        return _shopify_bytes(item["productId"], item.get("index"), item.get("url") or "")
    return _find_bytes(item["id"])


def _names(main: dict) -> dict:
    if main["source"] != "shopify":
        return {"productId": "", "fileName": "tether-studio-face.jpg", "imageAlt": "", "title": "", "vendor": ""}
    product = pair_product(main["productId"])
    return {
        "productId": product["productId"],
        "fileName": product["imageName"],
        "imageAlt": product["imageAlt"],
        "title": product.get("title") or "",
        "vendor": product.get("vendor") or "",
    }


def _paths(image_id: str) -> tuple[Path, Path]:
    if not re.fullmatch(r"[a-f0-9]{16}", image_id or ""):
        raise ValueError("That image is missing.")
    root = FACE_DIR.resolve()
    display = (FACE_DIR / f"{image_id}.jpg").resolve()
    original = (FACE_DIR / f"{image_id}-full.jpg").resolve()
    if root not in display.parents or root not in original.parents:
        raise ValueError("That image is missing.")
    return display, original


def face_file(image_id: str) -> Path:
    display, _original = _paths(image_id)
    if not display.is_file():
        raise ValueError("That image is missing.")
    return display


def face_original(image_id: str) -> Path:
    display, original = _paths(image_id)
    if original.is_file():
        return original
    if display.is_file():
        return display
    raise ValueError("That image is missing.")


def face_crop(image_id: str, crop_value) -> dict:
    display, original = _paths(image_id)
    if not display.is_file() and not original.is_file():
        raise ValueError("That image is missing.")
    if not original.is_file():
        shutil.copy2(display, original)
    box = clean_crop(crop_value) if crop_value not in (None, "", False) else None
    if box is None:
        shutil.copy2(original, display)
        return {"id": image_id, "url": f"/face-file/{image_id}"}
    write_crop_jpeg(original, display, box)
    return {"id": image_id, "url": f"/face-file/{image_id}"}


def face_make(face: object, main: object, prompt: str = "") -> dict:
    reference = _clean_item(face, "face card")
    product = _clean_item(main, "product photo")
    text = _prompt_text(prompt)
    save_face_prompt(text)
    ordered = face_order(reference, product)
    framed = _edit_images(ordered)
    blobs = [_item_bytes(item) for item in framed]
    image = studio_render(PAIR_MODEL, face_instruction(reference, product, text), blobs)
    image_id = uuid.uuid4().hex[:16]
    FACE_DIR.mkdir(parents=True, exist_ok=True)
    (FACE_DIR / f"{image_id}.jpg").write_bytes(image)
    (FACE_DIR / f"{image_id}-full.jpg").write_bytes(image)
    named = _names(product)
    return {
        "id": image_id,
        "url": f"/face-file/{image_id}",
        "productId": named["productId"],
        "fileName": named["fileName"],
        "imageAlt": named["imageAlt"],
        "title": named["title"],
        "vendor": named["vendor"],
    }


def face_add_product(image_id: str, product_id: str) -> dict:
    if not str(product_id or "").startswith("gid://shopify/Product/"):
        raise ValueError("Pick a product.")
    path = face_file(image_id)
    content = path.read_bytes()
    if content[:3] != b"\xff\xd8\xff" or len(content) < 1000:
        raise ValueError("That image could not be saved.")
    named = pair_product(product_id)
    before = set(product_media_tail(product_id))
    resource_url = _stage(content, named["imageName"], "PRODUCT_IMAGE")
    attached = shopify_graphql(
        ATTACH_EDIT_MUTATION,
        {"product": {"id": product_id}, "media": [{
            "alt": named["imageAlt"],
            "mediaContentType": "IMAGE",
            "originalSource": resource_url,
        }]},
    )
    update = attached.get("productUpdate") or {}
    message = shopify_user_message(update.get("userErrors"))
    if message:
        raise RuntimeError(message)
    fresh = ""
    for _attempt in range(5):
        added = [media_id for media_id in product_media_tail(product_id) if media_id not in before]
        if added:
            fresh = added[0]
            break
        time.sleep(0.4)
    if not fresh:
        raise RuntimeError("The photo is on the product. It could not be moved to the front.")
    move_media_to_front(product_id, fresh)
    admin = shopify_admin_product_url(product_id)
    return {
        "adminUrl": admin,
        "note": "The photo is on the product.",
        "productId": named["productId"],
        "fileName": named["imageName"],
        "imageAlt": named["imageAlt"],
        "title": named.get("title") or "",
        "vendor": named.get("vendor") or "",
    }
