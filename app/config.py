"""Paths, models, prompts, and other constants."""
from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ENV_PATH = ROOT / ".env"

STATIC = ROOT / "static"

DATA = Path(os.environ.get("TETHER_DATA") or (ROOT / "data")).expanduser().resolve()

CACHE_PATH = DATA / "products.json"

SHOOT_LIST_PATH = DATA / "shoot-list.json"

REMOVED_PATH = DATA / "shoot-removed.json"

TETHER_DIR = DATA / "tether"

TETHER_INBOX = TETHER_DIR / "inbox"

TETHER_NAMED = TETHER_DIR / "named"

TETHER_LIVE = TETHER_DIR / "live"

NETWORK_SHARE = TETHER_DIR / "share"

TETHER_MAP = TETHER_DIR / "map.json"

TETHER_HIDDEN = TETHER_DIR / "hidden.json"

TETHER_REFERENCE = TETHER_DIR / "reference.json"

FOLDER_SOURCE = TETHER_DIR / "folder.json"

FOLDER_MAP = TETHER_DIR / "folder-map.json"

LABEL_MODEL = "qwen/qwen3.7-plus"

# These are not garment shoots. A product of one of these types stays on the
# shoot list only when it has no photo. Title words are the fallback when
# Shopify left product type blank.
ACCESSORY_TYPES = {
    "accessories",
    "accessory",
    "bags",
    "belts",
    "bracelets",
    "cap",
    "caps",
    "earrings",
    "gloves",
    "hats",
    "headbands",
    "home",
    "keychains",
    "necklaces",
    "rings",
    "scarf",
    "scarves",
    "shoes",
    "socks",
    "ties",
    "wallets",
}

ACCESSORY_WORDS = re.compile(
    r"\b(socks?|shoes?|boots?|sneakers?|jordan|ballet|bags?|totes?|wallets?|clutch(?:es)?|"
    r"belts?|hats?|caps?|beanies?|bonnets?|headbands?|gloves?|earrings?|rings?|"
    r"necklaces?|bracelets?|pendants?|keychains?|scar(?:f|ves)|stoles?|ties?)\b",
    re.I,
)

APPAREL_WORDS = re.compile(
    r"\b(pants|trousers|shirts?|dress(?:es)?|jackets?|coats?|tops?|blouses?|knits?|"
    r"sweaters?|skirts?|hoodies?|jumpers?|pullovers?|vests?|polos?|gowns?|cardigans?|"
    r"shorts|tees?|denim)\b",
    re.I,
)

SAVED_PATH = DATA / "classifications.json"

HOST = os.environ.get("TETHER_HOST", "127.0.0.1").strip() or "127.0.0.1"

PORT = int(os.environ.get("TETHER_PORT", "4173") or "4173")

# Single-tenant deploy mode: local | production (docs only; auth is a separate PR).
DEPLOY_MODE = (os.environ.get("TETHER_DEPLOY_MODE") or "local").strip().lower()

CATALOG_TAG = os.getenv("TETHER_CATALOG_TAG", "").strip()

# List prices from the OpenRouter catalog on 29 Sep 2026, USD per 1M tokens.
# Qwen Image 3 Pro only returns images, so it cannot label a photo.
# Qwen3.7 Plus is the current Qwen vision model that can.
MODELS = [
    {
        "id": "qwen/qwen3.7-plus",
        "name": "Qwen3.7 Plus",
        "asked_as": "Qwen 3 Pro",
        "input_per_m": 0.32,
        "output_per_m": 1.28,
        "note": "The Qwen model that can look at a photo and answer. Qwen Image 3 Pro only draws images, so it is not usable here.",
    },
    {
        "id": "openai/gpt-5.4-image-2",
        "name": "GPT-5.4 Image 2",
        "asked_as": "ChatGPT 5.4 Image 2",
        "input_per_m": 8.0,
        "output_per_m": 15.0,
        "note": "Sees the photo and can answer in text. This is the expensive end of the list.",
    },
    {
        "id": "openai/gpt-5.4",
        "name": "GPT-5.4",
        "asked_as": None,
        "input_per_m": 2.5,
        "output_per_m": 15.0,
        "note": "Same family as Image 2, built to answer. Cheaper input, and a better fit for a label.",
    },
    {
        "id": "google/gemini-3.1-pro-preview",
        "name": "Gemini 3.1 Pro",
        "asked_as": None,
        "input_per_m": 2.0,
        "output_per_m": 12.0,
        "note": "Strong visual read. Cheaper than Image 2 on input and output.",
    },
    {
        "id": "anthropic/claude-sonnet-5.5",
        "name": "Claude Sonnet 5.5",
        "asked_as": None,
        "input_per_m": 2.0,
        "output_per_m": 10.0,
        "note": "Careful look at what is actually in the frame. Cheaper than Image 2.",
    },
]

MODEL_IDS = {m["id"] for m in MODELS}

# Qwen3.7 Plus thinks by default. A short token cap gets spent on that
# thinking, and the label never arrives. Turn thinking off where the model
# allows it. Claude and Gemini require some thinking, so they get a low
# effort and a budget large enough for the label afterward.
CALL = {
    "qwen/qwen3.7-plus": {"reasoning": {"enabled": False}, "max_tokens": 500, "temperature": 0},
    "openai/gpt-5.4-image-2": {"reasoning": {"effort": "none"}, "max_tokens": 800},
    "openai/gpt-5.4": {"reasoning": {"effort": "none"}, "max_tokens": 800},
    "google/gemini-3.1-pro-preview": {"reasoning": {"effort": "low"}, "max_tokens": 2500},
    "anthropic/claude-sonnet-5.5": {"reasoning": {"effort": "low"}, "max_tokens": 2500},
}

PROMPT = """You classify one fashion product photo.

Choose exactly one label:
- on_human: a real person is in the frame. They may be cropped. Skin, a face, hands, arms, or legs count. The garment is worn, held, or styled on that person.
- flat: no real person. Flat lays, hangers, ghost mannequins, dress forms, invisible mannequins, packs, still lifes, and fabric close-ups with no human body are flat.

A mannequin is flat. A cropped body with visible skin is on_human.

Reply with JSON only, no markdown:
{"label":"on_human" or "flat","confidence":0.0 to 1.0,"note":"one short sentence"}
"""

IMAGE_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".heic": "image/heic",
}

RAW_TYPES = {".cr2", ".cr3", ".nef", ".arw", ".raf", ".dng", ".rw2", ".orf"}
