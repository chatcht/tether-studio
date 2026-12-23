"""Watched Capture One folder, network share, naming."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .camera import _tether_status
from .config import (
    DATA,
    FOLDER_MAP,
    FOLDER_SOURCE,
    IMAGE_TYPES,
    NETWORK_SHARE,
    RAW_TYPES,
    TETHER_DIR,
    TETHER_LIVE,
    TETHER_NAMED,
)
from .http_util import lan_urls
from .photos import (
    capture_one_index,
    clean_crop,
    clean_filename_part,
    clean_tag,
    cos_index,
    crop_box,
    find_capture_one_db,
    is_product_label,
    merge_meta,
    read_photo_meta,
    shot_keywords,
    unique_named_path,
)
from .products import resolve_product_sku
from .shopify import shopify_graphql
from .state import _lock
from .tether import (
    barcode_read,
    load_reference,
    load_tether_map,
    lookup_label_product,
    remember_reference,
    scan_barcode,
    write_capture_xmp,
)

FOLDER_SKIP = {"cache", "proxies", "thumbnails", ".trash", "captureone"}

FOLDER_EXTS = set(IMAGE_TYPES) | set(RAW_TYPES) | {".tif", ".tiff"}

_folder_cache: dict = {"path": "", "at": 0.0, "payload": None}

_folder_files: dict[str, Path] = {}

def load_folder_source() -> dict:
    if not FOLDER_SOURCE.is_file():
        return {}
    data = json.loads(FOLDER_SOURCE.read_text())
    return data if isinstance(data, dict) else {}

def save_folder_source(path: str) -> None:
    TETHER_DIR.mkdir(parents=True, exist_ok=True)
    FOLDER_SOURCE.write_text(json.dumps({"path": path}, indent=2))

_folder_pick_lock = threading.Lock()

FOLDER_PICK_SCRIPT = r"""
import sys
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gio, GLib

initial = sys.argv[1] if len(sys.argv) > 1 else ""
Gtk.init()
loop = GLib.MainLoop()
dialog = Gtk.FileDialog()
dialog.set_title("Choose a folder")
dialog.set_accept_label("Open")
if initial:
    folder = Gio.File.new_for_path(initial)
    if folder.query_exists(None):
        dialog.set_initial_folder(folder)

def done(source, result, _data):
    try:
        chosen = source.select_folder_finish(result)
    except GLib.Error:
        loop.quit()
        return
    path = chosen.get_path() if chosen else ""
    if path:
        sys.stdout.write(path + "\n")
        sys.stdout.flush()
    loop.quit()

dialog.select_folder(None, None, done, None)
loop.run()
"""

def picker_env() -> dict[str, str]:
    env = os.environ.copy()
    runtime = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = runtime
    bus = Path(runtime) / "bus"
    if bus.exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    sockets = sorted(
        path.name
        for path in Path(runtime).glob("wayland-*")
        if path.is_socket() and not path.name.endswith(".lock")
    )
    if sockets:
        env["WAYLAND_DISPLAY"] = sockets[0]
    if not env.get("DISPLAY") and Path("/tmp/.X11-unix/X0").exists():
        env["DISPLAY"] = ":0"
    env.setdefault("XDG_CURRENT_DESKTOP", "Hyprland")
    env.setdefault("XDG_SESSION_DESKTOP", env.get("XDG_CURRENT_DESKTOP") or "Hyprland")
    env.setdefault("XDG_SESSION_TYPE", "wayland" if env.get("WAYLAND_DISPLAY") else "x11")
    return env

def pick_folder_dialog(initial: str) -> str | None:
    start = str(Path(initial).expanduser()) if initial else str(Path.home())
    if not Path(start).is_dir():
        start = str(Path.home())
    if not _folder_pick_lock.acquire(blocking=False):
        raise ValueError("The folder window is already open.")
    proc = subprocess.Popen(
        [sys.executable, "-c", FOLDER_PICK_SCRIPT, start],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=picker_env(),
    )
    try:
        out, err = proc.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise ValueError("The folder window was open too long.")
    finally:
        _folder_pick_lock.release()
    if proc.returncode not in (0, None):
        detail = (err or "").strip().splitlines()
        raise ValueError(detail[-1][:200] if detail else "The folder window could not open.")
    path = (out or "").strip()
    return path or None

def load_folder_map() -> dict:
    if not FOLDER_MAP.is_file():
        return {}
    for _attempt in range(3):
        try:
            data = json.loads(FOLDER_MAP.read_text())
        except json.JSONDecodeError:
            time.sleep(0.02)
            continue
        except OSError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}

def write_folder_map(rows: dict) -> None:
    TETHER_DIR.mkdir(parents=True, exist_ok=True)
    tmp = FOLDER_MAP.with_name(FOLDER_MAP.name + ".tmp")
    tmp.write_text(json.dumps(rows, indent=2))
    tmp.replace(FOLDER_MAP)

def folder_root() -> Path | None:
    raw = str(load_folder_source().get("path") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser().resolve()
    return path if path.is_dir() else None

def folder_id(relative: str) -> str:
    return hashlib.sha1(relative.encode()).hexdigest()[:16]

def ensure_network_share() -> Path:
    NETWORK_SHARE.mkdir(parents=True, exist_ok=True)
    return NETWORK_SHARE

def network_share_info() -> dict:
    ensure_network_share()
    ip = ""
    urls = lan_urls()
    if urls:
        ip = urls[0].split("//", 1)[-1].split(":", 1)[0]
    return {
        "path": str(NETWORK_SHARE),
        "name": "tether-studio",
        "smb": f"smb://{ip}/tether-studio" if ip else "",
        "windows": f"\\\\{ip}\\tether-studio" if ip else "",
    }

_share_seen: dict[str, tuple[int, float]] = {}

def file_ready(key: str, size: int, mtime: float) -> bool:
    """Wait until a file stops growing so a copy still in progress is not read."""
    now = time.time()
    previous = _share_seen.get(key)
    if previous and previous[0] != size:
        _share_seen[key] = (size, now)
        return False
    if previous and now - previous[1] < 1.5:
        return False
    if now - mtime < 5 and not previous:
        _share_seen[key] = (size, now)
        return False
    _share_seen[key] = (size, previous[1] if previous else now)
    return True

def watch_roots() -> list[tuple[str, Path]]:
    chosen = folder_root()
    if chosen:
        return [("", chosen)]
    return [("", ensure_network_share())]

def safe_relative(value: str) -> Path:
    raw = (value or "").replace("\\", "/").strip().lstrip("/")
    parts = [part for part in raw.split("/") if part not in ("", ".", "..")]
    if not parts:
        raise ValueError("Missing file name.")
    return Path(*parts)

def safe_computer(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", (value or "").strip()).strip("-._")
    return (text or "computer")[:40]

def store_arrived(computer: str, relative: str, blob: bytes) -> dict:
    name = safe_computer(computer)
    rel = safe_relative(relative)
    suffix = rel.suffix.lower()
    allowed = set(IMAGE_TYPES) | set(RAW_TYPES) | {".tif", ".tiff", ".xmp", ".cos", ".cosessiondb", ".cocatalogdb"}
    if suffix not in allowed:
        raise ValueError("That file is not a photo or Capture One sidecar.")
    dest = (TETHER_LIVE / name / rel).resolve()
    try:
        dest.relative_to(TETHER_LIVE.resolve())
    except ValueError as err:
        raise ValueError("That file path is not allowed.") from err
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(blob)
    with _lock:
        _folder_cache["at"] = 0.0
    return {"status": "stored", "path": str(dest.relative_to(TETHER_LIVE))}

_scan_lock = threading.Lock()

def _folder_cache_hit(cache_key: str, force: bool) -> dict | None:
    cached = _folder_cache.get("payload")
    if (
        not force
        and cached
        and _folder_cache.get("path") == cache_key
        and time.time() - float(_folder_cache.get("at") or 0) < 2
    ):
        return cached
    return None

def scan_folder(force: bool = False) -> dict:
    global _folder_files
    roots = watch_roots()
    cache_key = "|".join(str(root) for _prefix, root in roots)
    with _lock:
        cached = _folder_cache_hit(cache_key, force)
        if cached:
            return cached
    with _scan_lock:
        with _lock:
            cached = _folder_cache_hit(cache_key, force)
            if cached:
                return cached
        now = time.time()

        db_path = None
        session: dict[str, dict] = {}
        settings: dict[str, dict] = {}
        for _prefix, root in roots:
            found_db = find_capture_one_db(root)
            if found_db and db_path is None:
                db_path = found_db
                session.update(capture_one_index(found_db))
            settings.update(cos_index(root))
        overlay = load_folder_map()
        shots = []
        files: dict[str, Path] = {}
        seen: set[str] = set()
        stack = [(prefix, root, root, 0) for prefix, root in roots]
        while stack and len(shots) < 2500:
            prefix, base, current, depth = stack.pop()
            try:
                children = sorted(current.iterdir(), key=lambda item: item.name.lower())
            except OSError:
                continue
            for child in children:
                if child.name.startswith("."):
                    continue
                if child.is_dir():
                    if depth < 6 and child.name.lower() not in FOLDER_SKIP:
                        stack.append((prefix, base, child, depth + 1))
                    continue
                if child.suffix.lower() not in FOLDER_EXTS:
                    continue
                try:
                    stat = child.stat()
                except OSError:
                    continue
                if stat.st_size < 32:
                    continue
                relative = child.relative_to(base).as_posix()
                if prefix:
                    relative = f"{prefix}/{relative}"
                if relative in seen or not file_ready(f"{base}|{relative}", stat.st_size, stat.st_mtime):
                    continue
                seen.add(relative)
                meta = merge_meta(
                    session.get(child.name.lower()) or {},
                    settings.get(child.name.lower()) or {},
                )
                if meta["rating"] is None or not is_product_label(meta["label"], meta["keywords"]):
                    meta = merge_meta(meta, read_photo_meta(child))
                record = overlay.get(relative) or {}
                if "rating" in record:
                    meta["rating"] = record.get("rating")
                if isinstance(record.get("keywords"), list):
                    meta["keywords"] = [str(item) for item in record["keywords"] if str(item).strip()]
                folder_crop = crop_box(record.get("crop")) if "crop" in record else None
                shot_id = folder_id(relative)
                files[shot_id] = child
                suffix = child.suffix.lower()
                shots.append(
                    {
                        "id": shot_id,
                        "source": "folder",
                        "relative": relative,
                        "folder": str(Path(relative).parent.as_posix() if "/" in relative else ""),
                        "originalName": child.name,
                        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime)),
                        "bytes": stat.st_size,
                        "rating": meta["rating"],
                        "label": meta["label"],
                        "labelTag": is_product_label(meta["label"], meta["keywords"]),
                        "keywords": meta["keywords"],
                        "caption": meta["title"] or meta["caption"],
                        "metaFrom": meta["metaFrom"],
                        "preview": True,
                        "crop": folder_crop,
                        "raw": suffix in RAW_TYPES or suffix in {".tif", ".tiff"},
                        "url": f"/folder-file/{shot_id}",
                    "previewUrl": f"/folder-preview/{shot_id}",
                        "productId": record.get("productId"),
                        "vendor": record.get("vendor"),
                        "title": record.get("title"),
                        "sku": record.get("sku"),
                        "filename": record.get("filename"),
                        "role": record.get("role") or "",
                        "seriesStart": bool(record.get("seriesStart")),
                        "note": record.get("note") or "",
                        "barcode": (record.get("read") or {}).get("barcode") or "",
                    }
                )
        shots.sort(key=lambda row: (row.get("created") or "", row["relative"].lower()), reverse=True)
        labels: dict[str, int] = {}
        for shot in shots:
            if shot["label"]:
                labels[shot["label"]] = labels.get(shot["label"], 0) + 1
        chosen = folder_root()
        shown = chosen or ensure_network_share()
        try:
            folder_mtime = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(shown.stat().st_mtime))
        except OSError:
            folder_mtime = ""
        computers = []
        if not chosen and TETHER_LIVE.is_dir():
            computers = sorted(
                child.name
                for child in TETHER_LIVE.iterdir()
                if child.is_dir() and not child.name.startswith(".")
            )
        payload = {
            "folder": {
                "path": str(shown),
                "name": shown.name if chosen else "Network",
                "local": bool(chosen),
                "share": network_share_info(),
                "computers": computers,
                "modified": folder_mtime,
                "error": "",
                "captureOne": db_path.name if db_path else "",
                "counts": {
                    "files": len(shots),
                    "fiveStar": sum(1 for shot in shots if shot["rating"] == 5),
                    "labeled": sum(1 for shot in shots if shot.get("labelTag")),
                },
                "labels": labels,
            },
            "shots": shots,
        }
        with _lock:
            _folder_files = files
            _folder_cache["path"] = cache_key
            _folder_cache["at"] = now
            _folder_cache["payload"] = payload
        return payload

def known_folder_roots() -> list[Path]:
    roots: list[Path] = []
    current = folder_root()
    if current is not None:
        roots.append(current.resolve())
    for relative, record in load_folder_map().items():
        if not isinstance(record, dict):
            continue
        source = Path(str(record.get("source") or "")).expanduser()
        if not source.is_file():
            continue
        rel = Path(str(relative))
        try:
            root = source.parents[len(rel.parts) - 1]
        except IndexError:
            continue
        try:
            if (root / rel).resolve() == source.resolve():
                roots.append(root.resolve())
        except OSError:
            continue
    seen: list[Path] = []
    for root in roots:
        if root.is_dir() and root not in seen:
            seen.append(root)
    return seen

_known_files: dict = {"at": 0.0, "files": {}}

def files_by_shot_id() -> dict[str, Path]:
    now = time.time()
    cached = _known_files.get("files") or {}
    if cached and now - float(_known_files.get("at") or 0) < 30:
        return cached
    files: dict[str, Path] = {}
    for root in known_folder_roots():
        stack = [(root, 0)]
        while stack:
            current, depth = stack.pop()
            try:
                children = list(current.iterdir())
            except OSError:
                continue
            for child in children:
                if child.name.startswith("."):
                    continue
                try:
                    is_dir = child.is_dir()
                except OSError:
                    continue
                if is_dir:
                    if depth < 6 and child.name.lower() not in FOLDER_SKIP:
                        stack.append((child, depth + 1))
                    continue
                if child.suffix.lower() not in FOLDER_EXTS:
                    continue
                rel = child.relative_to(root).as_posix()
                files.setdefault(folder_id(rel), child)
    _known_files["at"] = now
    _known_files["files"] = files
    return files

def find_folder_file_by_id(shot_id: str) -> Path | None:
    path = files_by_shot_id().get(shot_id)
    if path is not None and path.is_file():
        return path
    return None

def _library_folder() -> Path | None:
    path = DATA / "find" / "source.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    raw = str(data.get("path") or "").strip() if isinstance(data, dict) else ""
    if not raw:
        return None
    folder = Path(raw).expanduser()
    return folder if folder.is_dir() else None

def capture_roots() -> list[Path]:
    """Folders that can hold a photo after the shoot folder was moved."""
    home = Path.home().resolve()
    data_root = DATA.resolve()
    found: list[Path] = []

    def add(path: Path) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            return
        if not resolved.is_dir() or resolved in {home, Path("/"), data_root}:
            return
        if data_root in resolved.parents or home == resolved:
            return
        if any(resolved == have or have in resolved.parents for have in found):
            return
        found[:] = [have for have in found if resolved not in have.parents]
        found.append(resolved)

    for root in known_folder_roots():
        add(root)
        add(root.parent)
    library = _library_folder()
    if library is not None:
        add(library)
        add(library.parent)
    return found

_capture_index: dict = {"at": 0.0, "files": {}}

def captures_by_name() -> dict[str, list[Path]]:
    now = time.time()
    cached = _capture_index.get("files") or {}
    if cached and now - float(_capture_index.get("at") or 0) < 30:
        return cached
    files: dict[str, list[Path]] = {}
    data_root = DATA.resolve()
    for root in capture_roots():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [name for name in dirnames if not name.startswith(".") and name.lower() not in FOLDER_SKIP]
            current = Path(dirpath)
            try:
                resolved = current.resolve()
            except OSError:
                dirnames.clear()
                continue
            if resolved == data_root or data_root in resolved.parents:
                dirnames.clear()
                continue
            for name in filenames:
                if name.startswith(".") or Path(name).suffix.lower() not in FOLDER_EXTS:
                    continue
                files.setdefault(name.lower(), []).append(current / name)
    _capture_index["at"] = now
    _capture_index["files"] = files
    return files

def largest_capture(paths: list[Path]) -> Path | None:
    files: list[Path] = []
    for path in paths:
        try:
            if path.is_file() and path.stat().st_size > 1000:
                files.append(path)
        except OSError:
            continue
    if not files:
        return None
    return max(files, key=lambda path: path.stat().st_size)

def find_capture(name: str) -> Path | None:
    """The camera file, including a copy that no longer sits at the saved path."""
    text = Path(str(name or "")).name
    if not text or text in {".", ".."}:
        return None
    return largest_capture(captures_by_name().get(text.lower()) or [])

def folder_file(shot_id: str) -> Path | None:
    path = _folder_files.get(shot_id)
    if path is None:
        scan_folder()
        path = _folder_files.get(shot_id)
    if path is None or not path.is_file():
        return None
    resolved = path.resolve()
    allowed = [root.resolve() for _prefix, root in watch_roots()]
    if not any(resolved == root or root in resolved.parents for root in allowed):
        return None
    return path

def list_folder_children(raw: str) -> dict:
    text = raw.strip() or str(load_folder_source().get("path") or "") or str(Path.home())
    path = Path(text).expanduser()
    if not path.is_dir():
        path = path.parent if path.parent.is_dir() else Path.home()
    path = path.resolve()
    dirs = []
    try:
        children = sorted(path.iterdir(), key=lambda item: item.name.lower())
    except OSError as err:
        raise ValueError(f"That folder cannot be read. {err}") from err
    images = 0
    for child in children:
        if child.name.startswith("."):
            continue
        try:
            if child.is_dir() and child.name.lower() not in FOLDER_SKIP:
                dirs.append(child.name)
            elif child.is_file() and child.suffix.lower() in FOLDER_EXTS:
                images += 1
        except OSError:
            continue
    parent = "" if path.parent == path else str(path.parent)
    return {"path": str(path), "parent": parent, "directories": dirs[:80], "images": images}

def folder_shot_record(shot_id: str) -> tuple[dict, Path]:
    payload = scan_folder()
    shot = next((row for row in payload["shots"] if row["id"] == shot_id), None)
    path = folder_file(shot_id)
    if shot is None or path is None:
        raise ValueError("That photo is not in the selected folder.")
    return shot, path

def remember_folder_shot(relative: str, **fields) -> None:
    with _lock:
        rows = load_folder_map()
        current = dict(rows.get(relative) or {})
        current.update(fields)
        rows[relative] = current
        write_folder_map(rows)
        _folder_cache["at"] = 0.0

def shot_crop(shot_id: str) -> dict | None:
    shot = load_tether_map().get(shot_id) or {}
    if "crop" in shot:
        return crop_box(shot.get("crop"))
    for relative, record in load_folder_map().items():
        if folder_id(relative) == shot_id and "crop" in record:
            return crop_box(record.get("crop"))
    return None

def mark_folder_capture(shot_id: str, body: dict) -> dict:
    shot, path = folder_shot_record(shot_id)
    if "rating" not in body and "tag" not in body and "untag" not in body and "crop" not in body:
        raise ValueError("Choose a star rating or a tag.")
    rating = shot.get("rating")
    keywords = shot_keywords(shot)
    changed_meta = "rating" in body or "tag" in body or "untag" in body
    if "rating" in body:
        raw = body.get("rating")
        if raw in (None, "", 0, "0"):
            rating = None
        else:
            number = int(raw)
            if number < 1 or number > 5:
                raise ValueError("Rating is 1 to 5.")
            rating = number
    if "tag" in body:
        tag = clean_tag(body.get("tag"))
        if tag not in keywords:
            keywords.append(tag)
    if "untag" in body:
        tag = clean_tag(body.get("untag"))
        keywords = [item for item in keywords if item != tag]
    fields: dict = {}
    if changed_meta:
        write_capture_xmp(path, rating, str(shot.get("label") or ""), keywords)
        fields["rating"] = rating
        fields["keywords"] = keywords
    crop = shot.get("crop")
    if "crop" in body:
        crop = clean_crop(body.get("crop"))
        fields["crop"] = crop
    if fields:
        remember_folder_shot(shot["relative"], **fields)
    return {"id": shot_id, "rating": rating, "keywords": keywords, "crop": crop_box(crop)}

def read_folder_label(shot_id: str) -> dict:
    shot, path = folder_shot_record(shot_id)
    if path.suffix.lower() not in IMAGE_TYPES:
        remember_folder_shot(shot["relative"], barcodeChecked=True, role="", note="No barcode in this frame.")
        return scan_folder(force=True)
    code = scan_barcode(path)
    remember_folder_shot(shot["relative"], barcodeChecked=True)
    if not code:
        remember_folder_shot(shot["relative"], role="", note="No barcode in this frame.")
        return scan_folder(force=True)
    read = barcode_read(code)
    match = None
    try:
        match = lookup_label_product("", "", "", code)
    except Exception as err:
        remember_folder_shot(shot["relative"], role="label", read=read, note=str(err)[:240])
        raise
    if not match:
        remember_folder_shot(
            shot["relative"],
            role="label",
            read=read,
            note=f"Barcode {code} is not on a Shopify product. Pick the product to start the series.",
        )
        return scan_folder(force=True)
    remember_reference(shot_id, match, read)
    remember_folder_shot(
        shot["relative"],
        role="label",
        read=read,
        productId=match["productId"],
        vendor=match["vendor"],
        title=match["title"],
        sku=match["sku"],
        note="",
    )
    return scan_folder(force=True)

def scan_uploaded_barcode(blob: bytes) -> dict:
    if not blob:
        raise ValueError("Take a photo of the barcode.")
    with tempfile.TemporaryDirectory(prefix="tether-studio-phone-") as tmp:
        path = Path(tmp) / "scan.jpg"
        path.write_bytes(blob)
        code = scan_barcode(path)
    if not code:
        raise ValueError("No barcode in that photo. Hold the code steady and fill the frame.")
    match = lookup_label_product("", "", "", code)
    if not match:
        raise ValueError(f"Barcode {code} is not on a Shopify product.")
    return {"code": code, "product": match}

def name_folder_photos(ids: list[str], product_id: str, sku: str) -> dict:
    chosen = [str(item or "").strip() for item in ids if str(item or "").strip()]
    if not chosen:
        raise ValueError("Choose the photos to name.")
    if not product_id:
        raise ValueError("Scan a barcode first.")
    for index, shot_id in enumerate(chosen):
        assign_folder_shot(shot_id, product_id, sku, start_series=index == 0)
    return scan_folder(force=True)

def assign_folder_shot(shot_id: str, product_id: str, sku: str, start_series: bool = False) -> dict:
    shot, source = folder_shot_record(shot_id)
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
    match = next((item for item in variants if (item.get("sku") or "").strip() == wanted), None) if wanted else None
    if match is None:
        with_sku = [item for item in variants if (item.get("sku") or "").strip()]
        if len(with_sku) == 1 and not wanted:
            match = with_sku[0]
        elif wanted:
            raise ValueError("That SKU is not on this product.")
        else:
            raise ValueError("Pick the SKU for this photo.")
    sku_value = (match.get("sku") or "").strip() or "nosku"
    vendor = product.get("vendor") or "Unknown"
    title = product.get("title") or "Untitled"
    existing = load_folder_map().get(shot["relative"]) or {}
    if (
        existing.get("productId") == product["id"]
        and existing.get("sku") == sku_value
        and existing.get("filename")
        and (TETHER_NAMED / existing["filename"]).is_file()
    ):
        if start_series:
            remember_folder_shot(
                shot["relative"],
                source=str(source.resolve()),
                seriesStart=True,
                role=shot.get("role") or "product",
                note="",
            )
            remember_reference(
                shot_id,
                {"productId": product["id"], "vendor": vendor, "title": title, "sku": sku_value},
                {"barcode": shot.get("barcode") or ""},
            )
        return scan_folder(force=True)
    prefix = "label" if shot.get("labelTag") or shot.get("role") == "label" else ""
    parts = [clean_filename_part(part) for part in (vendor, title, sku_value)]
    if prefix:
        parts.insert(0, prefix)
    stem = "-".join(parts)
    suffix = source.suffix.lower() or ".jpg"
    dest = unique_named_path(stem, suffix)
    shutil.copy2(source, dest)
    remember_folder_shot(
        shot["relative"],
        source=str(source.resolve()),
        productId=product["id"],
        vendor=vendor,
        title=title,
        sku=sku_value,
        filename=dest.name,
        role=shot.get("role") or "product",
        seriesStart=True if start_series else existing.get("seriesStart"),
        note="",
    )
    if start_series or shot.get("role") == "label" or shot.get("labelTag"):
        remember_reference(
            shot_id,
            {"productId": product["id"], "vendor": vendor, "title": title, "sku": sku_value},
            {"barcode": shot.get("barcode") or ""},
        )
    return scan_folder(force=True)

def relabel_folder_record(shot_id: str, product_id: str, vendor: str, title: str, sku_value: str) -> str:
    """Rename a folder photo after the open folder no longer contains it."""
    found = None
    for relative, record in load_folder_map().items():
        if folder_id(relative) == shot_id and isinstance(record, dict):
            found = (relative, record)
            break
    if not found:
        return ""
    relative, record = found
    current_name = Path(str(record.get("filename") or "")).name
    if record.get("productId") == product_id and record.get("sku") == sku_value and current_name:
        return current_name
    source = None
    saved = Path(str(record.get("source") or "")).expanduser()
    if record.get("source") and saved.is_file():
        source = saved
    else:
        live = folder_file(shot_id)
        if live is not None:
            source = live
        elif current_name and current_name not in {".", ".."} and (TETHER_NAMED / current_name).is_file():
            source = TETHER_NAMED / current_name
    suffix = (source.suffix.lower() if source is not None else Path(current_name).suffix.lower()) or ".jpg"
    parts = [clean_filename_part(part) for part in (vendor, title, sku_value)]
    stem = "-".join(part for part in parts if part)
    if source is not None:
        dest = unique_named_path(stem, suffix)
        if source.resolve() != dest.resolve():
            shutil.copy2(source, dest)
        filename = dest.name
    else:
        filename = f"{stem}{suffix}"
    fields = {
        "productId": product_id,
        "vendor": vendor,
        "title": title,
        "sku": sku_value,
        "filename": filename,
        "role": record.get("role") or "product",
        "note": "",
    }
    if source is not None:
        fields["source"] = str((saved if saved.is_file() else source).resolve())
    remember_folder_shot(relative, **fields)
    return filename

def read_uploaded_label(blob: bytes, suffix: str) -> dict:
    if suffix.lower() not in IMAGE_TYPES:
        raise ValueError("That frame is raw. The barcode has to be on a JPEG the page can read.")
    upload = TETHER_DIR / "uploads"
    upload.mkdir(parents=True, exist_ok=True)
    path = upload / f"label-{uuid.uuid4().hex[:10]}{suffix.lower()}"
    try:
        path.write_bytes(blob)
        code = scan_barcode(path)
    finally:
        path.unlink(missing_ok=True)
    read = barcode_read(code)
    match = lookup_label_product("", "", "", code) if code else None
    if match:
        remember_reference("local", match, read)
    return {"read": read, "match": match, "reference": load_reference()}

def assign_uploaded_shot(blob: bytes, suffix: str, product_id: str, sku: str, label_tag: bool) -> dict:
    product, sku_value = resolve_product_sku(product_id, sku)
    vendor = product.get("vendor") or "Unknown"
    title = product.get("title") or "Untitled"
    parts = [clean_filename_part(part) for part in (vendor, title, sku_value)]
    if label_tag:
        parts.insert(0, "label")
    dest = unique_named_path("-".join(parts), suffix.lower() or ".jpg")
    dest.write_bytes(blob)
    if label_tag:
        remember_reference(
            "local",
            {"productId": product["id"], "vendor": vendor, "title": title, "sku": sku_value},
            {},
        )
    return {
        "productId": product["id"],
        "vendor": vendor,
        "title": title,
        "sku": sku_value,
        "filename": dest.name,
        "reference": load_reference(),
    }

def advance_folder_series() -> None:
    ordered = sorted(scan_folder().get("shots") or [], key=lambda row: (row.get("created") or "", row.get("relative") or ""))
    current = None
    for shot in ordered:
        if shot.get("role") == "label" or shot.get("labelTag") or shot.get("seriesStart"):
            current = shot if shot.get("productId") else None
            continue
        if not current or shot.get("rating") != 5 or shot.get("productId"):
            continue
        assign_folder_shot(shot["id"], current["productId"], current.get("sku") or "")
        return

def folder_series_worker() -> None:
    while True:
        try:
            advance_folder_series()
        except Exception as err:
            _tether_status["message"] = str(err)[:240]
        time.sleep(2.0)
