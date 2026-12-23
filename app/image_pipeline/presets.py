"""Category presets. Numbers live in settings, not in the processor."""
from __future__ import annotations

import json

PRESET_IDS = (
    "full_body_model",
    "waist_down_model",
    "neck_down_tops",
    "flat_garment",
    "bag",
    "footwear",
    "ring_small_jewelry",
    "necklace_long_jewelry",
    "detail_macro",
    "editorial_lifestyle",
)

# Starting points. Settings can replace any of these.
_PRESETS = {
    "full_body_model": {
        "id": "full_body_model",
        "label": "Full-body model",
        "fit": "height",
        "target_height_fraction": 0.88,
        "target_width_fraction": None,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "top",
        "margins": {"top": 0.04, "bottom": 0.05, "left": 0.08, "right": 0.08},
        "max_upscale": None,
        "preserve_crop": False,
        "background": "extend",
        "allowed_operations": ["resize", "reposition", "extend_canvas", "crop_whitespace"],
        "trim_protrusions": False,
    },
    "waist_down_model": {
        "id": "waist_down_model",
        "label": "Waist-down pants on model",
        "fit": "height",
        "target_height_fraction": 0.86,
        "target_width_fraction": None,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "top",
        "margins": {"top": 0.05, "bottom": 0.06, "left": 0.10, "right": 0.10},
        "max_upscale": None,
        "preserve_crop": True,
        "background": "extend",
        "allowed_operations": ["resize", "reposition", "extend_canvas", "crop_whitespace"],
        "trim_protrusions": False,
    },
    "neck_down_tops": {
        "id": "neck_down_tops",
        "label": "Neck-down tops on model",
        "fit": "width",
        "target_height_fraction": None,
        "target_width_fraction": 0.80,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "top",
        "margins": {"top": 0.06, "bottom": 0.08, "left": 0.08, "right": 0.08},
        "max_upscale": None,
        "preserve_crop": True,
        "background": "extend",
        "allowed_operations": ["resize", "reposition", "extend_canvas", "crop_whitespace"],
        "trim_protrusions": False,
    },
    "flat_garment": {
        "id": "flat_garment",
        "label": "Flat garment",
        "fit": "max_dimension",
        "target_height_fraction": None,
        "target_width_fraction": None,
        "target_fraction": 0.82,
        "horizontal_anchor": "center",
        "vertical_anchor": "center",
        "margins": {"top": 0.08, "bottom": 0.08, "left": 0.08, "right": 0.08},
        "max_upscale": None,
        "preserve_crop": False,
        "background": "extend",
        "allowed_operations": ["resize", "reposition", "extend_canvas", "crop_whitespace"],
        "trim_protrusions": False,
    },
    "bag": {
        "id": "bag",
        "label": "Bag",
        "fit": "width",
        "target_height_fraction": None,
        "target_width_fraction": 0.72,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "center",
        "margins": {"top": 0.12, "bottom": 0.12, "left": 0.12, "right": 0.12},
        "max_upscale": None,
        "preserve_crop": False,
        "background": "extend",
        "allowed_operations": ["resize", "reposition", "extend_canvas", "crop_whitespace", "composite"],
        "trim_protrusions": True,
    },
    "footwear": {
        "id": "footwear",
        "label": "Footwear",
        "fit": "width",
        "target_height_fraction": None,
        "target_width_fraction": 0.75,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "center",
        "margins": {"top": 0.12, "bottom": 0.12, "left": 0.10, "right": 0.10},
        "max_upscale": None,
        "preserve_crop": False,
        "background": "extend",
        "allowed_operations": ["resize", "reposition", "extend_canvas", "crop_whitespace"],
        "trim_protrusions": True,
    },
    "ring_small_jewelry": {
        "id": "ring_small_jewelry",
        "label": "Rings and small jewelry",
        "fit": "width",
        "target_height_fraction": None,
        "target_width_fraction": 0.50,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "center",
        "margins": {"top": 0.18, "bottom": 0.18, "left": 0.18, "right": 0.18},
        "max_upscale": None,
        "preserve_crop": False,
        "background": "extend",
        "allowed_operations": ["resize", "reposition", "extend_canvas", "crop_whitespace"],
        "trim_protrusions": False,
    },
    "necklace_long_jewelry": {
        "id": "necklace_long_jewelry",
        "label": "Necklaces and long jewelry",
        "fit": "height",
        "target_height_fraction": 0.75,
        "target_width_fraction": None,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "center",
        "margins": {"top": 0.08, "bottom": 0.10, "left": 0.18, "right": 0.18},
        "max_upscale": None,
        "preserve_crop": False,
        "background": "extend",
        "allowed_operations": ["resize", "reposition", "extend_canvas", "crop_whitespace"],
        "trim_protrusions": False,
    },
    "detail_macro": {
        "id": "detail_macro",
        "label": "Detail or macro",
        "fit": "preserve",
        "target_height_fraction": None,
        "target_width_fraction": None,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "center",
        "margins": {"top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
        "max_upscale": None,
        "preserve_crop": True,
        "background": "pad",
        "allowed_operations": ["pad", "proportional_resize"],
        "trim_protrusions": False,
    },
    "editorial_lifestyle": {
        "id": "editorial_lifestyle",
        "label": "Editorial or lifestyle",
        "fit": "preserve",
        "target_height_fraction": None,
        "target_width_fraction": None,
        "target_fraction": None,
        "horizontal_anchor": "center",
        "vertical_anchor": "center",
        "margins": {"top": 0.0, "bottom": 0.0, "left": 0.0, "right": 0.0},
        "max_upscale": None,
        "preserve_crop": True,
        "background": "pad",
        "allowed_operations": ["pad", "proportional_resize"],
        "trim_protrusions": False,
    },
}

CATEGORY_PRESET = {
    "apparel_full": "full_body_model",
    "apparel_bottoms": "waist_down_model",
    "apparel_tops": "neck_down_tops",
    "apparel_flat": "flat_garment",
    "bags": "bag",
    "footwear": "footwear",
    "jewelry_small": "ring_small_jewelry",
    "jewelry_long": "necklace_long_jewelry",
    "detail": "detail_macro",
    "editorial": "editorial_lifestyle",
    "other": "flat_garment",
}


def default_presets() -> dict:
    return json.loads(json.dumps(_PRESETS))


def copy_preset(preset: dict) -> dict:
    return json.loads(json.dumps(preset))


def merge_preset(base: dict, incoming: dict | None) -> dict:
    merged = copy_preset(base)
    if not isinstance(incoming, dict):
        return merged
    for key in (
        "label",
        "fit",
        "target_height_fraction",
        "target_width_fraction",
        "target_fraction",
        "horizontal_anchor",
        "vertical_anchor",
        "max_upscale",
        "preserve_crop",
        "background",
        "trim_protrusions",
    ):
        if key in incoming:
            merged[key] = incoming[key]
    if isinstance(incoming.get("margins"), dict):
        margins = dict(merged["margins"])
        for side in ("top", "bottom", "left", "right"):
            if side in incoming["margins"]:
                margins[side] = incoming["margins"][side]
        merged["margins"] = margins
    if isinstance(incoming.get("allowed_operations"), list):
        merged["allowed_operations"] = [str(item) for item in incoming["allowed_operations"]]
    merged["id"] = base["id"]
    return merged


def get_preset(settings: dict, preset_id: str) -> dict:
    found = (settings.get("presets") or {}).get(preset_id)
    if not isinstance(found, dict):
        raise KeyError(preset_id)
    preset = copy_preset(found)
    preset["id"] = preset_id
    return preset
