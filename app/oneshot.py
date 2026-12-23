"""Filter the photo library, read each checked photo, then edit it."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .classify import answer_text, message_text, openrouter_chat, parse_json_object, provider_error
from .config import DATA, PORT
from .editorial import _catalog, editorial_file
from .edits import edit_input_jpeg
from .http_util import openrouter_key
from .products import sized
from .retouch import (
    ANALYSIS_FALLBACK,
    ANALYSIS_MODEL,
    ANALYSIS_PROMPT,
    MAX_RETRIES,
    QC_MODEL,
    QC_PROMPT,
    add_cost,
    apply_deterministic,
    apply_fidelity_gate,
    blank_qc,
    build_edit_prompt,
    export_pair,
    generative_needed,
    normalize_settings,
    pipeline_public,
    render_editor,
    review_status,
    route_editors,
    settings_key,
    validate_plan,
    validate_qc,
)
from .shopify import shopify_graphql
from .config import CATALOG_TAG
from .state import _lock
from .studio import studio_fetch_image, studio_jpeg

ONESHOT_DIR = DATA / "oneshot"
FACET_PATH = DATA / "oneshot-facets.json"
INDEX_PATH = ONESHOT_DIR / "index.json"
FACET_TTL = 900

FACET_QUERY = """
query CatalogFacets($cursor: String, $filter: String) {
  products(first: 40, after: $cursor, query: $filter) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        title
        vendor
        productType
        tags
        media(first: 50) {
          nodes {
            mediaContentType
            ... on MediaImage { image { url altText } }
          }
        }
      }
    }
  }
}
"""

_facets_cache: dict = {"at": 0.0, "rows": {}}


def _read_facets() -> dict:
    if not FACET_PATH.is_file():
        return {}
    try:
        data = json.loads(FACET_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    rows = data.get("rows") if isinstance(data, dict) else None
    return rows if isinstance(rows, dict) else {}


def _facets_ready(rows: dict) -> bool:
    if not rows:
        return False
    sample = next(iter(rows.values()))
    return isinstance(sample, dict) and isinstance(sample.get("images"), list)


def _product_images(node: dict) -> list[dict]:
    images = []
    for media in ((node.get("media") or {}).get("nodes") or []):
        if not isinstance(media, dict):
            continue
        if media.get("mediaContentType") not in (None, "", "IMAGE"):
            continue
        image = media.get("image") or {}
        url = str(image.get("url") or "")
        if not url.startswith("https://"):
            continue
        images.append({"url": url, "alt": str(image.get("altText") or "").strip()})
    return images


def _pull_facets() -> dict:
    cursor = None
    found: dict[str, dict] = {}
    while True:
        data = shopify_graphql(FACET_QUERY, {"cursor": cursor, "filter": "tag:" + json.dumps(CATALOG_TAG) if CATALOG_TAG else None})
        page = data["products"]
        for edge in page["edges"]:
            node = edge["node"]
            tags = [str(tag) for tag in (node.get("tags") or []) if str(tag).strip() and str(tag).strip().lower() != CATALOG_TAG.lower()]
            found[str(node["id"])] = {
                "title": str(node.get("title") or "").strip(),
                "vendor": str(node.get("vendor") or "").strip(),
                "productType": str(node.get("productType") or "").strip(),
                "tags": tags,
                "images": _product_images(node),
            }
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    DATA.mkdir(exist_ok=True)
    FACET_PATH.write_text(json.dumps({"savedAt": time.time(), "rows": found}))
    return found


def product_facets(force: bool = False) -> dict:
    now = time.time()
    with _lock:
        cached = _facets_cache["rows"]
        if cached and not force and _facets_ready(cached) and now - float(_facets_cache["at"]) < FACET_TTL:
            return cached
        if not force and FACET_PATH.is_file() and now - FACET_PATH.stat().st_mtime < FACET_TTL:
            rows = _read_facets()
            if _facets_ready(rows):
                _facets_cache["at"] = now
                _facets_cache["rows"] = rows
                return rows
    try:
        rows = _pull_facets()
    except Exception:
        rows = _read_facets()
    with _lock:
        if rows:
            _facets_cache["at"] = time.time()
            _facets_cache["rows"] = rows
        return rows or _facets_cache["rows"] or {}


def _counts(rows: list[dict], key: str) -> list[dict]:
    counts: dict[str, int] = {}
    for row in rows:
        value = row.get(key)
        values = value if isinstance(value, list) else [value]
        for item in values:
            text = str(item or "").strip()
            if text:
                counts[text] = counts.get(text, 0) + 1
    return [{"name": name, "count": count} for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0].lower()))]


def shopify_library_rows(facets: dict) -> list[dict]:
    """Every Shopify product image, in gallery order."""
    rows = []
    for product_id, product in facets.items():
        if not str(product_id).startswith("gid://shopify/Product/"):
            continue
        numeric = str(product_id).rsplit("/", 1)[-1]
        if not numeric.isdigit() or not isinstance(product, dict):
            continue
        title = str(product.get("title") or "").strip()
        vendor = str(product.get("vendor") or "").strip() or "Unknown"
        product_type = str(product.get("productType") or "").strip() or "Unspecified"
        tags = [str(tag) for tag in (product.get("tags") or []) if str(tag).strip()]
        images = product.get("images") if isinstance(product.get("images"), list) else []
        for index, image in enumerate(images):
            if not isinstance(image, dict):
                continue
            url = str(image.get("url") or "")
            if not url.startswith("https://"):
                continue
            alt = str(image.get("alt") or "").strip()
            rows.append({
                "kind": "shopify",
                "id": f"{numeric}-{index}",
                "name": alt or f"Photo {index + 1}",
                "title": title,
                "vendor": vendor,
                "productType": product_type,
                "tags": tags,
                "keywords": ["Shopify"],
                "rating": None,
                "thumb": sized(url, 640),
                "url": url,
            })
    return rows


def oneshot_library(force: bool = False) -> dict:
    facets = product_facets(force=force)
    images = []
    for row in _catalog():
        product = facets.get(str(row.get("productId") or "")) or {}
        vendor = str(row.get("vendor") or product.get("vendor") or "").strip() or "Unknown"
        product_type = str(product.get("productType") or "").strip() or "Unspecified"
        keywords = [str(word) for word in (row.get("keywords") or []) if str(word).strip()]
        images.append({
            "kind": row.get("kind") or "photo",
            "id": row.get("id") or "",
            "name": row.get("name") or "",
            "title": row.get("title") or "",
            "vendor": vendor,
            "productType": product_type,
            "tags": list(product.get("tags") or []),
            "keywords": keywords,
            "rating": row.get("rating") if row.get("rating") == 5 else None,
            "thumb": row.get("thumb") or "",
            "url": row.get("url") or "",
        })
    images.extend(shopify_library_rows(facets))
    images.sort(key=lambda row: (row["vendor"].lower(), row["title"].lower(), row["name"].lower()))
    photo_rows = []
    for row in images:
        words = list(row["keywords"])
        if row["rating"] == 5:
            words.append("5 stars")
        photo_rows.append({"keywords": words})
    return {
        "images": images,
        "vendors": _counts(images, "vendor"),
        "productTypes": _counts(images, "productType"),
        "tags": _counts(images, "tags"),
        "photoTags": _counts(photo_rows, "keywords"),
        "pipeline": pipeline_public(),
        "runs": oneshot_saved(),
    }


def oneshot_saved() -> list[dict]:
    """Finished edits, newest first. A reload of the page reads these back."""
    if not ONESHOT_DIR.is_dir():
        return []
    found = []
    for path in ONESHOT_DIR.glob("*.json"):
        if not re.fullmatch(r"[a-f0-9]{16}\.json", path.name):
            continue
        if not path.with_suffix(".jpg").is_file():
            continue
        try:
            record = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        run = record.get("run") if isinstance(record, dict) else None
        if not isinstance(run, dict) or not run.get("url"):
            continue
        saved = dict(run)
        saved["status"] = str(record.get("status") or saved.get("status") or "")
        found.append((path.stat().st_mtime, saved))
    found.sort(key=lambda item: item[0], reverse=True)
    return [run for _mtime, run in found]


def oneshot_file(run_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{16}", run_id or ""):
        raise ValueError("That edit is missing.")
    path = (ONESHOT_DIR / f"{run_id}.jpg").resolve()
    if ONESHOT_DIR.resolve() not in path.parents:
        raise ValueError("That edit is missing.")
    if not path.is_file():
        raise ValueError("That edit is missing.")
    return path


def oneshot_master(run_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{16}", run_id or ""):
        raise ValueError("That edit is missing.")
    path = (ONESHOT_DIR / f"{run_id}.tif").resolve()
    if ONESHOT_DIR.resolve() not in path.parents or not path.is_file():
        raise ValueError("That master is missing.")
    return path


def _load_index() -> dict:
    if not INDEX_PATH.is_file():
        return {}
    try:
        data = json.loads(INDEX_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _cached_run(key: str) -> dict | None:
    run_id = str(_load_index().get(key) or "")
    record_path = ONESHOT_DIR / f"{run_id}.json"
    image_path = ONESHOT_DIR / f"{run_id}.jpg"
    if not run_id or not record_path.is_file() or not image_path.is_file():
        return None
    try:
        record = json.loads(record_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    run = record.get("run") if isinstance(record, dict) else None
    if not isinstance(run, dict):
        return None
    saved = dict(run)
    saved["cached"] = True
    return saved


def _store_run(key: str, run_id: str, record: dict) -> None:
    ONESHOT_DIR.mkdir(parents=True, exist_ok=True)
    (ONESHOT_DIR / f"{run_id}.json").write_text(json.dumps(record))
    with _lock:
        index = _load_index()
        index[key] = run_id
        INDEX_PATH.write_text(json.dumps(index))


def oneshot_decide(run_id: str, decision: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{16}", run_id or ""):
        raise ValueError("That edit is missing.")
    choice = str(decision or "").strip().lower()
    if choice not in {"approve", "reject"}:
        raise ValueError("Choose approve or reject.")
    path = ONESHOT_DIR / f"{run_id}.json"
    if not path.is_file():
        raise ValueError("That edit is missing.")
    try:
        record = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as err:
        raise ValueError("That edit is missing.") from err
    if not isinstance(record, dict) or not isinstance(record.get("run"), dict):
        raise ValueError("That edit is missing.")
    status = "approved" if choice == "approve" else "rejected"
    record["status"] = status
    record["human"] = choice
    record["run"]["status"] = status
    path.write_text(json.dumps(record))
    return {"id": run_id, "status": status}


def _shopify_source(image_id: str) -> dict:
    match = re.fullmatch(r"(\d+)-(\d+)", image_id or "")
    if not match:
        raise ValueError("That photo is missing.")
    product_id = f"gid://shopify/Product/{match.group(1)}"
    index = int(match.group(2))
    product = product_facets().get(product_id) or {}
    images = product.get("images") if isinstance(product.get("images"), list) else []
    image = images[index] if 0 <= index < len(images) and isinstance(images[index], dict) else {}
    url = str(image.get("url") or "")
    if not url.startswith("https://"):
        raise ValueError("That photo is missing.")
    title = str(product.get("title") or "").strip()
    alt = str(image.get("alt") or "").strip()
    return {
        "name": alt or f"Photo {index + 1}",
        "title": title,
        "vendor": str(product.get("vendor") or "").strip(),
        "thumb": sized(url, 640),
        "url": url,
    }


def _read_photo(kind: str, image_id: str) -> tuple[bytes, dict]:
    if kind == "oneshot":
        if not re.fullmatch(r"[a-f0-9]{16}", image_id or ""):
            raise ValueError("That photo is missing.")
        path = ONESHOT_DIR / f"{image_id}.jpg"
        if not path.is_file():
            raise ValueError("That photo is missing.")
        blob = path.read_bytes()
        if len(blob) < 500:
            raise ValueError("That photo could not be read.")
        return blob, {"name": "Finished catalog frame"}
    if kind == "shopify":
        source = _shopify_source(image_id)
        blob = studio_fetch_image(source["url"])
        if len(blob) < 500:
            raise ValueError("That photo could not be read.")
        return blob, source
    path = editorial_file(kind, image_id)
    blob = edit_input_jpeg(path, None)
    if len(blob) < 1000:
        raise ValueError("That photo could not be read.")
    source = next((row for row in _catalog() if row.get("kind") == kind and row.get("id") == image_id), {})
    return blob, source


def _vision_payload(model_id: str, system: str, text: str, blobs: list[bytes]) -> dict:
    content: list[dict] = [{"type": "text", "text": text}]
    for blob in blobs:
        preview = studio_jpeg(blob, 1024)
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(preview).decode()}})
    return {
        "model": model_id,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        "max_tokens": 4000,
        "temperature": 0,
        "reasoning": {"effort": "low"},
    }


def _delta_text(event: dict) -> str:
    choices = event.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return ""
    delta = choices[0].get("delta") or choices[0].get("message") or {}
    if not isinstance(delta, dict):
        return ""
    content = delta.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                parts.append(str(part.get("text") or part.get("content") or ""))
        return "".join(parts)
    reasoning = delta.get("reasoning")
    return reasoning if isinstance(reasoning, str) else ""


class _NoStream(Exception):
    pass


def _stream_pieces(key: str, payload: dict, usage: list):
    body = dict(payload)
    body["stream"] = True
    request = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "HTTP-Referer": f"http://127.0.0.1:{PORT}",
            "X-Title": "Tether Studio",
        },
    )
    try:
        response = urllib.request.urlopen(request, timeout=120)
    except urllib.error.HTTPError:
        raise _NoStream()
    content_type = (response.headers.get("Content-Type") or "").lower()
    if "text/event-stream" not in content_type:
        response.close()
        raise _NoStream()
    try:
        for raw in response:
            line = raw.decode(errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                event = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(event.get("usage"), dict):
                usage.append(event["usage"])
            piece = _delta_text(event)
            if piece:
                yield piece
    finally:
        response.close()


def _blocking_text(key: str, payload: dict) -> tuple[str, dict]:
    status, body, _elapsed = openrouter_chat(key, payload, timeout=120)
    if status == 400:
        payload.pop("modalities", None)
        payload.pop("temperature", None)
        payload.pop("reasoning", None)
        status, body, _elapsed = openrouter_chat(key, payload, timeout=120)
    if status != 200 or not isinstance(body, dict) or not body.get("choices"):
        raise RuntimeError(provider_error(body if isinstance(body, dict) else {}, status))
    message = body["choices"][0].get("message") or {}
    text = message_text(message).strip() or answer_text(message).strip()
    if not text:
        raise RuntimeError("The text model returned no description.")
    spent = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    return text, spent


def _text_pieces(payload: dict, usage: list):
    key = openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter key is empty. Add it to .env")
    try:
        yield from _stream_pieces(key, payload, usage)
    except _NoStream:
        text, spent = _blocking_text(key, payload)
        if spent:
            usage.append(spent)
        yield text


def _checked_photo(kind: str, image_id: str) -> tuple[str, str]:
    kind = str(kind or "").strip()
    image_id = str(image_id or "").strip()
    if kind == "shopify" and re.fullmatch(r"\d+-\d+", image_id):
        return kind, image_id
    if kind not in {"edit", "photo", "tether", "made"} or not image_id:
        raise ValueError("Choose a photo.")
    return kind, image_id


def _read_plan(settings: dict, blob: bytes, reference: bytes = b""):
    """Yield text events, then return the plan and cost usages."""
    note = f"\n\nStudio notes:\n{settings['notes']}" if settings["notes"] else ""
    blobs = [blob]
    ask = "Analyze this photograph." + note
    if settings.get("catalog"):
        ask += (
            "\n\nCatalog consistency is required. Fit the model's posture, pose, and facial expression, "
            "and remove accessories that are not the garment: glasses, sunglasses, jewelry, watches, hats, scarves, and bags. "
            "Put each of those in recommended_edits. Do not protect the pose, the expression, or those accessories."
        )
    if reference:
        blobs.append(reference)
        ask += (
            "\n\nThe second image is the finished catalog frame. "
            "Fit this photograph's posture, pose, and facial expression to that frame, and keep this camera angle."
        )
    payload = _vision_payload(ANALYSIS_MODEL, ANALYSIS_PROMPT, ask, blobs)
    usage: list[dict] = []
    parts: list[str] = []
    for piece in _text_pieces(payload, usage):
        parts.append(piece)
        yield {"step": "text", "text": piece}
    text = "".join(parts)
    try:
        plan = validate_plan(parse_json_object(text))
        return plan, usage
    except ValueError:
        pass
    retry = _vision_payload(
        ANALYSIS_FALLBACK,
        ANALYSIS_PROMPT,
        "The last reply was not valid JSON. Return only the JSON object.\n\n" + text[:1500],
        blobs,
    )
    fallback, spent = _blocking_text(openrouter_key(), retry)
    if spent:
        usage.append(spent)
    yield {"step": "text", "text": fallback}
    plan = validate_plan(parse_json_object(fallback))
    return plan, usage


def _inspect(source: bytes, edited: bytes, notes: str = "", catalog: bool = False) -> tuple[dict, dict]:
    asked = " ".join(str(notes or "").split())
    instruction = "Image A is the original. Image B is the retouch."
    if asked:
        instruction += (
            f"\n\nThe studio required this change: {asked}\n"
            "That change is intentional. Do not reject Image B for making it. "
            "Reject Image B when that change is missing."
        )
    if catalog:
        instruction += (
            "\n\nCatalog consistency asked for a fitted posture, pose, and facial expression, and for accessories to come off. "
            "A changed pose, a changed expression, and a removed pair of glasses, jewelry, a watch, a hat, or a bag are intentional. "
            "Do not reject Image B for those changes. "
            "Reject Image B when the posture, pose, or expression were left as photographed, or when one of those accessories remains."
        )
    payload = _vision_payload(QC_MODEL, QC_PROMPT, instruction, [source, edited])
    try:
        text, spent = _blocking_text(openrouter_key(), payload)
        return validate_qc(parse_json_object(text)), spent
    except (RuntimeError, ValueError):
        payload["model"] = ANALYSIS_FALLBACK
        text, spent = _blocking_text(openrouter_key(), payload)
        try:
            return validate_qc(parse_json_object(text)), spent
        except ValueError:
            report = blank_qc()
            report["passed"] = False
            report["recommendation"] = "manual_review"
            report["issues"] = ["The fidelity check did not return a usable report."]
            return report, spent


def oneshot_stream(kind: str, image_id: str, settings: dict | None = None):
    """Yield the read, the plan, any correction, the edit, and the fidelity check."""
    chosen = normalize_settings(settings)
    kind, image_id = _checked_photo(kind, image_id)
    yield {"step": "read"}
    try:
        blob, source = _read_photo(kind, image_id)
        digest = hashlib.sha256(blob).hexdigest()
        key = settings_key(digest, chosen)
        if not chosen["force"]:
            cached = _cached_run(key)
            if cached:
                yield {"step": "done", "run": cached}
                return
        reference = b""
        same_photo = chosen["referenceKind"] == kind and chosen["referenceId"] == image_id
        if chosen["catalog"] and chosen["referenceId"] and not same_photo:
            try:
                reference, _ref_source = _read_photo(chosen["referenceKind"], chosen["referenceId"])
            except (ValueError, RuntimeError):
                reference = b""
        yield {"step": "analyze"}
        plan = None
        usages: list[dict] = []
        holder = _read_plan(chosen, blob, reference)
        while True:
            try:
                event = next(holder)
            except StopIteration as stop:
                plan, usages = stop.value
                break
            yield event
        if plan is None:
            raise RuntimeError("The read did not return a plan.")
        yield {"step": "plan", "plan": plan}
        corrected, operations = apply_deterministic(blob, plan, chosen)
        yield {"step": "correct", "applied": operations}
        edited = corrected
        editor_used = ""
        report = blank_qc()
        if generative_needed(plan, chosen):
            prompt = build_edit_prompt(plan, chosen, reference=bool(reference))
            sources = [corrected, reference] if reference else [corrected]
            last_error = ""
            for model in route_editors(chosen["editor"]):
                yield {"step": "edit", "model": model}
                try:
                    edited, spent = render_editor(model, prompt, sources)
                    if spent:
                        usages.append(spent)
                    editor_used = model
                    last_error = ""
                    break
                except RuntimeError as err:
                    last_error = str(err).strip() or "The editor failed."
            if not editor_used:
                raise RuntimeError(last_error or "The editor failed.")
            for attempt in range(MAX_RETRIES + 1):
                yield {"step": "qc"}
                report, spent = _inspect(blob, edited, chosen["notes"], catalog=bool(chosen["catalog"]))
                if spent:
                    usages.append(spent)
                report = apply_fidelity_gate(report, chosen, blob, edited)
                if report["recommendation"] != "reject" or attempt == MAX_RETRIES:
                    break
                yield {"step": "edit", "model": editor_used, "retry": attempt + 1}
                retry_prompt = build_edit_prompt(
                    plan,
                    chosen,
                    reference=bool(reference),
                    rejection="; ".join(report.get("issues") or []) or "The edit changed the product.",
                )
                try:
                    edited, spent = render_editor(editor_used, retry_prompt, sources)
                    if spent:
                        usages.append(spent)
                except RuntimeError:
                    break
        elif operations:
            yield {"step": "qc"}
            report, spent = _inspect(blob, edited, chosen["notes"], catalog=bool(chosen["catalog"]))
            if spent:
                usages.append(spent)
            report = apply_fidelity_gate(report, chosen, blob, edited)
        else:
            report = apply_fidelity_gate(report, chosen, blob, edited)
        status = review_status(plan, report)
        web, master = export_pair(edited)
        run_id = uuid.uuid4().hex[:16]
        ONESHOT_DIR.mkdir(parents=True, exist_ok=True)
        (ONESHOT_DIR / f"{run_id}.jpg").write_bytes(web)
        if master:
            (ONESHOT_DIR / f"{run_id}.tif").write_bytes(master)
        cost = None
        for spent in usages:
            cost = add_cost(cost, spent)
        edits = plan["recommended_edits"]
        run = {
            "id": run_id,
            "kind": kind,
            "sourceId": image_id,
            "name": source.get("name") or "",
            "title": source.get("title") or "",
            "vendor": source.get("vendor") or "",
            "plan": plan,
            "qc": report,
            "status": status,
            "editor": editor_used,
            "analysisModel": ANALYSIS_MODEL,
            "corrections": operations,
            "cost": cost,
            "description": "; ".join(edits) or ("No retouch needed." if not plan["needs_editing"] else "Tone corrected."),
            "instruction": "; ".join(edits),
            "model": editor_used or ANALYSIS_MODEL,
            "url": f"/oneshot-file/{run_id}",
            "master": f"/oneshot-master/{run_id}" if master else "",
            "thumb": source.get("thumb") or source.get("url") or "",
            "cached": False,
        }
        _store_run(key, run_id, {"status": status, "sourceSha": digest, "settings": chosen, "run": run})
        yield {"step": "done", "run": run}
    except Exception as err:
        message = str(err).strip() or "The edit failed."
        yield {"step": "error", "error": message}


def oneshot_run(kind: str, image_id: str, requirements: str = "", model_id: str = "", settings: dict | None = None) -> dict:
    body = dict(settings or {})
    if requirements and "prompt" not in body and "notes" not in body:
        body["prompt"] = requirements
    if model_id and "editor" not in body and "model" not in body:
        body["editor"] = model_id
    result = None
    error = ""
    for event in oneshot_stream(kind, image_id, body):
        if event.get("step") == "done":
            result = event.get("run")
        elif event.get("step") == "error":
            error = str(event.get("error") or "The edit failed.")
    if error and result is None:
        raise RuntimeError(error)
    if not isinstance(result, dict):
        raise RuntimeError("The edit did not finish.")
    return result
