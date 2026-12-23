"""Previews, XMP/EXIF, Capture One, crops, filenames."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .config import IMAGE_TYPES, TETHER_DIR, TETHER_NAMED

def clean_filename_part(value: str) -> str:
    text = re.sub(r"[\\/]+", "-", value or "")
    text = re.sub(r'[:"*?<>|\r\n]+', "", text).strip()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    return text or "untitled"

def unique_named_path(stem: str, suffix: str) -> Path:
    TETHER_NAMED.mkdir(parents=True, exist_ok=True)
    candidate = TETHER_NAMED / f"{stem}{suffix}"
    number = 2
    while candidate.exists():
        candidate = TETHER_NAMED / f"{stem}-{number}{suffix}"
        number += 1
    return candidate

def embedded_jpeg(path: Path) -> bytes:
    try:
        size = path.stat().st_size
    except OSError:
        return b""
    chunks = []
    try:
        with path.open("rb") as handle:
            chunks.append(handle.read(min(size, 2_000_000)))
            if size > 2_000_000:
                handle.seek(max(0, size - 8_000_000))
                chunks.append(handle.read(8_000_000))
    except OSError:
        return b""
    best = b""
    for chunk in chunks:
        start = 0
        while True:
            marker = chunk.find(b"\xff\xd8\xff", start)
            if marker < 0:
                break
            end = chunk.find(b"\xff\xd9", marker + 3)
            if end < 0:
                break
            blob = chunk[marker : end + 2]
            if len(blob) > len(best) and len(blob) >= 4000:
                best = blob
            start = end + 2
    return best

def frame_bytes(path: Path) -> tuple[bytes, str]:
    suffix = path.suffix.lower()
    if suffix in IMAGE_TYPES:
        return path.read_bytes(), IMAGE_TYPES[suffix]
    preview = embedded_jpeg(path)
    if preview:
        return preview, "image/jpeg"
    raise ValueError("That frame has no JPEG preview Qwen can read.")

def preview_cache(shot_id: str, path: Path) -> Path | None:
    cache = TETHER_DIR / "previews" / f"{shot_id}.jpg"
    try:
        if cache.is_file() and cache.stat().st_mtime >= path.stat().st_mtime:
            return cache
    except OSError:
        return None
    blob = embedded_jpeg(path)
    if not blob:
        return None
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(blob)
    return cache

_preview_slots = threading.Semaphore(2)

_preview_lock = threading.Lock()

_preview_busy: dict[str, threading.Lock] = {}

def _preview_item_lock(shot_id: str) -> threading.Lock:
    with _preview_lock:
        lock = _preview_busy.get(shot_id)
        if lock is None:
            lock = threading.Lock()
            _preview_busy[shot_id] = lock
        return lock

def grid_preview(shot_id: str, path: Path) -> Path | None:
    """Small JPEG for the card grid. The original stays on the full-size view."""
    dest = TETHER_DIR / "previews" / f"grid-{shot_id}.jpg"
    try:
        src_mtime = path.stat().st_mtime
    except OSError:
        return None
    try:
        cached = dest.stat()
        if dest.is_file() and cached.st_mtime >= src_mtime and cached.st_size > 500:
            return dest
    except OSError:
        pass
    with _preview_item_lock(shot_id):
        try:
            src_mtime = path.stat().st_mtime
            cached = dest.stat()
            if dest.is_file() and cached.st_mtime >= src_mtime and cached.st_size > 500:
                return dest
        except OSError:
            pass
        with _preview_slots:
            return _write_grid_preview(path, dest)

def thumb_preview(shot_id: str, path: Path) -> Path | None:
    """Card-sized JPEG. The grid never sends the original file."""
    dest = TETHER_DIR / "previews" / f"thumb-{shot_id}.jpg"
    try:
        src_mtime = path.stat().st_mtime
    except OSError:
        return None
    try:
        cached = dest.stat()
        if dest.is_file() and cached.st_mtime >= src_mtime and cached.st_size > 500:
            return dest
    except OSError:
        pass
    source = path
    grid = TETHER_DIR / "previews" / f"grid-{shot_id}.jpg"
    try:
        if grid.is_file() and grid.stat().st_mtime >= src_mtime and grid.stat().st_size > 500:
            source = grid
    except OSError:
        pass
    with _preview_item_lock(shot_id):
        try:
            cached = dest.stat()
            if dest.is_file() and cached.st_mtime >= path.stat().st_mtime and cached.st_size > 500:
                return dest
        except OSError:
            pass
        with _preview_slots:
            return _write_grid_preview(source, dest, "640x640>", "72")

def _write_grid_preview(path: Path, dest: Path, edge: str = "1600x1600>", quality: str = "82") -> Path | None:
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick:
        return None
    tmp = TETHER_DIR / "previews" / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    out = tmp / f"{uuid.uuid4().hex}.jpg"
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp)
    env["MAGICK_TMPDIR"] = str(tmp)
    suffix = path.suffix.lower()
    command = [magick, "-auto-orient", "-resize", edge, "-quality", quality, str(out)]
    try:
        if suffix in IMAGE_TYPES or suffix in {".tif", ".tiff"}:
            proc = subprocess.run([magick, str(path), *command[1:]], capture_output=True, timeout=90, env=env)
        else:
            blob = embedded_jpeg(path)
            if not blob:
                return None
            proc = subprocess.run([magick, "-", *command[1:]], input=blob, capture_output=True, timeout=90, env=env)
    except (OSError, subprocess.TimeoutExpired):
        out.unlink(missing_ok=True)
        return None
    if proc.returncode == 0 and out.is_file() and out.stat().st_size > 500:
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(out, dest)
        return dest
    out.unlink(missing_ok=True)
    return None

def compact_code(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())

def edit_distance(left: str, right: str) -> int:
    if left == right:
        return 0
    if not left or not right:
        return max(len(left), len(right))
    previous = list(range(len(right) + 1))
    for i, a in enumerate(left, start=1):
        current = [i]
        for j, b in enumerate(right, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (a != b)))
        previous = current
    return previous[-1]

def same_name(left: str, right: str) -> bool:
    a, b = compact_code(left), compact_code(right)
    return bool(a and b and (a == b or a in b or b in a))

# Capture One stores a color tag as 1–7 in its session database when the name
# is not written out to XMP. The XMP label string wins when both exist.
CAPTURE_ONE_COLORS = {
    1: "Red",
    2: "Orange",
    3: "Yellow",
    4: "Green",
    5: "Blue",
    6: "Pink",
    7: "Purple",
}

def xmp_packet(blob: bytes) -> str:
    start = blob.find(b"<x:xmpmeta")
    if start < 0:
        start = blob.find(b"<xmpmeta")
    if start < 0:
        return ""
    end = blob.find(b"</x:xmpmeta>", start)
    if end < 0:
        end = blob.find(b"</xmpmeta>", start)
    if end < 0:
        return ""
    chunk = blob[start : end + 20]
    return chunk.decode("utf-8", errors="ignore")

def xmp_value(xml: str, names: tuple[str, ...]) -> str:
    for name in names:
        match = re.search(rf'(?:[\w.-]+:)?{name}="([^"]*)"', xml)
        if match and match.group(1).strip():
            return match.group(1).strip()
        match = re.search(
            rf"<(?:[\w.-]+:)?{name}>([^<]+)</(?:[\w.-]+:)?{name}>",
            xml,
        )
        if match and match.group(1).strip():
            return match.group(1).strip()
    return ""

def xmp_bag(xml: str, name: str) -> list[str]:
    match = re.search(
        rf"<(?:[\w.-]+:)?{name}\b[^>]*>(.*?)</(?:[\w.-]+:)?{name}>",
        xml,
        re.S,
    )
    if not match:
        return []
    values = re.findall(r"<(?:[\w.-]+:)?li[^>]*>([^<]+)</(?:[\w.-]+:)?li>", match.group(1))
    if values:
        return [xml_unescape(item).strip() for item in values if item.strip()]
    text = re.sub(r"<[^>]+>", " ", match.group(1))
    text = " ".join(text.split())
    return [text] if text else []

def meta_from_xmp(xml: str) -> dict:
    if not xml:
        return {}
    numbers = [int(item) for item in re.findall(r'(?:[\w.-]+:)?Rating="(\d+)"', xml)]
    numbers += [int(item) for item in re.findall(r"<(?:[\w.-]+:)?Rating>(\d+)</", xml)]
    rating = next((number for number in numbers if 0 <= number <= 5), None)
    label = xmp_value(xml, ("Label",))
    title = ""
    titles = xmp_bag(xml, "title")
    if titles:
        title = titles[0]
    captions = xmp_bag(xml, "description")
    return {
        "rating": rating,
        "label": label,
        "keywords": xmp_bag(xml, "subject"),
        "title": title,
        "caption": captions[0] if captions else "",
        "metaFrom": "xmp",
    }

def read_exif_rating(path: Path) -> dict:
    """JPEG EXIF rating and the Windows title/keywords tags Capture One can write."""
    try:
        return _read_exif_rating(path)
    except Exception:
        return {}

def _read_exif_rating(path: Path) -> dict:
    try:
        blob = path.read_bytes()[:65536]
    except OSError:
        return {}
    if not blob.startswith(b"\xff\xd8"):
        return {}
    offset = 2
    app1 = b""
    while offset + 4 < len(blob):
        if blob[offset] != 0xFF:
            break
        marker = blob[offset + 1]
        size = int.from_bytes(blob[offset + 2 : offset + 4], "big")
        if size < 2 or offset + 2 + size > len(blob):
            break
        if marker == 0xE1 and blob[offset + 4 : offset + 10] == b"Exif\x00\x00":
            app1 = blob[offset + 10 : offset + 2 + size]
            break
        if marker == 0xDA:
            break
        offset += 2 + size
    if len(app1) < 8:
        return {}
    endian = "<" if app1[:2] == b"II" else ">" if app1[:2] == b"MM" else ""
    if not endian:
        return {}
    import struct

    def u16(pos: int) -> int:
        return struct.unpack_from(endian + "H", app1, pos)[0]

    def u32(pos: int) -> int:
        return struct.unpack_from(endian + "I", app1, pos)[0]

    ifd = u32(4)
    found: dict[str, bytes] = {}
    seen = 0
    while 0 < ifd < len(app1) - 2 and seen < 4:
        seen += 1
        count = u16(ifd)
        entry = ifd + 2
        next_ifd = 0
        for _ in range(count):
            if entry + 12 > len(app1):
                break
            tag = u16(entry)
            kind = u16(entry + 2)
            number = u32(entry + 4)
            if kind == 2:
                length = number
            elif kind == 3:
                length = number * 2
            elif kind == 4:
                length = number * 4
            else:
                length = number
            if length <= 4:
                raw = app1[entry + 8 : entry + 8 + max(length, 0)]
            else:
                point = u32(entry + 8)
                raw = app1[point : point + length] if point + length <= len(app1) else b""
            if tag in {0x4746, 0x9C9B, 0x9C9C, 0x9C9E, 0x8769}:
                found[hex(tag)] = raw
            if tag == 0x8769 and kind == 4 and len(raw) >= 4:
                next_ifd = struct.unpack_from(endian + "I", raw)[0]
            entry += 12
        next_pos = entry
        if next_ifd:
            ifd = next_ifd
        elif next_pos + 4 <= len(app1):
            ifd = u32(next_pos)
        else:
            break
    meta: dict = {}
    rating_raw = found.get("0x4746") or b""
    if rating_raw:
        rating = struct.unpack_from(endian + "H", rating_raw + b"\x00\x00")[0]
        if 0 <= rating <= 5:
            meta["rating"] = rating
            meta["metaFrom"] = "exif"
    for key, tag in (("title", "0x9c9b"), ("caption", "0x9c9c"), ("keywords", "0x9c9e")):
        raw = found.get(tag)
        if not raw:
            continue
        text = raw.decode("utf-16le", errors="ignore").strip("\x00").strip()
        if not text:
            continue
        if key == "keywords":
            meta["keywords"] = [part.strip() for part in re.split(r"[;,]", text) if part.strip()]
        else:
            meta[key] = text
        meta["metaFrom"] = "exif"
    return meta

def merge_meta(*parts: dict) -> dict:
    merged = {"rating": None, "label": "", "keywords": [], "title": "", "caption": "", "metaFrom": ""}
    for part in parts:
        if not part:
            continue
        if merged["rating"] is None and part.get("rating") is not None:
            merged["rating"] = part["rating"]
            merged["metaFrom"] = part.get("metaFrom") or merged["metaFrom"]
        if not merged["label"] and part.get("label"):
            merged["label"] = part["label"]
            merged["metaFrom"] = merged["metaFrom"] or part.get("metaFrom") or ""
        for word in part.get("keywords") or []:
            if word not in merged["keywords"]:
                merged["keywords"].append(word)
        if not merged["title"] and part.get("title"):
            merged["title"] = part["title"]
        if not merged["caption"] and part.get("caption"):
            merged["caption"] = part["caption"]
        if not merged["metaFrom"] and part.get("metaFrom"):
            merged["metaFrom"] = part["metaFrom"]
    return merged

def file_slices(path: Path) -> list[bytes]:
    try:
        size = path.stat().st_size
    except OSError:
        return []
    chunks = []
    try:
        with path.open("rb") as handle:
            chunks.append(handle.read(min(size, 1_000_000)))
            if size > 1_200_000:
                handle.seek(max(0, size - 512_000))
                chunks.append(handle.read(512_000))
    except OSError:
        return []
    return chunks

def read_photo_meta(path: Path) -> dict:
    packets = []
    for sidecar in (path.with_suffix(".xmp"), Path(str(path) + ".xmp")):
        if sidecar.is_file() and sidecar.stat().st_size < 2_000_000:
            packets.append(sidecar.read_text(errors="ignore"))
    if not packets:
        for chunk in file_slices(path):
            xml = xmp_packet(chunk)
            if xml:
                packets.append(xml)
                break
    meta = merge_meta(*(meta_from_xmp(xml) for xml in packets))
    if meta["rating"] is None or not meta["label"]:
        meta = merge_meta(meta, read_exif_rating(path))
    return meta

def find_capture_one_db(folder: Path) -> Path | None:
    cursor = folder
    for _ in range(4):
        try:
            matches = sorted(cursor.glob("*.cosessiondb")) + sorted(cursor.glob("*.cocatalogdb"))
        except OSError:
            matches = []
        real = [item for item in matches if item.is_file() and not item.name.startswith(".")]
        if real:
            return real[0]
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    return None

def is_product_label(label: str, keywords: list[str]) -> bool:
    tokens = [label, *keywords]
    return any(str(token or "").strip().lower() == "label" for token in tokens)

def _table_columns(con: sqlite3.Connection, table: str) -> dict[str, str]:
    return {str(row[1]).lower(): str(row[1]) for row in con.execute(f'PRAGMA table_info("{table}")')}

def _pick_column(columns: dict[str, str], options: tuple[str, ...]) -> str:
    for name in options:
        if name in columns:
            return columns[name]
    return ""

def keyword_tokens(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="ignore")
        if not text.strip("\x00 \t\r\n"):
            text = value.decode("utf-16le", errors="ignore")
    else:
        text = str(value)
    if "<string>" in text:
        parts = re.findall(r"<string>([^<]+)</string>", text)
    else:
        parts = re.split(r"[\n,;|]+", text)
    tokens = []
    for part in parts:
        token = " ".join(re.sub(r"[^\w .+&'/-]", " ", part).split())
        if token and token.lower() not in {"ns.object", "ns.string"} and len(token) <= 80:
            tokens.append(token)
    return tokens

def color_name(value) -> str:
    if isinstance(value, str) and value.strip() and not value.strip().lstrip("-").isdigit():
        return value.strip()
    if isinstance(value, int) or (isinstance(value, str) and value.strip().lstrip("-").isdigit()):
        number = int(value)
        return CAPTURE_ONE_COLORS.get(number, "")
    return ""

def remember_capture_row(found: dict[str, dict], name: str, rating, label, keywords) -> None:
    text = str(name or "").strip().replace("\\", "/")
    if not text or "." not in Path(text).name:
        return
    row: dict = {"metaFrom": "capture-one", "keywords": keyword_tokens(keywords)}
    if rating is not None and str(rating).strip().lstrip("-").isdigit():
        number = int(rating)
        if 0 <= number <= 5:
            row["rating"] = number
    color = color_name(label)
    if color:
        row["label"] = color
    if "rating" in row or row.get("label") or row["keywords"]:
        found[Path(text).name.lower()] = row

def capture_one_index(db_path: Path) -> dict[str, dict]:
    """Filename → rating, color tag, and keywords from a Capture One session or catalog."""
    found: dict[str, dict] = {}
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return found
    try:
        tables = [str(row[0]) for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        image_cols = _table_columns(con, "ZIMAGE") if "ZIMAGE" in tables else {}
        variant_cols = _table_columns(con, "ZVARIANT") if "ZVARIANT" in tables else {}
        meta_cols = _table_columns(con, "ZVARIANTMETADATA") if "ZVARIANTMETADATA" in tables else {}
        name_col = _pick_column(image_cols, ("zimagefilename", "zfilename", "zname"))
        image_link = _pick_column(variant_cols, ("zimage",))
        variant_link = _pick_column(meta_cols, ("zvariant",))
        rating_col = _pick_column(meta_cols, ("zrating", "rating"))
        color_col = _pick_column(meta_cols, ("zcolorlabel", "zcolortag", "zcolor", "label"))
        keyword_col = _pick_column(meta_cols, ("zcontent_keywords", "zkeywords", "keywords"))
        index_col = _pick_column(variant_cols, ("zindex",))
        if name_col and image_link and variant_link and (rating_col or color_col or keyword_col):
            rating_sql = f'm."{rating_col}"' if rating_col else "NULL"
            color_sql = f'm."{color_col}"' if color_col else "NULL"
            keyword_sql = f'm."{keyword_col}"' if keyword_col else "NULL"
            index_sql = f'v."{index_col}"' if index_col else "0"
            query = f'''
                SELECT i."{name_col}", {rating_sql}, {color_sql}, {keyword_sql}, {index_sql}
                FROM "ZIMAGE" i
                JOIN "ZVARIANT" v ON v."{image_link}" = i.Z_PK
                JOIN "ZVARIANTMETADATA" m ON m."{variant_link}" = v.Z_PK
            '''
            for name, rating, label, keywords, index in con.execute(query):
                if index_col:
                    try:
                        if int(index or 0) >> 7:
                            continue
                    except (TypeError, ValueError):
                        pass
                remember_capture_row(found, str(name or ""), rating, label, keywords)
        if found:
            return found
        for table in tables:
            columns = _table_columns(con, table)
            rating_name = _pick_column(columns, ("zrating", "rating"))
            file_name = _pick_column(columns, ("zfilename", "zimagefilename", "zname", "filename", "name"))
            if not rating_name or not file_name:
                continue
            label_name = _pick_column(columns, ("zlabel", "label", "zcolorlabel", "zcolortag", "zcolor", "color"))
            keyword_name = _pick_column(columns, ("zcontent_keywords", "zkeywords", "keywords"))
            label_sql = f', "{label_name}"' if label_name else ", NULL"
            keyword_sql = f', "{keyword_name}"' if keyword_name else ", NULL"
            query = f'SELECT "{file_name}", "{rating_name}"{label_sql}{keyword_sql} FROM "{table}"'
            for name, rating, label, keywords in con.execute(query):
                remember_capture_row(found, str(name or ""), rating, label, keywords)
            if found:
                break
    except sqlite3.Error:
        return found
    finally:
        con.close()
    return found

def read_cos_meta(path: Path) -> dict:
    try:
        text = path.read_text(errors="ignore")[:200_000]
    except OSError:
        return {}
    meta: dict = {"metaFrom": "cos", "keywords": []}
    rating_match = re.search(r'\bK="Rating"\s+V="(\d+)"', text)
    if rating_match:
        number = int(rating_match.group(1))
        if 0 <= number <= 5:
            meta["rating"] = number
    color_match = re.search(r'\bK="(?:ColorTag|Color|Label)"\s+V="([^"]+)"', text)
    if color_match:
        meta["label"] = color_name(color_match.group(1))
    meta["keywords"] = re.findall(r'\bK="Keyword"\s+V="([^"]+)"', text)
    if meta.get("rating") is None and not meta.get("label") and not meta["keywords"]:
        return {}
    return meta

def cos_index(folder: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    roots = []
    cursor = folder
    for _ in range(5):
        capture = cursor / "CaptureOne"
        if capture.is_dir():
            roots.append(capture)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    paths: list[Path] = []
    for root in roots:
        paths.extend(root.glob("Settings*/*.cos"))
        paths.extend(root.glob("Settings*/*/*.cos"))
        paths.extend(root.glob("Settings*/*/*/*.cos"))
    for path in paths:
        if not path.name.lower().endswith(".cos"):
            continue
        image_name = path.name[:-4]
        meta = read_cos_meta(path)
        if meta:
            found[image_name.lower()] = meta
    return found

def clean_crop(value) -> dict | None:
    if value in (None, "", False):
        return None
    if not isinstance(value, dict):
        raise ValueError("Crop needs a box.")
    try:
        x = float(value.get("x"))
        y = float(value.get("y"))
        width = float(value.get("w"))
        height = float(value.get("h"))
    except (TypeError, ValueError):
        raise ValueError("Crop needs a box.")
    if width < 0.02 or height < 0.02:
        raise ValueError("That crop is too small.")
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    width = min(max(width, 0.02), 1.0 - x)
    height = min(max(height, 0.02), 1.0 - y)
    if x <= 0.005 and y <= 0.005 and width >= 0.99 and height >= 0.99:
        return None
    return {"x": round(x, 4), "y": round(y, 4), "w": round(width, 4), "h": round(height, 4)}

def crop_box(value) -> dict | None:
    try:
        return clean_crop(value)
    except ValueError:
        return None

def parse_multipart(content_type: str, raw: bytes) -> dict[str, tuple[str, bytes]]:
    match = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not match:
        raise ValueError("Missing upload.")
    marker = b"--" + match.group(1).encode()
    fields: dict[str, tuple[str, bytes]] = {}
    for chunk in raw.split(marker):
        if chunk in (b"", b"--", b"--\r\n"):
            continue
        chunk = chunk.strip(b"\r\n")
        if chunk.endswith(b"--"):
            chunk = chunk[:-2].rstrip(b"\r\n")
        header, sep, body = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        if body.endswith(b"\r\n"):
            body = body[:-2]
        text = header.decode("utf-8", errors="ignore")
        name = re.search(r'name="([^"]+)"', text)
        filename = re.search(r'filename="([^"]*)"', text)
        if name:
            fields[name.group(1)] = (filename.group(1) if filename else "", body)
    return fields

def xml_text(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def xml_unescape(value: str) -> str:
    return value.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&amp;", "&")

def sidecar_for(path: Path) -> Path:
    return Path(str(path) + ".xmp")

def move_with_sidecar(source: Path, dest: Path) -> None:
    side = sidecar_for(source)
    shutil.move(source, dest)
    if side.is_file():
        shutil.move(side, sidecar_for(dest))

def shot_keywords(shot: dict) -> list[str]:
    raw = shot.get("keywords") or []
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if str(item).strip()]

def clean_tag(value: str) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise ValueError("Type a tag first.")
    if len(text) > 80:
        raise ValueError("That tag is too long.")
    return text
