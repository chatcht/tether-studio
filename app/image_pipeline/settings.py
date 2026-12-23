"""Configurable standards. Models and fractions are read from here."""
from __future__ import annotations

import json

from .paths import root
from .presets import PRESET_IDS, default_presets, merge_preset

PIPELINE_VERSION = 1

POLICIES = ("preserve_original", "neutral", "match_reference", "auto")
FORMATS = ("webp", "jpeg")

_FITS = {"height", "width", "max_dimension", "preserve"}
_ANCHORS_H = {"left", "center", "right"}
_ANCHORS_V = {"top", "center", "bottom"}


def default_settings() -> dict:
    return {
        "pipeline_version": PIPELINE_VERSION,
        "vision_model": "google/gemini-2.5-flash",
        "edit_model": "openai/gpt-image-2",
        "qa_model": "google/gemini-2.5-flash",
        "canvas": {"width": 1200, "height": 1600},
        "output_format": "webp",
        "quality": 92,
        "background_policy": "preserve_original",
        "neutral_color": "#f4f4f2",
        "reference_color": "",
        "max_upscale": 2.0,
        "confidence_threshold": 0.72,
        "generative_enabled": True,
        "qa_vision": True,
        "auto_approve": True,
        "concurrency": 2,
        "retries": 2,
        "qa": {"scale_tolerance": 0.03, "anchor_tolerance": 0.02},
        "presets": default_presets(),
        "exceptions": [],
    }


def _float_between(value, low: float, high: float, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as err:
        raise ValueError(f"{label} needs a number.") from err
    if number < low or number > high:
        raise ValueError(f"{label} must stay between {low} and {high}.")
    return number


def _merge(incoming: dict | None) -> dict:
    base = default_settings()
    if not isinstance(incoming, dict):
        return base
    for key in (
        "vision_model",
        "edit_model",
        "qa_model",
        "output_format",
        "background_policy",
        "neutral_color",
        "reference_color",
    ):
        if key in incoming and incoming[key] is not None:
            base[key] = str(incoming[key]).strip()
    if isinstance(incoming.get("canvas"), dict):
        if "width" in incoming["canvas"]:
            base["canvas"]["width"] = int(incoming["canvas"]["width"])
        if "height" in incoming["canvas"]:
            base["canvas"]["height"] = int(incoming["canvas"]["height"])
    for key in ("quality", "max_upscale", "confidence_threshold", "concurrency", "retries", "pipeline_version"):
        if key in incoming and incoming[key] is not None:
            base[key] = incoming[key]
    for key in ("generative_enabled", "qa_vision", "auto_approve"):
        if key in incoming:
            base[key] = bool(incoming[key])
    if isinstance(incoming.get("qa"), dict):
        for side in ("scale_tolerance", "anchor_tolerance"):
            if side in incoming["qa"]:
                base["qa"][side] = incoming["qa"][side]
    presets = default_presets()
    raw_presets = incoming.get("presets") if isinstance(incoming.get("presets"), dict) else {}
    for preset_id in PRESET_IDS:
        presets[preset_id] = merge_preset(presets[preset_id], raw_presets.get(preset_id))
    base["presets"] = presets
    if isinstance(incoming.get("exceptions"), list):
        base["exceptions"] = [item for item in incoming["exceptions"] if isinstance(item, dict)]
    return _validate(base)


def _validate(settings: dict) -> dict:
    if settings["output_format"] not in FORMATS:
        raise ValueError("Output format is webp or jpeg.")
    if settings["background_policy"] not in POLICIES:
        raise ValueError("Background policy is preserve, neutral, match reference, or auto.")
    for name in ("vision_model", "edit_model", "qa_model"):
        if not settings[name]:
            raise ValueError("Choose a model.")
    width = int(settings["canvas"]["width"])
    height = int(settings["canvas"]["height"])
    if width < 400 or width > 4000 or height < 400 or height > 4000:
        raise ValueError("Canvas size must stay between 400 and 4000 pixels.")
    settings["canvas"] = {"width": width, "height": height}
    settings["quality"] = int(_float_between(settings["quality"], 60, 100, "Quality"))
    settings["max_upscale"] = _float_between(settings["max_upscale"], 1, 4, "Maximum upscale")
    settings["confidence_threshold"] = _float_between(settings["confidence_threshold"], 0.3, 0.99, "Confidence")
    settings["concurrency"] = int(_float_between(settings["concurrency"], 1, 8, "Concurrency"))
    settings["retries"] = int(_float_between(settings["retries"], 0, 4, "Retries"))
    settings["qa"]["scale_tolerance"] = _float_between(settings["qa"]["scale_tolerance"], 0.005, 0.2, "Scale tolerance")
    settings["qa"]["anchor_tolerance"] = _float_between(settings["qa"]["anchor_tolerance"], 0.005, 0.2, "Anchor tolerance")
    color = str(settings.get("neutral_color") or "#f4f4f2")
    if len(color) != 7 or not color.startswith("#"):
        raise ValueError("Neutral color is a hex color like #f4f4f2.")
    settings["neutral_color"] = color.lower()
    reference = str(settings.get("reference_color") or "")
    if reference and (len(reference) != 7 or not reference.startswith("#")):
        raise ValueError("Reference color is a hex color.")
    settings["reference_color"] = reference.lower()
    for preset_id, preset in settings["presets"].items():
        if preset.get("fit") not in _FITS:
            raise ValueError(f"{preset.get('label') or preset_id} has an unknown fit.")
        if preset.get("horizontal_anchor") not in _ANCHORS_H or preset.get("vertical_anchor") not in _ANCHORS_V:
            raise ValueError(f"{preset.get('label') or preset_id} has an unknown anchor.")
        margins = preset.get("margins") or {}
        for side in ("top", "bottom", "left", "right"):
            margins[side] = _float_between(margins.get(side, 0), 0, 0.4, f"{preset_id} {side} margin")
        if margins["top"] + margins["bottom"] >= 0.9 or margins["left"] + margins["right"] >= 0.9:
            raise ValueError(f"{preset.get('label') or preset_id} margins leave no room for the product.")
        preset["margins"] = margins
        for field in ("target_height_fraction", "target_width_fraction", "target_fraction"):
            if preset.get(field) is None:
                continue
            preset[field] = _float_between(preset[field], 0.35, 0.95, f"{preset_id} {field}")
        if preset.get("max_upscale") is not None:
            preset["max_upscale"] = _float_between(preset["max_upscale"], 1, 4, f"{preset_id} upscale")
        preset["trim_protrusions"] = bool(preset.get("trim_protrusions"))
        preset["preserve_crop"] = bool(preset.get("preserve_crop"))
        preset["id"] = preset_id
    return settings


def settings_path():
    return root() / "settings.json"


def load_settings() -> dict:
    path = settings_path()
    if not path.is_file():
        return default_settings()
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default_settings()
    try:
        return _merge(raw)
    except ValueError:
        return default_settings()


def save_settings(incoming: dict) -> dict:
    merged = _merge(incoming)
    path = settings_path()
    path.write_text(json.dumps(merged, indent=2))
    return merged


def config_hash(settings: dict) -> str:
    import hashlib

    payload = {
        "pipeline_version": settings.get("pipeline_version"),
        "canvas": settings.get("canvas"),
        "output_format": settings.get("output_format"),
        "quality": settings.get("quality"),
        "max_upscale": settings.get("max_upscale"),
        "background_policy": settings.get("background_policy"),
        "neutral_color": settings.get("neutral_color"),
        "reference_color": settings.get("reference_color"),
        "generative_enabled": settings.get("generative_enabled"),
        "presets": settings.get("presets"),
        "exceptions": settings.get("exceptions"),
        "qa": settings.get("qa"),
        "vision_model": settings.get("vision_model"),
        "edit_model": settings.get("edit_model"),
        "qa_model": settings.get("qa_model"),
        "confidence_threshold": settings.get("confidence_threshold"),
        "auto_approve": settings.get("auto_approve"),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def preset_version(preset: dict) -> str:
    import hashlib

    raw = json.dumps(preset, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:12]
