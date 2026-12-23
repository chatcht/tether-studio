"""Paced library search.

Qwen3-VL-8B reads one page of photos at a time. An unsure read goes to the
larger Qwen3-VL model. OpenRouter Auto can read the page instead.
SigLIP2 ranks a garment phrase, and InsightFace keeps a stable id for each person.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import select
import subprocess
import threading
import time
from pathlib import Path

from .classify import message_text, openrouter_chat, parse_json_object, provider_error
from .config import DATA, ROOT
from .folder import FOLDER_SKIP, known_folder_roots, pick_folder_dialog
from .http_util import openrouter_key
from .photos import grid_preview

FIND_DIR = DATA / "find"
SOURCE_PATH = FIND_DIR / "source.json"
RECORDS_PATH = FIND_DIR / "records.json"
VECTORS_PATH = FIND_DIR / "vectors.json"
PEOPLE_PATH = FIND_DIR / "people.json"
WORKER = Path(__file__).with_name("find_worker.py")
VENV_PYTHON = ROOT / ".find-venv" / "bin" / "python"
PRIMARY = "qwen/qwen3-vl-8b-instruct"
BACKUP = "mistralai/mistral-small-3.2-24b-instruct"
LARGER = "qwen/qwen3-vl-30b-a3b-instruct"
AUTO = "openrouter/auto"
PAGE_CHOICES = (8, 12, 24, 50)
FACE_MATCH = 0.42

SHOTS = (("editorial", "Editorial"), ("ecom", "Standard ecom"))
POSES = (
    ("straight-on", "Straight on"),
    ("three-quarter", "3/4"),
    ("side", "Side"),
    ("back", "Back"),
    ("other", "Other"),
)
CROPS = (
    ("full-body", "Full body"),
    ("upper-body", "Upper body"),
    ("bottom", "Bottom"),
    ("detail", "Detail"),
)

PROMPT = """You describe one fashion photo for a search index.

Reply with JSON only, no markdown:
{
  "channel": "editorial" or "ecom" or "other",
  "pose": "straight-on" or "three-quarter" or "side" or "back" or "other",
  "crop": "full-body" or "upper-body" or "bottom" or "detail",
  "action": "standing",
  "subject": "male" or "female" or "multiple" or "none",
  "people": 0,
  "garments": [
    {"type": "jacket", "color": "black", "material": "leather", "fit": "oversized"}
  ],
  "confidence": 0.0,
  "ambiguous": false,
  "note": "one short sentence"
}

channel:
- editorial: a styled fashion story, campaign, lookbook, or location shot
- ecom: a standard catalog or store photo on a clean background
- other: a label, a screenshot, a swatch, or anything that is neither

pose is the direction of the body:
- straight-on: facing the camera
- three-quarter: turned about halfway between front and side
- side: profile
- back: facing away
- other: the direction cannot be told

crop:
- full-body: head and feet are both in frame
- upper-body: the torso, from the head through the waist
- bottom: the lower half, such as trousers, a skirt, or shoes
- detail: a close view of fabric, a collar, a hem, or a hand

action is what the person is doing, in four words or fewer, such as standing, walking, sitting, leaning, or hands in pockets. Use "" when no person is in the frame.
subject is the person wearing the clothes. none means no person.
List the visible garments, most prominent first. type is a single piece name such as jacket, knit, trouser, skirt, or shoe.
fit is oversized, regular, slim, cropped, or "".
material is leather, knit, wool, denim, cotton, silk, or "" when it is not clear.
ambiguous is true when the shot, the pose, the crop, or the main piece cannot be told from this frame.
confidence is how sure you are of the whole description, from 0 to 1.
"""

_lock = threading.Lock()
_worker_lock = threading.Lock()
_library: dict = {"at": 0.0, "rows": []}
_job = {"running": False, "done": 0, "total": 0, "current": "", "error": "", "reader": "setup"}
_worker: dict = {"proc": None, "ready": False, "log": None}


def _load(path: Path, fallback):
    if not path.is_file():
        return fallback() if callable(fallback) else fallback
    for _attempt in range(3):
        try:
            data = json.loads(path.read_text())
            return data
        except json.JSONDecodeError:
            time.sleep(0.05)
        except OSError:
            break
    return fallback() if callable(fallback) else fallback


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    tmp.replace(path)


def _records() -> dict:
    data = _load(RECORDS_PATH, dict)
    return data if isinstance(data, dict) else {}


def _vectors() -> dict:
    data = _load(VECTORS_PATH, dict)
    return data if isinstance(data, dict) else {}


def _people() -> dict:
    data = _load(PEOPLE_PATH, lambda: {"next": 1, "people": []})
    if not isinstance(data, dict):
        return {"next": 1, "people": []}
    data.setdefault("next", 1)
    if not isinstance(data.get("people"), list):
        data["people"] = []
    return data


def _saved_folder() -> str:
    data = _load(SOURCE_PATH, dict)
    if isinstance(data, dict):
        return str(data.get("path") or "").strip()
    return ""


def find_folder_info() -> dict:
    saved = _saved_folder()
    if saved:
        path = Path(saved).expanduser()
        if path.is_dir():
            return {"path": str(path.resolve()), "custom": True}
    return {"path": "", "custom": False}


def _library_roots() -> list[Path]:
    saved = _saved_folder()
    if saved:
        path = Path(saved).expanduser()
        if path.is_dir():
            return [path.resolve()]
        return []
    return known_folder_roots()


def find_choose_folder(path: str = "", pick: bool = False) -> dict:
    if pick:
        info = find_folder_info()
        start = info["path"] if info.get("custom") else str(Path.home())
        chosen = pick_folder_dialog(start)
        if not chosen:
            payload = find_library()
            payload["picked"] = False
            return payload
        path = chosen
    text = str(path or "").strip()
    if not text:
        _save(SOURCE_PATH, {"path": ""})
    else:
        resolved = Path(text).expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError("That folder is not on this machine.")
        _save(SOURCE_PATH, {"path": str(resolved)})
    _library["at"] = 0.0
    _library["rows"] = []
    payload = find_library()
    payload["picked"] = True
    return payload


def _library_rows() -> list[dict]:
    now = time.time()
    if _library["rows"] and now - float(_library["at"]) < 20:
        return _library["rows"]
    rows = []
    seen = set()
    allowed = {".jpg", ".jpeg", ".png", ".webp"}
    for root in _library_roots():
        root = root.resolve()
        for path in root.rglob("*"):
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                relative = path.resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            parts = Path(relative).parts
            if any(part.startswith(".") or part.lower() in FOLDER_SKIP for part in parts):
                continue
            if path.suffix.lower() not in allowed:
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            try:
                mtime = resolved.stat().st_mtime
            except OSError:
                continue
            image_id = hashlib.sha1(f"{root}\n{relative}".encode()).hexdigest()[:16]
            rows.append({
                "id": image_id,
                "name": resolved.name,
                "path": str(resolved),
                "root": str(root),
                "relative": relative,
                "mtime": mtime,
            })
    rows.sort(key=lambda row: (-row["mtime"], row["name"].lower(), row["id"]))
    _library["at"] = now
    _library["rows"] = rows
    return rows


def _page_size(value) -> int:
    try:
        size = int(value)
    except (TypeError, ValueError):
        size = 50
    return size if size in PAGE_CHOICES else 50


def _offset(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _job_public() -> dict:
    return {
        "running": bool(_job["running"]),
        "done": int(_job["done"]),
        "total": int(_job["total"]),
        "current": str(_job["current"] or ""),
        "error": str(_job["error"] or ""),
        "reader": "auto" if _job.get("reader") == "auto" else "setup",
    }


def _reader_choice(value) -> str:
    text = str(value or "").strip().lower()
    if text in {"auto", AUTO}:
        return "auto"
    return "setup"


def _named_product(row: dict) -> dict:
    """The product filed against this filename, when the photo lives outside the folder root."""
    from .folder import load_folder_map

    rows = load_folder_map()
    name = str(row.get("name") or "")
    record = rows.get(str(row.get("relative") or ""))
    if not isinstance(record, dict) or not record.get("productId"):
        matches = [
            item
            for key, item in rows.items()
            if isinstance(item, dict) and item.get("productId") and Path(str(key)).name == name
        ]
        record = matches[0] if len(matches) == 1 else None
    if not isinstance(record, dict) or not record.get("productId"):
        return {}
    return {
        "vendor": str(record.get("vendor") or ""),
        "title": str(record.get("title") or ""),
        "sku": str(record.get("sku") or ""),
        "productId": str(record.get("productId") or ""),
        "keywords": list(record.get("keywords") or []),
    }


def _public(row: dict, record: dict | None) -> dict:
    read = record.get("read") if isinstance(record, dict) else None
    photo = {
        "id": row["id"],
        "name": row["name"],
        "thumb": f"/find-file/{row['id']}",
        "full": f"/find-file/{row['id']}?full=1",
        "read": read if isinstance(read, dict) else None,
        "models": list(record.get("models") or []) if isinstance(record, dict) else [],
        "reader": str(record.get("reader") or "") if isinstance(record, dict) else "",
        "escalated": bool(record.get("escalated")) if isinstance(record, dict) else False,
    }
    try:
        from .editorial import editorial_for_path
        linked = editorial_for_path(row["path"])
    except Exception:
        linked = {}
    if not linked.get("productId"):
        named = _named_product(row)
        if named:
            linked = {**named, **{key: value for key, value in linked.items() if value}}
    photo.update({
        "kind": linked.get("kind") or "",
        "editorialId": linked.get("editorialId") or "",
        "keywords": linked.get("keywords") or [],
        "vendor": linked.get("vendor") or "",
        "title": linked.get("title") or "",
        "sku": linked.get("sku") or "",
        "productId": linked.get("productId") or "",
        "fileUrl": linked.get("url") or photo["full"],
    })
    return photo


def _title_label(value: str) -> str:
    words = str(value or "").replace("-", " ").split()
    return " ".join(word[:1].upper() + word[1:] for word in words if word)


def _facets(rows: list[dict], records: dict) -> dict:
    shot_counts: dict[str, int] = {}
    pose_counts: dict[str, int] = {}
    crop_counts: dict[str, int] = {}
    model_counts: dict[str, int] = {}
    piece_counts: dict[str, int] = {}
    action_counts: dict[str, int] = {}
    for row in rows:
        record = records.get(row["id"])
        if not isinstance(record, dict) or not isinstance(record.get("read"), dict):
            continue
        read = record["read"]
        channel = str(read.get("channel") or "")
        pose = str(read.get("pose") or "")
        crop = str(read.get("crop") or "")
        if channel:
            shot_counts[channel] = shot_counts.get(channel, 0) + 1
        if pose:
            pose_counts[pose] = pose_counts.get(pose, 0) + 1
        if crop:
            crop_counts[crop] = crop_counts.get(crop, 0) + 1
        models = [str(model_id) for model_id in (record.get("models") or [])]
        if models:
            for model_id in models:
                model_counts[model_id] = model_counts.get(model_id, 0) + 1
        else:
            model_counts["uncategorized"] = model_counts.get("uncategorized", 0) + 1
        seen_pieces = set()
        for garment in read.get("garments") or []:
            if not isinstance(garment, dict):
                continue
            piece = str(garment.get("type") or "").strip().lower()
            if not piece or piece in seen_pieces:
                continue
            seen_pieces.add(piece)
            piece_counts[piece] = piece_counts.get(piece, 0) + 1
        action = str(read.get("action") or "").strip().lower()
        if action:
            action_counts[action] = action_counts.get(action, 0) + 1

    def fixed(options, counts):
        return [{"id": key, "label": label, "count": counts.get(key, 0)} for key, label in options]

    def growing(counts, labeler):
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        return [{"id": key, "label": labeler(key), "count": count} for key, count in ranked]

    uncategorized = model_counts.pop("uncategorized", 0)
    models = [{"id": "uncategorized", "label": "Uncategorized", "count": uncategorized}]
    models.extend(growing(model_counts, lambda key: f"Model {key}"))
    return {
        "shot": fixed(SHOTS, shot_counts),
        "pose": fixed(POSES, pose_counts),
        "crop": fixed(CROPS, crop_counts),
        "model": models,
        "piece": growing(piece_counts, _title_label),
        "action": growing(action_counts, _title_label),
    }


def _photo_matches(record: dict, shot: str, pose: str, crop: str, model: str, piece: str, action: str) -> bool:
    read = record.get("read") if isinstance(record.get("read"), dict) else {}
    if shot and read.get("channel") != shot:
        return False
    if pose and read.get("pose") != pose:
        return False
    if crop and read.get("crop") != crop:
        return False
    models = [str(model_id) for model_id in (record.get("models") or [])]
    if model == "uncategorized":
        if models:
            return False
    elif model and model not in models:
        return False
    if piece:
        types = {str(item.get("type") or "").strip().lower() for item in read.get("garments") or [] if isinstance(item, dict)}
        if piece not in types:
            return False
    if action and str(read.get("action") or "").strip().lower() != action:
        return False
    return True


def _sort_name(value: str, default: str = "newest") -> str:
    name = " ".join(str(value or "").split()).lower()
    if name in {"newest", "oldest", "name", "relevance"}:
        return name
    return default


def _order(rows: list[dict], sort: str) -> list[dict]:
    if sort == "oldest":
        return sorted(rows, key=lambda row: (row["mtime"], row["name"].lower(), row["id"]))
    if sort == "name":
        return sorted(rows, key=lambda row: (row["name"].lower(), row["id"]))
    return sorted(rows, key=lambda row: (-row["mtime"], row["name"].lower(), row["id"]))


def _is_read(record: dict | None) -> bool:
    return isinstance(record, dict) and isinstance(record.get("read"), dict)


def _wants_unread(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def find_library(offset=0, limit=50, shot="", pose="", crop="", model="", piece="", action="", sort="newest", unread="") -> dict:
    size = _page_size(limit)
    start = _offset(offset)
    order = _sort_name(sort)
    rows = _order(_library_rows(), order)
    chosen = {
        "shot": " ".join(str(shot or "").split()).lower(),
        "pose": " ".join(str(pose or "").split()).lower(),
        "crop": " ".join(str(crop or "").split()).lower(),
        "model": " ".join(str(model or "").split()),
        "piece": " ".join(str(piece or "").split()).lower(),
        "action": " ".join(str(action or "").split()).lower(),
    }
    unread_only = _wants_unread(unread)
    filtering = any(chosen.values()) or unread_only
    with _lock:
        records = _records()
        job = _job_public()
    facets = _facets(rows, records)
    read = sum(1 for row in rows if _is_read(records.get(row["id"])))
    unread_count = len(rows) - read
    if unread_only:
        matched = [row for row in rows if not _is_read(records.get(row["id"]))]
        page = matched[start : start + size]
        photos = [_public(row, records.get(row["id"]) if isinstance(records.get(row["id"]), dict) else None) for row in page]
        total = len(matched)
    elif filtering:
        matched = []
        for row in rows:
            record = records.get(row["id"])
            if not isinstance(record, dict) or not isinstance(record.get("read"), dict):
                continue
            if _photo_matches(record, chosen["shot"], chosen["pose"], chosen["crop"], chosen["model"], chosen["piece"], chosen["action"]):
                matched.append(row)
        page = matched[start : start + size]
        photos = [_public(row, records.get(row["id"])) for row in page]
        total = len(matched)
    else:
        page = rows[start : start + size]
        photos = [_public(row, records.get(row["id"]) if isinstance(records.get(row["id"]), dict) else None) for row in page]
        total = len(rows)
    return {
        "total": len(rows),
        "matched": total if filtering else read,
        "filtered": filtering,
        "read": read,
        "unread": unread_count,
        "unreadOnly": unread_only,
        "offset": start,
        "limit": size,
        "facets": facets,
        "photos": photos,
        "folder": find_folder_info(),
        "sort": order,
        "job": job,
        "note": (
            "Every photo in this library has been read."
            if unread_only and total == 0
            else "None of the photos read so far match. Read another page."
            if filtering and total == 0
            else ""
        ),
    }


def find_file(image_id: str, full: bool = False) -> Path:
    if not re.fullmatch(r"[a-f0-9]{16}", image_id or ""):
        raise ValueError("That photo is missing.")
    match = next((row for row in _library_rows() if row["id"] == image_id), None)
    if match is None:
        raise ValueError("That photo is missing.")
    path = Path(match["path"])
    if not path.is_file():
        raise ValueError("That photo is missing.")
    if full:
        return path
    preview = grid_preview(image_id, path)
    return preview if preview is not None else path


def _clean_word(value, limit: int = 40) -> str:
    return " ".join(str(value or "").split())[:limit]


def _clean_read(obj: dict) -> dict:
    channel = str(obj.get("channel") or "").strip().lower().replace("_", "-")
    if channel in {"ecommerce", "e-com", "catalog", "product"}:
        channel = "ecom"
    if channel not in {"editorial", "ecom", "other"}:
        channel = "other"
    pose = str(obj.get("pose") or "").strip().lower().replace("_", "-").replace(" ", "-")
    if pose in {"front", "frontal", "straight", "straighton"}:
        pose = "straight-on"
    elif pose in {"three-quarters", "threequarter", "3/4", "3-4"}:
        pose = "three-quarter"
    elif pose in {"profile"}:
        pose = "side"
    elif pose in {"rear"}:
        pose = "back"
    if pose not in {key for key, _label in POSES}:
        pose = "other"
    crop = str(obj.get("crop") or obj.get("framing") or "").strip().lower().replace("_", "-").replace(" ", "-")
    if crop in {"full", "fullbody", "head-to-toe"}:
        crop = "full-body"
    elif crop in {"upper", "upperbody", "half", "torso", "waist-up"}:
        crop = "upper-body"
    elif crop in {"lower", "lower-body", "legs"}:
        crop = "bottom"
    elif crop in {"close", "close-up", "closeup"}:
        crop = "detail"
    if crop not in {key for key, _label in CROPS}:
        crop = ""
    subject = str(obj.get("subject") or "").strip().lower()
    if subject in {"man", "men"}:
        subject = "male"
    elif subject in {"woman", "women"}:
        subject = "female"
    elif subject in {"none", "no-person", "empty"}:
        subject = "none"
    if subject not in {"male", "female", "multiple", "none"}:
        subject = "none"
    try:
        people = max(0, int(obj.get("people") or 0))
    except (TypeError, ValueError):
        people = 0
    try:
        confidence = max(0.0, min(1.0, float(obj.get("confidence"))))
    except (TypeError, ValueError):
        confidence = 0.0
    garments = []
    raw_garments = obj.get("garments") if isinstance(obj.get("garments"), list) else []
    for item in raw_garments[:8]:
        if not isinstance(item, dict):
            continue
        garments.append({
            "type": _clean_word(item.get("type")).lower(),
            "color": _clean_word(item.get("color")).lower(),
            "material": _clean_word(item.get("material")).lower(),
            "fit": _clean_word(item.get("fit")).lower(),
        })
    action = _clean_word(obj.get("action"), 48).lower()
    unsure = bool(obj.get("ambiguous")) or confidence < 0.62 or not crop
    return {
        "channel": channel,
        "pose": pose,
        "crop": crop,
        "action": action,
        "subject": subject,
        "people": people,
        "garments": garments,
        "confidence": round(confidence, 2),
        "ambiguous": unsure,
        "note": _clean_word(obj.get("note"), 180),
    }


def _rate_limited(status: int, body: dict) -> bool:
    message = provider_error(body, status).lower()
    return status == 429 or "rate" in message


def _once(key: str, payload: dict) -> tuple[int, dict]:
    status, body, _elapsed = openrouter_chat(key, payload, timeout=120)
    if status == 400 and "reasoning" in payload:
        payload.pop("reasoning", None)
        status, body, _elapsed = openrouter_chat(key, payload, timeout=120)
    return status, body


def _ask(blob: bytes, model: str, earlier: str = "") -> tuple[dict, str]:
    key = openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter key is empty. Add it to .env")
    prompt = PROMPT
    if earlier:
        prompt += "\nA smaller model was unsure. Correct the description.\n" + earlier[:800]
    data_url = "data:image/jpeg;base64," + base64.b64encode(blob).decode()
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 900,
        "reasoning": {"enabled": False},
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }],
    }
    used = model
    status, body = _once(key, payload)
    if _rate_limited(status, body) and model not in {BACKUP, AUTO}:
        used = BACKUP
        payload["model"] = BACKUP
        status, body = _once(key, payload)
    if _rate_limited(status, body):
        time.sleep(12)
        status, body = _once(key, payload)
    if status != 200 or not body.get("choices"):
        raise RuntimeError(provider_error(body, status))
    text = message_text(body["choices"][0].get("message") or {}).strip()
    parsed = parse_json_object(text)
    if not isinstance(parsed, dict):
        raise RuntimeError("The model did not return JSON.")
    return _clean_read(parsed), used


def _readline(stream, timeout: float) -> str:
    ready, _, _ = select.select([stream], [], [], timeout)
    if not ready:
        raise TimeoutError("The vision models took too long.")
    line = stream.readline()
    if not line:
        raise RuntimeError("The vision models stopped.")
    return line.decode()


def _worker_call(payload: dict, timeout: float = 180) -> dict:
    with _worker_lock:
        proc = _worker["proc"]
        if proc is None or proc.poll() is not None:
            if not VENV_PYTHON.is_file():
                raise RuntimeError("The vision models are not installed.")
            FIND_DIR.mkdir(parents=True, exist_ok=True)
            log = _worker.get("log")
            if log is None or log.closed:
                log = open(FIND_DIR / "worker.log", "ab")
            env = os.environ.copy()
            env["HF_HOME"] = str(FIND_DIR / "hf")
            env["FIND_MODEL_DIR"] = str(FIND_DIR / "models")
            env["HF_HUB_DISABLE_TELEMETRY"] = "1"
            env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
            env["TOKENIZERS_PARALLELISM"] = "false"
            env["OMP_NUM_THREADS"] = "4"
            proc = subprocess.Popen(
                [str(VENV_PYTHON), "-u", str(WORKER)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                env=env,
            )
            _worker["proc"] = proc
            _worker["ready"] = False
            _worker["log"] = log
        if not _worker["ready"]:
            ready = json.loads(_readline(proc.stdout, 600))
            if not ready.get("ready"):
                raise RuntimeError(str(ready.get("error") or "The vision models did not start."))
            _worker["ready"] = True
        proc.stdin.write((json.dumps(payload) + "\n").encode())
        proc.stdin.flush()
        reply = json.loads(_readline(proc.stdout, timeout))
    if reply.get("error"):
        raise RuntimeError(str(reply["error"]))
    return reply


def _normalize(vector: list[float]) -> list[float]:
    total = sum(value * value for value in vector) ** 0.5
    if total <= 0:
        return vector
    return [round(value / total, 5) for value in vector]


def _cosine(left: list, right: list) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    return sum(a * b for a, b in zip(left, right))


def _assign_faces(embeddings: list[list[float]]) -> list[str]:
    with _lock:
        store = _people()
        found = []
        for embedding in embeddings:
            if not embedding:
                continue
            best = None
            best_score = FACE_MATCH
            for person in store["people"]:
                score = _cosine(embedding, person.get("vector") or [])
                if score > best_score:
                    best = person
                    best_score = score
            if best is None:
                number = int(store.get("next") or 1)
                store["next"] = number + 1
                person_id = f"{number:03d}"
                store["people"].append({"id": person_id, "vector": embedding, "count": 1})
            else:
                person_id = str(best["id"])
                count = int(best.get("count") or 1)
                mixed = [((a * count) + b) / (count + 1) for a, b in zip(best.get("vector") or [], embedding)]
                best["vector"] = _normalize(mixed)
                best["count"] = count + 1
            if person_id not in found:
                found.append(person_id)
        _save(PEOPLE_PATH, store)
        return found


def _model_id(value: str) -> str:
    text = " ".join(str(value or "").split())
    if text.lower().startswith("model "):
        text = text[6:].strip()
    if text.isdigit():
        return f"{int(text):03d}"
    return text


def find_merge_models(keep: str, drop: str) -> dict:
    kept_id = _model_id(keep)
    drop_id = _model_id(drop)
    if not kept_id or not drop_id or kept_id == drop_id:
        raise ValueError("Pick two different models.")
    with _lock:
        store = _people()
        people = [person for person in store["people"] if isinstance(person, dict)]
        kept = next((person for person in people if str(person.get("id")) == kept_id), None)
        gone = next((person for person in people if str(person.get("id")) == drop_id), None)
        if kept is None or gone is None:
            raise ValueError("Those models are not on file.")
        kept_count = max(1, int(kept.get("count") or 1))
        drop_count = max(1, int(gone.get("count") or 1))
        left = kept.get("vector") or []
        right = gone.get("vector") or []
        if left and right and len(left) == len(right):
            mixed = [((a * kept_count) + (b * drop_count)) / (kept_count + drop_count) for a, b in zip(left, right)]
            kept["vector"] = _normalize(mixed)
        kept["count"] = kept_count + drop_count
        store["people"] = [person for person in people if str(person.get("id")) != drop_id]
        _save(PEOPLE_PATH, store)
        records = _records()
        photos = 0
        for record in records.values():
            if not isinstance(record, dict):
                continue
            models = [str(model) for model in (record.get("models") or [])]
            if drop_id not in models:
                continue
            merged = []
            for model in models:
                model = kept_id if model == drop_id else model
                if model not in merged:
                    merged.append(model)
            record["models"] = merged
            photos += 1
        _save(RECORDS_PATH, records)
    return {"keep": kept_id, "drop": drop_id, "photos": photos}


def find_assign_model(image_id: str, model: str) -> dict:
    model_id = _model_id(model)
    if not model_id or model_id == "uncategorized":
        raise ValueError("Pick a model.")
    if not re.fullmatch(r"[a-f0-9]{16}", image_id or ""):
        raise ValueError("That photo is missing.")
    with _lock:
        store = _people()
        known = {str(person.get("id")) for person in store["people"] if isinstance(person, dict)}
        if model_id not in known:
            raise ValueError("That model is not on file.")
        records = _records()
        record = records.get(image_id)
        if not isinstance(record, dict) or not isinstance(record.get("read"), dict):
            raise ValueError("Read that photo before assigning a model.")
        record["models"] = [model_id]
        _save(RECORDS_PATH, records)
    return {"id": image_id, "model": model_id}


def _jpeg(row: dict) -> bytes:
    path = Path(row["path"])
    preview = grid_preview(row["id"], path)
    source = preview if preview is not None else path
    blob = source.read_bytes()
    if not blob:
        raise RuntimeError("That photo could not be read.")
    return blob


def _analyze(row: dict, reader: str = "setup") -> None:
    with _lock:
        record = _records().get(row["id"])
        record = dict(record) if isinstance(record, dict) else {}
        vectors = _vectors()
    changed = abs(float(record.get("mtime") or 0) - float(row["mtime"])) > 0.5
    if changed or not isinstance(record.get("read"), dict):
        blob = _jpeg(row)
        if reader == "auto":
            read, used = _ask(blob, AUTO)
            escalated = False
        else:
            read, used = _ask(blob, PRIMARY)
            escalated = False
            if read.get("ambiguous"):
                try:
                    read, used = _ask(blob, LARGER, json.dumps(read))
                    escalated = used == LARGER
                except Exception as err:
                    record["escalateError"] = str(err)[:240]
        record.update({
            "id": row["id"],
            "name": row["name"],
            "relative": row["relative"],
            "mtime": row["mtime"],
            "read": read,
            "reader": used,
            "escalated": escalated,
        })
    if row["id"] not in vectors:
        with _lock:
            _job["current"] = f"Similarity · {row['name']}"
        photo = _worker_call({"op": "photo", "path": row["path"]})
        vector = photo.get("vector") if isinstance(photo.get("vector"), list) else []
        faces = photo.get("faces") if isinstance(photo.get("faces"), list) else []
        embeddings = [face.get("embedding") for face in faces if isinstance(face, dict) and isinstance(face.get("embedding"), list)]
        models = _assign_faces(embeddings)
        with _lock:
            vectors = _vectors()
            vectors[row["id"]] = vector
            _save(VECTORS_PATH, vectors)
        record["models"] = models
        record["embedded"] = True
        record["faced"] = True
    with _lock:
        records = _records()
        records[row["id"]] = record
        _save(RECORDS_PATH, records)


def _needs(row: dict, records: dict) -> bool:
    record = records.get(row["id"])
    if not isinstance(record, dict) or not isinstance(record.get("read"), dict):
        return True
    if abs(float(record.get("mtime") or 0) - float(row["mtime"])) > 0.5:
        return True
    return not record.get("embedded") or not record.get("faced")


def _run_batch(rows: list[dict], reader: str) -> None:
    try:
        for index, row in enumerate(rows, start=1):
            with _lock:
                _job["current"] = row["name"]
                _job["done"] = index - 1
            try:
                _analyze(row, reader)
            except Exception as err:
                with _lock:
                    _job["error"] = f"{row['name']}: {err}"
            with _lock:
                _job["done"] = index
    finally:
        with _lock:
            _job["running"] = False
            _job["current"] = ""


def find_start(offset=0, limit=50, sort="newest", reader="setup", unread="") -> dict:
    size = _page_size(limit)
    start = _offset(offset)
    order = _sort_name(sort)
    mode = _reader_choice(reader)
    unread_only = _wants_unread(unread)
    rows = _order(_library_rows(), order)
    with _lock:
        if _job["running"]:
            busy = True
            chosen = []
        else:
            busy = False
            records = _records()
            if unread_only:
                rows = [row for row in rows if not _is_read(records.get(row["id"]))]
            chosen = [row for row in rows[start : start + size] if _needs(row, records)]
            if chosen:
                _job.update({"running": True, "done": 0, "total": len(chosen), "current": chosen[0]["name"], "error": "", "reader": mode})
            else:
                _job["error"] = "This page is already read."
                _job["done"] = 0
                _job["total"] = 0
    library = lambda: find_library(start, size, sort=order, unread="1" if unread_only else "")
    if busy or not chosen:
        return library() | {"started": False}
    threading.Thread(target=_run_batch, args=(chosen, mode), daemon=True).start()
    return library() | {"started": True}


_STOP = re.compile(r"\b(all|every|photo|photos|image|images|featuring|with|of|the|a|an|and|models?)\b", re.I)


def _parse_query(text: str) -> dict:
    raw = " ".join(str(text or "").split())
    model = ""
    found = re.search(r"\bmodels?\s*0*(\d+)\b", raw, re.I)
    if found:
        model = f"{int(found.group(1)):03d}"
        raw = raw[: found.start()] + " " + raw[found.end() :]
    channel = ""
    if re.search(r"e-?commerce|\bcatalog\b", raw, re.I):
        channel = "ecom"
    elif re.search(r"\beditorial\b", raw, re.I):
        channel = "editorial"
    framing = "full-body" if re.search(r"full[-\s]?body", raw, re.I) else ""
    subject = ""
    if re.search(r"\b(women|woman|female)\b", raw, re.I):
        subject = "female"
    elif re.search(r"\b(men|man|male)\b", raw, re.I):
        subject = "male"
    phrase = _STOP.sub(" ", raw)
    phrase = re.sub(
        r"\b(editorial|e-?commerce|catalog|full[-\s]?body|women|woman|female|men|man|male)\b",
        " ",
        phrase,
        flags=re.I,
    )
    phrase = " ".join(phrase.split())
    return {"channel": channel, "framing": framing, "subject": subject, "model": model, "phrase": phrase}


def _garment_text(read: dict) -> str:
    parts = [str(read.get("note") or "")]
    for item in read.get("garments") or []:
        if isinstance(item, dict):
            parts.extend(str(item.get(key) or "") for key in ("type", "color", "material", "fit"))
    return " ".join(parts).lower()


def _keyword_score(phrase: str, read: dict) -> float:
    hay = _garment_text(read)
    hits = 0
    tokens = [token for token in re.findall(r"[a-z0-9]+", phrase.lower()) if len(token) > 2]
    if not tokens:
        return 0.0
    for token in tokens:
        if token in hay or token.rstrip("s") in hay:
            hits += 1
    return hits / len(tokens)


def find_search(text: str, offset=0, limit=50, sort="relevance") -> dict:
    size = _page_size(limit)
    start = _offset(offset)
    parsed = _parse_query(text)
    rows = _library_rows()
    with _lock:
        records = _records()
        vectors = _vectors()
        job = _job_public()
    analyzed = [(row, records[row["id"]]) for row in rows if isinstance(records.get(row["id"]), dict) and isinstance(records[row["id"]].get("read"), dict)]
    note = ""
    if parsed["model"]:
        matched = [(row, record, 1.0) for row, record in analyzed if parsed["model"] in (record.get("models") or [])]
        if not matched:
            note = f"No read photo is filed as model {parsed['model']}."
    else:
        pool = []
        for row, record in analyzed:
            read = record["read"]
            if parsed["channel"] and read.get("channel") != parsed["channel"]:
                continue
            if parsed["framing"] and read.get("crop") != parsed["framing"] and read.get("framing") != parsed["framing"]:
                continue
            if parsed["subject"] and read.get("subject") != parsed["subject"]:
                continue
            pool.append((row, record))
        phrase = parsed["phrase"]
        if phrase:
            query_vector = []
            try:
                query_vector = _worker_call({"op": "text", "text": phrase}).get("vector") or []
            except Exception as err:
                note = str(err)
            scored = []
            for row, record in pool:
                visual = _cosine(query_vector, vectors.get(row["id"]) or [])
                words = _keyword_score(phrase, record["read"])
                scored.append((row, record, visual + (0.2 * words), words))
            scored.sort(key=lambda item: item[2], reverse=True)
            floor = max(0.04, scored[0][2] * 0.72) if scored else 1
            matched = [(row, record, score) for row, record, score, words in scored if words > 0 or score >= floor]
            if not matched and not note:
                note = "None of the photos read so far match. Read another page."
        else:
            matched = [(row, record, 1.0) for row, record in pool]
            if not matched:
                note = "None of the photos read so far match. Read another page."
    order = _sort_name(sort, "relevance")
    if order == "oldest":
        matched.sort(key=lambda item: (item[0]["mtime"], item[0]["name"].lower(), item[0]["id"]))
    elif order == "name":
        matched.sort(key=lambda item: (item[0]["name"].lower(), item[0]["id"]))
    elif order == "newest":
        matched.sort(key=lambda item: (-item[0]["mtime"], item[0]["name"].lower(), item[0]["id"]))
    page = matched[start : start + size]
    return {
        "query": " ".join(str(text or "").split()),
        "parsed": parsed,
        "matched": len(matched),
        "read": len(analyzed),
        "total": len(rows),
        "offset": start,
        "limit": size,
        "sort": order,
        "note": note,
        "photos": [_public(row, record) for row, record, _score in page],
        "job": job,
    }
