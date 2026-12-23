"""Placement math. One scale for both axes, so the product is never stretched."""
from __future__ import annotations

# A model already cut off by the photo still needs background under that edge.
BOTTOM_CLEARANCE = 0.22


def plan(source_w: int, source_h: int, subject: dict, preset: dict, canvas_w: int, canvas_h: int, max_upscale: float) -> dict:
    margins = _margins(preset)
    fit = preset.get("fit") or "height"
    subject_w = max(1, int(subject["w"]))
    subject_h = max(1, int(subject["h"]))
    subject_x = int(subject["x"])
    subject_y = int(subject["y"])
    limited = "target"
    if fit == "preserve":
        scale = min(canvas_w / source_w, canvas_h / source_h)
        limited = "preserve"
    elif fit == "width":
        target = float(preset.get("target_width_fraction") or 0.75)
        scale = (target * canvas_w) / subject_w
    elif fit == "max_dimension":
        target = float(preset.get("target_fraction") or 0.82)
        scale = min((target * canvas_w) / subject_w, (target * canvas_h) / subject_h)
    else:
        target = float(preset.get("target_height_fraction") or 0.86)
        scale = (target * canvas_h) / subject_h

    if fit != "preserve":
        safe_w = canvas_w * max(0.2, 1 - margins["left"] - margins["right"])
        safe_h = canvas_h * max(0.2, 1 - margins["top"] - margins["bottom"])
        if subject_w * scale > safe_w:
            scale = safe_w / subject_w
            limited = "margin"
        if subject_h * scale > safe_h:
            scale = safe_h / subject_h
            limited = "margin"
    if scale > max_upscale:
        scale = max_upscale
        limited = "upscale"
    # A neck-down crop is cut at the chest on purpose. Fill the frame so that
    # edge stays on the canvas bottom instead of floating above an empty field.
    if preset.get("id") == "neck_down_tops" and _cut_off_at_bottom(subject, source_h):
        scale = canvas_h / source_h
        if scale > max_upscale:
            scale = max_upscale
            limited = "upscale"
        else:
            limited = "frame"
    floor = limited != "frame" and fit != "preserve" and _cut_off_at_bottom(subject, source_h)
    if floor:
        clearance = max(margins["bottom"], BOTTOM_CLEARANCE)
        room_h = canvas_h * max(0.2, 1 - margins["top"] - clearance)
        room_w = canvas_w * max(0.2, 1 - margins["left"] - margins["right"])
        fitted = min(room_h / source_h, room_w / source_w)
        scale = min(scale, fitted)
        limited = "bottom_clearance"
    scale = max(scale, 1 / max(source_w, source_h))

    applied = scale
    scaled_w = max(1, int(round(source_w * applied)))
    applied = scaled_w / source_w
    scaled_h = max(1, int(round(source_h * applied)))

    sub_w = subject_w * applied
    sub_h = subject_h * applied
    sub_x = subject_x * applied
    sub_y = subject_y * applied

    if limited == "frame":
        offset_x = (canvas_w - scaled_w) / 2
        offset_y = 0
    elif fit == "preserve" or limited == "bottom_clearance":
        offset_x = (canvas_w - scaled_w) / 2
        offset_y = margins["top"] * canvas_h if limited == "bottom_clearance" else (canvas_h - scaled_h) / 2
    else:
        offset_x = _anchor_offset(
            preset.get("horizontal_anchor") or "center",
            canvas_w,
            sub_w,
            sub_x,
            margins["left"],
            margins["right"],
            axis="x",
        )
        offset_y = _anchor_offset(
            preset.get("vertical_anchor") or "center",
            canvas_h,
            sub_h,
            sub_y,
            margins["top"],
            margins["bottom"],
            axis="y",
        )
        offset_x = _shift_inside(offset_x, sub_x, sub_w, canvas_w)
        offset_y = _shift_inside(offset_y, sub_y, sub_h, canvas_h)

    offset_x_i = int(round(offset_x))
    offset_y_i = int(round(offset_y))
    out_x = offset_x_i + sub_x
    out_y = offset_y_i + sub_y
    clipped = out_x < -1 or out_y < -1 or out_x + sub_w > canvas_w + 1 or out_y + sub_h > canvas_h + 1
    uncovered = _uncovered(offset_x_i, offset_y_i, scaled_w, scaled_h, canvas_w, canvas_h)
    return {
        "scale": round(applied, 6),
        "limited_by": limited,
        "method": "preserve" if fit == "preserve" else "geometric",
        "canvas_w": canvas_w,
        "canvas_h": canvas_h,
        "scaled_w": scaled_w,
        "scaled_h": scaled_h,
        "offset_x": offset_x_i,
        "offset_y": offset_y_i,
        "subject_output": {
            "x": round(out_x, 2),
            "y": round(out_y, 2),
            "w": round(sub_w, 2),
            "h": round(sub_h, 2),
        },
        "width_fraction": sub_w / canvas_w,
        "height_fraction": sub_h / canvas_h,
        "top_fraction": out_y / canvas_h,
        "center_x_fraction": (out_x + sub_w / 2) / canvas_w,
        "center_y_fraction": (out_y + sub_h / 2) / canvas_h,
        "bottom_fraction": (out_y + sub_h) / canvas_h,
        "clipped_subject": clipped,
        "uncovered": round(uncovered, 4),
        "fit": fit,
    }


def _cut_off_at_bottom(subject: dict, source_h: int) -> bool:
    """The model runs into the bottom edge, so the frame has no floor under it."""
    bottom = int(subject["y"]) + int(subject["h"])
    return bottom >= int(source_h) * 0.97


def _margins(preset: dict) -> dict:
    raw = preset.get("margins") or {}
    return {
        "top": float(raw.get("top") or 0),
        "bottom": float(raw.get("bottom") or 0),
        "left": float(raw.get("left") or 0),
        "right": float(raw.get("right") or 0),
    }


def _anchor_offset(anchor: str, canvas: int, size: float, start: float, margin_a: float, margin_b: float, axis: str) -> float:
    if anchor in {"left", "top"}:
        desired = (margin_a * canvas)
    elif anchor in {"right", "bottom"}:
        desired = canvas - (margin_b * canvas) - size
    else:
        desired = (canvas - size) / 2
    return desired - start


def _shift_inside(offset: float, start: float, size: float, canvas: int) -> float:
    pos = offset + start
    if pos < 0:
        offset -= pos
    end = offset + start + size
    if end > canvas:
        offset -= end - canvas
    return offset


def _uncovered(x: int, y: int, width: int, height: int, canvas_w: int, canvas_h: int) -> float:
    left = max(0, x)
    top = max(0, y)
    right = min(canvas_w, x + width)
    bottom = min(canvas_h, y + height)
    covered = max(0, right - left) * max(0, bottom - top)
    return 1 - (covered / (canvas_w * canvas_h))


def working_preset(preset: dict, directive: dict) -> dict:
    """Use the directive's accepted anchors. Fit and target stay with the preset."""
    updated = dict(preset)
    updated["margins"] = dict(preset.get("margins") or {})
    normalization = directive.get("normalization") or {}
    if normalization.get("horizontal_anchor"):
        updated["horizontal_anchor"] = normalization["horizontal_anchor"]
    if normalization.get("vertical_anchor"):
        updated["vertical_anchor"] = normalization["vertical_anchor"]
    return updated
