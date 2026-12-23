"""Background extension only. The subject is not regenerated."""
from __future__ import annotations

import base64
from pathlib import Path

from .errors import PipelineError

PROMPT = """Extend only the existing studio background so the photograph fills the frame.

Do not change the product, the model, the pose, the garment length, the fit, the fabric, the color, the pattern, the jewelry, or the lighting on the subject.

Do not redraw a person. Do not invent parts of the product that were cropped on purpose.

Fill only empty or broken background. Keep the background color and gradient that are already there.
"""


def should_extend(directive: dict, settings: dict, placed: dict, measurements: dict) -> bool:
    if not settings.get("generative_enabled"):
        return False
    if directive["constraints"].get("allow_subject_regeneration"):
        return False
    if directive["normalization"]["action"] == "preserve" or placed.get("method") == "preserve":
        return False
    explicit = directive["normalization"]["action"] == "generative_extend" and directive["constraints"].get("allow_outpainting")
    if explicit and (not measurements.get("uniform_background") or placed.get("uncovered", 0) > 0.02):
        return True
    if measurements.get("uniform_background"):
        return False
    return placed.get("uncovered", 0) > 0.08 and directive["constraints"].get("allow_outpainting")


def default_edit(path: Path, settings: dict) -> tuple[bytes, float, int]:
    import time

    from ..http_util import http_json, openrouter_key

    key = openrouter_key()
    if not key:
        raise PipelineError("missing_key", "OpenRouter key is empty.")
    blob = path.read_bytes()
    data_url = "data:image/jpeg;base64," + base64.b64encode(blob).decode()
    model = settings.get("edit_model") or "openai/gpt-image-2"
    payload = {
        "model": model,
        "prompt": PROMPT,
        "input_references": [{"type": "image_url", "image_url": {"url": data_url}}],
    }
    started = time.time()
    try:
        status, body = http_json(
            "https://openrouter.ai/api/v1/images",
            payload=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "HTTP-Referer": "http://127.0.0.1:4173",
                "X-Title": "Tether Studio product photo normalize",
            },
            timeout=180,
        )
    except Exception as err:
        raise PipelineError("outpainting_failed", "Background extension timed out.") from err
    elapsed = int((time.time() - started) * 1000)
    if status != 200 or not isinstance(body, dict):
        raise PipelineError("outpainting_failed", f"Background extension failed ({status}).")
    return _image_bytes(body), 0.0, elapsed


def _image_bytes(body: dict) -> bytes:
    data = body.get("data")
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise PipelineError("outpainting_failed", "The editor returned no image.")
    item = data[0]
    encoded = str(item.get("b64_json") or "")
    if encoded:
        return base64.b64decode(encoded)
    url = str(item.get("url") or "")
    if url.startswith("data:"):
        _header, _, encoded = url.partition(",")
        return base64.b64decode(encoded)
    raise PipelineError("outpainting_failed", "The editor returned no image.")
