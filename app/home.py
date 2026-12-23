"""Home screen: page menu, vendor progress, and description tasks."""
from __future__ import annotations

import json
import re
import time

from .config import DATA, CATALOG_TAG
from datetime import date, timedelta
from .http_util import shopify_admin_store
from .nav import PAGES
from .shopify import shopify_graphql
from .state import _lock

CACHE_PATH = DATA / "home-stats.json"
CACHE_SECONDS = 900
SEASONS = {
    "30D": 30,
    "90D": 90,
}
_FILLER = {
    "shop", "the", "at", "tether-studio", "and", "with", "for", "from", "item", "code",
    "style", "composition", "made", "japan", "italy", "china", "romania", "turkey",
    "poland", "portugal", "india", "france", "korea", "belgium", "brazil", "thailand",
    "black", "white", "navy", "blue", "green", "red", "grey", "gray", "brown", "beige",
    "pink", "purple", "orange", "yellow", "midnight", "cotton", "polyester", "wool",
    "nylon", "polyamide", "elastane", "spandex", "cupro", "acetate", "viscose", "linen",
    "acrylic", "silk", "leather", "cashmere", "polyurethane", "recycled", "organic",
}
_SEASONS = (
    "shop the",
)


def home_pages() -> list[dict]:
    pages = []
    for href, label, _name, blurb in PAGES:
        text = " ".join(str(blurb or "").split())
        if len(text) > 75:
            text = text[:75].rstrip()
        if href == "/":
            continue
        pages.append({"href": href, "label": label, "description": text})
    return pages


def _plain(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", value or "")
    return " ".join(text.split())


def _meaningful(text: str, vendor: str, title: str) -> list[str]:
    folded = _plain(text).lower()
    for phrase in _SEASONS:
        folded = folded.replace(phrase, " ")
    for bit in re.findall(r"[a-z0-9]+", f"{vendor} {title}".lower()):
        if len(bit) > 2:
            folded = re.sub(rf"\b{re.escape(bit)}\b", " ", folded)
    folded = re.sub(r"\d+\s*%", " ", folded)
    return [word for word in re.findall(r"[a-z]{3,}", folded) if word not in _FILLER]


def _copy(product: dict) -> str:
    body = _plain(product.get("description") or "")
    seo = _plain(((product.get("seo") or {}).get("description")) or "")
    return body or seo


def _has_photo(product: dict) -> bool:
    nodes = ((product.get("media") or {}).get("nodes")) or []
    return any(isinstance(node, dict) and node.get("mediaContentType") == "IMAGE" for node in nodes)


def _percent(part: int, whole: int) -> int:
    if whole <= 0:
        return 0
    return max(0, min(100, round(100 * part / whole)))


def _admin(product_id: str) -> str:
    numeric = str(product_id or "").rsplit("/", 1)[-1]
    if not numeric.isdigit():
        return ""
    slug = shopify_admin_store()
    if not slug:
        return ""
    return f"https://admin.shopify.com/store/{slug}/products/{numeric}"


def season_choice(value: str) -> str:
    text = str(value or "").strip().upper()
    return text if text in SEASONS else "30D"


def _products(season: str) -> list[dict]:
    cursor = None
    found: list[dict] = []
    while True:
        data = shopify_graphql(
            """
            query HomeProducts($cursor: String, $query: String!) {
              products(first: 80, after: $cursor, query: $query) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  id
                  title
                  vendor
                  productType
                  description
                  onlineStoreUrl
                  totalInventory
                  media(first: 5) { nodes { mediaContentType } }
                  seo { description }
                }
              }
            }
            """,
            {"cursor": cursor, "query": "tag:" + json.dumps(CATALOG_TAG) if CATALOG_TAG else ""},
        )
        page = data["products"]
        found.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return found
        cursor = page["pageInfo"]["endCursor"]


def _sold_units(since: str) -> dict[str, int]:
    cursor = None
    sold: dict[str, int] = {}
    pages = 0
    while pages < 60:
        data = shopify_graphql(
            """
            query HomeOrders($cursor: String, $query: String!) {
              orders(first: 80, after: $cursor, query: $query) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  lineItems(first: 40) {
                    nodes { quantity product { id } }
                  }
                }
              }
            }
            """,
            {"cursor": cursor, "query": f"created_at:>={since}"},
        )
        page = data["orders"]
        pages += 1
        for order in page["nodes"]:
            for line in ((order.get("lineItems") or {}).get("nodes")) or []:
                product = line.get("product") or {}
                product_id = str(product.get("id") or "")
                if not product_id:
                    continue
                try:
                    quantity = int(line.get("quantity") or 0)
                except (TypeError, ValueError):
                    quantity = 0
                if quantity > 0:
                    sold[product_id] = sold.get(product_id, 0) + quantity
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    return sold


def _row(product: dict) -> dict:
    return {
        "title": product.get("title") or "Untitled",
        "vendor": product.get("vendor") or "Unknown",
        "adminUrl": _admin(product.get("id") or ""),
    }


def _type_name(product: dict) -> str:
    return str(product.get("productType") or "").strip() or "No type"


def _count(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _vendor_stats(products: list[dict], sold: dict[str, int]) -> list[dict]:
    vendors: dict[str, dict] = {}
    for product in products:
        vendor = product.get("vendor") or "Unknown"
        bucket = vendors.setdefault(vendor, {"products": 0, "online": 0, "sold": 0, "onHand": 0, "types": {}})
        bucket["products"] += 1
        if product.get("onlineStoreUrl"):
            bucket["online"] += 1
        on_hand = _count(product.get("totalInventory"))
        units = sold.get(product.get("id") or "", 0)
        bucket["onHand"] += on_hand
        bucket["sold"] += units
        kind = bucket["types"].setdefault(_type_name(product), {"products": 0, "sold": 0, "onHand": 0})
        kind["products"] += 1
        kind["onHand"] += on_hand
        kind["sold"] += units
    rows = []
    for name, bucket in vendors.items():
        types = []
        for type_name, kind in bucket["types"].items():
            types.append({
                "type": type_name,
                "products": kind["products"],
                "sellThrough": _percent(kind["sold"], kind["sold"] + kind["onHand"]),
            })
        types.sort(key=lambda row: (-row["sellThrough"], -row["products"], row["type"].lower()))
        rows.append({
            "vendor": name,
            "products": bucket["products"],
            "online": _percent(bucket["online"], bucket["products"]),
            "sellThrough": _percent(bucket["sold"], bucket["sold"] + bucket["onHand"]),
            "types": types,
        })
    rows.sort(key=lambda row: (-row["products"], row["vendor"].lower()))
    return rows


def _build(season: str) -> dict:
    products = _products(season)
    sold = _sold_units((date.today() - timedelta(days=SEASONS[season]-1)).isoformat())
    missing = []
    thin = []
    for product in products:
        vendor = product.get("vendor") or "Unknown"
        if not _has_photo(product):
            continue
        text = _copy(product)
        if not text:
            missing.append(_row(product))
            continue
        if len(_meaningful(text, vendor, product.get("title") or "")) < 8:
            thin.append(_row(product))
    vendor_rows = _vendor_stats(products, sold)
    missing.sort(key=lambda row: (row["vendor"].lower(), row["title"].lower()))
    thin.sort(key=lambda row: (row["vendor"].lower(), row["title"].lower()))
    return {
        "season": season,
        "pages": home_pages(),
        "vendors": vendor_rows,
        "missing": missing,
        "thin": thin,
    }


def _read_store() -> dict:
    try:
        cached = json.loads(CACHE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(cached, dict):
        return {}
    if isinstance(cached.get("payload"), dict):
        cached = {"30D": {"at": cached.get("at") or 0, "payload": cached["payload"]}}
    store = {}
    for season in SEASONS:
        entry = cached.get(season)
        if isinstance(entry, dict) and isinstance(entry.get("payload"), dict):
            store[season] = entry
    return store


def _has_type_rows(payload: dict) -> bool:
    rows = payload.get("vendors")
    return isinstance(rows, list) and all(isinstance(row, dict) and isinstance(row.get("types"), list) for row in rows)


def home_dashboard(season: str = "30D") -> dict:
    season = season_choice(season)
    now = time.time()
    with _lock:
        cached = _read_store().get(season)
        if cached and _has_type_rows(cached["payload"]) and now - float(cached.get("at") or 0) < CACHE_SECONDS:
            payload = cached["payload"]
            if payload.get("season") == season:
                return payload
    payload = _build(season)
    DATA.mkdir(exist_ok=True)
    with _lock:
        store = _read_store()
        store[season] = {"at": time.time(), "payload": payload}
        CACHE_PATH.write_text(json.dumps(store))
    return payload
