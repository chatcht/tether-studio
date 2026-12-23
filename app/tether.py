"""Live tether shots, barcodes, and the current series."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .camera import _tether_status
from .classify import message_text, openrouter_chat, parse_json_object, provider_error
from .config import (
    IMAGE_TYPES,
    LABEL_MODEL,
    RAW_TYPES,
    TETHER_DIR,
    TETHER_HIDDEN,
    TETHER_INBOX,
    TETHER_MAP,
    TETHER_NAMED,
    TETHER_REFERENCE,
)
from .http_util import openrouter_key
from .photos import (
    clean_crop,
    clean_filename_part,
    clean_tag,
    compact_code,
    crop_box,
    edit_distance,
    frame_bytes,
    move_with_sidecar,
    same_name,
    shot_keywords,
    sidecar_for,
    unique_named_path,
    xml_text,
)
from .shopify import shopify_graphql
from .state import _lock

def load_tether_map() -> dict:
    if not TETHER_MAP.is_file():
        return {}
    for _attempt in range(3):
        try:
            data = json.loads(TETHER_MAP.read_text())
        except json.JSONDecodeError:
            time.sleep(0.02)
            continue
        except OSError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}

def write_tether_map(shots: dict) -> None:
    TETHER_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TETHER_MAP.with_name(TETHER_MAP.name + ".tmp")
    tmp.write_text(json.dumps(shots, indent=2))
    tmp.replace(TETHER_MAP)

def tether_file(shot: dict) -> Path | None:
    rel = shot.get("file") or ""
    path = (TETHER_DIR / rel).resolve()
    try:
        path.relative_to(TETHER_DIR.resolve())
    except ValueError:
        return None
    return path if path.is_file() else None

def load_hidden_shots() -> set[str]:
    if not TETHER_HIDDEN.is_file():
        return set()
    data = json.loads(TETHER_HIDDEN.read_text())
    return {str(item) for item in data} if isinstance(data, list) else set()

def hide_tether_shot(shot_id: str) -> None:
    """Drop a frame from the page. The file stays on disk and on the camera card."""
    with _lock:
        shots = load_tether_map()
        shot = shots.get(shot_id)
        if not shot:
            raise ValueError("That photo is not on the tether.")
        hidden = load_hidden_shots()
        if shot.get("file"):
            hidden.add(str(shot["file"]))
        shots.pop(shot_id, None)
        TETHER_DIR.mkdir(parents=True, exist_ok=True)
        TETHER_HIDDEN.write_text(json.dumps(sorted(hidden), indent=2))
        write_tether_map(shots)
        release_removed_series(shots)

def scan_tether_inbox() -> dict:
    TETHER_INBOX.mkdir(parents=True, exist_ok=True)
    TETHER_NAMED.mkdir(parents=True, exist_ok=True)
    with _lock:
        shots = load_tether_map()
        hidden = load_hidden_shots()
        known = {row.get("file") for row in shots.values()} | hidden
        for folder in (TETHER_INBOX, TETHER_NAMED):
            for path in folder.iterdir():
                if not path.is_file() or path.name.startswith("."):
                    continue
                if path.suffix.lower() not in IMAGE_TYPES and path.suffix.lower() not in RAW_TYPES:
                    continue
                if path.stat().st_size < 32:
                    continue
                rel = path.relative_to(TETHER_DIR).as_posix()
                if rel in known:
                    continue
                shot_id = uuid.uuid4().hex[:12]
                shots[shot_id] = {
                    "id": shot_id,
                    "file": rel,
                    "originalName": path.name,
                    "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(path.stat().st_mtime)),
                    "productId": None,
                    "vendor": None,
                    "title": None,
                    "sku": None,
                    "filename": None,
                }
                known.add(rel)
        write_tether_map(shots)
        return shots

def assign_tether_shot(shot_id: str, product_id: str, sku: str, stem_prefix: str = "") -> dict:
    data = shopify_graphql(
        """
        query One($id: ID!) {
          product(id: $id) {
            id
            title
            vendor
            variants(first: 50) { nodes { sku title } }
          }
        }
        """,
        {"id": product_id},
    )
    product = data.get("product")
    if not product:
        raise ValueError("That product is not in Shopify.")
    variants = product.get("variants", {}).get("nodes") or []
    wanted = (sku or "").strip()
    match = next((v for v in variants if (v.get("sku") or "").strip() == wanted), None) if wanted else None
    if match is None:
        with_sku = [v for v in variants if (v.get("sku") or "").strip()]
        if len(with_sku) == 1 and not wanted:
            match = with_sku[0]
        elif wanted:
            raise ValueError("That SKU is not on this product.")
        else:
            raise ValueError("Pick the SKU for this photo.")
    sku_value = (match.get("sku") or "").strip() or "nosku"
    vendor = product.get("vendor") or "Unknown"
    title = product.get("title") or "Untitled"
    parts = [clean_filename_part(part) for part in (vendor, title, sku_value)]
    if stem_prefix:
        parts.insert(0, clean_filename_part(stem_prefix))
    stem = "-".join(parts)
    with _lock:
        shots = load_tether_map()
        shot = shots.get(shot_id)
        if not shot:
            raise ValueError("That photo is not on the tether.")
        source = tether_file(shot)
        if source is None:
            raise ValueError("The photo file is missing.")
        suffix = source.suffix.lower() or ".jpg"
        dest = TETHER_NAMED / f"{stem}{suffix}"
        if source.resolve() != dest.resolve():
            dest = unique_named_path(stem, suffix)
            move_with_sidecar(source, dest)
        shot.update(
            {
                "file": dest.relative_to(TETHER_DIR).as_posix(),
                "productId": product["id"],
                "vendor": vendor,
                "title": title,
                "sku": sku_value,
                "filename": dest.name,
            }
        )
        shots[shot_id] = shot
        write_tether_map(shots)
        return shot

LABEL_PROMPT = """This frame is from a fashion studio tether.

Decide whether it is a product label or a product photograph.
A label is a hangtag, sticker, barcode label, or printed card whose job is to identify the item. It shows some of: SKU, title, vendor, barcode.
A product photograph is the garment or accessory itself, on a person, a mannequin, a hanger, or a flat lay.

Reply with JSON only, no markdown:
{"kind":"label" or "product","vendor":"","title":"","sku":"","barcode":""}

When kind is product, leave the other fields empty.
When kind is label, copy the printed vendor, title, SKU, and barcode digits exactly. Leave a field empty if it is not printed.
"""

def load_reference() -> dict | None:
    if not TETHER_REFERENCE.is_file():
        return None
    data = json.loads(TETHER_REFERENCE.read_text())
    return data if isinstance(data, dict) and data.get("vendor") else None

def save_reference(reference: dict) -> None:
    TETHER_DIR.mkdir(parents=True, exist_ok=True)
    TETHER_REFERENCE.write_text(json.dumps(reference, indent=2))

def release_removed_series(shots: dict) -> None:
    """A series belongs to the label frame still on the page. Removing that frame ends it."""
    reference = load_reference()
    if not reference:
        return
    label_id = str(reference.get("labelShotId") or "")
    if len(label_id) != 12 or label_id in shots:
        return
    TETHER_REFERENCE.unlink(missing_ok=True)

def mark_shot(shot_id: str, **fields) -> dict | None:
    with _lock:
        shots = load_tether_map()
        shot = shots.get(shot_id)
        if not shot:
            return None
        shot.update(fields)
        shots[shot_id] = shot
        write_tether_map(shots)
        return dict(shot)

def read_frame(path: Path) -> dict:
    blob, mime = frame_bytes(path)
    return read_frame_blob(blob, mime)

def read_frame_blob(blob: bytes, mime: str) -> dict:
    import base64

    key = openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter key is empty, so the label cannot be read.")
    data_url = f"data:{mime};base64,{base64.b64encode(blob).decode()}"
    payload = {
        "model": LABEL_MODEL,
        "temperature": 0,
        "max_tokens": 400,
        "reasoning": {"enabled": False},
        "modalities": ["text"],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": LABEL_PROMPT},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
    }
    status, body = 0, {}
    for attempt in range(3):
        if attempt:
            time.sleep(4 * attempt)
        status, body, _elapsed = openrouter_chat(key, payload)
        if status == 400 and "modalities" in payload:
            payload.pop("modalities", None)
            status, body, _elapsed = openrouter_chat(key, payload)
        if status != 429:
            break
    if status != 200 or not body.get("choices"):
        raise RuntimeError(provider_error(body, status))
    text = message_text(body["choices"][0].get("message") or {}).strip()
    parsed = parse_json_object(text) or {}
    kind = str(parsed.get("kind") or "").strip().lower()
    if kind not in {"label", "product"}:
        kind = "label" if any(parsed.get(field) for field in ("sku", "barcode", "title")) else "product"
    return {
        "kind": kind,
        "vendor": str(parsed.get("vendor") or "").strip(),
        "title": str(parsed.get("title") or "").strip(),
        "sku": str(parsed.get("sku") or "").strip(),
        "barcode": str(parsed.get("barcode") or "").strip(),
    }

def variant_score(vendor: str, title: str, sku: str, barcode: str, node: dict, variant: dict) -> int | None:
    """Lower is closer. None means this variant is not the label."""
    read_sku = compact_code(sku)
    read_barcode = compact_code(barcode)
    actual_sku = compact_code(variant.get("sku") or "")
    actual_barcode = compact_code(variant.get("barcode") or "")
    if not actual_sku and not actual_barcode:
        return None
    if read_sku and actual_sku == read_sku:
        return 0
    if read_barcode and actual_barcode == read_barcode:
        return 0
    if not same_name(title, node.get("title") or ""):
        return None
    if vendor and node.get("vendor") and not same_name(vendor, node.get("vendor") or ""):
        return None
    barcode_distance = edit_distance(read_barcode, actual_barcode) if read_barcode and actual_barcode else 99
    sku_distance = edit_distance(read_sku, actual_sku) if read_sku and actual_sku else 99
    # A label photo often misreads one or two digits. The color and size tail still has to agree.
    tail = ""
    if "-" in (sku or ""):
        tail = compact_code(sku.split("-", 1)[1])
    tail_ok = bool(tail and actual_sku.endswith(tail))
    if barcode_distance <= 1 or (tail_ok and sku_distance <= 3):
        return min(barcode_distance, sku_distance) + 1
    return None

def lookup_label_product(vendor: str, title: str, sku: str, barcode: str) -> dict | None:
    queries = []
    if sku:
        queries.append(f"sku:{sku}")
        queries.append(sku)
    if barcode:
        queries.append(f"barcode:{barcode}")
        queries.append(barcode)
    if title and vendor:
        queries.append(f'vendor:"{vendor}" title:"{title}"')
        queries.append(f"{vendor} {title}")
    elif title:
        queries.append(f'title:"{title}"')
        queries.append(title)
    seen = set()
    best: tuple[int, dict] | None = None
    for query in queries:
        query = " ".join(query.split())
        if len(query) < 2 or query in seen:
            continue
        seen.add(query)
        data = shopify_graphql(
            """
            query FindLabel($q: String!) {
              products(first: 8, query: $q) {
                edges {
                  node {
                    id
                    title
                    vendor
                    variants(first: 100) { nodes { sku barcode title } }
                  }
                }
              }
            }
            """,
            {"q": query},
        )
        for edge in data["products"]["edges"]:
            node = edge["node"]
            for variant in node.get("variants", {}).get("nodes") or []:
                score = variant_score(vendor, title, sku, barcode, node, variant)
                if score is None:
                    continue
                if best is None or score < best[0]:
                    best = (
                        score,
                        {
                            "productId": node["id"],
                            "title": node["title"],
                            "vendor": node["vendor"] or vendor or "Unknown",
                            "sku": (variant.get("sku") or "").strip(),
                        },
                    )
                if score == 0:
                    return best[1]
    return best[1] if best else None

def remember_reference(shot_id: str, product: dict, read: dict) -> dict:
    reference = {
        "labelShotId": shot_id,
        "productId": product.get("productId"),
        "vendor": product.get("vendor") or read.get("vendor") or "",
        "title": product.get("title") or read.get("title") or "",
        "sku": product.get("sku") or read.get("sku") or "",
        "barcode": read.get("barcode") or "",
    }
    save_reference(reference)
    return reference

def rematch_open_labels() -> None:
    for shot in list(load_tether_map().values()):
        if shot.get("role") != "label" or shot.get("productId"):
            continue
        read = shot.get("read") or {}
        if not any(read.get(field) for field in ("sku", "barcode", "title")):
            continue
        try:
            match = lookup_label_product(read.get("vendor") or "", read.get("title") or "", read.get("sku") or "", read.get("barcode") or "")
        except Exception:
            return
        if not match:
            continue
        assign_tether_shot(shot["id"], match["productId"], match["sku"], stem_prefix="label")
        mark_shot(shot["id"], role="label", read=read, note="")
        remember_reference(shot["id"], match, read)

_barcode_lock = threading.Lock()

_BARCODE_TYPES = {"EAN-13", "EAN-8", "UPC-A", "UPC-E", "ISBN-13", "ISBN-10", "CODE-128", "CODE-39", "I2/5"}

def zbar_digits(image: Path) -> str:
    try:
        proc = subprocess.run(
            ["zbarimg", "-q", str(image)],
            capture_output=True,
            text=True,
            timeout=12,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    for line in proc.stdout.splitlines():
        if ":" not in line:
            continue
        kind, value = line.split(":", 1)
        digits = re.sub(r"\D", "", value)
        if kind.strip().upper() in _BARCODE_TYPES and 8 <= len(digits) <= 14:
            return digits
    return ""

def scan_barcode(path: Path) -> str:
    """Read a product barcode locally. An empty string means the frame has no barcode."""
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick or not shutil.which("zbarimg"):
        raise RuntimeError("Barcode tools are missing (ImageMagick and zbarimg).")
    with _barcode_lock:
        with tempfile.TemporaryDirectory(prefix="tether-studio-barcode-") as tmp:
            root = Path(tmp)
            base = root / "base.jpg"
            subprocess.run(
                [
                    magick,
                    str(path),
                    "-resize",
                    "2200x2200>",
                    "-colorspace",
                    "Gray",
                    "-normalize",
                    "-sharpen",
                    "0x1.5",
                    str(base),
                ],
                capture_output=True,
                timeout=40,
            )
            if not base.is_file():
                return ""
            found = zbar_digits(base)
            if found:
                return found
            tiles = root / "tiles"
            tiles.mkdir()
            subprocess.run(
                [
                    magick,
                    str(base),
                    "-crop",
                    "3x3@",
                    "+repage",
                    "-sharpen",
                    "0x2",
                    "-resize",
                    "200%",
                    str(tiles / "t.jpg"),
                ],
                capture_output=True,
                timeout=40,
            )
            for index in (4, 1, 3, 5, 7, 0, 2, 6, 8):
                candidate = tiles / f"t-{index}.jpg"
                if not candidate.is_file():
                    continue
                found = zbar_digits(candidate)
                if found:
                    return found
    return ""

def barcode_read(code: str) -> dict:
    return {"kind": "label", "vendor": "", "title": "", "sku": "", "barcode": code}

def advance_series() -> None:
    shots = scan_tether_inbox()
    pending = [shot for shot in shots.values() if not shot.get("barcodeChecked")]
    pending.sort(key=lambda shot: (shot.get("created") or "", shot.get("file") or "", shot.get("id") or ""))
    if not pending:
        return
    shot = pending[0]
    original = shot.get("role") or ""
    mark_shot(shot["id"], role="reading", note="Scanning the barcode.")
    path = tether_file(load_tether_map().get(shot["id"]) or shot)
    if path is None:
        mark_shot(shot["id"], role="needs-product", barcodeChecked=True, note="The photo file is missing.")
        return
    if path.suffix.lower() not in IMAGE_TYPES:
        mark_shot(shot["id"], barcodeChecked=True, role="" if original == "reading" else original, note="")
        if original in {"", "reading"}:
            apply_reference(shot["id"])
        return
    try:
        code = scan_barcode(path)
    except Exception as err:
        mark_shot(shot["id"], role="needs-product", barcodeChecked=True, note=str(err)[:240])
        return
    if code:
        adopt_label(shot["id"], barcode_read(code))
        mark_shot(shot["id"], barcodeChecked=True)
        return
    if original in {"", "reading"}:
        mark_shot(shot["id"], barcodeChecked=True, note="")
        apply_reference(shot["id"])
        return
    mark_shot(shot["id"], barcodeChecked=True, role=original, note="")

def adopt_label(shot_id: str, read: dict) -> None:
    match = None
    try:
        match = lookup_label_product(read["vendor"], read["title"], read["sku"], read["barcode"])
    except Exception as err:
        mark_shot(shot_id, role="label", read=read, note=str(err)[:240])
        return
    if not match:
        code = read.get("barcode") or ""
        note = (
            f"Barcode {code} is not on a Shopify product. Pick the product to start the series."
            if code
            else "No barcode in this frame."
        )
        mark_shot(
            shot_id,
            role="label",
            read=read,
            vendor=read["vendor"],
            title=read["title"],
            sku=read["sku"],
            note=note,
        )
        return
    assign_tether_shot(shot_id, match["productId"], match["sku"], stem_prefix="label")
    mark_shot(shot_id, role="label", read=read, note="")
    remember_reference(shot_id, match, read)

def apply_reference(shot_id: str) -> None:
    release_removed_series(load_tether_map())
    reference = load_reference()
    if not reference or not reference.get("productId"):
        mark_shot(shot_id, role="needs-product", note="Pick a product or shoot a barcode to start the series.")
        return
    assign_tether_shot(shot_id, reference["productId"], reference.get("sku") or "")
    mark_shot(shot_id, role="product", note="")

def begin_series(shot_id: str) -> None:
    """The chosen frame starts the series. Later frames of the previous series take the new product."""
    shot = load_tether_map().get(shot_id)
    if not shot or not shot.get("productId"):
        return
    previous = load_reference() or {}
    old_product = previous.get("productId") or ""
    old_sku = previous.get("sku") or ""
    remember_reference(shot_id, shot, shot.get("read") or {})
    if shot.get("role") != "label":
        mark_shot(shot_id, role="product", barcodeChecked=True, note="")
    else:
        mark_shot(shot_id, barcodeChecked=True, note="")
    ordered = sorted(
        load_tether_map().values(),
        key=lambda row: (row.get("created") or "", row.get("file") or "", row.get("id") or ""),
    )
    started = False
    for row in ordered:
        if row["id"] == shot_id:
            started = True
            continue
        if not started or row.get("role") == "label":
            if started and row.get("role") == "label":
                break
            continue
        if not row.get("barcodeChecked"):
            continue
        product_id = row.get("productId") or ""
        sku = row.get("sku") or ""
        if product_id and (product_id != old_product or sku != old_sku):
            break
        if product_id == shot.get("productId") and sku == (shot.get("sku") or ""):
            continue
        assign_tether_shot(row["id"], shot["productId"], shot.get("sku") or "")
        mark_shot(row["id"], role="product", note="")

def series_worker() -> None:
    while True:
        try:
            advance_series()
        except Exception as err:
            _tether_status["message"] = str(err)[:240]
        time.sleep(1.2)

def tether_public_shot(shot: dict) -> dict:
    path = tether_file(shot)
    suffix = path.suffix.lower() if path else ""
    return {
        "id": shot["id"],
        "created": shot.get("created"),
        "originalName": shot.get("originalName"),
        "preview": bool(suffix in IMAGE_TYPES),
        "raw": bool(suffix in RAW_TYPES),
        "url": f"/tether-file/{shot['id']}" if suffix in IMAGE_TYPES else "",
        "previewUrl": f"/tether-preview/{shot['id']}" if suffix in IMAGE_TYPES or suffix in RAW_TYPES else "",
        "productId": shot.get("productId"),
        "vendor": shot.get("vendor"),
        "title": shot.get("title"),
        "sku": shot.get("sku"),
        "filename": shot.get("filename"),
        "role": shot.get("role") or "",
        "note": shot.get("note") or "",
        "barcode": (shot.get("read") or {}).get("barcode") or "",
        "rating": shot.get("rating"),
        "label": shot.get("label") or "",
        "keywords": shot_keywords(shot),
        "crop": crop_box(shot.get("crop")) if "crop" in shot else None,
        "version": int(shot.get("version") or 0),
    }

CAPTURE_COLORS = ("Red", "Orange", "Yellow", "Green", "Blue", "Pink", "Purple")

def write_capture_xmp(path: Path, rating, color: str, keywords: list[str] | None = None) -> None:
    sidecar = sidecar_for(path)
    words = [word for word in (keywords or []) if str(word).strip()]
    if rating is None and not color and not words:
        if sidecar.is_file():
            sidecar.unlink()
        return
    rating_attr = f' xmp:Rating="{int(rating)}"' if rating is not None else ""
    label_attr = f' photoshop:Label="{xml_text(color)}"' if color else ""
    subject = ""
    if words:
        items = "\n".join(f"      <rdf:li>{xml_text(word)}</rdf:li>" for word in words)
        subject = f"\n   <dc:subject>\n    <rdf:Bag>\n{items}\n    </rdf:Bag>\n   </dc:subject>\n  "
    closer = f">{subject}</rdf:Description>" if subject else "/>"
    sidecar.write_text(
        "<?xml version=\"1.0\"?>\n"
        "<x:xmpmeta xmlns:x=\"adobe:ns:meta/\">\n"
        " <rdf:RDF xmlns:rdf=\"http://www.w3.org/1999/02/22-rdf-syntax-ns#\">\n"
        "  <rdf:Description rdf:about=\"\"\n"
        "    xmlns:xmp=\"http://ns.adobe.com/xap/1.0/\"\n"
        "    xmlns:dc=\"http://purl.org/dc/elements/1.1/\"\n"
        "    xmlns:photoshop=\"http://ns.adobe.com/photoshop/1.0/\""
        f"{rating_attr}{label_attr}{closer}\n"
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n"
    )

def rotate_tether_file(path: Path, degrees: int) -> None:
    if path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}:
        raise ValueError("Raw frames stay as shot. Turn applies to JPEG and TIFF.")
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick:
        raise ValueError("ImageMagick is not installed, so the frame cannot turn.")
    temporary = path.with_name(path.name + ".turn")
    result = subprocess.run(
        [magick, str(path), "-rotate", str(degrees), str(temporary)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not temporary.is_file():
        if temporary.exists():
            temporary.unlink()
        raise ValueError("The frame did not turn.")
    temporary.replace(path)

def mark_tether_capture(shot_id: str, body: dict) -> dict:
    shot = load_tether_map().get(shot_id)
    if not shot:
        raise ValueError("That photo is not on the tether.")
    path = tether_file(shot)
    if path is None:
        raise ValueError("The photo file is missing.")
    fields: dict = {}
    if "rating" in body:
        raw = body.get("rating")
        if raw in (None, "", 0, "0"):
            fields["rating"] = None
        else:
            number = int(raw)
            if number < 1 or number > 5:
                raise ValueError("Rating is 1 to 5.")
            fields["rating"] = number
    if "color" in body:
        color = str(body.get("color") or "").strip()
        if color and color not in CAPTURE_COLORS:
            raise ValueError("That color is not a Capture One tag.")
        fields["label"] = color
    keywords = shot_keywords(shot)
    if "tag" in body:
        tag = clean_tag(body.get("tag"))
        if tag not in keywords:
            keywords.append(tag)
        fields["keywords"] = keywords
    if "untag" in body:
        tag = clean_tag(body.get("untag"))
        keywords = [item for item in keywords if item != tag]
        fields["keywords"] = keywords
    if "crop" in body:
        fields["crop"] = clean_crop(body.get("crop"))
    if body.get("turn"):
        degrees = int(body.get("turn"))
        if degrees not in {90, -90}:
            raise ValueError("Turn is a quarter turn.")
        rotate_tether_file(path, degrees)
        fields["version"] = int(shot.get("version") or 0) + 1
    updated = mark_shot(shot_id, **fields) or shot
    write_capture_xmp(
        tether_file(updated) or path,
        updated.get("rating"),
        str(updated.get("label") or ""),
        shot_keywords(updated),
    )
    return tether_public_shot(load_tether_map().get(shot_id) or updated)
