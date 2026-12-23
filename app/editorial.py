"""Search tagged photos and send an editorial edit to Shopify."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from pathlib import Path

from .config import DATA, IMAGE_TYPES
from .http_util import shopify_admin_store
from .edits import (
    ATTACH_EDIT_MUTATION,
    STAGE_EDIT_MUTATION,
    edit_disk,
    edit_input_jpeg,
    load_edits,
    mark_edit,
    post_staged_file,
    shopify_user_message,
    shot_keywords_for,
)
from .folder import folder_id, folder_root, load_folder_map, remember_folder_shot
from .photos import clean_tag, shot_keywords
from .shopify import shopify_graphql
from .studio import studio_fetch_image, studio_render
from .tether import load_tether_map, mark_tether_capture, tether_file, write_capture_xmp

EDITORIAL_DIR = DATA / "editorial"
EDITORIAL_INDEX = EDITORIAL_DIR / "made.json"
EDITORIAL_MODEL = "openai/gpt-image-2"
_lock = threading.Lock()
_catalog_cache: dict = {"at": 0.0, "rows": []}
_path_index: dict[tuple[str, str], str] = {}
_by_path: dict[str, tuple[str, str]] = {}

SKIP_TAGS = {"label", "product", "barcode"}


def _public(row: dict) -> dict:
    shown = {key: row[key] for key in (
        "id", "kind", "name", "vendor", "title", "sku", "productId", "keywords", "rating", "thumb", "url",
    )}
    return shown


def _hay(parts: list) -> str:
    return " ".join(str(part or "") for part in parts).lower()


def _keywords(raw) -> list[str]:
    if not isinstance(raw, list):
        return []
    words = []
    for item in raw:
        text = " ".join(str(item or "").split())
        if not text or text.lower() in SKIP_TAGS or text.isdigit():
            continue
        if text not in words:
            words.append(text)
    return words


def _made_rows() -> list[dict]:
    if not EDITORIAL_INDEX.is_file():
        return []
    try:
        data = json.loads(EDITORIAL_INDEX.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


def _save_made(rows: list[dict]) -> None:
    EDITORIAL_DIR.mkdir(parents=True, exist_ok=True)
    EDITORIAL_INDEX.write_text(json.dumps(rows, indent=2))


def _remember_path(kind: str, image_id: str, path: Path) -> None:
    resolved = str(Path(path).resolve())
    _path_index[(kind, image_id)] = resolved
    _by_path.setdefault(resolved, (kind, image_id))


def editorial_for_path(path: str) -> dict:
    """The editorial record for a file, when the saved read and the library are the same photo."""
    try:
        resolved = str(Path(path).resolve())
    except OSError:
        return {}
    rows = _catalog()
    hit = _by_path.get(resolved)
    if not hit:
        return {}
    kind, image_id = hit
    row = next((item for item in rows if item.get("kind") == kind and item.get("id") == image_id), None)
    if not row:
        return {}
    return {
        "kind": kind,
        "editorialId": image_id,
        "keywords": list(row.get("keywords") or []),
        "vendor": row.get("vendor") or "",
        "title": row.get("title") or "",
        "sku": row.get("sku") or "",
        "productId": row.get("productId") or "",
        "url": row.get("url") or "",
    }


def editorial_file(kind: str, image_id: str) -> Path:
    if kind not in {"edit", "photo", "tether", "made"} or not re.fullmatch(r"[a-f0-9]{16}", image_id or ""):
        raise ValueError("That photo is missing.")
    _catalog()
    cached = _path_index.get((kind, image_id))
    if cached:
        path = Path(cached)
        if path.is_file():
            return path
    raise ValueError("That photo is missing.")


def _catalog() -> list[dict]:
    now = time.time()
    if _catalog_cache["rows"] and now - float(_catalog_cache["at"]) < 20:
        return _catalog_cache["rows"]
    rows: list[dict] = []
    _path_index.clear()
    _by_path.clear()
    edits = load_edits()
    for item in edits.values():
        if item.get("status") != "done":
            continue
        image_id = str(item.get("id") or "")
        path = edit_disk(item, edits)
        if path is None or not path.is_file():
            continue
        keywords = _keywords(_merge_words(shot_keywords_for(image_id), item.get("keywords")))
        vendor = str(item.get("vendor") or "")
        title = str(item.get("title") or "")
        sku = str(item.get("sku") or "")
        rows.append({
            "id": image_id,
            "kind": "edit",
            "name": Path(str(item.get("filename") or path.name)).name,
            "vendor": vendor,
            "title": title,
            "sku": sku,
            "productId": str(item.get("productId") or ""),
            "keywords": keywords,
            "rating": None,
            "thumb": f"/editorial-thumb/edit/{image_id}",
            "url": f"/editorial-file/edit/{image_id}",
            "created": str(item.get("created") or ""),
            "search": _hay([vendor, title, sku, item.get("filename"), *keywords, "edit"]),
        })
        _remember_path("edit", image_id, path)
    root = folder_root()
    if root is not None:
        root_resolved = root.resolve()
        folder_rows = load_folder_map()
        for path in root_resolved.rglob("*"):
            if not path.is_file() or path.name.startswith("."):
                continue
            resolved = path.resolve()
            try:
                relative = resolved.relative_to(root_resolved).as_posix()
            except ValueError:
                continue
            if any(part.startswith(".") for part in Path(relative).parts):
                continue
            if resolved.suffix.lower() not in IMAGE_TYPES:
                continue
            record = folder_rows.get(relative) if isinstance(folder_rows.get(relative), dict) else {}
            if record.get("role") == "label":
                continue
            keywords = _keywords(record.get("keywords"))
            product_id = str(record.get("productId") or "")
            image_id = folder_id(relative)
            vendor = str(record.get("vendor") or "")
            title = str(record.get("title") or "")
            sku = str(record.get("sku") or "")
            rows.append({
                "id": image_id,
                "kind": "photo",
                "name": path.name,
                "vendor": vendor,
                "title": title,
                "sku": sku,
                "productId": product_id,
                "keywords": keywords,
                "rating": record.get("rating"),
                "thumb": f"/editorial-thumb/photo/{image_id}",
                "url": f"/editorial-file/photo/{image_id}",
                "created": "",
                "search": _hay([vendor, title, sku, path.name, relative, *keywords, "photo"]),
            })
            _remember_path("photo", image_id, resolved)
    for shot in load_tether_map().values():
        if not isinstance(shot, dict):
            continue
        keywords = _keywords(shot.get("keywords"))
        product_id = str(shot.get("productId") or "")
        if not product_id and not keywords:
            continue
        path = tether_file(shot)
        if path is None or path.suffix.lower() not in IMAGE_TYPES:
            continue
        image_id = str(shot.get("id") or "")
        if not re.fullmatch(r"[a-f0-9]{16}", image_id):
            continue
        vendor = str(shot.get("vendor") or "")
        title = str(shot.get("title") or "")
        sku = str(shot.get("sku") or "")
        rows.append({
            "id": image_id,
            "kind": "tether",
            "name": str(shot.get("originalName") or path.name),
            "vendor": vendor,
            "title": title,
            "sku": sku,
            "productId": product_id,
            "keywords": keywords,
            "rating": shot.get("rating"),
            "thumb": f"/editorial-thumb/tether/{image_id}",
            "url": f"/editorial-file/tether/{image_id}",
            "created": str(shot.get("created") or ""),
            "search": _hay([vendor, title, sku, shot.get("originalName"), *keywords, "tether"]),
        })
        _remember_path("tether", image_id, path)
    for item in _made_rows():
        image_id = str(item.get("id") or "")
        path = EDITORIAL_DIR / f"{image_id}.jpg"
        if not path.is_file():
            continue
        keywords = _keywords(item.get("keywords"))
        vendor = str(item.get("vendor") or "")
        title = str(item.get("title") or "")
        sku = str(item.get("sku") or "")
        rows.append({
            "id": image_id,
            "kind": "made",
            "name": str(item.get("name") or "editorial.jpg"),
            "vendor": vendor,
            "title": title,
            "sku": sku,
            "productId": str(item.get("productId") or ""),
            "keywords": keywords,
            "rating": None,
            "thumb": f"/editorial-thumb/made/{image_id}",
            "url": f"/editorial-file/made/{image_id}",
            "created": str(item.get("created") or ""),
            "search": _hay([vendor, title, sku, item.get("instruction"), *keywords, "editorial"]),
        })
        _remember_path("made", image_id, path)
    _catalog_cache["at"] = now
    _catalog_cache["rows"] = rows
    return rows


def editorial_search(text: str, tag: str) -> dict:
    tokens = [part for part in re.split(r"\s+", text.strip().lower()) if part]
    wanted = tag.strip().lower()
    rows = _catalog()
    counts: dict[str, int] = {}
    for row in rows:
        for word in row["keywords"]:
            counts[word] = counts.get(word, 0) + 1
    tags = [word for word, _count in sorted(counts.items(), key=lambda item: (-item[1], item[0].lower()))[:18]]
    matched = []
    for row in rows:
        if wanted and wanted not in {word.lower() for word in row["keywords"]}:
            continue
        if tokens and any(token not in row["search"] for token in tokens):
            continue
        points = 0
        title = row["title"].lower()
        for token in tokens:
            if token in title:
                points += 8
            if token in row["sku"].lower():
                points += 5
            if any(token in word.lower() for word in row["keywords"]):
                points += 6
            if token in row["vendor"].lower():
                points += 3
        if row["kind"] == "edit":
            points += 2
        if row.get("rating") == 5:
            points += 2
        matched.append((points, row.get("created") or "", row))
    if tokens or wanted:
        matched.sort(key=lambda item: (item[0], item[1]), reverse=True)
    else:
        order = {"photo": 0, "edit": 1, "tether": 2, "made": 3}
        matched.sort(key=lambda item: (
            order.get(item[2]["kind"], 9),
            0 if item[2].get("rating") == 5 else 1,
            (item[2].get("name") or "").lower(),
        ))
    images = [_public(row) for _points, _created, row in matched]
    return {"images": images, "tags": tags, "count": len(matched)}


def _merge_words(*groups: object) -> list[str]:
    words: list[str] = []
    for group in groups:
        if not isinstance(group, list):
            continue
        for word in group:
            text = str(word).strip()
            if text and text not in words:
                words.append(text)
    return words


def _change_words(words: list[str], word: str, remove: bool) -> list[str]:
    if remove:
        return [item for item in words if item != word]
    if word not in words:
        return [*words, word]
    return words


def _folder_relative(image_id: str) -> str:
    for relative in load_folder_map():
        if folder_id(relative) == image_id:
            return relative
    return ""


def _tag_folder(image_id: str, word: str, remove: bool) -> None:
    relative = _folder_relative(image_id)
    if not relative:
        raise ValueError("That photo is missing.")
    record = load_folder_map().get(relative) or {}
    words = _change_words(shot_keywords(record), word, remove)
    root = folder_root()
    path = (root / relative).resolve() if root else None
    if path and root and path.is_file():
        try:
            path.relative_to(root.resolve())
        except ValueError:
            path = None
    if path and path.is_file():
        write_capture_xmp(path, record.get("rating"), str(record.get("label") or ""), words)
    remember_folder_shot(relative, keywords=words)


def _tag_edit(image_id: str, word: str, remove: bool) -> None:
    current = load_edits().get(image_id) or {}
    if not current:
        raise ValueError("That photo is missing.")
    words = _change_words(_merge_words(shot_keywords_for(image_id), current.get("keywords")), word, remove)
    mark_edit(image_id, keywords=words)


def _tag_made(image_id: str, word: str, remove: bool) -> None:
    with _lock:
        rows = _made_rows()
        item = next((row for row in rows if row.get("id") == image_id), None)
        if not item:
            raise ValueError("That photo is missing.")
        item["keywords"] = _change_words(_merge_words(item.get("keywords")), word, remove)
        _save_made(rows)


def editorial_tag(kind: str, image_id: str, tag: str = "", untag: str = "") -> dict:
    adding = " ".join(str(tag or "").split())
    removing = " ".join(str(untag or "").split())
    if bool(adding) == bool(removing):
        raise ValueError("Type a tag first.")
    word = clean_tag(adding or removing)
    if adding and not _keywords([word]):
        raise ValueError("That tag is reserved.")
    if kind == "made":
        _tag_made(image_id, word, not adding)
    elif kind == "tether" or (kind == "edit" and load_tether_map().get(image_id)):
        mark_tether_capture(image_id, {"tag": word} if adding else {"untag": word})
    elif _folder_relative(image_id):
        _tag_folder(image_id, word, not adding)
    elif kind == "edit":
        _tag_edit(image_id, word, not adding)
    else:
        raise ValueError("That photo is missing.")
    _catalog_cache["at"] = 0.0
    try:
        return _public(_lookup(kind, image_id))
    except ValueError:
        return _public(_tagged_row(kind, image_id))


def _tagged_row(kind: str, image_id: str) -> dict:
    relative = _folder_relative(image_id)
    record = load_folder_map().get(relative) or {} if relative else {}
    name = Path(relative).name if relative else "editorial.jpg"
    return {
        "id": image_id,
        "kind": kind,
        "name": name,
        "vendor": str(record.get("vendor") or ""),
        "title": str(record.get("title") or ""),
        "sku": str(record.get("sku") or ""),
        "productId": str(record.get("productId") or ""),
        "keywords": _keywords(record.get("keywords")),
        "rating": record.get("rating"),
        "thumb": f"/editorial-thumb/{kind}/{image_id}",
        "url": f"/editorial-file/{kind}/{image_id}",
    }


def _lookup(kind: str, image_id: str) -> dict:
    for row in _catalog():
        if row["kind"] == kind and row["id"] == image_id:
            return row
    if kind == "made":
        for item in _made_rows():
            if item.get("id") == image_id:
                return item
    raise ValueError("That photo is missing.")


def _shopify_jpeg(product_id: str, image_index) -> tuple[bytes, dict]:
    from .pair import pair_product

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
    blob = studio_fetch_image(images[index]["url"])
    numeric = str(product["productId"]).rsplit("/", 1)[-1]
    name = str(product.get("imageName") or "shopify.jpg")
    if not name.lower().endswith((".jpg", ".jpeg")):
        name += ".jpg"
    return blob, {
        "id": f"{numeric}-{index}",
        "kind": "shopify",
        "name": name,
        "vendor": product.get("vendor") or "",
        "title": product.get("title") or "",
        "sku": "",
        "productId": product["productId"],
        "keywords": [],
    }


def _jpeg(kind: str, image_id: str) -> tuple[bytes, dict]:
    row = _lookup(kind, image_id)
    path = editorial_file(kind, image_id)
    blob = edit_input_jpeg(path, None)
    if len(blob) < 1000:
        raise ValueError("That photo could not be read.")
    return blob, row


def editorial_edit(kind: str, image_id: str, instruction: str, source_product_id: str = "", image_index=None) -> dict:
    text = " ".join(str(instruction or "").split())
    if not text:
        raise ValueError("Write an instruction first.")
    if len(text) > 4000:
        raise ValueError("Keep the instruction under 4000 characters.")
    if kind == "shopify":
        blob, row = _shopify_jpeg(source_product_id, image_index)
    else:
        blob, row = _jpeg(kind, image_id)
    prompt = (
        "Edit the photograph you are given. Follow the instruction. "
        "Keep the garment, the person, the pose, and the framing the same except where the instruction changes them. "
        f"Instruction: {text}"
    )
    image = studio_render(EDITORIAL_MODEL, prompt, [blob])
    made_id = uuid.uuid4().hex[:16]
    EDITORIAL_DIR.mkdir(parents=True, exist_ok=True)
    (EDITORIAL_DIR / f"{made_id}.jpg").write_bytes(image)
    record = {
        "id": made_id,
        "kind": "made",
        "name": Path(str(row.get("name") or "editorial.jpg")).stem + "-editorial.jpg",
        "vendor": row.get("vendor") or "",
        "title": row.get("title") or "",
        "sku": row.get("sku") or "",
        "productId": row.get("productId") or "",
        "keywords": row.get("keywords") or [],
        "rating": None,
        "instruction": text,
        "sourceKind": kind,
        "sourceId": image_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "thumb": f"/editorial-thumb/made/{made_id}",
        "url": f"/editorial-file/made/{made_id}",
    }
    with _lock:
        rows = [item for item in _made_rows() if item.get("id") != made_id]
        rows.append(record)
        _save_made(rows)
        _catalog_cache["at"] = 0.0
    return _public(record)


def _stage(content: bytes, filename: str, resource: str) -> str:
    staged = shopify_graphql(
        STAGE_EDIT_MUTATION,
        {"input": [{
            "filename": filename,
            "mimeType": "image/jpeg",
            "resource": resource,
            "httpMethod": "POST",
            "fileSize": str(len(content)),
        }]},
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
    post_staged_file(upload_url, parameters, filename, content, "image/jpeg")
    return resource_url


def _safe_name(row: dict) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", str(row.get("name") or "editorial")).strip("-")
    return (stem or "editorial")[:80] + ".jpg"


def _full_jpeg(kind: str, image_id: str) -> tuple[bytes, dict]:
    row = _lookup(kind, image_id)
    path = editorial_file(kind, image_id)
    data = path.read_bytes()
    if data[:3] != b"\xff\xd8\xff":
        data = edit_input_jpeg(path, None)
    if len(data) < 1000 or data[:3] != b"\xff\xd8\xff":
        raise ValueError("That photo could not be saved as a JPEG.")
    return data, row


def _admin(kind: str, gid: str) -> str:
    numeric = str(gid or "").split("/")[-1]
    if not numeric.isdigit():
        return ""
    leaf = {"product": "products", "collection": "collections", "article": "articles"}.get(kind, "")
    if not leaf:
        return ""
    slug = shopify_admin_store()
    if not slug:
        return ""
    return f"https://admin.shopify.com/store/{slug}/{leaf}/{numeric}"


def _photo_bytes(kind: str, image_id: str, source_product_id: str = "", image_index=None) -> tuple[bytes, dict]:
    if kind == "shopify":
        return _shopify_jpeg(source_product_id, image_index)
    return _full_jpeg(kind, image_id)


def editorial_add_product(kind: str, image_id: str, product_id: str, source_product_id: str = "", image_index=None) -> dict:
    if not str(product_id or "").startswith("gid://shopify/Product/"):
        raise ValueError("Pick a product.")
    content, row = _photo_bytes(kind, image_id, source_product_id, image_index)
    filename = _safe_name(row)
    alt = " ".join(str(row.get("title") or filename).split())[:512]
    resource_url = _stage(content, filename, "PRODUCT_IMAGE")
    attached = shopify_graphql(
        ATTACH_EDIT_MUTATION,
        {"product": {"id": product_id}, "media": [{
            "alt": alt,
            "mediaContentType": "IMAGE",
            "originalSource": resource_url,
        }]},
    )
    update = attached.get("productUpdate") or {}
    message = shopify_user_message(update.get("userErrors"))
    if message:
        raise RuntimeError(message)
    return {"adminUrl": _admin("product", product_id), "note": "The photo is on the product."}


def editorial_add_collection(kind: str, image_id: str, collection_id: str, source_product_id: str = "", image_index=None) -> dict:
    if not str(collection_id or "").startswith("gid://shopify/Collection/"):
        raise ValueError("Pick a collection.")
    content, row = _photo_bytes(kind, image_id, source_product_id, image_index)
    resource_url = _stage(content, _safe_name(row), "COLLECTION_IMAGE")
    alt = " ".join(str(row.get("title") or "Editorial").split())[:512]
    updated = shopify_graphql(
        """
        mutation Picture($input: CollectionInput!) {
          collectionUpdate(input: $input) {
            collection { id }
            userErrors { message }
          }
        }
        """,
        {"input": {"id": collection_id, "image": {"src": resource_url, "altText": alt}}},
    )
    result = updated.get("collectionUpdate") or {}
    message = shopify_user_message(result.get("userErrors"))
    if message:
        raise RuntimeError(message)
    note = "This photo is the collection image."
    product_id = str(row.get("productId") or "")
    if product_id.startswith("gid://shopify/Product/"):
        joined = shopify_graphql(
            """
            mutation Join($product: ProductUpdateInput!) {
              productUpdate(product: $product) {
                product { id }
                userErrors { message }
              }
            }
            """,
            {"product": {"id": product_id, "collectionsToJoin": [collection_id]}},
        )
        join_message = shopify_user_message(((joined.get("productUpdate") or {}).get("userErrors")))
        if not join_message:
            note = "This photo is the collection image, and its product is in the collection."
    return {"adminUrl": _admin("collection", collection_id), "note": note}


def editorial_blogs() -> dict:
    data = shopify_graphql(
        """
        query Blogs {
          blogs(first: 30) { nodes { id title handle } }
        }
        """
    )
    blogs = []
    for node in ((data.get("blogs") or {}).get("nodes")) or []:
        if isinstance(node, dict) and node.get("id"):
            blogs.append({"id": node["id"], "title": node.get("title") or "Blog", "handle": node.get("handle") or ""})
    return {"blogs": blogs}


def editorial_collections(text: str) -> dict:
    query = " ".join(str(text or "").split())
    data = shopify_graphql(
        """
        query Find($q: String) {
          collections(first: 20, query: $q) { nodes { id title handle } }
        }
        """,
        {"q": query or None},
    )
    rows = []
    for node in ((data.get("collections") or {}).get("nodes")) or []:
        if isinstance(node, dict) and node.get("id"):
            rows.append({"id": node["id"], "title": node.get("title") or "Collection", "handle": node.get("handle") or ""})
    return {"collections": rows}


def editorial_add_blog(kind: str, image_id: str, blog_id: str, title: str, source_product_id: str = "", image_index=None) -> dict:
    if not str(blog_id or "").startswith("gid://shopify/Blog/"):
        raise ValueError("Pick a blog.")
    heading = " ".join(str(title or "").split())
    if not heading:
        raise ValueError("Write a title for the article.")
    if len(heading) > 200:
        raise ValueError("Keep the title under 200 characters.")
    content, row = _photo_bytes(kind, image_id, source_product_id, image_index)
    resource_url = _stage(content, _safe_name(row), "IMAGE")
    alt = heading[:512]
    created = shopify_graphql(
        """
        mutation Post($article: ArticleCreateInput!) {
          articleCreate(article: $article) {
            article { id }
            userErrors { message }
          }
        }
        """,
        {"article": {
            "blogId": blog_id,
            "title": heading,
            "author": {"name": "Tether Studio"},
            "isPublished": False,
            "image": {"url": resource_url, "altText": alt},
            "tags": [word for word in (row.get("keywords") or [])[:8]],
        }},
    )
    result = created.get("articleCreate") or {}
    message = shopify_user_message(result.get("userErrors"))
    if message:
        raise RuntimeError(message)
    article_id = str((result.get("article") or {}).get("id") or "")
    if not article_id:
        raise RuntimeError("Shopify did not create the article.")
    return {"adminUrl": _admin("article", article_id), "note": "A draft article is on the blog."}


def editorial_digest(kind: str, image_id: str) -> str:
    """Stable short id used only as a cache key for thumbs."""
    return hashlib.sha1(f"{kind}:{image_id}".encode()).hexdigest()[:16]
