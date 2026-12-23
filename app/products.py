"""catalog, shoot list, product search."""
from __future__ import annotations

import time
import urllib.parse
import json

from .config import (
    ACCESSORY_TYPES,
    ACCESSORY_WORDS,
    APPAREL_WORDS,
    CACHE_PATH,
    DATA,
    REMOVED_PATH,
    SHOOT_LIST_PATH,
)
from .http_util import shopify_admin_product_url
from .shopify import shopify_graphql
from .config import CATALOG_TAG
from .state import _lock

_products: list[dict] | None = None

_shoot_list: list[dict] | None = None

PRODUCTS_QUERY = """
query Catalog($cursor: String, $filter: String) {
  products(first: 100, after: $cursor, query: $filter) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        title
        handle
        vendor
        status
        productType
        totalInventory
        updatedAt
        media(first: 8) {
          nodes {
            mediaContentType
            ... on MediaImage { image { url } }
          }
        }
      }
    }
  }
}
"""

SHOOT_LIST_QUERY = """
query CatalogShootList($cursor: String, $filter: String) {
  products(first: 100, after: $cursor, query: $filter) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        title
        handle
        vendor
        status
        productType
        tags
        totalInventory
        media(first: 20) {
          nodes {
            mediaContentType
            ... on MediaImage { image { url } }
          }
        }
      }
    }
  }
}
"""

def is_accessory(product: dict) -> bool:
    ptype = str(product.get("productType") or "").strip().lower()
    if ptype:
        return ptype in ACCESSORY_TYPES
    text = f"{product.get('title') or ''} {product.get('handle') or ''}"
    if APPAREL_WORDS.search(text):
        return False
    return bool(ACCESSORY_WORDS.search(text))

def load_removed() -> set[str]:
    if not REMOVED_PATH.is_file():
        return set()
    data = json.loads(REMOVED_PATH.read_text())
    if not isinstance(data, list):
        return set()
    return {str(item) for item in data if item}

def remember_removed(product_id: str) -> set[str]:
    with _lock:
        removed = load_removed()
        removed.add(product_id)
        DATA.mkdir(exist_ok=True)
        REMOVED_PATH.write_text(json.dumps(sorted(removed), indent=2))
        return removed

def sized(url: str, width: int) -> str:
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "width"]
    query.append(("width", str(width)))
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))

def _catalog_has_updated_at(rows: list) -> bool:
    return bool(rows) and isinstance(rows[0], dict) and bool(rows[0].get("updatedAt"))

def fetch_products(force: bool = False) -> list[dict]:
    global _products
    with _lock:
        if _products is not None and not force and _catalog_has_updated_at(_products):
            return _products
        if not force and CACHE_PATH.is_file():
            cached = json.loads(CACHE_PATH.read_text())
            if isinstance(cached, list) and _catalog_has_updated_at(cached):
                _products = cached
                return _products

    cursor = None
    found: list[dict] = []
    while True:
        data = shopify_graphql(PRODUCTS_QUERY, {"cursor": cursor, "filter": "tag:" + json.dumps(CATALOG_TAG) if CATALOG_TAG else None})
        page = data["products"]
        for edge in page["edges"]:
            node = edge["node"]
            image = None
            for media in node.get("media", {}).get("nodes", []):
                url = (media.get("image") or {}).get("url")
                if media.get("mediaContentType") == "IMAGE" and url:
                    image = url
                    break
            if not image:
                continue
            numeric = node["id"].rsplit("/", 1)[-1]
            found.append(
                {
                    "id": node["id"],
                    "title": node["title"],
                    "handle": node["handle"],
                    "vendor": node["vendor"] or "Unknown",
                    "status": node["status"],
                    "productType": node.get("productType") or "",
                    "inventory": node.get("totalInventory") or 0,
                    "updatedAt": node.get("updatedAt") or "",
                    "image": image,
                    "preview": sized(image, 640),
                    "adminUrl": shopify_admin_product_url(node["id"]),
                }
            )
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    found.sort(key=lambda p: (p["vendor"].lower(), p["title"].lower(), p["id"]))
    DATA.mkdir(exist_ok=True)
    CACHE_PATH.write_text(json.dumps(found))
    with _lock:
        _products = found
        return found

def has_media_image(node: dict) -> bool:
    for media in node.get("media", {}).get("nodes", []) or []:
        if media.get("mediaContentType") == "IMAGE":
            return True
        if (media.get("image") or {}).get("url"):
            return True
    return False

def fetch_shoot_list(force: bool = False) -> list[dict]:
    global _shoot_list
    with _lock:
        if _shoot_list is not None and not force:
            return _shoot_list
        if not force and SHOOT_LIST_PATH.is_file():
            cached = json.loads(SHOOT_LIST_PATH.read_text())
            if isinstance(cached, list) and cached:
                _shoot_list = cached
                return _shoot_list

    cursor = None
    found: list[dict] = []
    while True:
        data = shopify_graphql(SHOOT_LIST_QUERY, {"cursor": cursor, "filter": "tag:" + json.dumps(CATALOG_TAG) if CATALOG_TAG else None})
        page = data["products"]
        for edge in page["edges"]:
            node = edge["node"]
            inventory = int(node.get("totalInventory") or 0)
            if inventory <= 0:
                continue
            if has_media_image(node):
                continue
            numeric = node["id"].rsplit("/", 1)[-1]
            tags = [str(t) for t in (node.get("tags") or []) if t]
            found.append(
                {
                    "id": node["id"],
                    "title": node["title"],
                    "handle": node["handle"],
                    "vendor": node["vendor"] or "Unknown",
                    "status": node["status"],
                    "productType": node.get("productType") or "",
                    "tags": tags,
                    "inventory": inventory,
                    "adminUrl": shopify_admin_product_url(node["id"]),
                }
            )
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    found.sort(key=lambda p: (-p["inventory"], p["vendor"].lower(), p["title"].lower(), p["id"]))
    DATA.mkdir(exist_ok=True)
    SHOOT_LIST_PATH.write_text(json.dumps(found))
    with _lock:
        _shoot_list = found
        return found

def compose_shoot_list(force: bool = False) -> list[dict]:
    """In-stock products with no photo, plus saved flats that still have stock."""
    from .classify import load_saved

    rows: list[dict] = []
    seen: set[str] = set()
    for row in fetch_shoot_list(force=force):
        if int(row.get("inventory") or 0) <= 0:
            continue
        item = dict(row)
        item["preview"] = None
        item["reason"] = "no_image"
        rows.append(item)
        seen.add(item["id"])

    catalog = {p["id"]: p for p in fetch_products(force=force)}
    for saved in load_saved().values():
        if saved.get("label") != "flat":
            continue
        product_id = str(saved.get("productId") or "")
        if not product_id or product_id in seen:
            continue
        product = catalog.get(product_id) or {}
        inventory = int(product.get("inventory") or 0)
        if inventory <= 0:
            continue
        if is_accessory({**product, "title": saved.get("title") or product.get("title"), "handle": product.get("handle") or saved.get("handle") or ""}):
            continue
        numeric = product_id.rsplit("/", 1)[-1]
        rows.append(
            {
                "id": product_id,
                "title": saved.get("title") or product.get("title") or "Untitled",
                "handle": product.get("handle") or "",
                "vendor": saved.get("vendor") or product.get("vendor") or "Unknown",
                "status": saved.get("status") or product.get("status") or "",
                "tags": [CATALOG_TAG, "Flat"] if CATALOG_TAG else ["Flat"],
                "inventory": inventory,
                "adminUrl": product.get("adminUrl") or shopify_admin_product_url(product.get("id") or numeric),
                "preview": saved.get("preview") or product.get("preview"),
                "reason": "flat",
            }
        )
        seen.add(product_id)

    removed = load_removed()
    rows = [row for row in rows if row["id"] not in removed]
    rows.sort(key=lambda p: (-int(p.get("inventory") or 0), str(p.get("vendor") or "").lower(), str(p.get("title") or "").lower(), p["id"]))
    return rows

_PRODUCT_NODE = """
id
title
vendor
media(first: 1) { nodes { ... on MediaImage { image { url } } } }
variants(first: 40) { nodes { sku title } }
"""

_recent_products: dict = {"at": 0.0, "nodes": []}

_IMAGE_NODE = """
id
title
vendor
        productType
tags
totalInventory
media(first: 30) {
  pageInfo { hasNextPage }
  nodes {
    id
    mediaContentType
    ... on MediaImage { image { url } }
  }
}
"""


def _search_quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def product_inventory(product_ids: list[str]) -> dict[str, int]:
    """Stock for each product. A missing product counts as none."""
    found: dict[str, int] = {}
    ids = [str(product_id) for product_id in product_ids if str(product_id).startswith("gid://shopify/Product/")]
    for start in range(0, len(ids), 50):
        chunk = ids[start : start + 50]
        data = shopify_graphql(
            """
            query Stock($ids: [ID!]!) {
              nodes(ids: $ids) { ... on Product { id totalInventory } }
            }
            """,
            {"ids": chunk},
        )
        nodes = data.get("nodes") or []
        for product_id, node in zip(chunk, nodes):
            if isinstance(node, dict) and node.get("id"):
                found[str(node["id"])] = int(node.get("totalInventory") or 0)
            else:
                found[product_id] = 0
    return found


def _search_nodes(query: str, limit: int, node: str) -> tuple[list[dict], bool]:
    """Products matching ``query``, and whether Shopify had more past ``limit``."""
    cursor = None
    found: list[dict] = []
    while len(found) < limit:
        data = shopify_graphql(
            f"""
            query Find($q: String!, $n: Int!, $cursor: String) {{
              products(first: $n, after: $cursor, query: $q) {{
                pageInfo {{ hasNextPage endCursor }}
                edges {{ node {{ {node} }} }}
              }}
            }}
            """,
            {"q": query, "n": min(100, limit - len(found)), "cursor": cursor},
        )
        page = data["products"]
        page_count = 0
        for edge in page.get("edges") or []:
            item = edge.get("node") if isinstance(edge, dict) else None
            if isinstance(item, dict):
                found.append(item)
                page_count += 1
        info = page.get("pageInfo") or {}
        has_next = bool(info.get("hasNextPage") and info.get("endCursor"))
        if len(found) >= limit:
            return found[:limit], has_next or page_count > (limit - (len(found) - page_count))
        if not has_next:
            return found, False
        cursor = info["endCursor"]
    return found[:limit], True


def _product_nodes(query: str, limit: int = 1000) -> list[dict]:
    """Every product Shopify matches, in relevance order, up to ``limit``."""
    nodes, _truncated = _search_nodes(query, limit, _PRODUCT_NODE)
    return nodes


def _tags(node: dict) -> list[str]:
    raw = node.get("tags") or []
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    found: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in found:
            found.append(text)
    return found


def _has_tag(node: dict, tag: str) -> bool:
    if not tag:
        return True
    needle = tag.casefold()
    return any(item.casefold() == needle for item in _tags(node))


def _has_product_type(node: dict, product_type: str) -> bool:
    if not product_type:
        return True
    return str(node.get("productType") or "").casefold() == product_type.casefold()


def _catalog_query(vendor: str, tag: str, product_type: str, in_stock: bool = False) -> str:
    parts = []
    if len(vendor) >= 2:
        parts.append(f'vendor:"{_search_quote(vendor)}"')
    if tag:
        parts.append(f'tag:"{_search_quote(tag)}"')
    if product_type:
        parts.append(f'product_type:"{_search_quote(product_type)}"')
    if in_stock:
        parts.append("inventory_total:>0")
    return " ".join(parts)


def _is_in_stock(node: dict, required: bool) -> bool:
    if not required or "totalInventory" not in node:
        return True
    return int(node.get("totalInventory") or 0) > 0


def _flatten_images(nodes: list[dict]) -> list[dict]:
    images: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for node in nodes:
        shots: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for media in ((node.get("media") or {}).get("nodes") or []):
            if not isinstance(media, dict):
                continue
            if media.get("mediaContentType") not in (None, "", "IMAGE"):
                continue
            url = str((media.get("image") or {}).get("url") or "")
            if not url.startswith("https://") or url in seen_urls:
                continue
            seen_urls.add(url)
            shots.append((url, str(media.get("id") or "")))
        product_id = str(node.get("id") or "")
        for index, (url, media_id) in enumerate(shots, start=1):
            key = (product_id, url.split("?", 1)[0])
            if key in seen:
                continue
            seen.add(key)
            name = urllib.parse.urlparse(url).path.rsplit("/", 1)[-1] or f"photo-{index}.jpg"
            images.append(
                {
                    "productId": product_id,
                    "title": node.get("title") or "",
                    "vendor": node.get("vendor") or "Unknown",
                    "productType": node.get("productType") or "",
                    "inventory": int(node.get("totalInventory") or 0),
                    "tags": _tags(node),
                    "url": url,
                    "preview": sized(url, 480),
                    "index": index,
                    "count": len(shots),
                    "mediaId": media_id,
                    "filename": name,
                }
            )
    return images


def catalog_images(text: str, tag: str = "", product_type: str = "", limit: int = 200, in_stock: bool = True) -> dict:
    """Shopify photos for a vendor, narrowed by tag, product type, and stock."""
    vendor = " ".join(str(text or "").split())
    tag = " ".join(str(tag or "").split())
    product_type = " ".join(str(product_type or "").split())
    if len(vendor) < 2 and len(tag) < 2 and len(product_type) < 2:
        raise ValueError("Type a vendor, a tag, or a product type.")
    nodes, truncated = _search_nodes(_catalog_query(vendor, tag, product_type, in_stock), limit, _IMAGE_NODE)
    nodes = [node for node in nodes if _has_tag(node, tag) and _has_product_type(node, product_type) and _is_in_stock(node, in_stock)]
    if not nodes and len(vendor) >= 2:
        broad_query = f"{vendor} inventory_total:>0" if in_stock else vendor
        broad, broad_truncated = _search_nodes(broad_query, limit, _IMAGE_NODE)
        needle = vendor.casefold()
        nodes = [
            node
            for node in broad
            if needle in str(node.get("vendor") or "").casefold()
            and _has_tag(node, tag)
            and _has_product_type(node, product_type)
            and _is_in_stock(node, in_stock)
        ]
        truncated = broad_truncated
    images = _flatten_images(nodes)
    vendors = sorted({str(image["vendor"]) for image in images}, key=str.lower)
    return {
        "query": vendor,
        "tag": tag,
        "product_type": product_type,
        "in_stock": bool(in_stock),
        "vendors": vendors,
        "count": len(images),
        "products": len(nodes),
        "truncated": truncated,
        "images": images,
    }

def _recent_product_nodes() -> list[dict]:
    now = time.time()
    if _recent_products["nodes"] and now - float(_recent_products["at"]) < 45:
        return _recent_products["nodes"]
    data = shopify_graphql(
        f"""
        query Recent {{
          products(first: 50, sortKey: CREATED_AT, reverse: true) {{
            edges {{ node {{ {_PRODUCT_NODE} }} }}
          }}
        }}
        """
    )
    nodes = [edge["node"] for edge in data["products"]["edges"] if isinstance(edge.get("node"), dict)]
    _recent_products["at"] = now
    _recent_products["nodes"] = nodes
    return nodes

def _node_matches(node: dict, tokens: list[str]) -> bool:
    parts = [str(node.get("title") or ""), str(node.get("vendor") or "")]
    for variant in (node.get("variants") or {}).get("nodes") or []:
        if isinstance(variant, dict):
            parts.append(str(variant.get("sku") or ""))
            parts.append(str(variant.get("title") or ""))
    hay = " ".join(parts).lower()
    return all(token in hay for token in tokens)

def _variant_rows(node: dict) -> list[dict]:
    preview = ""
    for media in (node.get("media") or {}).get("nodes") or []:
        url = str(((media or {}).get("image") or {}).get("url") or "")
        if url.startswith("https://"):
            preview = sized(url, 320)
            break
    variants = [item for item in (node.get("variants") or {}).get("nodes") or [] if isinstance(item, dict)]
    usable = [item for item in variants if (item.get("sku") or "").strip()]
    chosen = usable or variants[:1] or [{}]
    return [
        {
            "productId": node.get("id"),
            "title": node.get("title") or "",
            "vendor": node.get("vendor") or "Unknown",
            "sku": (variant.get("sku") or "").strip(),
            "variant": variant.get("title") or "",
            "preview": preview,
        }
        for variant in chosen
    ]

def search_products(text: str) -> list[dict]:
    query = " ".join(text.split())
    if len(query) < 2:
        return []
    tokens = [part.lower() for part in query.split() if len(part) > 1]
    nodes: list[dict] = []
    seen: set[str] = set()

    def add(batch: list[dict]) -> None:
        for node in batch:
            product_id = str(node.get("id") or "")
            if not product_id or product_id in seen:
                continue
            seen.add(product_id)
            nodes.append(node)

    if tokens:
        add([node for node in _recent_product_nodes() if _node_matches(node, tokens)])
    add(_product_nodes(query))
    rows: list[dict] = []
    for node in nodes:
        rows.extend(_variant_rows(node))
    return rows

def resolve_product_sku(product_id: str, sku: str) -> tuple[dict, str]:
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
    return product, sku_value
