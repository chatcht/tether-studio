"""White-background edits, prompt lab, Shopify upload."""
from __future__ import annotations

import os
import unicodedata
import urllib.error
import urllib.request
import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .classify import provider_error
from .config import CACHE_PATH, DATA, IMAGE_TYPES, PORT, TETHER_NAMED
from .folder import (
    assign_folder_shot,
    find_capture,
    find_folder_file_by_id,
    folder_file,
    folder_id,
    folder_root,
    load_folder_map,
    relabel_folder_record,
    scan_folder,
    shot_crop,
)
from .http_util import http_json, openrouter_key
from .photos import clean_crop, clean_filename_part, crop_box, frame_bytes, shot_keywords, unique_named_path
from .products import resolve_product_sku
from .shopify import shopify_graphql
from .tether import assign_tether_shot, load_tether_map, tether_file

EDITS_DIR = DATA / "edits"

EDITS_PATH = DATA / "edits.json"

EDIT_MODEL = "openai/gpt-image-2"
NANO_BANANA = "google/gemini-3.1-flash-image"

EDIT_SYSTEM = (
    "You edit the photograph you are given. "
    "Keep the garment, the person, the pose, and the framing. "
    "Do not redesign the clothing or replace the model. "
    "The background must be a flat field of pure white, exactly #FFFFFF, RGB 255, 255, 255. "
    "No gray, off-white, cream, gradient, vignette, or color cast in the background. "
    "Light the subject in an ASOS studio style. "
    "Change the background and the light only. Do not add props, text, or a colored backdrop."
)

EDIT_PROMPT_PATH = DATA / "edit-prompt.txt"

_edit_lock = threading.Lock()

def load_edit_prompt() -> str:
    try:
        text = EDIT_PROMPT_PATH.read_text().strip()
    except OSError:
        text = ""
    return text or EDIT_SYSTEM

def save_edit_prompt(text: str) -> str:
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("Write a prompt first.")
    if len(cleaned) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    DATA.mkdir(exist_ok=True)
    EDIT_PROMPT_PATH.write_text(cleaned + "\n")
    return cleaned

ACCESSORY_PROMPT = (
    "This is an accessory, not a garment worn by a model. Keep the accessory exactly as photographed: "
    "its shape, color, material, hardware, stitching, and any logo or text already on it. "
    "Do not redesign it, change its proportions, or add another product. "
    "Remove any person, hand, stand, or surface around it. "
    "The background is a flat field of pure white, exactly #FFFFFF. "
    "Do not add props, text, or a colored backdrop."
)

DETAIL_PROMPT = (
    "Replace only the background with a flat field of pure white, exactly #FFFFFF. "
    "This is a detail photograph. Do not add a person, face, hands, arms, or body. "
    "Keep the garment, texture, stitching, hardware, color, crop, and framing exactly as photographed."
)

def edit_prompt_choices() -> list[dict]:
    rows = [
        {
            "id": "current",
            "name": "Current edit",
            "note": "The prompt saved for the edits page.",
            "prompt": load_edit_prompt(),
        },
        {
            "id": "accessory",
            "name": "Accessories",
            "note": "Used when a photo is tagged Accessory.",
            "prompt": ACCESSORY_PROMPT,
        },
        {
            "id": "detail",
            "name": "Detail shot",
            "note": "Used when a photo is tagged Detail shot. Replaces the background only.",
            "prompt": DETAIL_PROMPT,
        },
    ]
    for item in LAB_PRESETS:
        rows.append(
            {
                "id": item["id"],
                "name": item["name"],
                "note": item["note"],
                "prompt": item["prompt"],
            }
        )
    return rows

def shot_keywords_for(shot_id: str) -> list[str]:
    shot = load_tether_map().get(shot_id)
    if shot:
        return shot_keywords(shot)
    for _relative, record in load_folder_map().items():
        if folder_id(_relative) == shot_id:
            return shot_keywords(record)
    return []

def shot_has_accessory(shot_id: str) -> bool:
    return any(word.lower() in {"accessory", "accessories"} for word in shot_keywords_for(shot_id))

def shot_has_detail(shot_id: str) -> bool:
    return any(word.lower() in {"detail shot", "detail", "details"} for word in shot_keywords_for(shot_id))

def read_json_map(load) -> dict:
    try:
        data = load()
    except json.JSONDecodeError:
        time.sleep(0.05)
        try:
            data = load()
        except (OSError, json.JSONDecodeError):
            return {}
    except OSError:
        return {}
    return data if isinstance(data, dict) else {}

def shot_record_index() -> dict[str, dict]:
    index: dict[str, dict] = {}
    for shot_id, shot in read_json_map(load_tether_map).items():
        if isinstance(shot, dict):
            index[str(shot_id)] = shot
    for relative, record in read_json_map(load_folder_map).items():
        if isinstance(record, dict):
            index.setdefault(folder_id(str(relative)), record)
    return index

def keyword_index() -> dict[str, list[str]]:
    return {shot_id: shot_keywords(shot) for shot_id, shot in shot_record_index().items()}

def fold_search(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.lower().split())

def _search_add(bits: list[str], value) -> None:
    text = " ".join(str(value or "").split())
    if text and text not in bits:
        bits.append(text)

def edit_keywords(item: dict, shot: dict | None = None) -> list[str]:
    words: list[str] = []
    for group in (item.get("keywords"), (shot or {}).get("keywords")):
        if not isinstance(group, list):
            continue
        for word in group:
            _search_add(words, word)
    return words

def edit_search_text(item: dict, shot: dict | None = None, product: dict | None = None) -> str:
    """One string for the edits search: saved photo tags and the Shopify product."""
    shot = shot or {}
    product = product or {}
    bits: list[str] = []
    for value in (
        item.get("filename"),
        item.get("vendor"),
        item.get("title"),
        item.get("sku"),
        shot.get("filename"),
        shot.get("originalName"),
        shot.get("caption"),
        shot.get("label"),
        shot.get("note"),
        product.get("vendor"),
        product.get("title"),
        product.get("productType"),
        product.get("handle"),
    ):
        _search_add(bits, value)
    for word in edit_keywords(item, shot):
        _search_add(bits, word)
    tags = product.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            _search_add(bits, tag)
    return fold_search(" ".join(bits))

_catalog_products: dict = {"mtime": -1.0, "rows": {}}

def catalog_by_id() -> dict[str, dict]:
    try:
        mtime = CACHE_PATH.stat().st_mtime
    except OSError:
        return {}
    if _catalog_products["mtime"] == mtime:
        return _catalog_products["rows"]
    try:
        data = json.loads(CACHE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    rows: dict[str, dict] = {}
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("id"):
                rows[str(item["id"])] = item
    _catalog_products["mtime"] = mtime
    _catalog_products["rows"] = rows
    return rows

def prompt_from_words(words: list[str], default: str) -> str:
    lowered = {str(word).lower() for word in words}
    if lowered & {"detail shot", "detail", "details"}:
        return DETAIL_PROMPT
    if lowered & {"accessory", "accessories"}:
        return ACCESSORY_PROMPT
    return default

def prompts_for(edits: dict) -> dict[str, str]:
    missing = [str(item.get("id") or "") for item in edits.values() if not str(item.get("prompt") or "").strip()]
    if not missing:
        return {}
    default = load_edit_prompt()
    words = keyword_index()
    return {shot_id: prompt_from_words(words.get(shot_id, []), default) for shot_id in missing}

def resolve_edit_prompt(shot_id: str) -> str:
    item = load_edits().get(shot_id) or {}
    return display_prompt(item)

def display_prompt(item: dict, prompts: dict[str, str] | None = None) -> str:
    chosen = str(item.get("prompt") or "").strip()
    if chosen:
        return chosen
    shot_id = str(item.get("id") or "")
    if prompts is not None:
        return prompts.get(shot_id) or load_edit_prompt()
    try:
        if shot_has_detail(shot_id):
            return DETAIL_PROMPT
        if shot_has_accessory(shot_id):
            return ACCESSORY_PROMPT
    except (OSError, json.JSONDecodeError):
        return load_edit_prompt()
    return load_edit_prompt()

def edit_settings() -> dict:
    return {
        "prompt": load_edit_prompt(),
        "settings": [
            {"label": "Model", "value": EDIT_MODEL},
            {"label": "Aspect ratio", "value": "auto"},
            {"label": "Background", "value": "opaque"},
            {"label": "Quality", "value": "auto"},
            {"label": "Input", "value": "JPEG, long side at most 2048 pixels"},
            {
                "label": "After the model",
                "value": "The backdrop is set to pure white, #FFFFFF. A slight contact shadow stays. The file keeps its tether name.",
            },
        ],
    }

LAB_DIR = DATA / "prompt-lab"

LAB_RUNS = LAB_DIR / "runs.json"

_lab_lock = threading.Lock()

LAB_PRESETS = [
    {
        "id": "background-only",
        "name": "Background only",
        "note": "The person and the light already on them stay as photographed.",
        "prompt": (
            "Change only the background. Keep everything else the same: the person, "
            "hair color, hair length, hairline, hair texture, face shape, eyes, nose, lips, jaw, ears, "
            "expression, skin, garment, pose, framing, and the light already on them. "
            "Do not beautify, slim, or rebuild the face. "
            "The new background is a flat field of pure white, exactly #FFFFFF, with a soft contact shadow under the feet. "
            "Do not add props, text, or a colored backdrop."
        ),
    },
    {
        "id": "garment-light",
        "name": "Even the garment light",
        "note": "Hair and face stay as photographed. The light on the garment may even out.",
        "prompt": (
            "Keep this exact person. Hair color, hair length, hairline, and hair texture stay as photographed. "
            "Face shape, eyes, nose, lips, jaw, ears, age, and expression stay as photographed. "
            "Skin tone stays the same. Do not beautify, slim, or rebuild the face. "
            "You may even the light on the garment. Leave the light on the hair and the face as photographed. "
            "Replace the background with a flat field of pure white, exactly #FFFFFF, and add a soft contact shadow under the feet. "
            "Do not add props, text, or a colored backdrop."
        ),
    },
    {
        "id": "named-lock",
        "name": "Name every feature",
        "note": "Lists the features that have been drifting, and leaves the original light alone.",
        "prompt": (
            "Replace the background only. Keep the original person, garment, pose, framing, and the light already on them. "
            "Do not relight the subject. Do not change hair color, hair length, hairline, or hair texture. "
            "Do not change face shape, eyes, nose, lips, jaw, ears, age, or expression. "
            "Do not beautify, slim, or smooth the skin. "
            "The background is a flat field of pure white, exactly #FFFFFF. "
            "Do not add props, text, or a colored backdrop."
        ),
    },
]

def prompt_lab_prompts() -> list[dict]:
    presets = [dict(item) for item in LAB_PRESETS]
    presets.append(
        {
            "id": "current",
            "name": "Current edit prompt",
            "note": "The prompt saved on the Edits page, copied here for a side-by-side test.",
            "prompt": load_edit_prompt(),
        }
    )
    return presets

def load_lab_runs() -> list[dict]:
    if not LAB_RUNS.is_file():
        return []
    try:
        data = json.loads(LAB_RUNS.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []

def save_lab_runs(rows: list[dict]) -> None:
    LAB_DIR.mkdir(parents=True, exist_ok=True)
    LAB_RUNS.write_text(json.dumps(rows, indent=2))

def prompt_lab_series() -> dict:
    payload = scan_folder()
    edits = load_edits()
    shots = sorted(
        payload.get("shots") or [],
        key=lambda row: str(row.get("originalName") or row.get("relative") or "").lower(),
    )
    groups: list[dict] = []
    current: dict | None = None

    def close() -> None:
        nonlocal current
        if current and current["shots"]:
            groups.append(current)
        current = None

    for shot in shots:
        if shot.get("raw") or shot.get("role") == "label" or shot.get("labelTag"):
            continue
        product = str(shot.get("productId") or "")
        if not product:
            continue
        sku = str(shot.get("sku") or "")
        if current is None or current["productId"] != product or current["sku"] != sku:
            close()
            current = {
                "id": hashlib.sha1(f"{product}|{sku}".encode()).hexdigest()[:16],
                "productId": product,
                "vendor": shot.get("vendor") or "",
                "title": shot.get("title") or "Untitled",
                "sku": sku,
                "shots": [],
            }
        edit = edits.get(shot["id"]) or {}
        edit_path = edit_disk(edit, edits) if edit else None
        current["shots"].append(
            {
                "id": shot["id"],
                "name": shot.get("originalName") or "",
                "url": shot.get("url") or "",
                "rating": shot.get("rating"),
                "created": shot.get("created") or "",
                "editUrl": f"/edit-file/{shot['id']}" if edit_path is not None and edit.get("status") == "done" else "",
            }
        )
    close()
    groups.sort(key=lambda item: str((item["shots"][-1] if item["shots"] else {}).get("name") or ""), reverse=True)
    chosen = folder_root()
    return {
        "folder": {"path": str(chosen), "name": chosen.name} if chosen else None,
        "series": groups,
        "prompts": prompt_lab_prompts(),
        "runs": load_lab_runs(),
    }

def lab_file(run_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{16}", run_id or ""):
        raise ValueError("That test is missing.")
    path = (LAB_DIR / f"{run_id}.jpg").resolve()
    if LAB_DIR.resolve() not in path.parents:
        raise ValueError("That test is missing.")
    return path

def shopify_lab_input(product_id: str, image_index) -> tuple[str, bytes]:
    """JPEG for one Shopify product image, plus a stable id for the lab board."""
    from .pair import pair_product
    from .studio import studio_fetch_image

    if not str(product_id or "").startswith("gid://shopify/Product/"):
        raise ValueError("Pick a Shopify product.")
    try:
        index = int(image_index)
    except (TypeError, ValueError):
        raise ValueError("Pick a product image.")
    product = pair_product(product_id)
    images = product["images"]
    if index < 0 or index >= len(images):
        raise ValueError("That image is not on the product.")
    numeric = str(product["productId"]).rsplit("/", 1)[-1]
    if not numeric.isdigit():
        raise ValueError("Pick a Shopify product.")
    return f"s{numeric}-{index}", studio_fetch_image(images[index]["url"])

def run_prompt_lab(shot_id: str, prompt: str, prompt_key: str, name: str, product_id: str = "", image_index=None) -> dict:
    import base64

    text = str(prompt or "").strip()
    if not text:
        raise ValueError("Write a prompt first.")
    if len(text) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    product_id = str(product_id or "").strip()
    if product_id:
        shot_id, blob = shopify_lab_input(product_id, image_index)
    else:
        shot_id = str(shot_id or "").strip()
        path, _filename = edit_display_name(shot_id)
        blob = edit_input_jpeg(path, shot_crop(shot_id))
    known = {item["id"] for item in LAB_PRESETS} | {"current"}
    key = str(prompt_key or "").strip().lower()
    if key not in known:
        key = "custom-" + hashlib.sha1(text.encode()).hexdigest()[:8]
    label = str(name or "").strip()[:80] or key
    key_api = openrouter_key()
    if not key_api:
        raise RuntimeError("OpenRouter key is empty. Add it to .env")
    data_url = "data:image/jpeg;base64," + base64.b64encode(blob).decode()
    payload = {
        "model": EDIT_MODEL,
        "prompt": text,
        "aspect_ratio": "auto",
        "background": "opaque",
        "quality": "auto",
        "input_references": [
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
    }
    status, body = http_json(
        "https://openrouter.ai/api/v1/images",
        payload=payload,
        headers={
            "Authorization": f"Bearer {key_api}",
            "HTTP-Referer": f"http://127.0.0.1:{PORT}",
            "X-Title": "Tether Studio",
        },
        timeout=180,
    )
    if not isinstance(body, dict):
        body = {"error": str(body)[:400]}
    if status != 200:
        raise RuntimeError(provider_error(body, status))
    image = force_white_background(image_bytes_from_images_api(body))
    if len(image) < 1000:
        raise RuntimeError("The model returned an empty image.")
    if image[:3] != b"\xff\xd8\xff":
        magick = shutil.which("magick") or shutil.which("convert")
        if not magick:
            raise RuntimeError("The model returned an image that could not be saved.")
        converted = subprocess.run([magick, "-", "jpeg:-"], input=image, capture_output=True, timeout=40)
        if converted.returncode != 0 or len(converted.stdout) < 1000:
            raise RuntimeError("The model returned an image that could not be saved.")
        image = converted.stdout
    run_id = uuid.uuid4().hex[:16]
    record = {
        "id": run_id,
        "shotId": shot_id,
        "promptKey": key,
        "name": label,
        "prompt": text,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "url": f"/prompt-lab-file/{run_id}",
    }
    dest = lab_file(run_id)
    with _lab_lock:
        rows = load_lab_runs()
        kept = []
        for row in rows:
            if row.get("shotId") == shot_id and row.get("promptKey") == key:
                try:
                    lab_file(str(row.get("id") or "")).unlink(missing_ok=True)
                except ValueError:
                    pass
            else:
                kept.append(row)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(image)
        kept.append(record)
        save_lab_runs(kept)
    return record

def load_edits() -> dict:
    if not EDITS_PATH.is_file():
        return {}
    for _attempt in range(3):
        try:
            data = json.loads(EDITS_PATH.read_text())
        except json.JSONDecodeError:
            time.sleep(0.02)
            continue
        except OSError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}

def save_edits(edits: dict) -> None:
    DATA.mkdir(exist_ok=True)
    tmp = EDITS_PATH.with_name(EDITS_PATH.name + ".tmp")
    tmp.write_text(json.dumps(edits, indent=2))
    tmp.replace(EDITS_PATH)

def folder_edit_record(shot_id: str) -> tuple[str, dict] | None:
    for relative, record in load_folder_map().items():
        if folder_id(relative) == shot_id and isinstance(record, dict):
            return relative, record
    return None

def saved_folder_file(record: dict) -> Path | None:
    """A named photo stays editable after the open folder changes."""
    source = Path(str(record.get("source") or "")).expanduser()
    if record.get("source") and source.is_file():
        return source
    filename = Path(str(record.get("filename") or "")).name
    if not filename or filename in {".", ".."}:
        return None
    named = TETHER_NAMED / filename
    if named.is_file():
        return named
    return None

def edit_display_name(shot_id: str) -> tuple[Path, str]:
    shot = load_tether_map().get(shot_id)
    if shot:
        path = tether_file(shot)
        if path is None:
            raise ValueError("The photo file is missing.")
        name = shot.get("filename") or shot.get("originalName") or path.name
        return path, Path(str(name)).name
    found = folder_edit_record(shot_id)
    path = folder_file(shot_id)
    if path is None and found:
        path = saved_folder_file(found[1])
    if path is None:
        saved = load_edits().get(shot_id) or {}
        source = Path(str(saved.get("source") or "")).expanduser()
        if saved.get("source") and source.is_file():
            path = source
    if path is None:
        path = find_folder_file_by_id(shot_id)
    if path is None and found:
        path = find_capture(Path(found[0]).name)
    if path is None:
        raise ValueError("That photo is not on the tether.")
    name = path.name
    if found:
        name = found[1].get("filename") or Path(found[0]).name
    return path, Path(str(name)).name

def edit_product(shot_id: str) -> dict:
    shot = load_tether_map().get(shot_id) or {}
    if not shot:
        for relative, record in load_folder_map().items():
            if folder_id(relative) == shot_id:
                shot = record
                break
    return {
        "productId": shot.get("productId") or "",
        "vendor": shot.get("vendor") or "",
        "title": shot.get("title") or "",
        "sku": shot.get("sku") or "",
    }

def edit_owned_path(shot_id: str, filename: str) -> Path:
    suffix = Path(filename).suffix.lower()
    if suffix not in IMAGE_TYPES:
        suffix = ".jpg"
    return EDITS_DIR / f"{shot_id}{suffix}"

def edit_disk(item: dict, edits: dict | None = None) -> Path | None:
    """Each shot keeps its own file. An older edit may still sit under the product name when that name belongs to this shot alone."""
    shot_id = str(item.get("id") or "")
    filename = Path(str(item.get("filename") or "")).name
    if shot_id:
        owned = edit_owned_path(shot_id, filename)
        if owned.is_file():
            return owned
    if not filename or filename in {".", ".."}:
        return None
    legacy = EDITS_DIR / filename
    if not legacy.is_file():
        return None
    rows = edits if edits is not None else load_edits()
    owners = [other for other in rows.values() if Path(str(other.get("filename") or "")).name == filename]
    if len(owners) == 1 and str(owners[0].get("id") or "") == shot_id:
        return legacy
    return None

def public_edit(
    item: dict,
    edits: dict | None = None,
    prompts: dict[str, str] | None = None,
    shots: dict[str, dict] | None = None,
    catalog: dict[str, dict] | None = None,
) -> dict:
    filename = Path(str(item.get("filename") or "")).name
    path = edit_disk(item, edits)
    product = {
        "productId": item.get("productId") or "",
        "vendor": item.get("vendor") or "",
        "title": item.get("title") or "",
        "sku": item.get("sku") or "",
    }
    if not product["productId"]:
        product = edit_product(str(item.get("id") or ""))
    if shots is None:
        shots = shot_record_index()
    if catalog is None:
        catalog = catalog_by_id()
    shot = shots.get(str(item.get("id") or "")) or {}
    shop = catalog.get(str(product["productId"] or "")) or {}
    keywords = edit_keywords(item, shot)
    return {
        "id": item.get("id"),
        "filename": filename,
        "status": item.get("status") or "",
        "note": item.get("note") or "",
        "created": item.get("created") or "",
        "productId": product["productId"],
        "vendor": product["vendor"],
        "title": product["title"],
        "sku": product["sku"],
        "productType": shop.get("productType") or "",
        "keywords": keywords,
        "search": edit_search_text(item, shot, shop),
        "shopifyStatus": item.get("shopifyStatus") or "",
        "shopifyNote": item.get("shopifyNote") or "",
        "version": int(path.stat().st_mtime) if path is not None else 0,
        "url": f"/edit-file/{item.get('id')}" if path is not None else "",
        "originalUrl": f"/edit-original/{item.get('id')}",
        "prompt": display_prompt(item, prompts),
        "usedOriginal": bool(item.get("usedOriginal")),
    }

def list_edits() -> list[dict]:
    with _edit_lock:
        edits = load_edits()
        prompts = prompts_for(edits)
        shots = shot_record_index()
        catalog = catalog_by_id()
        rows = [public_edit(item, edits, prompts, shots, catalog) for item in edits.values()]
    rows.sort(key=lambda row: row.get("created") or "", reverse=True)
    return rows

FIX_LINT_PROMPT = (
    "Remove lint, hair, dust, and stray fibers from the garment and the background. "
    "Change nothing else. Keep the person, face, hair, pose, garment shape, color, wrinkles, seams, framing, light, and the white background exactly as they are."
)

FIX_DERINKLE_PROMPT = (
    "Smooth the unwanted wrinkles and creases in the garment so the cloth looks pressed. "
    "Change nothing else. Keep the person, face, hair, pose, garment shape, color, seams, framing, light, and the white background exactly as they are."
)

FIX_SEAMLESS_PROMPT = (
    "Replace the background with a pure white seamless. "
    "Change nothing else. Keep the person, face, hair, pose, garment shape, color, wrinkles, seams, framing, and light exactly as they are."
)

def fix_request(kind: str, text: str = "") -> tuple[str, str]:
    choice = str(kind or "").strip().lower()
    if choice == "lint":
        return FIX_LINT_PROMPT, "Remove lint"
    if choice in {"derinkle", "dewrinkle"}:
        return FIX_DERINKLE_PROMPT, "Derinkle garment"
    if choice == "seamless":
        return FIX_SEAMLESS_PROMPT, "White seamless"
    if choice == "prompt":
        written = str(text or "").strip()
        if not written:
            raise ValueError("Write a prompt first.")
        if len(written) > 4000:
            raise ValueError("Keep the prompt under 4000 characters.")
        return written, "Fix"
    if choice != "custom":
        raise ValueError("Choose a fix.")
    custom = " ".join(str(text or "").split())
    if not custom:
        raise ValueError("Write what to fix.")
    prompt = (
        f"Change only this: {custom} "
        "Keep everything else the same, including the person, garment, pose, framing, light, and background."
    )
    if len(prompt) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    return prompt, "Custom fix"

def queue_fix(shot_id: str, kind: str, text: str = "") -> dict:
    prompt, label = fix_request(kind, text)
    shot_id = str(shot_id or "").strip()
    if not shot_id:
        raise ValueError("Choose a photo to fix.")
    with _edit_lock:
        edits = load_edits()
        current = edits.get(shot_id)
        if not current:
            raise ValueError("That edit is already gone.")
        if current.get("status") == "editing":
            raise ValueError("That photo is already being edited.")
        from_edit = str(kind or "").strip().lower() not in {"prompt", "seamless"}
        if from_edit:
            path = edit_disk(current, edits)
            if path is None or not path.is_file() or path.stat().st_size < 1000:
                raise ValueError("This photo is not finished yet.")
        else:
            edit_display_name(shot_id)
        item = dict(current)
        item["status"] = "queued"
        item["note"] = ""
        item["prompt"] = prompt
        item["promptName"] = label
        item["fixFromEdit"] = from_edit
        item["usedOriginal"] = False
        edits[shot_id] = item
        save_edits(edits)
    return {"edits": list_edits()}

def rename_edit(shot_id: str, product_id: str, sku: str) -> dict:
    """Point a finished edit at a different product. The image is not sent back through the model."""
    shot_id = str(shot_id or "").strip()
    product_id = str(product_id or "").strip()
    if not shot_id:
        raise ValueError("Choose a photo to rename.")
    if not product_id.startswith("gid://shopify/Product/"):
        raise ValueError("Choose the right product.")
    with _edit_lock:
        current = dict(load_edits().get(shot_id) or {})
    if not current:
        raise ValueError("That edit is already gone.")
    if current.get("status") == "editing":
        raise ValueError("That photo is already being edited.")
    product, sku_value = resolve_product_sku(product_id, sku)
    vendor = product.get("vendor") or "Unknown"
    title = product.get("title") or "Untitled"
    filename = ""
    if load_tether_map().get(shot_id):
        try:
            assign_tether_shot(shot_id, product["id"], sku_value)
            _path, filename = edit_display_name(shot_id)
        except ValueError as err:
            if "not on the tether" not in str(err):
                raise
    else:
        try:
            assign_folder_shot(shot_id, product["id"], sku_value)
            _path, filename = edit_display_name(shot_id)
        except ValueError as err:
            if "not in the selected folder" not in str(err):
                raise
            filename = relabel_folder_record(shot_id, product["id"], vendor, title, sku_value)
    if not filename:
        parts = [clean_filename_part(part) for part in (vendor, title, sku_value)]
        suffix = Path(str(current.get("filename") or "")).suffix.lower() or ".jpg"
        filename = unique_named_path("-".join(parts), suffix).name
    fields = {
        "filename": filename,
        "productId": product["id"],
        "vendor": vendor,
        "title": title,
        "sku": sku_value,
    }
    previous = Path(str(current.get("filename") or "")).name
    if current.get("shopifyStatus") and (
        current.get("productId") != product["id"] or current.get("sku") != sku_value or previous != filename
    ):
        fields["shopifyStatus"] = ""
        fields["shopifyNote"] = ""
    mark_edit(shot_id, **fields)
    return {"edits": list_edits()}

def queue_edits(ids: list[str], prompt: str = "", prompt_name: str = "") -> dict:
    cleaned = str(prompt or "").strip()
    if len(cleaned) > 4000:
        raise ValueError("Keep the prompt under 4000 characters.")
    label = str(prompt_name or "").strip()[:80]
    queued: list[str] = []
    skipped: list[dict] = []
    seen: set[str] = set()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with _edit_lock:
        edits = load_edits()
        for raw in ids:
            shot_id = str(raw or "").strip()
            if not shot_id or shot_id in seen:
                continue
            seen.add(shot_id)
            try:
                _path, filename = edit_display_name(shot_id)
            except ValueError as err:
                skipped.append({"id": shot_id, "error": str(err)})
                continue
            current = edits.get(shot_id) or {}
            if current.get("status") == "editing":
                queued.append(shot_id)
                continue
            edits[shot_id] = {
                "id": shot_id,
                "filename": filename,
                "source": str(_path.resolve()),
                "status": "queued",
                "note": "",
                "created": current.get("created") or now,
                "prompt": cleaned,
                "promptName": label if cleaned else "",
                **edit_product(shot_id),
            }
            queued.append(shot_id)
        save_edits(edits)
    return {"queued": queued, "skipped": skipped, "edits": list_edits()}

def _link_original_edit(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        dest.unlink()
    try:
        os.link(source, dest)
    except OSError:
        shutil.copy2(source, dest)

def accept_named_edits(ids: list[str]) -> dict:
    """Put named photos on the edits page as the original file. Nothing is sent to the model."""
    placed: list[str] = []
    skipped: list[dict] = []
    seen: set[str] = set()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with _edit_lock:
        edits = load_edits()
        for raw in ids:
            shot_id = str(raw or "").strip()
            if not shot_id or shot_id in seen:
                continue
            seen.add(shot_id)
            product = edit_product(shot_id)
            if not product.get("productId"):
                skipped.append({"id": shot_id, "error": "That photo has no name."})
                continue
            try:
                source, filename = edit_display_name(shot_id)
            except ValueError as err:
                skipped.append({"id": shot_id, "error": str(err)})
                continue
            if source.suffix.lower() not in IMAGE_TYPES or not source.is_file() or source.stat().st_size < 1000:
                skipped.append({"id": shot_id, "error": "That photo has no image file."})
                continue
            current = edits.get(shot_id) or {}
            if current.get("status") == "editing":
                skipped.append({"id": shot_id, "error": "That photo is already being edited."})
                continue
            if current.get("status") == "done" and edit_disk(current, edits) is not None:
                skipped.append({"id": shot_id, "error": "Already on the edits page."})
                continue
            dest = edit_owned_path(shot_id, filename)
            _link_original_edit(source, dest)
            edits[shot_id] = {
                "id": shot_id,
                "filename": filename,
                "status": "done",
                "note": "",
                "created": current.get("created") or now,
                "prompt": "",
                "promptName": "No edit needed",
                **product,
            }
            placed.append(shot_id)
        save_edits(edits)
    return {"placed": placed, "skipped": skipped, "edits": list_edits()}

def edit_input_jpeg(path: Path, crop: dict | None = None) -> bytes:
    blob, _mime = frame_bytes(path)
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick:
        return blob
    command = [magick, "-", "-auto-orient"]
    box = crop_box(crop)
    if box:
        ident = subprocess.run(
            [magick, "-", "-auto-orient", "-format", "%w %h", "info:"],
            input=blob,
            capture_output=True,
            timeout=40,
        )
        if ident.returncode == 0:
            try:
                width, height = (int(part) for part in ident.stdout.split())
            except ValueError:
                width = height = 0
            if width > 1 and height > 1:
                left = max(0, min(width - 1, int(round(box["x"] * width))))
                top = max(0, min(height - 1, int(round(box["y"] * height))))
                cropped_w = max(1, min(width - left, int(round(box["w"] * width))))
                cropped_h = max(1, min(height - top, int(round(box["h"] * height))))
                command += ["-crop", f"{cropped_w}x{cropped_h}+{left}+{top}", "+repage"]
    command += ["-resize", "2048x2048>", "-quality", "86", "jpeg:-"]
    result = subprocess.run(
        command,
        input=blob,
        capture_output=True,
        timeout=40,
    )
    if result.returncode == 0 and len(result.stdout) > 1000:
        return result.stdout
    return blob

def force_white_background(blob: bytes) -> bytes:
    """Turn the flat backdrop into #FFFFFF. A contact shadow keeps its smooth falloff."""
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick or len(blob) < 1000:
        return blob
    ident = subprocess.run([magick, "-", "-format", "%w %h", "info:"], input=blob, capture_output=True, timeout=40)
    if ident.returncode != 0:
        return blob
    try:
        width, height = (int(part) for part in ident.stdout.split())
    except ValueError:
        return blob
    if width < 2 or height < 2 or width * height > 8_000_000:
        return blob
    raw = subprocess.run([magick, "-", "-depth", "8", "rgb:-"], input=blob, capture_output=True, timeout=40)
    if raw.returncode != 0 or len(raw.stdout) != width * height * 3:
        return blob
    data = bytearray(raw.stdout)
    count = width * height
    reds: list[int] = []
    greens: list[int] = []
    blues: list[int] = []

    def consider(x: int, y: int) -> None:
        offset = (y * width + x) * 3
        red, green, blue = data[offset], data[offset + 1], data[offset + 2]
        if min(red, green, blue) >= 200 and max(red, green, blue) - min(red, green, blue) <= 14:
            reds.append(red)
            greens.append(green)
            blues.append(blue)

    for x in range(0, width, 2):
        consider(x, 0)
        consider(x, height - 1)
    for y in range(0, height, 2):
        consider(0, y)
        consider(width - 1, y)
    if len(reds) >= 24:
        reference = tuple(sorted(channel)[len(channel) // 2] for channel in (reds, greens, blues))
        tolerance = 18
    else:
        reference = (255, 255, 255)
        tolerance = 8

    def flat_field(offset: int) -> bool:
        red, green, blue = data[offset], data[offset + 1], data[offset + 2]
        if max(red, green, blue) - min(red, green, blue) > 16:
            return False
        return max(abs(red - reference[0]), abs(green - reference[1]), abs(blue - reference[2])) <= tolerance

    mask = bytearray(count)
    seen = bytearray(count)
    stack: list[tuple[int, int]] = []
    for x in range(width):
        stack.append((x, 0))
        stack.append((x, height - 1))
    for y in range(height):
        stack.append((0, y))
        stack.append((width - 1, y))
    while stack:
        x, y = stack.pop()
        pixel = y * width + x
        if seen[pixel]:
            continue
        seen[pixel] = 1
        offset = pixel * 3
        if not flat_field(offset):
            continue
        mask[pixel] = 255
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < width and 0 <= ny < height:
                stack.append((nx, ny))
    if not any(mask):
        return blob
    blurred = subprocess.run(
        [magick, "-size", f"{width}x{height}", "-depth", "8", "gray:-", "-blur", "0x3.5", "gray:-"],
        input=bytes(mask),
        capture_output=True,
        timeout=40,
    )
    if blurred.returncode != 0 or len(blurred.stdout) != count:
        return blob
    soft = blurred.stdout
    for pixel in range(count):
        alpha = soft[pixel]
        if alpha < 8:
            continue
        offset = pixel * 3
        red, green, blue = data[offset], data[offset + 1], data[offset + 2]
        # The feather overlaps the subject. Leave dark and colored pixels alone
        # so the garment edge is not pulled into a hard white halo.
        if max(red, green, blue) - min(red, green, blue) > 20 or min(red, green, blue) < 170:
            continue
        if alpha >= 247:
            data[offset] = data[offset + 1] = data[offset + 2] = 255
            continue
        scale = alpha / 255
        for channel in range(3):
            data[offset + channel] = int(data[offset + channel] * (1 - scale) + 255 * scale + 0.5)
    out = subprocess.run(
        [magick, "-size", f"{width}x{height}", "-depth", "8", "rgb:-", "-sampling-factor", "4:4:4", "-quality", "95", "jpeg:-"],
        input=bytes(data),
        capture_output=True,
        timeout=40,
    )
    if out.returncode != 0 or len(out.stdout) < 1000:
        return blob
    return out.stdout

def image_bytes_from_images_api(body: dict) -> bytes:
    import base64

    data = body.get("data")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise RuntimeError("The model returned no image.")
    item = data[0]
    encoded = str(item.get("b64_json") or "")
    if encoded:
        return base64.b64decode(encoded)
    url = str(item.get("url") or "")
    if url.startswith("data:"):
        _header, _, encoded = url.partition(",")
        return base64.b64decode(encoded)
    if url.startswith("http://") or url.startswith("https://"):
        request = urllib.request.Request(url, headers={"User-Agent": "tether-studio"})
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read()
    raise RuntimeError("The model returned no image.")

def write_named_edit(shot_id: str, filename: str, blob: bytes) -> Path:
    name = Path(filename).name
    if not shot_id or not name or name in {".", ".."}:
        raise ValueError("That frame has no file name.")
    EDITS_DIR.mkdir(parents=True, exist_ok=True)
    dest = edit_owned_path(shot_id, name)
    suffix = dest.suffix.lower()
    if suffix not in IMAGE_TYPES:
        dest = dest.with_suffix(".jpg")
        suffix = ".jpg"
    kind = "image/jpeg" if blob[:3] == b"\xff\xd8\xff" else "image/png" if blob[:8] == b"\x89PNG\r\n\x1a\n" else "image/webp" if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP" else ""
    wanted = IMAGE_TYPES.get(suffix, "image/jpeg")
    if kind == wanted:
        dest.write_bytes(blob)
        return dest
    magick = shutil.which("magick") or shutil.which("convert")
    incoming = dest.with_name(f".{dest.name}.in")
    incoming.write_bytes(blob)
    if not magick:
        dest.write_bytes(blob)
        incoming.unlink(missing_ok=True)
        return dest
    result = subprocess.run([magick, str(incoming), str(dest)], capture_output=True, text=True, timeout=40)
    incoming.unlink(missing_ok=True)
    if result.returncode != 0 or not dest.is_file():
        dest.write_bytes(blob)
    return dest

def edit_exists(shot_id: str) -> bool:
    with _edit_lock:
        return shot_id in load_edits()

def delete_edit(shot_id: str) -> None:
    shot_id = str(shot_id or "").strip()
    if not shot_id:
        raise ValueError("Choose an edit to delete.")
    with _edit_lock:
        edits = load_edits()
        item = edits.get(shot_id)
        if not item:
            raise ValueError("That edit is already gone.")
        path = edit_disk(item, edits)
        edits.pop(shot_id, None)
        save_edits(edits)
    if path is not None:
        resolved = path.resolve()
        if resolved.parent == EDITS_DIR.resolve() and resolved.is_file():
            resolved.unlink()
    full = (EDITS_DIR / f"{shot_id}.full.jpg").resolve()
    if full.parent == EDITS_DIR.resolve() and full.is_file():
        full.unlink()

STAGE_EDIT_MUTATION = """
mutation StageEdit($input: [StagedUploadInput!]!) {
  stagedUploadsCreate(input: $input) {
    stagedTargets {
      url
      resourceUrl
      parameters {
        name
        value
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

ATTACH_EDIT_MUTATION = """
mutation AttachEdit($product: ProductUpdateInput!, $media: [CreateMediaInput!]) {
  productUpdate(product: $product, media: $media) {
    product {
      id
    }
    userErrors {
      field
      message
    }
  }
}
"""

def shopify_user_message(errors) -> str:
    if not isinstance(errors, list) or not errors or not isinstance(errors[0], dict):
        return ""
    return str(errors[0].get("message") or "").strip()[:240]

def post_staged_file(url: str, parameters: list, filename: str, content: bytes, mime: str) -> None:
    boundary = f"----TetherStudioEdit{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for param in parameters:
        if not isinstance(param, dict):
            continue
        name = str(param.get("name") or "")
        value = str(param.get("value") or "")
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    safe_name = filename.replace('"', "").replace("\r", "").replace("\n", "")
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode()
    )
    chunks.append(content)
    chunks.append(f"\r\n--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    req.add_header("Content-Length", str(len(body)))
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            if res.status >= 300:
                raise RuntimeError(f"Shopify did not accept the photo ({res.status}).")
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"Shopify did not accept the photo ({err.code}).") from err

def edit_full_path(shot_id: str) -> Path:
    return EDITS_DIR / f"{shot_id}.full.jpg"

def jpeg_size(path: Path) -> tuple[int, int]:
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick:
        raise RuntimeError("ImageMagick is not installed.")
    ident = subprocess.run(
        [magick, str(path), "-auto-orient", "-format", "%w %h", "info:"],
        capture_output=True,
        timeout=40,
    )
    if ident.returncode != 0:
        raise RuntimeError("Could not read that photo.")
    try:
        width, height = (int(part) for part in ident.stdout.split())
    except ValueError as err:
        raise RuntimeError("Could not read that photo.") from err
    if width < 2 or height < 2:
        raise RuntimeError("Could not read that photo.")
    return width, height

def write_crop_jpeg(source: Path, dest: Path, box: dict) -> None:
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick:
        raise RuntimeError("ImageMagick is not installed.")
    width, height = jpeg_size(source)
    left = max(0, min(width - 1, int(round(box["x"] * width))))
    top = max(0, min(height - 1, int(round(box["y"] * height))))
    cropped_w = max(1, min(width - left, int(round(box["w"] * width))))
    cropped_h = max(1, min(height - top, int(round(box["h"] * height))))
    dest.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            magick,
            str(source),
            "-auto-orient",
            "-crop",
            f"{cropped_w}x{cropped_h}+{left}+{top}",
            "+repage",
            "-quality",
            "90",
            str(dest),
        ],
        capture_output=True,
        timeout=40,
    )
    if result.returncode != 0 or not dest.is_file() or dest.stat().st_size < 1000:
        raise RuntimeError("Could not crop that photo.")

def crop_edit_image(shot_id: str, crop_value) -> dict:
    shot_id = str(shot_id or "").strip()
    with _edit_lock:
        item = dict(load_edits().get(shot_id) or {})
    if not item:
        raise ValueError("That edit is already gone.")
    if item.get("status") != "done":
        raise ValueError("This photo is not finished yet.")
    filename = Path(str(item.get("filename") or "")).name
    display = edit_disk(item)
    if display is None or not filename:
        raise ValueError("This edit has no photo yet.")
    display = display.resolve()
    if display.parent != EDITS_DIR.resolve() or not display.is_file():
        raise ValueError("This edit has no photo yet.")
    full = edit_full_path(shot_id).resolve()
    owned = edit_owned_path(shot_id, filename).resolve()
    if full.parent != EDITS_DIR.resolve() or owned.parent != EDITS_DIR.resolve():
        raise ValueError("This edit has no photo yet.")
    box = clean_crop(crop_value) if crop_value not in (None, "", False) else None
    if box is None:
        if full.is_file():
            legacy = (EDITS_DIR / filename).resolve()
            if legacy.is_file() and legacy != owned:
                if owned.is_file():
                    owned.unlink()
            else:
                owned.write_bytes(full.read_bytes())
            full.unlink()
        return public_edit(item)
    if not full.is_file():
        shutil.copy2(display, full)
    write_crop_jpeg(full, owned, box)
    return public_edit(item)

def product_media_tail(product_id: str) -> list[str]:
    data = shopify_graphql(
        """
        query Tail($id: ID!) {
          product(id: $id) {
            media(first: 25, sortKey: POSITION, reverse: true) {
              nodes { id }
            }
          }
        }
        """,
        {"id": product_id},
    )
    nodes = (((data.get("product") or {}).get("media") or {}).get("nodes")) or []
    return [str(node.get("id") or "") for node in nodes if isinstance(node, dict) and node.get("id")]

def move_media_to_front(product_id: str, media_id: str) -> None:
    data = shopify_graphql(
        """
        mutation Front($id: ID!, $moves: [MoveInput!]!) {
          productReorderMedia(id: $id, moves: $moves) {
            mediaUserErrors { message }
          }
        }
        """,
        {"id": product_id, "moves": [{"id": media_id, "newPosition": "0"}]},
    )
    errors = ((data.get("productReorderMedia") or {}).get("mediaUserErrors")) or []
    message = shopify_user_message(errors)
    if message:
        raise RuntimeError(message)

def original_upload_bytes(path: Path) -> bytes:
    """Full original for Shopify. JPEG stays as shot. Anything else becomes a JPEG without a resize."""
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        data = path.read_bytes()
        if len(data) > 1000 and data[:3] == b"\xff\xd8\xff":
            return data
    blob, _mime = frame_bytes(path)
    if len(blob) > 1000 and blob[:3] == b"\xff\xd8\xff":
        return blob
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick:
        raise ValueError("That original could not be saved as a JPEG.")
    converted = subprocess.run([magick, "-", "-auto-orient", "jpeg:-"], input=blob, capture_output=True, timeout=60)
    if converted.returncode != 0 or len(converted.stdout) < 1000 or converted.stdout[:3] != b"\xff\xd8\xff":
        raise ValueError("That original could not be saved as a JPEG.")
    return converted.stdout

def use_original_edit(shot_id: str) -> dict:
    """Replace the edit file with the original so Shopify upload sends that photo."""
    shot_id = str(shot_id or "").strip()
    if not shot_id:
        raise ValueError("Choose a photo.")
    with _edit_lock:
        current = dict(load_edits().get(shot_id) or {})
    if not current:
        raise ValueError("That edit is already gone.")
    if current.get("status") == "editing":
        raise ValueError("That photo is already being edited.")
    source, filename = edit_display_name(shot_id)
    blob = original_upload_bytes(source)
    dest = edit_owned_path(shot_id, filename)
    if dest.suffix.lower() not in {".jpg", ".jpeg"}:
        dest = dest.with_suffix(".jpg")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(blob)
    fields = {
        "status": "done",
        "note": "",
        "filename": Path(str(filename or dest.name)).name,
        "usedOriginal": True,
        "fixFromEdit": False,
        "promptName": "Original",
    }
    if current.get("shopifyStatus"):
        fields["shopifyStatus"] = ""
        fields["shopifyNote"] = ""
    mark_edit(shot_id, **fields)
    return {"edits": list_edits()}

def upload_edit(shot_id: str) -> None:
    shot_id = str(shot_id or "").strip()
    if not shot_id:
        raise ValueError("Choose an edit to upload.")
    with _edit_lock:
        item = dict(load_edits().get(shot_id) or {})
    if not item:
        raise ValueError("That edit is already gone.")
    if item.get("status") != "done":
        raise ValueError("This photo is not finished yet.")
    filename = Path(str(item.get("filename") or "")).name
    path = edit_disk(item)
    if path is None or not filename or filename in {".", ".."}:
        raise ValueError("This edit has no photo yet.")
    path = path.resolve()
    if path.parent != EDITS_DIR.resolve() or not path.is_file():
        raise ValueError("This edit has no photo yet.")
    product_id = str(item.get("productId") or "") or str(edit_product(shot_id).get("productId") or "")
    if not product_id.startswith("gid://shopify/Product/"):
        raise ValueError("This edit is not tied to a product.")
    content = path.read_bytes()
    if not content:
        raise ValueError("This edit has no photo yet.")
    alt = re.sub(r"\s+", " ", str(item.get("title") or filename)).strip()[:512] or filename
    staged = shopify_graphql(
        STAGE_EDIT_MUTATION,
        {
            "input": [
                {
                    "filename": filename,
                    "mimeType": "image/jpeg",
                    "resource": "PRODUCT_IMAGE",
                    "httpMethod": "POST",
                    "fileSize": str(len(content)),
                }
            ]
        },
    )
    stage = staged.get("stagedUploadsCreate") or {}
    message = shopify_user_message(stage.get("userErrors"))
    if message:
        raise RuntimeError(message)
    targets = stage.get("stagedTargets") or []
    target = targets[0] if targets and isinstance(targets[0], dict) else {}
    upload_url = str(target.get("url") or "")
    resource_url = str(target.get("resourceUrl") or "")
    parameters = target.get("parameters") or []
    if not upload_url or not resource_url or not isinstance(parameters, list):
        raise RuntimeError("Shopify did not return an upload address.")
    before = set(product_media_tail(product_id))
    post_staged_file(upload_url, parameters, filename, content, "image/jpeg")
    attached = shopify_graphql(
        ATTACH_EDIT_MUTATION,
        {
            "product": {"id": product_id},
            "media": [
                {
                    "alt": alt,
                    "mediaContentType": "IMAGE",
                    "originalSource": resource_url,
                }
            ],
        },
    )
    update = attached.get("productUpdate") or {}
    message = shopify_user_message(update.get("userErrors"))
    if message:
        raise RuntimeError(message)
    if not (update.get("product") or {}).get("id"):
        raise RuntimeError("Shopify did not attach the photo.")
    fresh = ""
    for _attempt in range(5):
        after = product_media_tail(product_id)
        added = [media_id for media_id in after if media_id not in before]
        if added:
            fresh = added[0]
            break
        time.sleep(0.4)
    if not fresh:
        mark_edit(shot_id, shopifyStatus="uploaded", shopifyNote="On Shopify. It could not be moved to the front.")
        return
    try:
        move_media_to_front(product_id, fresh)
    except RuntimeError as err:
        mark_edit(shot_id, shopifyStatus="uploaded", shopifyNote=f"On Shopify. It stayed at the end. {err}")
        return
    mark_edit(shot_id, shopifyStatus="uploaded", shopifyNote="")

def mark_edit(shot_id: str, **fields) -> None:
    with _edit_lock:
        edits = load_edits()
        item = edits.get(shot_id)
        if not item:
            return
        item.update(fields)
        edits[shot_id] = item
        save_edits(edits)

def run_edit(shot_id: str) -> None:
    import base64

    key = openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter key is empty. Add it to .env")
    path, filename = edit_display_name(shot_id)
    with _edit_lock:
        edits = load_edits()
        current = edits.get(shot_id) or {}
        source = edit_disk(current, edits) if current.get("fixFromEdit") else None
    if source is not None and source.is_file():
        blob = edit_input_jpeg(source, None)
    else:
        blob = edit_input_jpeg(path, shot_crop(shot_id))
    data_url = "data:image/jpeg;base64," + base64.b64encode(blob).decode()
    model = str(current.get("model") or EDIT_MODEL)
    payload = {
        "model": model,
        "prompt": resolve_edit_prompt(shot_id),
        "input_references": [
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
    }
    if model.startswith("openai/"):
        payload["aspect_ratio"] = "auto"
        payload["background"] = "opaque"
        payload["quality"] = "auto"
    else:
        payload["resolution"] = "2K"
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
        raise RuntimeError("The model returned an empty image.")
    if not edit_exists(shot_id):
        return
    written = write_named_edit(shot_id, filename, force_white_background(image))
    if not edit_exists(shot_id):
        if written.is_file():
            written.unlink()
        return
    mark_edit(shot_id, status="done", note="", filename=Path(filename).name, fixFromEdit=False, usedOriginal=False)

def edit_worker() -> None:
    with _edit_lock:
        edits = load_edits()
        changed = False
        for item in edits.values():
            note = item.get("note") or ""
            if item.get("status") == "editing" or (item.get("status") == "failed" and "chat/completions" in note):
                item["status"] = "queued"
                item["note"] = ""
                changed = True
        if changed:
            save_edits(edits)
    while True:
        shot_id = ""
        with _edit_lock:
            edits = load_edits()
            for item in edits.values():
                if item.get("status") == "queued":
                    shot_id = str(item.get("id") or "")
                    item["status"] = "editing"
                    item["note"] = ""
                    break
            if shot_id:
                save_edits(edits)
        if not shot_id:
            time.sleep(1.2)
            continue
        try:
            run_edit(shot_id)
        except Exception as err:
            if edit_exists(shot_id):
                mark_edit(shot_id, status="failed", note=str(err)[:240])
