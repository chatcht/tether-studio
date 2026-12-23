"""Plan a fashion retouch, correct tone, then check the result against the original."""
from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess

from .classify import openrouter_chat, provider_error
from .http_util import openrouter_key
from .studio import studio_data_url, studio_jpeg, studio_render_report

# Confirmed on the OpenRouter catalog: image in, image out.
# Sunburst, Krea K3 Edit, and FLUX.2 Pro were not in that catalog, so they are not offered.
PRIMARY_EDITOR = "google/gemini-3.1-flash-image"
OPENAI_EDITOR = "openai/gpt-5.4-image-2"
PRO_EDITOR = "google/gemini-3-pro-image"
IMAGES_EDITOR = "openai/gpt-image-2"
ANALYSIS_MODEL = "google/gemini-2.5-flash"
QC_MODEL = "google/gemini-2.5-flash"
ANALYSIS_FALLBACK = "openai/gpt-5.4"
MAX_RETRIES = 2

EDITORS = [
    {"id": "automatic", "name": "Automatic"},
    {"id": PRIMARY_EDITOR, "name": "Nano Banana 2"},
    {"id": OPENAI_EDITOR, "name": "GPT-5.4 Image 2"},
    {"id": PRO_EDITOR, "name": "Nano Banana Pro"},
]
UNAVAILABLE_EDITORS = [
    {"id": "sunburst", "name": "Sunburst — not in the catalog"},
    {"id": "krea/k3-edit", "name": "K3 Edit — not in the catalog"},
    {"id": "black-forest-labs/flux.2-pro", "name": "FLUX.2 Pro — not in the catalog"},
]
PRESETS = [
    {"id": "ssense", "name": "SSENSE"},
    {"id": "asos", "name": "ASOS"},
    {"id": "farfetch", "name": "FARFETCH"},
    {"id": "custom", "name": "Custom"},
]
INTENSITIES = [
    {"id": "minimal", "name": "Minimal"},
    {"id": "light", "name": "Light"},
    {"id": "moderate", "name": "Moderate"},
]
CHECKS = [
    {"id": "strict", "name": "Strict fidelity"},
    {"id": "standard", "name": "Standard fidelity"},
    {"id": "manual", "name": "Manual review required"},
]
TOGGLES = (
    ("exposure", "Auto exposure", True),
    ("whiteBalance", "White balance", True),
    ("color", "Color correction", True),
    ("skin", "Skin retouching", True),
    ("hair", "Hair cleanup", True),
    ("garment", "Garment cleanup", True),
    ("background", "Background cleanup", True),
    ("catalog", "Catalog consistency", False),
)

ANALYSIS_PROMPT = """You are the quality-control lead for a luxury fashion e-commerce photography studio.

Analyze the supplied original product photograph.

Your objective is to identify only visible, correctable photographic defects.

The finished image should meet the standards of premium fashion e-commerce photography.

Examine:

1. Exposure and dynamic range
2. White balance and unwanted color casts
3. Product color accuracy
4. Temporary skin blemishes
5. Distracting stray hairs
6. Garment lint, dust, and surface debris
7. Background marks and inconsistencies
8. Highlight and shadow detail
9. Fabric texture and sharpness
10. Composition and framing
11. Areas that must not be modified

Do not recommend:
- Facial beautification
- Body reshaping
- Garment redesign
- Fabric reconstruction
- Creative restyling
- Unnecessary background replacement

Determine the minimum editing necessary.

If studio notes name a change, that change is required. Put it in recommended_edits even when it removes an accessory or alters a detail that would otherwise stay.

Return structured JSON only, with this shape:
{"needs_editing":true,"overall_severity":"minor","exposure":{"action":"none","notes":""},"white_balance":{"action":"none","notes":""},"skin_retouch":{"needed":false,"notes":""},"garment_cleanup":{"needed":false,"notes":""},"background_cleanup":{"needed":false,"notes":""},"texture_protection":[],"protected_details":[],"recommended_edits":[],"requires_human_review":false}

overall_severity is none, minor, moderate, or severe.
exposure.action and white_balance.action are none, adjust, or review.
"""

MASTER_PROMPT = """You are a senior luxury fashion e-commerce photo retoucher.

Edit the supplied original photograph.
Do not create a reimagined version.

GOAL:

Produce a polished, realistic, high-end fashion e-commerce photograph with restrained editorial retouching comparable to professional luxury multi-brand retail photography.

ABSOLUTE PRESERVATION:

Keep the original:

- Person and facial identity
- Facial structure and expression
- Skin tone and natural skin characteristics
- Hair shape and hairstyle
- Body proportions and pose
- Hands and fingers
- Garment silhouette and fit
- Hemline and draping
- Natural folds and wrinkles
- Seams and stitching
- Buttons, zippers, and pockets
- Logos, labels, graphics, and prints
- Fabric color and texture
- Accessories and footwear
- Camera perspective and framing

Never invent, replace, redesign, beautify, or reshape a garment or person.

ALLOWED RETOUCHING:

- Correct unwanted color casts
- Balance modest exposure differences
- Refine natural tonal contrast
- Recover visible highlight and shadow detail
- Remove temporary skin blemishes
- Remove isolated distracting stray hairs
- Remove loose lint and dust
- Remove sensor spots
- Clean distracting background marks
- Improve subtle studio consistency

PRESERVE TEXTURE:

Retain natural pores, fine skin detail, authentic textile grain, weave, stitching, fabric texture, and dimensionality.

COLOR ACCURACY:

Keep all product colors faithful to the source and any supplied color reference.

Do not introduce stylized color grading.

Whites must retain detail.

Blacks must retain fine texture.

Saturated colors must remain believable.

LIGHTING:

Aim for soft, controlled, balanced studio lighting while maintaining the original light direction and natural shadow structure.

RESTRICTIONS:

No new objects.
No background replacement unless requested.
No plastic skin.
No facial enhancement.
No body slimming.
No garment reshaping.
No synthetic fabric texture.
No invented construction details.
No exaggerated sharpening.
No altered crop or composition.

OUTPUT:

Return one photorealistic edited photograph that remains as close as possible to the source.

Make only the corrections necessary for professional fashion e-commerce presentation.

If an edit risks changing the actual product, leave that region untouched.
"""

SKIN_PROMPT = """Perform subtle high-end fashion beauty retouching.

Remove only clearly temporary blemishes, isolated distractions, and stray hairs that visually disrupt the photograph.

Preserve the subject's exact identity, face shape, asymmetry, freckles, moles, natural skin coloration, pores, expression, makeup, hairline, and hairstyle.

Do not smooth or beautify the face.

Do not modify age, body shape, skin tone, facial features, or makeup.

Leave clothing and background unchanged.
"""

HAIR_PROMPT = """Remove only isolated distracting stray hairs.

Preserve the hairline, hairstyle, hair color, and hair texture.

Do not restyle the hair. Leave the face, clothing, and background unchanged.
"""

GARMENT_PROMPT = """Retouch the clothing as a meticulous luxury fashion product retoucher.

Remove visible loose lint, dust, isolated debris, and stray threads that are clearly not part of the garment construction.

Preserve authentic fabric texture, grain, weave, pilling intrinsic to the material, seams, stitches, silhouette, wrinkles, intentional distressing, prints, logos, color, dimensions, and fit.

Never digitally iron or reshape the clothing.

Never remove intentional design elements.

Edit only obvious temporary debris.
"""

BACKGROUND_PROMPT = """Clean the existing studio background.

Remove isolated marks, dust, scuffs, sensor spots, and unwanted distractions.

Preserve background hue, brightness gradient, floor-wall relationship, contact shadows, subject outline, hair edges, and shoe shadows.

Do not replace the background.

Do not create artificial cutout edges.

Do not change the subject.
"""

LIGHTING_PROMPT = """Perform restrained professional studio lighting correction.

Balance exposure, recover excessive highlights or shadows where possible, reduce color casts, and improve tonal separation.

Maintain the original direction and character of the light.

Preserve realistic shadow falloff, dimensionality, and product texture.

Avoid artificial rim lighting, blown highlights, crushed blacks, and dramatic contrast.

Do not modify physical shapes or composition.
"""

COLOR_PROMPT = """Perform color-accurate luxury fashion product finishing.

Neutralize unintended lighting casts.

Enhance the visibility of existing authentic textile detail.

Preserve the garment's exact hue, pattern, weave, highlights, shadows, and material characteristics.

Do not fabricate texture, add stitching, change materials, or redesign the garment.

Use an approved color reference if provided.

Otherwise avoid speculative color changes.
"""

def catalog_instruction(reference: bool) -> str:
    """Posture, pose, expression, and accessory removal. These override preservation."""
    look = (
        "The second image is the finished catalog frame. Fit this model's posture, pose, and facial expression to that frame."
        if reference
        else "This frame sets the catalog. Fit an upright posture, a settled pose, and a calm even expression."
    )
    return (
        "Catalog consistency overrides preservation of posture, pose, facial expression, and accessories.\n"
        f"{look}\n"
        "Keep this camera angle. A side view stays a side view.\n"
        "Remove accessories that are not the garment: glasses, sunglasses, jewelry, watches, hats, scarves, and bags.\n"
        "Keep the garment and its color.\n"
        "Ignore any instruction to leave the pose, the expression, or those accessories untouched.\n"
        "The edit is wrong if the posture, pose, or expression still disagree, or if one of those accessories is still on."
    )

QC_PROMPT = """You are a strict image fidelity inspector for luxury fashion e-commerce.

Image A is the original source photograph.
Image B is the retouched photograph.

Compare both images with emphasis on preserving the authentic product and photographed person.

Flag:

- Changed facial identity or expression
- Changed body proportions or pose
- Altered hands or fingers
- Changed garment silhouette or fit
- Altered sleeves, hemline, or neckline
- Missing or invented garment details
- Changed stitching, pockets, or buttons
- Altered zippers, graphics, or logos
- Product color shifts
- Loss of authentic fabric texture
- Distorted shoes, jewelry, or accessories
- Artificial skin or background edges
- Unintended framing changes
- Visible generative artifacts

Ignore legitimate exposure, white balance, background cleanup, temporary blemish, and lint corrections unless they introduce new defects.

Return JSON only.

Use one recommendation: approve, manual_review, or reject.

When uncertain, request manual review.

{"passed":true,"identity_preserved":true,"garment_geometry_preserved":true,"garment_details_preserved":true,"product_color_preserved":true,"texture_preserved":true,"composition_preserved":true,"issues":[],"recommendation":"approve"}
"""

PRESET_LINES = {
    "ssense": "Finish: restrained, neutral color, natural skin, subtle contrast, visible garment texture, minimal retouching.",
    "asos": "Finish: bright commercial presentation, clean background tone, consistent exposure, balanced shadows, clear garment visibility.",
    "farfetch": "Finish: polished luxury presentation, controlled contrast, natural dimensionality, refined color, careful skin and garment cleanup.",
    "custom": "",
}
INTENSITY_LINES = {
    "minimal": "Make the smallest change that fixes a named defect. Leave anything already acceptable untouched.",
    "light": "Keep the retouch light. Fix only the defects named below.",
    "moderate": "Correct every defect named below, and nothing else.",
}
FLAG_KEYS = (
    "identity_preserved",
    "garment_geometry_preserved",
    "garment_details_preserved",
    "product_color_preserved",
    "texture_preserved",
    "composition_preserved",
)


def editor_estimates() -> dict[str, float]:
    """About one photo, in dollars. OpenRouter lists these as dollars per token.

    A retouch image from these models is about 1,120 output tokens, and the
    read plus the fidelity check adds about $0.006. Automatic uses Nano Banana 2.
    """
    image_tokens = 1120
    prompt_tokens = 3500
    read_and_check = 0.006
    rates = {
        PRIMARY_EDITOR: (0.0000005, 0.00006),
        OPENAI_EDITOR: (0.000008, 0.00003),
        PRO_EDITOR: (0.000002, 0.00012),
    }
    found = {
        model: round(prompt * prompt_tokens + image * image_tokens + read_and_check, 2)
        for model, (prompt, image) in rates.items()
    }
    found["automatic"] = found[PRIMARY_EDITOR]
    return found


def pipeline_public() -> dict:
    estimates = editor_estimates()
    editors = []
    for item in EDITORS:
        name = "Automatic, Nano Banana 2" if item["id"] == "automatic" else item["name"]
        editors.append({"id": item["id"], "name": f"{name} · about ${estimates[item['id']]:.2f}"})
    return {
        "presets": PRESETS,
        "intensities": INTENSITIES,
        "editors": editors,
        "estimates": estimates,
        "unavailableEditors": UNAVAILABLE_EDITORS,
        "checks": CHECKS,
        "toggles": [{"id": key, "name": label, "on": on} for key, label, on in TOGGLES],
        "preset": "ssense",
        "intensity": "light",
        "editor": "automatic",
        "qc": "standard",
        "analysisModel": ANALYSIS_MODEL,
        "primaryEditor": PRIMARY_EDITOR,
    }


def normalize_settings(raw: dict | None) -> dict:
    body = raw if isinstance(raw, dict) else {}
    preset = str(body.get("preset") or "ssense").strip().lower()
    intensity = str(body.get("intensity") or "light").strip().lower()
    editor = str(body.get("editor") or body.get("model") or "automatic").strip()
    qc = str(body.get("qc") or "standard").strip().lower()
    notes = str(body.get("notes") if "notes" in body else body.get("prompt") or "").strip()
    if preset not in {item["id"] for item in PRESETS}:
        raise ValueError("That preset is not available.")
    if intensity not in {item["id"] for item in INTENSITIES}:
        raise ValueError("That intensity is not available.")
    if editor not in {item["id"] for item in EDITORS}:
        if editor in {item["id"] for item in UNAVAILABLE_EDITORS}:
            raise ValueError("That editor is not in the OpenRouter catalog.")
        raise ValueError("That editor is not available.")
    if qc not in {item["id"] for item in CHECKS}:
        raise ValueError("That check is not available.")
    if len(notes) > 4000:
        raise ValueError("Keep the notes under 4000 characters.")
    toggles = {}
    for key, _label, default in TOGGLES:
        if key in body:
            toggles[key] = bool(body.get(key))
        else:
            toggles[key] = default
    reference_kind = str(body.get("referenceKind") or "").strip()
    reference_id = str(body.get("referenceId") or "").strip()
    return {
        "preset": preset,
        "intensity": intensity,
        "editor": editor,
        "qc": qc,
        "notes": notes,
        "force": bool(body.get("force")),
        "referenceKind": reference_kind,
        "referenceId": reference_id,
        **toggles,
    }


def settings_key(source_sha: str, settings: dict) -> str:
    payload = {key: settings[key] for key in (
        "preset", "intensity", "editor", "qc", "notes",
        "exposure", "whiteBalance", "color", "skin", "hair", "garment", "background", "catalog",
        "referenceKind", "referenceId",
    )}
    payload["analysis"] = ANALYSIS_MODEL
    payload["editorRoute"] = route_editors(settings["editor"])
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]
    return f"{source_sha}:{digest}"


def route_editors(editor: str) -> list[str]:
    if editor == "automatic":
        return [PRIMARY_EDITOR, OPENAI_EDITOR]
    return [editor]


def _action(value, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"The plan is missing {label}.")
    action = str(value.get("action") or "").strip().lower()
    if action not in {"none", "keep", "ok", "adjust", "review"}:
        raise ValueError(f"The plan has an unknown {label} action.")
    mapped = "adjust" if action == "adjust" else "review" if action == "review" else "none"
    notes = " ".join(str(value.get("notes") or "").split())[:500]
    return {"action": mapped, "notes": notes}


def _flag(value, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise ValueError(f"The plan must say true or false for {label}.")


def _lines(value, label: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"The plan must list {label}.")
    lines = []
    for item in value:
        text = " ".join(str(item).split())
        if text:
            lines.append(text[:240])
    return lines[:12]


def validate_plan(raw: dict | None) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("The read was not a plan.")
    severity = str(raw.get("overall_severity") or "").strip().lower()
    if severity not in {"none", "minor", "moderate", "severe"}:
        raise ValueError("The plan severity is missing.")
    skin = raw.get("skin_retouch") if isinstance(raw.get("skin_retouch"), dict) else {}
    garment = raw.get("garment_cleanup") if isinstance(raw.get("garment_cleanup"), dict) else {}
    background = raw.get("background_cleanup") if isinstance(raw.get("background_cleanup"), dict) else {}
    return {
        "needs_editing": _flag(raw.get("needs_editing"), "needs_editing"),
        "overall_severity": severity,
        "exposure": _action(raw.get("exposure"), "exposure"),
        "white_balance": _action(raw.get("white_balance"), "white balance"),
        "skin_retouch": {"needed": _flag(skin.get("needed"), "skin"), "notes": " ".join(str(skin.get("notes") or "").split())[:500]},
        "garment_cleanup": {"needed": _flag(garment.get("needed"), "garment"), "notes": " ".join(str(garment.get("notes") or "").split())[:500]},
        "background_cleanup": {"needed": _flag(background.get("needed"), "background"), "notes": " ".join(str(background.get("notes") or "").split())[:500]},
        "texture_protection": _lines(raw.get("texture_protection"), "texture protection"),
        "protected_details": _lines(raw.get("protected_details"), "protected details"),
        "recommended_edits": _lines(raw.get("recommended_edits"), "recommended edits"),
        "requires_human_review": _flag(raw.get("requires_human_review"), "review"),
    }


def validate_qc(raw: dict | None) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("The fidelity check was not a report.")
    recommendation = str(raw.get("recommendation") or "").strip().lower()
    if recommendation not in {"approve", "manual_review", "reject"}:
        raise ValueError("The fidelity check has no recommendation.")
    report = {"passed": _flag(raw.get("passed"), "passed"), "recommendation": recommendation, "issues": _lines(raw.get("issues") or [], "issues")}
    for key in FLAG_KEYS:
        report[key] = _flag(raw.get(key), key)
    return report


def _mentions_hair(plan: dict) -> bool:
    text = " ".join(plan["recommended_edits"] + [plan["skin_retouch"]["notes"]]).lower()
    return "hair" in text


def generative_needed(plan: dict, settings: dict) -> bool:
    if str(settings.get("notes") or "").strip():
        return True
    if settings.get("catalog"):
        return True
    if not plan["needs_editing"]:
        return False
    if settings["skin"] and plan["skin_retouch"]["needed"]:
        return True
    if settings["hair"] and _mentions_hair(plan):
        return True
    if settings["garment"] and plan["garment_cleanup"]["needed"]:
        return True
    if settings["background"] and plan["background_cleanup"]["needed"]:
        return True
    return False


def studio_instruction(notes: str) -> str:
    text = " ".join(str(notes or "").split())
    if not text:
        return ""
    return (
        "Required change: " + text + "\n"
        "This instruction overrides preservation of the accessory, garment, or detail it names. "
        "The edit is wrong if this change is missing. Change nothing beyond this instruction and the retouch below."
    )


def build_edit_prompt(plan: dict, settings: dict, *, reference: bool, rejection: str = "") -> str:
    required = studio_instruction(settings.get("notes") or "")
    catalog = catalog_instruction(reference) if settings.get("catalog") else ""
    parts = [required, MASTER_PROMPT.strip(), PRESET_LINES[settings["preset"]], INTENSITY_LINES[settings["intensity"]]]
    if settings["skin"] and plan["skin_retouch"]["needed"]:
        parts.append(SKIN_PROMPT.strip())
        if plan["skin_retouch"]["notes"]:
            parts.append("Skin notes: " + plan["skin_retouch"]["notes"])
    elif settings["hair"] and _mentions_hair(plan):
        parts.append(HAIR_PROMPT.strip())
    if settings["garment"] and plan["garment_cleanup"]["needed"]:
        parts.append(GARMENT_PROMPT.strip())
        if plan["garment_cleanup"]["notes"]:
            parts.append("Garment notes: " + plan["garment_cleanup"]["notes"])
    if settings["background"] and plan["background_cleanup"]["needed"]:
        parts.append(BACKGROUND_PROMPT.strip())
        if plan["background_cleanup"]["notes"]:
            parts.append("Background notes: " + plan["background_cleanup"]["notes"])
    if settings["exposure"] and plan["exposure"]["action"] == "adjust" and settings["intensity"] == "moderate":
        parts.append(LIGHTING_PROMPT.strip())
    if settings["color"] and plan["white_balance"]["action"] == "adjust":
        parts.append(COLOR_PROMPT.strip())
    if catalog:
        parts.append(catalog)
    if plan["protected_details"]:
        parts.append("Leave these untouched: " + "; ".join(plan["protected_details"]))
    if plan["texture_protection"]:
        parts.append("Keep this texture: " + "; ".join(plan["texture_protection"]))
    if plan["recommended_edits"]:
        parts.append("Do these and nothing more: " + "; ".join(plan["recommended_edits"]))
    if rejection:
        complaint = "The previous edit was rejected. Repair only this, and keep everything else: " + rejection
        if required:
            complaint += " If that complaint is about the required change, ignore the complaint and keep the required change."
        if catalog:
            complaint += " If that complaint is about posture, pose, expression, or a removed accessory, ignore the complaint and keep the catalog change."
        parts.append(complaint)
    if required:
        parts.append(required)
    if catalog:
        parts.append(catalog)
    text = "\n\n".join(part for part in parts if part)
    keep = "\n\n".join(part for part in (required, catalog) if part)
    if len(text) <= 7000 or not keep:
        return text[:7000]
    room = 7000 - len(keep) - 2
    body = "\n\n".join(part for part in parts if part and part not in {required, catalog})[: max(room, 0)]
    return f"{body}\n\n{keep}"[:7000]


def _magick() -> str:
    binary = shutil.which("magick") or shutil.which("convert")
    if not binary:
        raise RuntimeError("ImageMagick is not installed.")
    return binary


def _measure(blob: bytes) -> tuple[float, float, float, int]:
    result = subprocess.run(
        [_magick(), "-", "-auto-orient", "-format", "%[fx:mean.r] %[fx:mean.g] %[fx:mean.b] %w %h", "info:"],
        input=blob,
        capture_output=True,
        timeout=40,
    )
    if result.returncode != 0:
        raise RuntimeError("The photograph could not be measured.")
    parts = result.stdout.decode().split()
    if len(parts) < 5:
        raise RuntimeError("The photograph could not be measured.")
    red, green, blue = (float(parts[0]), float(parts[1]), float(parts[2]))
    side = max(int(float(parts[3])), int(float(parts[4])))
    return red, green, blue, side


def long_side(blob: bytes) -> int:
    _red, _green, _blue, side = _measure(blob)
    return side


def apply_deterministic(blob: bytes, plan: dict, settings: dict) -> tuple[bytes, list[str]]:
    """Small, repeatable tone corrections. Skip a move that would clip the frame."""
    red, green, blue, _side = _measure(blob)
    mean = (red + green + blue) / 3
    spread = max(red, green, blue) - min(red, green, blue)
    operations: list[str] = []
    command = [_magick(), "-", "-auto-orient"]
    if settings["exposure"] and plan["exposure"]["action"] == "adjust":
        if mean < 0.42:
            command += ["-brightness-contrast", "4x0"]
            operations.append("exposure")
        elif mean > 0.78:
            command += ["-brightness-contrast", "-4x0"]
            operations.append("exposure")
    if settings["whiteBalance"] and plan["white_balance"]["action"] == "adjust" and spread > 0.04:
        command += ["-white-balance"]
        operations.append("white balance")
    if settings["intensity"] == "moderate" and "exposure" in operations:
        command += ["-brightness-contrast", "0x4"]
        operations.append("contrast")
    if not operations:
        return blob, []
    command += ["-clamp", "-quality", "92", "jpeg:-"]
    result = subprocess.run(command, input=blob, capture_output=True, timeout=60)
    if result.returncode != 0 or len(result.stdout) < 100 or result.stdout[:3] != b"\xff\xd8\xff":
        return blob, []
    return result.stdout, operations


def usage_cost(usage: dict | None) -> float | None:
    if not isinstance(usage, dict):
        return None
    cost = usage.get("cost")
    if isinstance(cost, (int, float)):
        return float(cost)
    return None


def add_cost(total: float | None, usage: dict | None) -> float | None:
    amount = usage_cost(usage)
    if amount is None:
        return total
    return round((total or 0) + amount, 6)


def decode_message_image(message: dict) -> bytes:
    candidates = []
    images = message.get("images")
    if isinstance(images, list):
        candidates.extend(images)
    content = message.get("content")
    if isinstance(content, list):
        candidates.extend(content)
    for item in candidates:
        if not isinstance(item, dict):
            continue
        url = ""
        image_url = item.get("image_url")
        if isinstance(image_url, dict):
            url = str(image_url.get("url") or "")
        elif isinstance(image_url, str):
            url = image_url
        if not url:
            url = str(item.get("url") or "")
        if url.startswith("data:"):
            _header, _, encoded = url.partition(",")
            try:
                return base64.b64decode(encoded)
            except (ValueError, TypeError):
                continue
    return b""


def render_editor(model: str, prompt: str, sources: list[bytes]) -> tuple[bytes, dict]:
    """Use the images endpoint for the current editor, and chat for catalog image models."""
    if model == IMAGES_EDITOR:
        return studio_render_report(model, prompt, sources)
    key = openrouter_key()
    if not key:
        raise RuntimeError("OpenRouter key is empty. Add it to .env")
    content: list[dict] = [{"type": "text", "text": prompt}]
    for blob in sources[:2]:
        content.append({"type": "image_url", "image_url": {"url": studio_data_url(studio_jpeg(blob, 1600))}})
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "modalities": ["image", "text"],
    }
    status, body, _elapsed = openrouter_chat(key, payload, timeout=180)
    if status != 200 or not isinstance(body, dict) or not body.get("choices"):
        if model == OPENAI_EDITOR:
            return studio_render_report(IMAGES_EDITOR, prompt, sources)
        raise RuntimeError(provider_error(body if isinstance(body, dict) else {}, status))
    message = body["choices"][0].get("message") or {}
    image = decode_message_image(message)
    if len(image) < 1000:
        if model == OPENAI_EDITOR:
            return studio_render_report(IMAGES_EDITOR, prompt, sources)
        raise RuntimeError("The editor returned no image.")
    if image[:3] != b"\xff\xd8\xff":
        image = studio_jpeg(image, 2400)
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    return image, usage


def apply_fidelity_gate(report: dict, settings: dict, source: bytes, edited: bytes) -> dict:
    gated = dict(report)
    issues = list(gated.get("issues") or [])
    try:
        source_side = long_side(source)
        edited_side = long_side(edited)
    except RuntimeError:
        source_side = edited_side = 0
    if source_side and edited_side and edited_side < int(source_side * 0.8):
        issues.append("The edit is smaller than the photograph, so it was not enlarged.")
        gated["passed"] = False
        if gated.get("recommendation") == "approve":
            gated["recommendation"] = "manual_review"
    if settings["qc"] == "strict":
        broken = gated.get("passed") is False or any(gated.get(key) is False for key in FLAG_KEYS)
        if broken and gated.get("recommendation") == "approve":
            gated["recommendation"] = "manual_review"
    if settings["qc"] == "manual" and gated.get("recommendation") == "approve":
        gated["recommendation"] = "manual_review"
    gated["issues"] = issues
    return gated


def review_status(plan: dict, report: dict) -> str:
    if plan.get("requires_human_review"):
        return "manual_review"
    if report.get("recommendation") == "approve" and report.get("passed", True):
        return "approved"
    return "manual_review"


def export_pair(blob: bytes) -> tuple[bytes, bytes]:
    """sRGB JPEG for the page, and a TIFF master when ImageMagick can write one."""
    binary = _magick()
    jpeg = subprocess.run(
        [binary, "-", "-colorspace", "sRGB", "-quality", "90", "jpeg:-"],
        input=blob,
        capture_output=True,
        timeout=60,
    )
    web = jpeg.stdout if jpeg.returncode == 0 and jpeg.stdout[:3] == b"\xff\xd8\xff" else blob
    tiff = subprocess.run(
        [binary, "-", "-colorspace", "sRGB", "tiff:-"],
        input=blob,
        capture_output=True,
        timeout=60,
    )
    master = tiff.stdout if tiff.returncode == 0 and len(tiff.stdout) > 1000 else b""
    return web, master


def blank_qc() -> dict:
    report = {"passed": True, "recommendation": "approve", "issues": []}
    for key in FLAG_KEYS:
        report[key] = True
    return report
