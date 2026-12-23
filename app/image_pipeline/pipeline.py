"""One photograph: direct, measure, place, check, and record."""
from __future__ import annotations

import time
from pathlib import Path

from .classification import classify_image, default_chat
from .errors import PipelineError
from .generative import default_edit, should_extend
from .geometry import plan, working_preset
from .presets import get_preset
from .processing import background_color, choose_method, render_plan
from .quality_assurance import evaluate, retarget
from .raster import jpeg_preview, sniff_ext, write_bytes
from .schema import apply_exceptions, apply_operator_preset, directive_for, sanitize
from .segmentation import measure
from .settings import load_settings, preset_version
from .storage import begin, claim, get_job, idempotency_key, new_id, now, store_original, update_job

LOW_RES = 700


def stage_bytes(blob: bytes, filename: str = "", metadata: dict | None = None, settings: dict | None = None, directive: dict | None = None) -> dict:
    """Store the original and open a job. The same bytes and settings return the existing job."""
    meta = dict(metadata or {})
    current = settings or load_settings()
    ext = sniff_ext(blob) or Path(filename).suffix.lower()
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    if not blob:
        return _failed_without_file(filename, meta, "unsupported_format", "That file is empty.")
    try:
        digest, relative = store_original(blob, ext or ".img")
    except OSError as err:
        return _failed_without_file(filename, meta, "retrieval_failed", str(err)[:240])
    operator = str(meta.get("preset") or "")
    key = idempotency_key(digest, current, operator)
    job, _should_run = begin(
        key,
        lambda: _new_job(key, digest, relative, filename, meta, operator, directive, current),
    )
    if directive is not None and job.get("state") in {"pending", "failed"}:
        job = update_job(job["id"], directive_override=directive)
    return job


def process_bytes(
    blob: bytes,
    filename: str = "",
    metadata: dict | None = None,
    settings: dict | None = None,
    directive: dict | None = None,
    chat=None,
    editor=None,
    vision=None,
    offline: bool = False,
) -> dict:
    meta = dict(metadata or {})
    current = settings or load_settings()
    job = stage_bytes(blob, filename, meta, current, directive)
    if job.get("state") not in {"pending", "failed"}:
        return job
    if not claim(job["id"]):
        return get_job(job["id"])
    try:
        return _execute(job["id"], current, meta, chat=chat, editor=editor, vision=vision, offline=offline, directive=directive)
    except PipelineError as err:
        return update_job(job["id"], state="failed", error_code=err.code, error=str(err)[:400], reasons=[err.code])
    except Exception as err:
        return update_job(job["id"], state="failed", error_code="failed", error=str(err)[:400], reasons=["failed"])


def execute_job(job_id: str, settings: dict | None = None, offline: bool = False) -> dict:
    job = get_job(job_id)
    if job.get("state") not in {"pending", "failed"}:
        return job
    if not claim(job_id):
        return get_job(job_id)
    current = settings or load_settings()
    meta = {
        "title": job.get("title") or "",
        "vendor": job.get("vendor") or "",
        "product_type": job.get("product_type") or "",
        "product_id": job.get("product_id") or "",
        "image_index": job.get("image_index"),
        "image_count": job.get("image_count"),
        "media_id": job.get("media_id") or "",
        "preset": job.get("operator_preset") or "",
    }
    try:
        return _execute(
            job_id,
            current,
            meta,
            chat=None,
            editor=None,
            vision=None,
            offline=offline,
            directive=job.get("directive_override") or job.get("directive") or None,
        )
    except PipelineError as err:
        return update_job(job_id, state="failed", error_code=err.code, error=str(err)[:400], reasons=[err.code])
    except Exception as err:
        return update_job(job_id, state="failed", error_code="failed", error=str(err)[:400], reasons=["failed"])


def _execute(job_id: str, settings: dict, metadata: dict, chat, editor, vision, offline: bool, directive) -> dict:
    started = time.monotonic()
    job = get_job(job_id)
    source = _original_path(job)
    cost = float(job.get("cost") or 0)
    operator = str(metadata.get("preset") or job.get("operator_preset") or "")
    if directive is None:
        directive = job.get("directive_override")
    if directive is None and operator:
        directive = directive_for(operator, settings, confidence=1)
    elif directive is None:
        if offline and chat is None:
            raise PipelineError("invalid_json", "No directive was provided.")
        update_job(job_id, state="analyzing")
        caller = chat or default_chat
        directive, spent, _elapsed = classify_image(
            source,
            metadata,
            settings,
            caller,
            retries=int(settings.get("retries") or 0),
        )
        cost += spent
    directive = sanitize(directive, settings)
    directive = apply_exceptions(directive, metadata, settings)
    if operator:
        directive = apply_operator_preset(directive, operator, settings)
    if not metadata.get("title") and not metadata.get("vendor") and not metadata.get("product_type"):
        directive = dict(directive)
        directive["corrections"] = list(directive.get("corrections") or [])
        if "missing_metadata" not in directive["corrections"]:
            directive["corrections"].append("missing_metadata")
    if directive["normalization"]["action"] == "skip":
        return update_job(
            job_id,
            state="skipped",
            directive=directive,
            classification=directive["classification"],
            preset=directive["normalization"]["preset"],
            cost=round(cost, 6),
            duration_ms=int((time.monotonic() - started) * 1000),
            summary="Skipped",
            reasons=list(directive.get("corrections") or []),
            models=_models(settings),
        )

    update_job(job_id, state="processing", directive=directive, classification=directive["classification"])
    preset = working_preset(get_preset(settings, directive["normalization"]["preset"]), directive)
    version = preset_version(preset)
    try:
        measurements = measure(source, trim=bool(preset.get("trim_protrusions")))
    except PipelineError:
        raise
    except Exception as err:
        raise PipelineError("segmentation_failed", str(err)[:240]) from err

    reasons = list(directive.get("corrections") or [])
    review = bool(directive.get("requires_review"))
    if not measurements.get("found"):
        reasons.append("segmentation_failed")
        review = True
    if measurements.get("multiple_subjects"):
        reasons.append("multiple_subjects")
        review = True
    if measurements.get("source_clipped") and preset.get("fit") != "preserve":
        reasons.append("source_clipped")
        review = True
    long_side = max(int(measurements["source_width"]), int(measurements["source_height"]))
    if long_side < LOW_RES:
        reasons.append("low_resolution")
        review = True
    method = choose_method(directive, preset, measurements)
    canvas = settings.get("canvas") or {}
    canvas_w = int(canvas.get("width") or 1200)
    canvas_h = int(canvas.get("height") or 1600)
    limit = float(preset.get("max_upscale") or settings.get("max_upscale") or 2)
    subject = measurements["core_bbox"] if measurements.get("found") else {
        "x": 0,
        "y": 0,
        "w": measurements["source_width"],
        "h": measurements["source_height"],
    }
    if method == "preserve":
        subject = {"x": 0, "y": 0, "w": measurements["source_width"], "h": measurements["source_height"]}
        # Keep the detected subject on the plan when we have one, so QA can
        # see that a detail stayed small. Placement still contains the frame.
        placed = plan(
            measurements["source_width"],
            measurements["source_height"],
            measurements["core_bbox"] if measurements.get("found") else subject,
            preset,
            canvas_w,
            canvas_h,
            limit,
        )
    else:
        placed = plan(
            measurements["source_width"],
            measurements["source_height"],
            subject,
            preset,
            canvas_w,
            canvas_h,
            limit,
        )
    color = background_color(measurements, settings)
    suffix = ".jpg" if settings.get("output_format") == "jpeg" else ".webp"
    relative = f"outputs/{job_id}{suffix}"
    dest = _root_file(relative)
    method, color = render_plan(
        source,
        dest,
        placed,
        color,
        int(settings.get("quality") or 92),
        "preserve" if method == "preserve" else method,
    )
    placed["method"] = method
    placed["background_color"] = list(color)

    update_job(job_id, state="qa_review", output_file=relative)
    output_measured = measure(dest, trim=bool(preset.get("trim_protrusions")) and method != "preserve")
    qa = evaluate(directive, preset, placed, output_measured, settings, vision=None)
    attempts = 1
    if qa.get("correctable") and method == "geometric":
        adjusted = retarget(preset, float(qa.get("correction_ratio") or 1))
        placed = plan(
            measurements["source_width"],
            measurements["source_height"],
            subject,
            adjusted,
            canvas_w,
            canvas_h,
            limit,
        )
        method, color = render_plan(source, dest, placed, color, int(settings.get("quality") or 92), method)
        placed["method"] = method
        placed["background_color"] = list(color)
        output_measured = measure(dest, trim=bool(preset.get("trim_protrusions")))
        qa = evaluate(directive, preset, placed, output_measured, settings, vision=None)
        attempts = 2

    generated = False
    if should_extend(directive, settings, placed, measurements):
        editor_fn = editor if editor is not None else (None if offline else default_edit)
        if editor_fn is not None:
            try:
                blob, spent, _ms = editor_fn(dest, settings)
                cost += float(spent or 0)
            except PipelineError as err:
                reasons.append(err.code or "outpainting_failed")
                review = True
                blob = b""
            except Exception:
                reasons.append("outpainting_failed")
                review = True
                blob = b""
            verdict = None
            if blob:
                verdict = _vision_result(source, blob, directive, settings, vision, offline)
                if verdict and verdict.get("appearance_ok") and verdict.get("background_ok", True):
                    write_bytes(blob, dest, canvas_w, canvas_h, int(settings.get("quality") or 92))
                    generated = True
                    placed["method"] = "generative"
                    review = True
                    output_measured = measure(dest, trim=False)
                    qa = evaluate(directive, preset, placed, output_measured, settings, vision=verdict)
                else:
                    reasons.append("generative_rejected")
                    review = True
                    if verdict:
                        qa = dict(qa)
                        qa["vision"] = verdict

    if not generated and settings.get("qa_vision") and not offline and vision is None:
        verdict = _vision_files(source, dest, directive, settings)
        if verdict:
            qa = evaluate(directive, preset, placed, output_measured, settings, vision=verdict)
            if verdict.get("appearance_ok") is False:
                review = True

    if vision is not None and not generated:
        try:
            verdict = vision(source, dest, directive, settings)
        except Exception:
            verdict = None
        if verdict:
            qa = evaluate(directive, preset, placed, output_measured, settings, vision=verdict)

    state = _finish_state(qa, review, placed.get("method") or method, settings)
    reasons.extend(reason for reason in qa.get("reasons") or [] if reason not in reasons)
    summary = _summary(directive, preset, qa, placed.get("method") or method)
    return update_job(
        job_id,
        state=state,
        directive=directive,
        classification=directive["classification"],
        preset=preset.get("id"),
        preset_version=version,
        preset_label=preset.get("label") or "",
        measurements=measurements,
        target={
            "width_fraction": preset.get("target_width_fraction"),
            "height_fraction": preset.get("target_height_fraction"),
            "fraction": preset.get("target_fraction"),
            "fit": preset.get("fit"),
        },
        transform=placed,
        method=placed.get("method") or method,
        output_file=relative,
        output_id=job_id,
        models=_models(settings),
        cost=round(cost, 6),
        duration_ms=int((time.monotonic() - started) * 1000),
        qa=qa,
        attempts=attempts,
        reasons=reasons,
        requires_review=state == "manual_review",
        summary=summary,
        error="",
        error_code="",
        decision="",
    )


def _finish_state(qa: dict, review: bool, method: str, settings: dict) -> str:
    if method == "generative":
        return "manual_review"
    if review or not qa.get("passed"):
        return "manual_review"
    if not settings.get("auto_approve", True):
        return "manual_review"
    return "approved"


def _summary(directive: dict, preset: dict, qa: dict, method: str) -> str:
    label = preset.get("label") or directive["normalization"]["preset"]
    if method == "preserve" or preset.get("fit") == "preserve":
        return f"{label} · framing kept"
    if method == "white":
        return f"{label} · white ground"
    if method == "generative":
        return f"{label} · background extended"
    fraction = qa.get("measured_fraction")
    if fraction is None:
        return label
    percent = round(float(fraction) * 100)
    axis = "width" if preset.get("fit") == "width" else "frame" if preset.get("fit") == "max_dimension" else "height"
    return f"{label} · {percent}% {axis}"


def _models(settings: dict) -> dict:
    return {
        "vision": settings.get("vision_model"),
        "edit": settings.get("edit_model"),
        "qa": settings.get("qa_model"),
    }


def _vision_result(original: Path, blob: bytes, directive: dict, settings: dict, vision, offline: bool):
    if vision is None:
        return {"appearance_ok": False, "background_ok": False} if offline else None
    try:
        return vision(original, blob, directive, settings)
    except Exception:
        return None


def _vision_files(original: Path, output: Path, directive: dict, settings: dict):
    import base64

    from .classification import default_chat

    prompt = (
        "Compare the original product photo and the normalized photo. "
        "Reply with JSON only: "
        '{"classification_ok":true,"preset_ok":true,"scale_ok":true,"position_ok":true,'
        '"crop_ok":true,"appearance_ok":true,"background_ok":true,"detail_preserved":true,"notes":""}. '
        "appearance_ok is false when the garment, model, color, or jewelry changed."
    )
    try:
        first = "data:image/jpeg;base64," + base64.b64encode(jpeg_preview(original)).decode()
        second = "data:image/jpeg;base64," + base64.b64encode(jpeg_preview(output)).decode()
        payload = {
            "model": settings.get("qa_model") or settings.get("vision_model"),
            "max_tokens": 800,
            "temperature": 0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": first}},
                        {"type": "image_url", "image_url": {"url": second}},
                    ],
                }
            ],
        }
        text, _cost, _ms = default_chat(payload)
    except Exception:
        return None
    from ..classify import parse_json_object

    parsed = parse_json_object(text or "")
    return parsed if isinstance(parsed, dict) else None


def _tag_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    found: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in found:
            found.append(text)
        if len(found) >= 20:
            break
    return found


def _new_job(key: str, digest: str, relative: str, filename: str, metadata: dict, operator: str, directive, settings: dict) -> dict:
    stamp = now()
    return {
        "id": new_id(),
        "state": "pending",
        "checksum": digest,
        "idempotency_key": key,
        "original_file": relative,
        "filename": Path(filename).name if filename else f"{digest[:8]}{Path(relative).suffix}",
        "product_id": str(metadata.get("product_id") or ""),
        "vendor": str(metadata.get("vendor") or ""),
        "title": str(metadata.get("title") or ""),
        "product_type": str(metadata.get("product_type") or ""),
        "tag": str(metadata.get("tag") or ""),
        "tags": _tag_list(metadata.get("tags")),
        "image_index": metadata.get("image_index"),
        "image_count": metadata.get("image_count"),
        "media_id": str(metadata.get("media_id") or ""),
        "operator_preset": operator,
        "directive_override": directive,
        "config_hash": key,
        "pipeline_version": settings.get("pipeline_version"),
        "created_at": stamp,
        "updated_at": stamp,
        "reasons": [],
        "cost": 0,
        "decision": "",
    }


def _original_path(job: dict) -> Path:
    from .paths import root

    return root() / job["original_file"]


def _root_file(relative: str) -> Path:
    from .paths import root

    return root() / relative


def _failed_without_file(filename: str, metadata: dict, code: str, message: str) -> dict:
    job = {
        "id": new_id(),
        "state": "failed",
        "filename": filename,
        "product_id": str(metadata.get("product_id") or ""),
        "vendor": str(metadata.get("vendor") or ""),
        "title": str(metadata.get("title") or ""),
        "error_code": code,
        "error": message,
        "reasons": [code],
        "created_at": now(),
        "decision": "",
    }
    from .storage import _lock, _read, _write

    with _lock:
        data = _read()
        data["jobs"][job["id"]] = job
        _write(data)
    return job
