"""Strict directive schema. The model proposes; this module accepts or corrects."""
from __future__ import annotations

from .errors import PipelineError
from .presets import CATEGORY_PRESET, PRESET_IDS, get_preset

CATEGORIES = (
    "apparel_full",
    "apparel_bottoms",
    "apparel_tops",
    "apparel_flat",
    "bags",
    "footwear",
    "jewelry_small",
    "jewelry_long",
    "detail",
    "editorial",
    "other",
)

COMPOSITIONS = (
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
    "secondary_angle",
)

ROLES = ("primary", "secondary", "detail", "editorial")
ACTIONS = ("resize_reposition", "composite", "generative_extend", "preserve", "skip")
BACKGROUNDS = (
    "uniform_white",
    "uniform_offwhite",
    "uniform_gray",
    "solid_color",
    "gradient",
    "textured_studio",
    "environmental",
    "unknown",
)
HORIZONTAL = ("left", "center", "right")
VERTICAL = ("top", "center", "bottom")
UNIFORM_BACKGROUNDS = {"uniform_white", "uniform_offwhite", "uniform_gray", "solid_color"}

_CATEGORY_ALIASES = {
    "apparel": "apparel_full",
    "apparel_full": "apparel_full",
    "full_body": "apparel_full",
    "apparel_bottoms": "apparel_bottoms",
    "bottoms": "apparel_bottoms",
    "pants": "apparel_bottoms",
    "apparel_tops": "apparel_tops",
    "tops": "apparel_tops",
    "apparel_flat": "apparel_flat",
    "flat": "apparel_flat",
    "bags": "bags",
    "bag": "bags",
    "footwear": "footwear",
    "shoes": "footwear",
    "jewelry_small": "jewelry_small",
    "jewelry": "jewelry_small",
    "rings": "jewelry_small",
    "jewelry_long": "jewelry_long",
    "necklace": "jewelry_long",
    "detail": "detail",
    "macro": "detail",
    "editorial": "editorial",
    "lifestyle": "editorial",
    "other": "other",
}

_COMPOSITION_ALIASES = {
    "full_body": "full_body_model",
    "full_body_model": "full_body_model",
    "modeled_full": "full_body_model",
    "waist_down": "waist_down_model",
    "waist_down_model": "waist_down_model",
    "modeled_bottoms": "waist_down_model",
    "pants_on_model": "waist_down_model",
    "neck_down": "neck_down_tops",
    "neck_down_tops": "neck_down_tops",
    "modeled_tops": "neck_down_tops",
    "flat_lay": "flat_garment",
    "flat_garment": "flat_garment",
    "flat": "flat_garment",
    "bag": "bag",
    "bags": "bag",
    "footwear": "footwear",
    "shoes": "footwear",
    "ring": "ring_small_jewelry",
    "rings": "ring_small_jewelry",
    "ring_small_jewelry": "ring_small_jewelry",
    "necklace": "necklace_long_jewelry",
    "necklace_long_jewelry": "necklace_long_jewelry",
    "detail": "detail_macro",
    "macro": "detail_macro",
    "detail_macro": "detail_macro",
    "close_up": "detail_macro",
    "editorial": "editorial_lifestyle",
    "editorial_lifestyle": "editorial_lifestyle",
    "lifestyle": "editorial_lifestyle",
    "secondary": "secondary_angle",
    "secondary_angle": "secondary_angle",
}

_BACKGROUND_ALIASES = {
    "white": "uniform_white",
    "pure_white": "uniform_white",
    "uniform_white": "uniform_white",
    "offwhite": "uniform_offwhite",
    "off_white": "uniform_offwhite",
    "uniform_offwhite": "uniform_offwhite",
    "gray": "uniform_gray",
    "grey": "uniform_gray",
    "uniform_gray": "uniform_gray",
    "uniform_grey": "uniform_gray",
    "solid": "solid_color",
    "solid_color": "solid_color",
    "gradient": "gradient",
    "textured": "textured_studio",
    "textured_studio": "textured_studio",
    "studio": "textured_studio",
    "environmental": "environmental",
    "editorial": "environmental",
    "lifestyle": "environmental",
    "unknown": "unknown",
}

_ROLE_ALIASES = {
    "primary": "primary",
    "hero": "primary",
    "product": "primary",
    "secondary": "secondary",
    "angle": "secondary",
    "detail": "detail",
    "macro": "detail",
    "close_up": "detail",
    "editorial": "editorial",
    "lifestyle": "editorial",
}


def _token(value) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in {0, 1}:
        return bool(value)
    token = _token(value)
    if token in {"true", "yes", "1"}:
        return True
    if token in {"false", "no", "0"}:
        return False
    return default


def _number(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clamp_fraction(value, fallback, corrections: list[str], field: str):
    number = _number(value)
    if number is None:
        return fallback
    if number < 0.35 or number > 0.95:
        corrections.append(f"{field}_out_of_range")
        return fallback
    if fallback is not None and abs(number - float(fallback)) > 0.05:
        corrections.append(f"{field}_replaced_with_preset")
        return fallback
    return number


def _blank(preset_id: str, settings: dict) -> dict:
    preset = get_preset(settings, preset_id)
    return {
        "classification": {
            "category": next((key for key, item in CATEGORY_PRESET.items() if item == preset_id), "other"),
            "composition": preset_id if preset_id in COMPOSITIONS else "secondary_angle",
            "image_role": "detail" if preset_id == "detail_macro" else "editorial" if preset_id == "editorial_lifestyle" else "primary",
            "has_person": preset_id in {"full_body_model", "waist_down_model", "neck_down_tops"},
            "is_detail": preset_id == "detail_macro",
            "confidence": 0.0,
        },
        "background": {"type": "unknown", "preserve": True},
        "normalization": {
            "action": "preserve" if preset["fit"] == "preserve" else "resize_reposition",
            "preset": preset_id,
            "target_height_fraction": preset.get("target_height_fraction"),
            "target_width_fraction": preset.get("target_width_fraction"),
            "horizontal_anchor": preset["horizontal_anchor"],
            "vertical_anchor": preset["vertical_anchor"],
            "preserve_crop": bool(preset.get("preserve_crop")),
        },
        "constraints": {
            "preserve_product_geometry": True,
            "preserve_product_color": True,
            "allow_subject_regeneration": False,
            "allow_outpainting": False,
        },
        "requires_review": False,
        "corrections": [],
    }


def directive_for(composition: str, settings: dict, **overrides) -> dict:
    """A valid directive for tests and operator overrides."""
    preset_id = _COMPOSITION_ALIASES.get(_token(composition), composition)
    if preset_id not in PRESET_IDS:
        preset_id = "flat_garment"
    directive = _blank(preset_id, settings)
    directive["classification"]["confidence"] = 0.96
    directive["classification"]["composition"] = preset_id
    directive["background"]["type"] = "uniform_gray"
    for key, value in overrides.items():
        if key in directive["classification"]:
            directive["classification"][key] = value
        elif key in directive["normalization"]:
            directive["normalization"][key] = value
        elif key in directive["constraints"]:
            directive["constraints"][key] = value
        elif key in {"requires_review"}:
            directive[key] = value
        elif key == "background":
            directive["background"]["type"] = value
    return sanitize(directive, settings)


def sanitize(raw, settings: dict) -> dict:
    """Return a directive the processor is allowed to run.

    Harmless aliases are rewritten. Contradictions are corrected and marked
    for review. A payload that is not an object is rejected.
    """
    if not isinstance(raw, dict):
        raise PipelineError("invalid_json", "The model did not return a JSON object.")
    corrections: list[str] = []
    review = _bool(raw.get("requires_review"), False)

    classification = raw.get("classification") if isinstance(raw.get("classification"), dict) else {}
    background = raw.get("background") if isinstance(raw.get("background"), dict) else {}
    normalization = raw.get("normalization") if isinstance(raw.get("normalization"), dict) else {}
    constraints = raw.get("constraints") if isinstance(raw.get("constraints"), dict) else {}
    if not classification and not normalization:
        raise PipelineError("invalid_json", "The model JSON has no classification.")

    category = _CATEGORY_ALIASES.get(_token(classification.get("category")))
    if category is None:
        corrections.append("category_corrected")
        category = "other"
        review = True

    composition = _COMPOSITION_ALIASES.get(_token(classification.get("composition")))
    preset_token = _COMPOSITION_ALIASES.get(_token(normalization.get("preset")))
    if composition is None and preset_token in COMPOSITIONS:
        composition = preset_token
        corrections.append("composition_from_preset")
    if composition is None:
        corrections.append("composition_corrected")
        composition = "secondary_angle"
        review = True

    role = _ROLE_ALIASES.get(_token(classification.get("image_role")))
    if role is None:
        role = "detail" if _bool(classification.get("is_detail"), False) else "primary"
        if classification.get("image_role"):
            corrections.append("role_corrected")
            review = True

    is_detail = _bool(classification.get("is_detail"), False) or role == "detail" or composition == "detail_macro"
    if role == "editorial" or composition == "editorial_lifestyle":
        role = "editorial"

    confidence = _number(classification.get("confidence"))
    if confidence is None:
        confidence = 0.0
        corrections.append("confidence_missing")
        review = True
    confidence = max(0.0, min(1.0, confidence))

    if composition == "secondary_angle":
        preset_id = preset_token if preset_token in PRESET_IDS else CATEGORY_PRESET.get(category, "flat_garment")
    elif composition in PRESET_IDS:
        preset_id = composition
    else:
        preset_id = CATEGORY_PRESET.get(category, "flat_garment")
    if preset_token in PRESET_IDS and preset_token != preset_id and composition in PRESET_IDS:
        corrections.append("preset_followed_composition")
    elif preset_token in PRESET_IDS:
        preset_id = preset_token
    if is_detail or role == "detail":
        if preset_id != "detail_macro":
            corrections.append("detail_forced_preserve")
        preset_id = "detail_macro"
        role = "detail"
        is_detail = True
    elif role == "editorial":
        if preset_id != "editorial_lifestyle":
            corrections.append("editorial_forced_preserve")
            review = True
        preset_id = "editorial_lifestyle"

    try:
        preset = get_preset(settings, preset_id)
    except KeyError as err:
        raise PipelineError("invalid_json", "That preset is not configured.") from err

    action = _token(normalization.get("action"))
    if action not in ACTIONS:
        action = "preserve" if preset["fit"] == "preserve" else "resize_reposition"
        if normalization.get("action"):
            corrections.append("action_corrected")
            review = True
    if preset["fit"] == "preserve" and action in {"resize_reposition", "composite", "generative_extend"}:
        corrections.append("preserve_framing")
        action = "preserve"
    if action == "generative_extend" and _token(background.get("type")) in {*_alias_uniform(), "uniform_white", "uniform_offwhite", "uniform_gray", "solid_color"}:
        corrections.append("uniform_background_stays_geometric")
        action = "resize_reposition"

    background_type = _BACKGROUND_ALIASES.get(_token(background.get("type")), "unknown")
    if background.get("type") and background_type == "unknown" and _token(background.get("type")) not in {"unknown", ""}:
        corrections.append("background_corrected")

    horizontal = _token(normalization.get("horizontal_anchor")) or preset["horizontal_anchor"]
    vertical = _token(normalization.get("vertical_anchor")) or preset["vertical_anchor"]
    if horizontal not in HORIZONTAL:
        corrections.append("horizontal_anchor_corrected")
        horizontal = preset["horizontal_anchor"]
    if vertical not in VERTICAL:
        corrections.append("vertical_anchor_corrected")
        vertical = preset["vertical_anchor"]

    height = _clamp_fraction(
        normalization.get("target_height_fraction"),
        preset.get("target_height_fraction"),
        corrections,
        "target_height_fraction",
    )
    width = _clamp_fraction(
        normalization.get("target_width_fraction"),
        preset.get("target_width_fraction"),
        corrections,
        "target_width_fraction",
    )
    if height is None:
        height = preset.get("target_height_fraction")
    if width is None:
        width = preset.get("target_width_fraction")

    geometry = _bool(constraints.get("preserve_product_geometry"), True)
    color = _bool(constraints.get("preserve_product_color"), True)
    regenerate = _bool(constraints.get("allow_subject_regeneration"), False)
    outpaint = _bool(constraints.get("allow_outpainting"), action == "generative_extend")
    if not geometry:
        corrections.append("geometry_locked")
        review = True
        geometry = True
    if not color:
        corrections.append("color_locked")
        review = True
        color = True
    if regenerate:
        corrections.append("regeneration_refused")
        review = True
        regenerate = False
    if action != "generative_extend":
        outpaint = False
    if is_detail or role == "editorial":
        outpaint = False
        action = "skip" if action == "skip" else "preserve"

    has_person = _bool(classification.get("has_person"), preset_id in {"full_body_model", "waist_down_model", "neck_down_tops"})
    if preset_id == "full_body_model" and not has_person:
        corrections.append("full_body_without_person")
        review = True

    if confidence < float(settings.get("confidence_threshold") or 0.72):
        review = True

    directive = {
        "classification": {
            "category": category,
            "composition": composition if composition in COMPOSITIONS else "secondary_angle",
            "image_role": role if role in ROLES else "primary",
            "has_person": has_person,
            "is_detail": is_detail,
            "confidence": round(confidence, 4),
        },
        "background": {
            "type": background_type,
            "preserve": _bool(background.get("preserve"), True),
        },
        "normalization": {
            "action": action,
            "preset": preset_id,
            "target_height_fraction": height,
            "target_width_fraction": width,
            "horizontal_anchor": horizontal,
            "vertical_anchor": vertical,
            "preserve_crop": _bool(normalization.get("preserve_crop"), bool(preset.get("preserve_crop"))),
        },
        "constraints": {
            "preserve_product_geometry": geometry,
            "preserve_product_color": color,
            "allow_subject_regeneration": False,
            "allow_outpainting": outpaint,
        },
        "requires_review": review,
        "corrections": corrections,
    }
    return directive


def _alias_uniform() -> set[str]:
    return {"white", "gray", "grey", "offwhite", "off_white", "solid"}


def apply_operator_preset(directive: dict, preset_id: str, settings: dict) -> dict:
    token = _COMPOSITION_ALIASES.get(_token(preset_id))
    if token not in PRESET_IDS:
        raise PipelineError("invalid_json", "That preset is not configured.")
    prepared = {
        "classification": dict(directive.get("classification") or {}),
        "background": dict(directive.get("background") or {}),
        "normalization": dict(directive.get("normalization") or {}),
        "constraints": dict(directive.get("constraints") or {}),
        "requires_review": directive.get("requires_review"),
    }
    if token not in {"detail_macro", "editorial_lifestyle"}:
        prepared["classification"]["is_detail"] = False
        if prepared["classification"].get("image_role") in {"detail", "editorial"}:
            prepared["classification"]["image_role"] = "primary"
        prepared["classification"]["composition"] = token
    updated = sanitize(prepared, settings)
    preset = get_preset(settings, token)
    updated["normalization"]["preset"] = token
    updated["normalization"]["action"] = "preserve" if preset["fit"] == "preserve" else "resize_reposition"
    updated["normalization"]["target_height_fraction"] = preset.get("target_height_fraction")
    updated["normalization"]["target_width_fraction"] = preset.get("target_width_fraction")
    updated["normalization"]["horizontal_anchor"] = preset["horizontal_anchor"]
    updated["normalization"]["vertical_anchor"] = preset["vertical_anchor"]
    updated["normalization"]["preserve_crop"] = bool(preset.get("preserve_crop"))
    if token in COMPOSITIONS:
        updated["classification"]["composition"] = token
    updated["classification"]["is_detail"] = token == "detail_macro"
    updated["classification"]["image_role"] = "detail" if token == "detail_macro" else "editorial" if token == "editorial_lifestyle" else updated["classification"]["image_role"]
    if "operator_preset" not in updated["corrections"]:
        updated["corrections"].append("operator_preset")
    updated["constraints"]["allow_outpainting"] = False
    updated["constraints"]["allow_subject_regeneration"] = False
    return updated


def apply_exceptions(directive: dict, metadata: dict, settings: dict) -> dict:
    if directive["classification"]["image_role"] in {"detail", "editorial"} or directive["classification"]["is_detail"]:
        return directive
    product_type = str(metadata.get("product_type") or "").casefold()
    title = str(metadata.get("title") or "").casefold()
    for rule in settings.get("exceptions") or []:
        if not isinstance(rule, dict):
            continue
        match = rule.get("match") if isinstance(rule.get("match"), dict) else {}
        preset_id = _COMPOSITION_ALIASES.get(_token(rule.get("preset")))
        if preset_id not in PRESET_IDS:
            continue
        wanted_type = str(match.get("product_type") or "").casefold()
        wanted_title = str(match.get("title_contains") or "").casefold()
        if wanted_type and wanted_type != product_type:
            continue
        if wanted_title and wanted_title not in title:
            continue
        if not wanted_type and not wanted_title:
            continue
        return apply_operator_preset(directive, preset_id, settings)
    return directive
