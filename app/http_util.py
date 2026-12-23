"""Env files, OpenRouter key, Shopify config, JSON HTTP."""
from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
import json
from pathlib import Path

from .config import ENV_PATH, PORT

def load_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out

def openrouter_key() -> str:
    return load_env_file(ENV_PATH).get("OPENROUTER_API_KEY", "").strip()

def shopify_admin_store(cfg: dict[str, str] | None = None) -> str:
    """Admin store slug for admin.shopify.com links (single-tenant)."""
    data = cfg if cfg is not None else shopify_config()
    explicit = (data.get("SHOPIFY_ADMIN_STORE") or "").strip()
    if explicit:
        return explicit
    store = (data.get("SHOPIFY_STORE") or "").strip()
    if store.endswith(".myshopify.com"):
        return store[: -len(".myshopify.com")]
    if "." in store:
        return store.split(".", 1)[0]
    return store


def shopify_admin_product_url(product_id: str, cfg: dict[str, str] | None = None) -> str:
    slug = shopify_admin_store(cfg)
    numeric = str(product_id or "").rsplit("/", 1)[-1]
    if not slug or not numeric.isdigit():
        return ""
    return f"https://admin.shopify.com/store/{slug}/products/{numeric}"


def shopify_config() -> dict[str, str]:
    """Read only this installation and its process environment."""
    import os

    local = load_env_file(ENV_PATH)
    # Process env wins for single-tenant host config.
    cfg = {
        "SHOPIFY_STORE": (os.environ.get("SHOPIFY_STORE") or local.get("SHOPIFY_STORE", "")).strip(),
        "SHOPIFY_CLIENT_ID": (os.environ.get("SHOPIFY_CLIENT_ID") or local.get("SHOPIFY_CLIENT_ID", "")).strip(),
        "SHOPIFY_CLIENT_SECRET": (os.environ.get("SHOPIFY_CLIENT_SECRET") or local.get("SHOPIFY_CLIENT_SECRET", "")).strip(),
        "SHOPIFY_API_VERSION": (os.environ.get("SHOPIFY_API_VERSION") or local.get("SHOPIFY_API_VERSION", "")).strip(),
        "SHOPIFY_ADMIN_STORE": (os.environ.get("SHOPIFY_ADMIN_STORE") or local.get("SHOPIFY_ADMIN_STORE", "")).strip(),
    }
    cfg["SHOPIFY_API_VERSION"] = cfg["SHOPIFY_API_VERSION"] or "2026-04"
    return cfg

def http_json(url: str, payload: dict | None = None, headers: dict | None = None, method: str | None = None, form: dict | None = None, timeout: int = 60):
    data = None
    req_headers = {"User-Agent": "tether-studio", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif payload is not None:
        data = json.dumps(payload).encode()
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = res.read()
            return res.status, json.loads(body.decode() or "null")
    except urllib.error.HTTPError as err:
        raw = err.read().decode(errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"error": raw[:800]}
        return err.code, parsed

def lan_urls() -> list[str]:
    from .config import HOST
    if HOST in {"localhost", "127.0.0.1", "::1"}:
        return []
    urls: list[str] = []
    try:
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            urls.append(f"http://{ip}:{PORT}")
    except OSError:
        pass
    return urls
