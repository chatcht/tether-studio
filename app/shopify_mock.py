"""Mock Shopify publisher for synthetic RC smoke tests.

When TETHER_SHOPIFY_MODE=mock, normalize.publish never touches a live store.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from .config import DATA


def shopify_mode() -> str:
    value = (os.environ.get("TETHER_SHOPIFY_MODE") or "").strip()
    if not value:
        try:
            from .config import ENV_PATH
            from .http_util import load_env_file

            value = (load_env_file(ENV_PATH).get("TETHER_SHOPIFY_MODE") or "").strip()
        except Exception:
            value = ""
    return "live" if value.lower() == "live" else "mock"


def mock_enabled() -> bool:
    return shopify_mode() in {"mock", "dry-run", "synthetic"}


def mock_log_path() -> Path:
    return DATA / "mock-shopify" / "publishes.jsonl"


def mock_publish(product_id: str, content: bytes, filename: str, media_id: str = "", position=None) -> str:
    """Record a synthetic publish and return a fake media GID."""
    DATA.mkdir(parents=True, exist_ok=True)
    folder = mock_log_path().parent
    folder.mkdir(parents=True, exist_ok=True)
    fresh = f"gid://shopify/MediaImage/mock-{uuid.uuid4().hex[:12]}"
    row = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "productId": product_id,
        "filename": filename,
        "bytes": len(content or b""),
        "replacedMediaId": media_id or "",
        "position": position,
        "mediaId": fresh,
        "skuHint": _sku_from_filename(filename),
    }
    with mock_log_path().open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    return fresh


def _sku_from_filename(filename: str) -> str:
    stem = Path(filename or "").stem
    # Synthetic fixtures use SYN-SKU-#### in the name when present.
    for part in stem.replace("_", "-").split("-"):
        if part.upper().startswith("SKU"):
            return part.upper()
    if "SYN-" in stem.upper():
        return stem.upper()
    return ""


SYNTHETIC_PRODUCT = {
    "id": "gid://shopify/Product/900001",
    "title": "RC Synthetic Tee",
    "vendor": "TetherRC",
    "sku": "SYN-SKU-1001",
    "handle": "rc-synthetic-tee",
}
