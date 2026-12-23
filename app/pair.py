"""Up to three images and a prompt. Each image has a role."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .config import DATA, IMAGE_TYPES, RAW_TYPES
from .http_util import shopify_admin_store
from .edits import ATTACH_EDIT_MUTATION, edit_input_jpeg, move_media_to_front, product_media_tail, shopify_user_message, write_crop_jpeg
from .editorial import _stage, editorial_file
from .photos import clean_crop
from .shopify import shopify_graphql
from .studio import studio_fetch_image, studio_render

PAIR_DIR = DATA / "pair"
PROMPT_PATH = DATA / "pair-prompts.json"
CHATS_PATH = DATA / "pair-chats.json"
PAIR_MODEL = "openai/gpt-image-2"
_prompt_lock = threading.Lock()
_chat_lock = threading.Lock()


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
        name = " ".join(str(item.get("name") or "").split())
        text = str(item.get("text") or "").strip()
        prompt_id = str(item.get("id") or "")
        if not name or not text or not re.fullmatch(r"[a-f0-9]{16}", prompt_id):
            continue
        rows.append({"id": prompt_id, "name": name[:80], "text": text[:4000]})
    rows.sort(key=lambda row: row["name"].lower())
    return rows


def _write_prompts(rows: list[dict]) -> None:
    DATA.mkdir(exist_ok=True)
    PROMPT_PATH.write_text(json.dumps(rows, indent=2))


def pair_prompts() -> list[dict]:
    with _prompt_lock:
        return _read_prompts()


def save_pair_prompt(name: str, text: str) -> list[dict]:
    cleaned_name = " ".join(str(name or "").split())
    cleaned = str(text or "").strip()
    if not cleaned_name:
        raise ValueError("Name the prompt.")
    if len(cleaned_name) > 80:
        raise ValueError("Keep the name under 80 characters.")
    if not cleaned:
        raise ValueError("Write a prompt first.")
    if len(cleaned) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    with _prompt_lock:
        rows = _read_prompts()
        match = next((row for row in rows if row["name"].lower() == cleaned_name.lower()), None)
        if match:
            match["name"] = cleaned_name
            match["text"] = cleaned
        else:
            rows.append({"id": uuid.uuid4().hex[:16], "name": cleaned_name, "text": cleaned})
        rows.sort(key=lambda row: row["name"].lower())
        _write_prompts(rows)
        return rows


def delete_pair_prompt(prompt_id: str) -> list[dict]:
    prompt_id = str(prompt_id or "").strip()
    if not re.fullmatch(r"[a-f0-9]{16}", prompt_id):
        raise ValueError("That prompt is missing.")
    with _prompt_lock:
        rows = [row for row in _read_prompts() if row["id"] != prompt_id]
        _write_prompts(rows)
        return rows


def pair_season(tags) -> str:
    """A season tag such as AW26 or SS25. Other tags are ignored."""
    for tag in tags or []:
        text = re.sub(r"\s+", "", str(tag or "")).upper()
        if re.fullmatch(r"(?:AW|SS|FW|PF)\d{2}", text):
            return text
    return ""


def pair_chat_name(title: str, vendor: str, label: str = "") -> str:
    """The chat is named for the product, then the vendor."""
    title = " ".join(str(title or "").split())
    vendor = " ".join(str(vendor or "").split())
    if title and vendor:
        return f"{title} · {vendor}"[:160]
    if title or vendor:
        return (title or vendor)[:160]
    label = " ".join(str(label or "").split())
    return (label or "Upload")[:160]


def _read_chats() -> list[dict]:
    try:
        raw = json.loads(CHATS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, list):
        return []
    rows = []
    for item in raw:
        if isinstance(item, dict) and re.fullmatch(r"[a-f0-9]{12}", str(item.get("id") or "")):
            rows.append(item)
    return rows


def _write_chats(rows: list[dict]) -> None:
    CHATS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHATS_PATH.write_text(json.dumps(rows, indent=2))


def _clip(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _media_id(value) -> str:
    media_id = str(value or "").strip()
    if media_id.startswith("gid://shopify/MediaImage/"):
        return media_id
    return ""


def _clean_slot(item: object) -> dict | None:
    """A photo the chat can open again. Uploads are skipped; the file is gone after reload."""
    if not isinstance(item, dict):
        return None
    source = str(item.get("source") or "")
    if source not in {"shopify", "photo", "find"}:
        return None
    row: dict = {"source": source}
    if source == "shopify":
        product_id = str(item.get("productId") or "")
        if not product_id.startswith("gid://shopify/Product/"):
            return None
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            return None
        if index < 0 or index > 40:
            return None
        row["productId"] = product_id
        row["index"] = index
        media_id = _media_id(item.get("mediaId"))
        if media_id:
            row["mediaId"] = media_id
    elif source == "find":
        image_id = str(item.get("id") or "")
        if not re.fullmatch(r"[a-f0-9]{16}", image_id):
            return None
        row["id"] = image_id
    else:
        kind = str(item.get("kind") or "")
        image_id = str(item.get("id") or "")
        if not re.fullmatch(r"[a-z0-9-]{1,40}", kind) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", image_id):
            return None
        row["kind"] = kind
        row["id"] = image_id
    for key, limit in (("preview", 2000), ("full", 2000), ("label", 160), ("imageAlt", 512), ("fileName", 120)):
        text = str(item.get(key) or "").strip()
        if not text:
            continue
        if key in {"preview", "full"} and not (text.startswith("https://") or text.startswith("/")):
            continue
        row[key] = text[:limit]
    return row


def _public_chat(row: dict) -> dict:
    edits = []
    for edit in row.get("edits") or []:
        if not isinstance(edit, dict):
            continue
        image_id = str(edit.get("id") or "")
        if not re.fullmatch(r"[a-f0-9]{16}", image_id):
            continue
        product_id = str(edit.get("productId") or "")
        if not product_id.startswith("gid://shopify/Product/"):
            product_id = ""
        edits.append({
            "id": image_id,
            "url": f"/pair-file/{image_id}",
            "prompt": str(edit.get("prompt") or "")[:4000],
            "at": str(edit.get("at") or ""),
            "productId": product_id,
            "fileName": _clip(edit.get("fileName"), 120),
            "imageAlt": str(edit.get("imageAlt") or "").strip()[:512],
            "label": _clip(edit.get("label"), 160),
            "mediaId": _media_id(edit.get("mediaId")),
        })
    title = _clip(row.get("title"), 120)
    vendor = _clip(row.get("vendor"), 80)
    product_id = str(row.get("productId") or "")
    if not product_id.startswith("gid://shopify/Product/"):
        product_id = ""
    slots = [_clean_slot(item) for item in (row.get("slots") or [])][:3]
    while len(slots) < 3:
        slots.append(None)
    thread = [slot for slot in (_clean_slot(item) for item in (row.get("thread") or [])) if slot][:24]
    return {
        "id": row.get("id") or "",
        "name": pair_chat_name(title, vendor, str(row.get("label") or "")),
        "title": title,
        "vendor": vendor,
        "productType": _clip(row.get("productType"), 80),
        "season": pair_season([row.get("season")]),
        "productId": product_id,
        "prompt": str(row.get("prompt") or "")[:4000],
        "fixOn": bool(row.get("fixOn")),
        "slots": slots,
        "thread": thread,
        "updated": str(row.get("updated") or ""),
        "unseen": bool(edits) and str(row.get("seen") or "") < str(row.get("updated") or ""),
        "edits": edits,
    }


def pair_chats() -> list[dict]:
    """Previous chats, newest first. The page groups them."""
    with _chat_lock:
        rows = _read_chats()
    rows.sort(key=lambda item: item.get("updated") or "", reverse=True)
    return [_public_chat(item) for item in rows]


def record_pair_chat(meta: dict, edit: dict) -> dict:
    """Append one image to a chat. A missing id starts a chat."""
    if not isinstance(meta, dict) or not isinstance(edit, dict):
        raise ValueError("That chat could not be saved.")
    image_id = str(edit.get("id") or "")
    if not re.fullmatch(r"[a-f0-9]{16}", image_id):
        raise ValueError("That image is missing.")
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    product_id = str(meta.get("productId") or "")
    if not product_id.startswith("gid://shopify/Product/"):
        product_id = ""
    title = _clip(meta.get("title"), 120)
    vendor = _clip(meta.get("vendor"), 80)
    product_type = _clip(meta.get("productType"), 80)
    season = pair_season([meta.get("season")])
    prompt = str(meta.get("prompt") or edit.get("prompt") or "").strip()[:4000]
    slots = [_clean_slot(item) for item in (meta.get("slots") if isinstance(meta.get("slots"), list) else [])][:3]
    while len(slots) < 3:
        slots.append(None)
    thread = [slot for slot in (_clean_slot(item) for item in (meta.get("thread") if isinstance(meta.get("thread"), list) else [])) if slot][:24]
    edit_product = str(edit.get("productId") or "")
    if not edit_product.startswith("gid://shopify/Product/"):
        edit_product = ""
    edit_row = {
        "id": image_id,
        "prompt": str(edit.get("prompt") or prompt)[:4000],
        "at": now,
        "productId": edit_product,
        "fileName": _clip(edit.get("fileName"), 120),
        "imageAlt": str(edit.get("imageAlt") or "").strip()[:512],
        "label": _clip(edit.get("label"), 160),
        "mediaId": _media_id(edit.get("mediaId")),
    }
    chat_id = str(meta.get("id") or "")
    with _chat_lock:
        rows = _read_chats()
        match = None
        if re.fullmatch(r"[a-f0-9]{12}", chat_id):
            match = next((row for row in rows if row.get("id") == chat_id), None)
        if match is None:
            match = {"id": uuid.uuid4().hex[:12], "edits": [], "created": now}
            rows.append(match)
        if product_id and not match.get("productId"):
            match["productId"] = product_id
        if title and not match.get("title"):
            match["title"] = title
        if vendor and not match.get("vendor"):
            match["vendor"] = vendor
        if product_type and not match.get("productType"):
            match["productType"] = product_type
        if season and not match.get("season"):
            match["season"] = season
        if edit_row["label"] and not match.get("title") and not match.get("vendor") and not match.get("label"):
            match["label"] = edit_row["label"]
        match["prompt"] = prompt
        match["fixOn"] = bool(meta.get("fixOn"))
        match["slots"] = slots
        match["thread"] = thread
        edits = [item for item in (match.get("edits") or []) if isinstance(item, dict) and item.get("id") != image_id]
        edits.append(edit_row)
        match["edits"] = edits[-100:]
        match["updated"] = now
        _write_chats(rows)
        saved = dict(match)
    return _public_chat(saved)


def pair_mark_seen(chat_id: str) -> dict:
    """The open chat has been looked at. A later image marks it unseen again."""
    if not re.fullmatch(r"[a-f0-9]{12}", chat_id or ""):
        raise ValueError("That chat is missing.")
    with _chat_lock:
        rows = _read_chats()
        match = next((row for row in rows if row.get("id") == chat_id), None)
        if match is None:
            raise ValueError("That chat is missing.")
        match["seen"] = match.get("updated") or datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        _write_chats(rows)
        saved = dict(match)
    return _public_chat(saved)


def pair_product(product_id: str) -> dict:
    if not str(product_id or "").startswith("gid://shopify/Product/"):
        raise ValueError("Pick a Shopify product.")
    data = shopify_graphql(
        """
        query PairProduct($id: ID!) {
          product(id: $id) {
            id
            title
            vendor
            productType
            tags
            options { name values }
            seo { description }
            media(first: 24, sortKey: POSITION) {
              nodes {
                id
                ... on MediaImage { image { url altText } }
              }
            }
          }
        }
        """,
        {"id": product_id},
    )
    product = data.get("product")
    if not product:
        raise ValueError("That product is not in Shopify.")
    images = _product_images(product)
    if not images:
        raise ValueError("That product has no image.")
    named = _media_copy(product)
    tags = product.get("tags") or []
    return {
        "productId": product["id"],
        "title": product.get("title") or "Untitled",
        "vendor": product.get("vendor") or "",
        "productType": _words(product.get("productType")),
        "season": pair_season(tags),
        "imageAlt": named["alt"],
        "imageName": named["filename"],
        "images": images,
    }


_FOLD = str.maketrans({
    "ø": "o", "Ø": "o", "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe",
    "ł": "l", "Ł": "l", "đ": "d", "Đ": "d", "ß": "ss",
})


def _words(value: str) -> str:
    return " ".join(str(value or "").split())


def _slug_words(value: str) -> list[str]:
    text = unicodedata.normalize("NFKD", _words(value).translate(_FOLD))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = text.replace("'", "").replace("’", "")
    text = re.sub(r"\bt[\s-]?shirts?\b", "tshirt", text)
    return [word for word in re.sub(r"[^a-z0-9]+", " ", text).split() if len(word) > 1]


def _seen(words: set[str], word: str) -> bool:
    stem = word[:-1] if word.endswith("s") and len(word) > 3 else word
    plural = word + "s"
    return word in words or stem in words or plural in words


def _option_color(product: dict) -> str:
    for option in product.get("options") or []:
        if not isinstance(option, dict):
            continue
        if str(option.get("name") or "").strip().lower() != "color":
            continue
        values = [_words(value) for value in option.get("values") or [] if _words(value)]
        if len(values) == 1:
            return values[0]
    return ""


def _audience(tags: list) -> str:
    for tag in tags or []:
        key = _words(tag).lower()
        if key in {"men's", "mens", "men"}:
            return "men's"
        if key in {"women's", "womens", "women", "ladies", "ladies'"}:
            return "women's"
        if key == "unisex":
            return "unisex"
    return ""


def _seo_detail(description: str) -> str:
    text = _words(description)
    if not text:
        return ""
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
    kept = []
    for sentence in sentences:
        folded = sentence.lower()
        if folded.startswith("shop the ") and "tether-studio" in folded:
            continue
        kept.append(sentence if sentence[-1] in ".!?" else sentence + ".")
    detail = " ".join(kept)
    return detail[:240]


def _product_images(product: dict) -> list[dict]:
    """Images in Shopify position order. `position` is the media slot, including videos."""
    images = []
    nodes = ((product.get("media") or {}).get("nodes")) or []
    for position, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        image = node.get("image") or {}
        if not isinstance(image, dict):
            continue
        url = str(image.get("url") or "")
        if not url.startswith("https://"):
            continue
        images.append({
            "index": len(images),
            "position": position,
            "id": str(node.get("id") or ""),
            "url": url,
            "alt": str(image.get("altText") or ""),
        })
    return images


def _media_copy(product: dict) -> dict:
    vendor = _words(product.get("vendor"))
    title = _words(product.get("title") or "Product")
    product_type = _words(product.get("productType"))
    color = _option_color(product)
    audience = _audience(product.get("tags") or [])
    title_words = set(_slug_words(title))
    vendor_words = _slug_words(vendor)
    show_vendor = bool(vendor_words) and not _seen(title_words, vendor_words[0])
    phrase = " ".join(part for part in ((vendor if show_vendor else ""), audience, title) if part)
    if color and not _seen(title_words, _slug_words(color)[0] if _slug_words(color) else ""):
        phrase += f" in {color.lower() if color.isupper() else color}"
    detail = _seo_detail((product.get("seo") or {}).get("description") or "")
    if detail:
        phrase = f"{phrase}. {detail}"
    alt = phrase[:512]

    seen: set[str] = set()
    parts: list[str] = []
    for value in (vendor, title, color, audience, product_type):
        for word in _slug_words(value):
            if _seen(seen, word):
                continue
            seen.add(word)
            if word.endswith("s") and len(word) > 3:
                seen.add(word[:-1])
            parts.append(word)
    stem = "-".join(parts) or "tether-studio-product"
    if len(stem) > 80:
        trimmed = stem[:80]
        stem = trimmed.rsplit("-", 1)[0] if "-" in trimmed else trimmed
    return {"alt": alt, "filename": f"{stem}.jpg"}


def _pair_paths(image_id: str) -> tuple[Path, Path]:
    if not re.fullmatch(r"[a-f0-9]{16}", image_id or ""):
        raise ValueError("That image is missing.")
    root = PAIR_DIR.resolve()
    display = (PAIR_DIR / f"{image_id}.jpg").resolve()
    original = (PAIR_DIR / f"{image_id}-full.jpg").resolve()
    if root not in display.parents or root not in original.parents:
        raise ValueError("That image is missing.")
    return display, original


def pair_file(image_id: str) -> Path:
    display, _original = _pair_paths(image_id)
    if not display.is_file():
        raise ValueError("That image is missing.")
    return display


def pair_original(image_id: str) -> Path:
    display, original = _pair_paths(image_id)
    if original.is_file():
        return original
    if display.is_file():
        return display
    raise ValueError("That image is missing.")


def pair_crop(image_id: str, crop_value) -> dict:
    display, original = _pair_paths(image_id)
    if not display.is_file() and not original.is_file():
        raise ValueError("That image is missing.")
    if not original.is_file():
        shutil.copy2(display, original)
    box = clean_crop(crop_value) if crop_value not in (None, "", False) else None
    if box is None:
        shutil.copy2(original, display)
        return {"id": image_id, "url": f"/pair-file/{image_id}"}
    write_crop_jpeg(original, display, box)
    return {"id": image_id, "url": f"/pair-file/{image_id}"}


def _url_key(url: str) -> str:
    parts = urllib.parse.urlsplit(str(url or "").strip())
    if parts.scheme != "https" or not parts.netloc or not parts.path:
        return ""
    return f"{parts.netloc.lower()}{parts.path}"


def _shopify_choice(images: list[dict], index: object, url: str) -> dict:
    wanted = _url_key(url)
    if wanted:
        match = next((image for image in images if _url_key(image.get("url") or "") == wanted), None)
        if match is None:
            raise ValueError("That product photo changed. Pick it again.")
        return match
    try:
        number = int(index)
    except (TypeError, ValueError):
        raise ValueError("Pick an image from the product.") from None
    if number < 0 or number >= len(images):
        raise ValueError("Pick an image from the product.")
    return images[number]


def _shopify_bytes(product_id: str, index: object, url: str = "") -> bytes:
    product = pair_product(product_id)
    chosen = _shopify_choice(product["images"], index, url)
    try:
        blob = studio_fetch_image(chosen["url"])
    except Exception as err:
        raise RuntimeError("A product photo could not be read.") from err
    if len(blob) < 500:
        raise RuntimeError("A product photo could not be read.")
    return blob


def _photo_bytes(kind: str, image_id: str) -> bytes:
    path = editorial_file(kind, image_id)
    blob = edit_input_jpeg(path, None)
    if len(blob) < 1000:
        raise ValueError("That photo could not be read.")
    return blob


def _jpeg_bytes(blob: bytes) -> bool:
    return len(blob) >= 100 and blob[:3] == b"\xff\xd8\xff"


def _jpeg_from_bytes(blob: bytes, filename: str) -> bytes:
    if not _jpeg_bytes(blob) and len(blob) < 100:
        raise ValueError("That uploaded photo could not be read.")
    suffix = Path(str(filename or "")).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", suffix or ""):
        suffix = ".img"
    magick = shutil.which("magick") or shutil.which("convert")
    with tempfile.NamedTemporaryFile(suffix=suffix) as tmp:
        tmp.write(blob)
        tmp.flush()
        path = Path(tmp.name)
        if suffix in IMAGE_TYPES or suffix in RAW_TYPES:
            try:
                data = edit_input_jpeg(path, None)
            except (OSError, ValueError):
                data = b""
            if _jpeg_bytes(data):
                return data
        if not magick:
            raise ValueError("That uploaded photo could not be read.")
        result = subprocess.run(
            [magick, str(path), "-auto-orient", "-resize", "2048x2048>", "-quality", "86", "jpeg:-"],
            capture_output=True,
            timeout=60,
        )
    if result.returncode != 0 or not _jpeg_bytes(result.stdout):
        raise ValueError("That uploaded photo could not be read.")
    return result.stdout


def _source_bytes(item: object, uploads: dict[str, tuple[str, bytes]] | None = None) -> bytes:
    if not isinstance(item, dict):
        raise ValueError("Choose an image.")
    source = str(item.get("source") or "")
    if source == "shopify":
        return _shopify_bytes(str(item.get("productId") or ""), item.get("index"), str(item.get("url") or ""))
    if source == "photo":
        return _photo_bytes(str(item.get("kind") or ""), str(item.get("id") or ""))
    if source == "find":
        from .find import find_file
        path = find_file(str(item.get("id") or ""), full=True)
        blob = edit_input_jpeg(path, None)
        if len(blob) < 1000:
            raise ValueError("That photo could not be read.")
        return blob
    if source == "upload":
        image_id = str(item.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", image_id):
            raise ValueError("That uploaded photo is missing. Upload it again.")
        filename, blob = (uploads or {}).get(image_id) or ("", b"")
        return _jpeg_from_bytes(blob, filename)
    raise ValueError("Choose an image.")


_ROLE_ORDER = ("main", "reference", "addin")


def _edit_images(ordered: list[dict]) -> list[dict]:
    """Keep the main photo at both ends so the edit cannot come from a later image."""
    if len(ordered) <= 1:
        return ordered
    return [ordered[0], *ordered[1:], ordered[0]]


def _edit_instruction(ordered: list[dict], text: str) -> str:
    if len(ordered) == 1:
        return (
            "Edit the photograph you are given. It is the only photograph. "
            "Keep the garment, the person, the pose, and the framing the same except where the instruction changes them. "
            f"Instruction: {text}"
        )
    notes = []
    for number, item in enumerate(ordered[1:], start=2):
        role = str(item.get("role") or "")
        if role == "reference":
            notes.append(
                f"Image {number} only supplies a detail named in the instruction, such as a material, a color, or a finish. "
                f"Leave Image {number}'s person, pose, framing, and garment out of the output."
            )
        else:
            notes.append(
                f"Image {number} is an object to place into Image 1 only where the instruction says to. "
                f"Leave the rest of Image {number} out of the output."
            )
    last = len(ordered) + 1
    return (
        f"You are given {last} images. Image 1 is the photograph to edit. "
        f"Image {last} is that same photograph again. "
        "The output must be Image 1. Keep its person, garment, pose, framing, and background except where the instruction changes them. "
        + " ".join(notes)
        + f" Instruction: {text} "
        "Apply that instruction to Image 1. The output is wrong if it shows a middle image instead of Image 1."
    )


def pair_make(images: object, prompt: str, uploads: dict[str, tuple[str, bytes]] | None = None, chat: object = None) -> dict:
    text = " ".join(str(prompt or "").split())
    if not text:
        raise ValueError("Write what the model should do.")
    if len(text) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    if not isinstance(images, list):
        raise ValueError("Choose an image.")
    chosen = [item for item in images if isinstance(item, dict) and item.get("source")]
    if not chosen:
        raise ValueError("Choose an image.")
    if len(chosen) > 3:
        raise ValueError("Use at most three images.")
    by_role: dict[str, dict] = {}
    for item in chosen:
        role = str(item.get("role") or "")
        if role not in _ROLE_ORDER:
            raise ValueError("Each image needs a role.")
        if role in by_role:
            raise ValueError("Each role can be used once.")
        by_role[role] = item
    if "main" not in by_role:
        raise ValueError("Choose the main product. That is the photo that gets edited.")
    ordered = [by_role[role] for role in _ROLE_ORDER if role in by_role]
    framed = _edit_images(ordered)
    blobs = [_source_bytes(item, uploads) for item in framed]
    instruction = _edit_instruction(ordered, text)
    image = studio_render(PAIR_MODEL, instruction, blobs)
    image_id = uuid.uuid4().hex[:16]
    PAIR_DIR.mkdir(parents=True, exist_ok=True)
    (PAIR_DIR / f"{image_id}.jpg").write_bytes(image)
    (PAIR_DIR / f"{image_id}-full.jpg").write_bytes(image)
    result = {"id": image_id, "url": f"/pair-file/{image_id}"}
    if isinstance(chat, dict):
        result["chat"] = record_pair_chat(chat, {
            "id": image_id,
            "prompt": text,
            "productId": chat.get("editProductId") or "",
            "fileName": chat.get("fileName") or "",
            "imageAlt": chat.get("imageAlt") or "",
            "label": chat.get("label") or "",
            "mediaId": chat.get("mediaId") or "",
        })
    return result


def _admin_url(product_id: str) -> str:
    numeric = str(product_id).split("/")[-1]
    if not numeric.isdigit():
        return ""
    slug = shopify_admin_store()
    if not slug:
        return ""
    return f"https://admin.shopify.com/store/{slug}/products/{numeric}"


def _attach_pair_image(image_id: str, product_id: str, named: dict | None = None) -> str:
    path = pair_file(image_id)
    content = path.read_bytes()
    if content[:3] != b"\xff\xd8\xff" or len(content) < 1000:
        raise ValueError("That image could not be saved.")
    if named is None:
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
    return fresh


def _reorder_media(product_id: str, media_id: str, position: int) -> None:
    data = shopify_graphql(
        """
        mutation Place($id: ID!, $moves: [MoveInput!]!) {
          productReorderMedia(id: $id, moves: $moves) {
            mediaUserErrors { message }
          }
        }
        """,
        {"id": product_id, "moves": [{"id": media_id, "newPosition": str(position)}]},
    )
    errors = ((data.get("productReorderMedia") or {}).get("mediaUserErrors")) or []
    message = shopify_user_message(errors)
    if message:
        raise RuntimeError(message)


def _delete_media(product_id: str, media_id: str) -> None:
    data = shopify_graphql(
        """
        mutation Drop($id: ID!, $media: [ID!]!) {
          productDeleteMedia(productId: $id, mediaIds: $media) {
            deletedMediaIds
            mediaUserErrors { message }
          }
        }
        """,
        {"id": product_id, "media": [media_id]},
    )
    payload = data.get("productDeleteMedia") or {}
    message = shopify_user_message(payload.get("mediaUserErrors"))
    if message:
        raise RuntimeError(message)
    deleted = payload.get("deletedMediaIds") or []
    if media_id not in deleted:
        raise RuntimeError("The old photo is still on the product.")


def _media_position(product: dict, media_id: str) -> int | None:
    for image in product.get("images") or []:
        if image.get("id") == media_id:
            return int(image["position"])
    return None


def pair_add_product(image_id: str, product_id: str, alt: str = "") -> dict:
    del alt
    if not str(product_id or "").startswith("gid://shopify/Product/"):
        raise ValueError("Pick a product.")
    fresh = _attach_pair_image(image_id, product_id)
    if not fresh:
        raise RuntimeError("The photo is on the product. It could not be moved to the front.")
    move_media_to_front(product_id, fresh)
    return {"adminUrl": _admin_url(product_id), "note": "The photo is on the product."}


def pair_swap_product(image_id: str, product_id: str, media_id: str) -> dict:
    """Put the edit in one Shopify photo's place and remove that photo."""
    if not str(product_id or "").startswith("gid://shopify/Product/"):
        raise ValueError("Pick a product.")
    media_id = str(media_id or "").strip()
    if not media_id.startswith("gid://shopify/MediaImage/"):
        raise ValueError("Pick a photo on the product.")
    pair_file(image_id)
    current = pair_product(product_id)
    if _media_position(current, media_id) is None:
        raise ValueError("That photo is no longer on the product.")
    fresh = _attach_pair_image(image_id, product_id, current)
    if not fresh:
        raise RuntimeError("The edit is on the product. It could not take that photo's place.")
    placed = pair_product(product_id)
    position = _media_position(placed, media_id)
    if position is None:
        position = _media_position(current, media_id)
    if position is None:
        raise RuntimeError("The edit is on the product. The photo it should replace is already gone.")
    try:
        _reorder_media(product_id, fresh, position)
    except RuntimeError as err:
        raise RuntimeError(f"The edit is on the product. It did not take that photo's place. {err}") from err
    try:
        _delete_media(product_id, media_id)
    except RuntimeError as err:
        raise RuntimeError(f"The edit took that photo's place. The old photo is still on the product. {err}") from err
    updated = {
        **current,
        "images": [image for image in current["images"] if image.get("id") != media_id],
    }
    for _attempt in range(5):
        try:
            fetched = pair_product(product_id)
        except ValueError:
            time.sleep(0.4)
            continue
        fetched = {
            **fetched,
            "images": [image for image in fetched["images"] if image.get("id") != media_id],
        }
        updated = fetched
        if fresh in [image.get("id") for image in updated["images"]]:
            break
        time.sleep(0.4)
    return {
        "adminUrl": _admin_url(product_id),
        "note": "The edit replaced that photo.",
        "product": updated,
    }

