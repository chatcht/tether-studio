"""Choose and apply a measurable transform."""
from __future__ import annotations

from pathlib import Path

from .raster import paint_white_ground, render


def choose_method(directive: dict, preset: dict, measurements: dict) -> str:
    action = directive["normalization"]["action"]
    if action == "skip":
        return "skip"
    if action == "preserve" or preset.get("fit") == "preserve":
        return "preserve"
    if action == "composite" and measurements.get("uniform_background") and "composite" in (preset.get("allowed_operations") or []):
        return "composite"
    if preset.get("id") == "footwear" and measurements.get("background_separable") and _cream_ground(measurements.get("background_color")):
        return "white"
    return "geometric"


def _cream_ground(color) -> bool:
    if not color or len(color) < 3:
        return False
    luma = (int(color[0]) + int(color[1]) + int(color[2])) / 3
    return luma < 240


def background_color(measurements: dict, settings: dict) -> tuple[int, int, int]:
    policy = settings.get("background_policy") or "preserve_original"
    sampled = tuple(int(channel) for channel in measurements.get("background_color") or (244, 244, 242))
    if policy == "neutral":
        return parse_hex(settings.get("neutral_color") or "#f4f4f2")
    if policy == "match_reference" and settings.get("reference_color"):
        return parse_hex(settings["reference_color"])
    if policy == "auto" and not measurements.get("uniform_background"):
        return parse_hex(settings.get("neutral_color") or "#f4f4f2")
    return sampled


def parse_hex(value: str) -> tuple[int, int, int]:
    text = str(value or "").strip().lstrip("#")
    if len(text) != 6:
        return (244, 244, 242)
    try:
        return tuple(int(text[index : index + 2], 16) for index in (0, 2, 4))
    except ValueError:
        return (244, 244, 242)


def render_plan(source: Path, dest: Path, placed: dict, color: tuple[int, int, int], quality: int, method: str) -> tuple[str, tuple[int, int, int]]:
    """Draw the plan. A footwear cream ground is replaced with white before it is scaled."""
    painted = None
    render_source = source
    render_color = color
    render_method = method
    if method == "white":
        painted = paint_white_ground(source)
        if painted is None:
            render_method = "geometric"
        else:
            render_source = painted
            render_color = (255, 255, 255)
    try:
        render(render_source, dest, placed, render_color, quality, composite=render_method == "composite")
    finally:
        if painted is not None:
            painted.unlink(missing_ok=True)
    return render_method, render_color
