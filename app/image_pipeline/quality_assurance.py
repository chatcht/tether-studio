"""Geometry checks, plus an optional vision pass. One correction, then a person."""
from __future__ import annotations


def evaluate(directive: dict, preset: dict, placed: dict, measured: dict, settings: dict, vision: dict | None = None) -> dict:
    tolerances = settings.get("qa") or {}
    scale_tol = float(tolerances.get("scale_tolerance") or 0.03)
    anchor_tol = float(tolerances.get("anchor_tolerance") or 0.02)
    intended = directive["normalization"]["action"] in {"resize_reposition", "composite", "generative_extend"} and preset.get("fit") != "preserve"
    reasons: list[str] = []
    correctable = False
    target = _target(preset)
    measured_fraction = _measured(preset, measured)

    if not intended:
        if measured.get("found") and placed.get("method") == "preserve":
            if abs(float(measured.get("width_fraction") or 0) - float(placed.get("width_fraction") or 0)) > 0.06:
                reasons.append("framing")
            if abs(float(measured.get("center_x_fraction") or 0) - float(placed.get("center_x_fraction") or 0)) > 0.06:
                reasons.append("framing")
        passed = not reasons
    else:
        held = placed.get("limited_by") in {"upscale", "margin", "bottom_clearance", "frame"}
        if placed.get("limited_by") == "frame":
            target = measured_fraction
            anchor_miss = []
        else:
            if target is not None and measured_fraction is not None and abs(measured_fraction - target) > scale_tol:
                reasons.append("scale")
                if not held:
                    correctable = True
            anchor_miss = _anchor_miss(preset, measured, anchor_tol)
            reasons.extend(anchor_miss)
            if anchor_miss and not held:
                correctable = True
            if measured.get("source_clipped"):
                reasons.append("clipped")
                if not held:
                    correctable = True
        passed = not reasons

    if vision:
        if vision.get("appearance_ok") is False:
            reasons.append("appearance")
            passed = False
            correctable = False
        if vision.get("background_ok") is False:
            reasons.append("background")
            passed = False
        if intended and vision.get("scale_ok") is False and "scale" not in reasons:
            reasons.append("scale")
            passed = False

    ratio = 1.0
    if intended and correctable and "scale" in reasons and measured_fraction and target:
        ratio = target / measured_fraction
    if "clipped" in reasons and correctable:
        ratio *= 0.97

    return {
        "passed": passed and not (vision and vision.get("appearance_ok") is False),
        "correctable": bool(correctable and intended and not passed),
        "correction_ratio": round(ratio, 4),
        "reasons": reasons,
        "intended": intended,
        "target_fraction": target,
        "measured_fraction": measured_fraction,
        "measurements": {
            "width_fraction": measured.get("width_fraction"),
            "height_fraction": measured.get("height_fraction"),
            "top_fraction": measured.get("top_fraction"),
            "center_x_fraction": measured.get("center_x_fraction"),
            "center_y_fraction": measured.get("center_y_fraction"),
            "found": measured.get("found"),
        },
        "tolerances": {"scale": scale_tol, "anchor": anchor_tol},
        "vision": vision,
    }


def retarget(preset: dict, ratio: float) -> dict:
    updated = dict(preset)
    updated["margins"] = dict(preset.get("margins") or {})
    if ratio <= 0:
        return updated
    fit = preset.get("fit")
    if fit == "width" and preset.get("target_width_fraction"):
        updated["target_width_fraction"] = float(preset["target_width_fraction"]) * ratio
    elif fit == "max_dimension" and preset.get("target_fraction"):
        updated["target_fraction"] = float(preset["target_fraction"]) * ratio
    elif preset.get("target_height_fraction"):
        updated["target_height_fraction"] = float(preset["target_height_fraction"]) * ratio
    return updated


def _target(preset: dict):
    fit = preset.get("fit")
    if fit == "width":
        return _float(preset.get("target_width_fraction"))
    if fit == "max_dimension":
        return _float(preset.get("target_fraction"))
    if fit == "preserve":
        return None
    return _float(preset.get("target_height_fraction"))


def _measured(preset: dict, measured: dict):
    fit = preset.get("fit")
    if fit == "width":
        return _float(measured.get("width_fraction"))
    if fit == "max_dimension":
        width = _float(measured.get("width_fraction")) or 0
        height = _float(measured.get("height_fraction")) or 0
        return max(width, height)
    return _float(measured.get("height_fraction"))


def _float(value):
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _anchor_miss(preset: dict, measured: dict, tolerance: float) -> list[str]:
    reasons = []
    margins = preset.get("margins") or {}
    horizontal = preset.get("horizontal_anchor") or "center"
    vertical = preset.get("vertical_anchor") or "center"
    if horizontal == "center":
        actual = _float(measured.get("center_x_fraction"))
        if actual is not None and abs(actual - 0.5) > tolerance:
            reasons.append("horizontal_anchor")
    elif horizontal == "left":
        actual = _float((measured.get("margins") or {}).get("left"))
        if actual is not None and abs(actual - float(margins.get("left") or 0)) > tolerance:
            reasons.append("horizontal_anchor")
    else:
        actual = _float((measured.get("margins") or {}).get("right"))
        if actual is not None and abs(actual - float(margins.get("right") or 0)) > tolerance:
            reasons.append("horizontal_anchor")
    if vertical == "top":
        actual = _float(measured.get("top_fraction"))
        if actual is not None and abs(actual - float(margins.get("top") or 0)) > tolerance:
            reasons.append("vertical_anchor")
    elif vertical == "bottom":
        actual = _float(measured.get("bottom_fraction"))
        expected = 1 - float(margins.get("bottom") or 0)
        if actual is not None and abs(actual - expected) > tolerance:
            reasons.append("vertical_anchor")
    else:
        actual = _float(measured.get("center_y_fraction"))
        if actual is not None and abs(actual - 0.5) > tolerance:
            reasons.append("vertical_anchor")
    return reasons
