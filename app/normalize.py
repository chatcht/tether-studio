"""Normalize page: submit a batch, review it, and publish an approved photo."""
from __future__ import annotations

import time
import urllib.parse
import urllib.request
from pathlib import Path

from .image_pipeline.batch import run_batch, start_workers
from .image_pipeline.pipeline import _failed_without_file, stage_bytes
from .image_pipeline.raster import run as magick_run
from .image_pipeline.raster import magick
from .image_pipeline.settings import load_settings, save_settings
from .image_pipeline.storage import STATES, all_jobs, clear_jobs, delete_job, get_job, new_id, public_job, resolve_file, update_job
from .http_util import shopify_admin_product_url

_ACTIVE = {"pending", "analyzing", "processing", "qa_review"}


def list_jobs(composition: str = "", vendor: str = "", status: str = "", reason: str = "", tag: str = "", product_type: str = "") -> dict:
    composition = composition.strip()
    vendor = vendor.strip().casefold()
    status = status.strip()
    reason = reason.strip().casefold()
    tag = tag.strip().casefold()
    product_type = product_type.strip().casefold()
    rows = []
    vendors = set()
    compositions = set()
    tags: dict[str, str] = {}
    product_types: dict[str, str] = {}
    every = all_jobs()
    for job in every:
        found_vendor = str(job.get("vendor") or "")
        found_composition = str((job.get("classification") or {}).get("composition") or "")
        found_type = str(job.get("product_type") or "")
        if found_vendor:
            vendors.add(found_vendor)
        if found_composition:
            compositions.add(found_composition)
        if found_type:
            product_types.setdefault(found_type.casefold(), found_type)
        for label in _job_tags(job):
            tags.setdefault(label.casefold(), label)
        if composition and found_composition != composition:
            continue
        if vendor and found_vendor.casefold() != vendor:
            continue
        if product_type and found_type.casefold() != product_type:
            continue
        if tag and tag not in {label.casefold() for label in _job_tags(job)}:
            continue
        if status and job.get("state") != status:
            continue
        if reason and reason not in _reason_text(job):
            continue
        rows.append(public_job(job))
    settings = load_settings()
    return {
        "jobs": rows,
        "count": len(rows),
        "settings": settings,
        "statuses": list(STATES),
        "vendors": sorted(vendors, key=str.lower),
        "tags": sorted(tags.values(), key=str.lower),
        "product_types": sorted(product_types.values(), key=str.lower),
        "compositions": sorted(compositions),
        "runs": _run_summaries(every),
    }


def current_settings() -> dict:
    return load_settings()


def update_current_settings(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Settings have to be an object.")
    incoming = payload.get("settings") if isinstance(payload.get("settings"), dict) else payload
    return save_settings(incoming)


def submit(items: list | None, files: list[tuple[str, bytes]] | None, metadata: dict | None = None, wait: bool = False, start: bool = True) -> dict:
    shared = _meta(metadata or {})
    prepared: list[tuple[str, bytes, dict]] = []
    failures = []
    for filename, blob in files or []:
        prepared.append((filename or "photo.jpg", blob, dict(shared)))
    for item in items or []:
        if not isinstance(item, dict):
            continue
        meta = dict(shared)
        for key in ("title", "vendor", "product_type", "product_id", "preset", "image_index", "image_count", "media_id", "tag"):
            if item.get(key) not in (None, ""):
                meta[key] = item.get(key)
        if isinstance(item.get("tags"), list):
            meta["tags"] = item.get("tags")
        try:
            if item.get("path"):
                filename, blob = _read_path(str(item.get("path")))
            elif item.get("url"):
                filename, blob = _read_url(str(item.get("url")))
            else:
                raise ValueError("Choose a photo.")
        except Exception as err:
            failures.append(
                public_job(
                    _failed_without_file(
                        str(item.get("url") or item.get("path") or "photo"),
                        meta,
                        "retrieval_failed",
                        str(err)[:240],
                    )
                )
            )
            continue
        prepared.append((filename, blob, meta))
    settings = load_settings()
    if wait:
        jobs = run_batch(
            [{"blob": blob, "filename": name, "metadata": meta} for name, blob, meta in prepared],
            settings=settings,
            offline=False,
        )
        return {"jobs": [public_job(job) for job in jobs] + failures}
    staged = [stage_bytes(blob, name, meta, settings) for name, blob, meta in prepared]
    pending = _schedule(staged, _batch_size((metadata or {}).get("batch_size")))
    if start and pending:
        start_workers(pending, int(settings.get("concurrency") or 2))
    shown = []
    for job in staged:
        if job.get("id"):
            try:
                shown.append(public_job(get_job(job["id"])))
                continue
            except KeyError:
                pass
        shown.append(public_job(job))
    return {"jobs": shown + failures}


def decide(job_id: str, decision: str) -> dict:
    choice = str(decision or "").strip().lower()
    if choice not in {"approve", "reject"}:
        raise ValueError("Choose approve or reject.")
    job = _must(job_id)
    if job.get("state") == "queued":
        raise ValueError("This photo is waiting for its batch.")
    if job.get("state") in _ACTIVE:
        raise ValueError("This photo is still running.")
    if choice == "approve" and not job.get("output_file"):
        raise ValueError("There is no normalized photo to approve.")
    if choice == "approve":
        # Human approval is separate from automated QA state="approved".
        updated = update_job(
            job_id,
            state="approved",
            decision="approved",
            human_approved=True,
            requires_review=False,
        )
    else:
        updated = update_job(
            job_id,
            state="manual_review",
            decision="rejected",
            human_approved=False,
            requires_review=True,
            reasons=_with(job, "rejected"),
        )
    return public_job(updated)


def reprocess(job_id: str, preset: str = "", wait: bool = True) -> dict:
    """Run the open photo again. The same photo stays open, with the new output."""
    job = _must(job_id)
    if not job.get("original_file"):
        raise ValueError("The original photo is missing.")
    resolve_file(job_id, "original")
    chosen = str(preset or "").strip()
    fields = {"state": "pending", "decision": "", "error": "", "error_code": ""}
    if chosen:
        from .image_pipeline.schema import directive_for

        fields["operator_preset"] = chosen
        fields["directive_override"] = directive_for(chosen, load_settings())
    update_job(job_id, **fields)
    if wait:
        from .image_pipeline.pipeline import execute_job

        return public_job(execute_job(job_id))
    start_workers([job_id], int(load_settings().get("concurrency") or 2))
    return public_job(get_job(job_id))


def file_for(job_id: str, which: str) -> Path:
    try:
        return resolve_file(job_id, which)
    except KeyError as err:
        raise ValueError("That photo is missing.") from err


def publish(job_id: str, uploader=None) -> dict:
    job = _must(job_id)
    # Explicit human approval required — automated QA "approved" state is not enough.
    if job.get("decision") != "approved" or not job.get("human_approved", job.get("decision") == "approved"):
        raise ValueError("A person must approve the photo before it goes to Shopify.")
    if job.get("decision") == "rejected":
        raise ValueError("Approve the photo before it goes to Shopify.")
    product_id = str(job.get("product_id") or "")
    if not product_id.startswith("gid://shopify/Product/"):
        raise ValueError("This photo is not tied to a product.")
    path = file_for(job_id, "output")
    content = _jpeg(path)
    filename = f"{job.get('filename') or job_id}.jpg"
    if not filename.lower().endswith(".jpg"):
        filename = f"{Path(filename).stem}.jpg"
    from .connections import ProviderError, shopify_writes_allowed
    from .shopify import begin_write, finish_write
    from .shopify_mock import mock_enabled, mock_publish

    if uploader is not None:
        slot = _source_slot(job)
        sender = uploader
        live = False
    elif mock_enabled():
        slot = {"id": str(job.get("media_id") or ""), "position": job.get("image_index")}
        sender = mock_publish
        live = False
    else:
        if not shopify_writes_allowed():
            raise ProviderError(
                "shopify",
                "writes_disabled",
                "Live Shopify writes are disabled. Enable TETHER_SHOPIFY_WRITES or use mock mode.",
            )
        slot = _source_slot(job)
        sender = _shopify_replace
        live = True

    intent_id = f"normalize-publish:{job_id}"
    if live:
        begin_write(intent_id, {"jobId": job_id, "productId": product_id, "filename": filename})
    try:
        media_id = sender(product_id, content, filename, slot["id"], slot["position"])
    except ProviderError as err:
        if live:
            finish_write(intent_id, ok=False, ambiguous=err.code == "ambiguous_write", result=str(err))
        raise
    except Exception as err:
        if live:
            # Network/timeout mid-write: treat as ambiguous so we never blind-replay.
            finish_write(intent_id, ok=False, ambiguous=True, result=str(err)[:200])
        raise
    if live:
        finish_write(intent_id, ok=True, result=str(media_id or ""))
    updated = update_job(
        job_id,
        shopify_media_id=str(media_id or ""),
        shopify_status="replaced" if slot["id"] else "added",
        shopify_url=_admin_url(product_id),
    )
    return public_job(updated)


def _admin_url(product_id: str) -> str:
    return shopify_admin_product_url(product_id)


def _source_slot(job: dict) -> dict:
    """The Shopify photo this job came from. Empty when the file was local."""
    media_id = str(job.get("media_id") or "")
    try:
        index = int(job.get("image_index") or 0)
    except (TypeError, ValueError):
        index = 0
    if not media_id.startswith("gid://shopify/MediaImage/") and index < 1:
        return {"id": "", "position": None}
    slots = _media_slots(str(job.get("product_id") or ""))
    images = [slot for slot in slots if slot.get("image")]
    if media_id.startswith("gid://shopify/MediaImage/"):
        match = next((slot for slot in slots if slot["id"] == media_id), None)
    elif 1 <= index <= len(images):
        match = images[index - 1]
    else:
        match = None
    if match is None:
        raise ValueError("That photo is no longer on the product.")
    return {"id": match["id"], "position": match["position"]}


def _media_slots(product_id: str) -> list[dict]:
    from .shopify import shopify_graphql

    data = shopify_graphql(
        """
        query Slots($id: ID!) {
          product(id: $id) {
            media(first: 50, sortKey: POSITION) {
              nodes { id mediaContentType }
            }
          }
        }
        """,
        {"id": product_id},
    )
    nodes = (((data.get("product") or {}).get("media") or {}).get("nodes")) or []
    slots = []
    for position, node in enumerate(nodes):
        if not isinstance(node, dict) or not node.get("id"):
            continue
        slots.append(
            {
                "id": str(node["id"]),
                "image": node.get("mediaContentType") in (None, "", "IMAGE"),
                "position": position,
            }
        )
    return slots


def _shopify_replace(product_id: str, content: bytes, filename: str, media_id: str = "", position: int | None = None) -> str:
    before = {slot["id"] for slot in _media_slots(product_id)}
    _shopify_add(product_id, content, filename)
    fresh = ""
    for _attempt in range(5):
        added = [slot["id"] for slot in _media_slots(product_id) if slot["id"] not in before]
        if added:
            fresh = added[-1]
            break
        time.sleep(0.4)
    if not media_id:
        return fresh
    if not fresh or position is None:
        raise RuntimeError("The new photo is on the product. It could not take the old photo's place.")
    _reorder_media(product_id, fresh, int(position))
    _delete_media(product_id, media_id)
    return fresh


def _reorder_media(product_id: str, media_id: str, position: int) -> None:
    from .edits import shopify_user_message
    from .shopify import shopify_graphql

    data = shopify_graphql(
        """
        mutation Place($id: ID!, $moves: [MoveInput!]!) {
          productReorderMedia(id: $id, moves: $moves) {
            mediaUserErrors { message }
          }
        }
        """,
        {"id": product_id, "moves": [{"id": media_id, "newPosition": str(position)}]},
    )
    message = shopify_user_message(((data.get("productReorderMedia") or {}).get("mediaUserErrors")) or [])
    if message:
        raise RuntimeError(f"The new photo is on the product. It did not take the old photo's place. {message}")


def _delete_media(product_id: str, media_id: str) -> None:
    from .edits import shopify_user_message
    from .shopify import shopify_graphql

    data = shopify_graphql(
        """
        mutation Drop($id: ID!, $media: [ID!]!) {
          productDeleteMedia(productId: $id, mediaIds: $media) {
            deletedMediaIds
            mediaUserErrors { message }
          }
        }
        """,
        {"id": product_id, "media": [media_id]},
    )
    payload = data.get("productDeleteMedia") or {}
    message = shopify_user_message(payload.get("mediaUserErrors"))
    if message:
        raise RuntimeError(f"The new photo took that place. The old photo is still on the product. {message}")
    if media_id not in (payload.get("deletedMediaIds") or []):
        raise RuntimeError("The new photo took that place. The old photo is still on the product.")


def _shopify_add(product_id: str, content: bytes, filename: str) -> str:
    from .edits import ATTACH_EDIT_MUTATION, STAGE_EDIT_MUTATION, post_staged_file, shopify_user_message
    from .shopify import shopify_graphql

    staged = shopify_graphql(
        STAGE_EDIT_MUTATION,
        {
            "input": [
                {
                    "filename": filename,
                    "mimeType": "image/jpeg",
                    "resource": "PRODUCT_IMAGE",
                    "httpMethod": "POST",
                    "fileSize": str(len(content)),
                }
            ]
        },
    )
    stage = staged.get("stagedUploadsCreate") or {}
    message = shopify_user_message(stage.get("userErrors"))
    if message:
        raise RuntimeError(message)
    target = (stage.get("stagedTargets") or [{}])[0]
    upload_url = str(target.get("url") or "")
    resource_url = str(target.get("resourceUrl") or "")
    if not upload_url or not resource_url:
        raise RuntimeError("Shopify did not return an upload address.")
    post_staged_file(upload_url, target.get("parameters") or [], filename, content, "image/jpeg")
    attached = shopify_graphql(
        ATTACH_EDIT_MUTATION,
        {
            "product": {"id": product_id},
            "media": [{"alt": Path(filename).stem, "mediaContentType": "IMAGE", "originalSource": resource_url}],
        },
    )
    update = attached.get("productUpdate") or {}
    message = shopify_user_message(update.get("userErrors"))
    if message:
        raise RuntimeError(message)
    return str((update.get("product") or {}).get("id") or "")


def _jpeg(path: Path) -> bytes:
    if path.suffix.lower() in {".jpg", ".jpeg"}:
        return path.read_bytes()
    result = magick_run([magick(), str(path), "-auto-orient", "-quality", "92", "jpeg:-"], timeout=60)
    if len(result.stdout) < 500:
        raise ValueError("Could not prepare the photo for Shopify.")
    return result.stdout


def _meta(raw: dict) -> dict:
    return {
        "title": str(raw.get("title") or ""),
        "vendor": str(raw.get("vendor") or ""),
        "product_type": str(raw.get("product_type") or ""),
        "tag": str(raw.get("tag") or ""),
        "product_id": str(raw.get("product_id") or raw.get("productId") or ""),
        "media_id": str(raw.get("media_id") or raw.get("mediaId") or ""),
        "preset": str(raw.get("preset") or ""),
        "image_index": raw.get("image_index") or raw.get("imageIndex"),
        "image_count": raw.get("image_count") or raw.get("imageCount"),
    }


def _read_path(value: str) -> tuple[str, bytes]:
    path = Path(value).expanduser()
    if not path.is_file():
        raise ValueError("That photo is missing.")
    if path.stat().st_size > 40_000_000:
        raise ValueError("That photo is too large.")
    return path.name, path.read_bytes()


def _read_url(url: str) -> tuple[str, bytes]:
    if not url.startswith("http://") and not url.startswith("https://"):
        raise ValueError("That photo address is not usable.")
    request = urllib.request.Request(url, headers={"User-Agent": "tether-studio-normalize"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            blob = response.read(25_000_001)
    except Exception as err:
        raise ValueError("Could not download that photo.") from err
    if not blob or len(blob) > 25_000_000:
        raise ValueError("Could not download that photo.")
    name = Path(urllib.parse.urlparse(url).path).name or "photo.jpg"
    return name, blob


def _must(job_id: str) -> dict:
    try:
        return get_job(str(job_id or ""))
    except KeyError as err:
        raise ValueError("That photo is not in the queue.") from err


def _reason_text(job: dict) -> str:
    parts = [str(job.get("error_code") or ""), str(job.get("decision") or "")]
    parts.extend(str(item) for item in job.get("reasons") or [])
    parts.extend(str(item) for item in (job.get("qa") or {}).get("reasons") or [])
    return " ".join(parts).casefold()


def _with(job: dict, reason: str) -> list:
    reasons = [str(item) for item in job.get("reasons") or []]
    if reason not in reasons:
        reasons.append(reason)
    return reasons


def drop_unstocked(stock_for=None) -> dict:
    """Take waiting photos for out-of-stock products off the queue."""
    from .products import product_inventory

    waiting = [job for job in all_jobs() if job.get("state") in {"queued", "pending"}]
    product_ids = sorted(
        {
            str(job.get("product_id") or "")
            for job in waiting
            if str(job.get("product_id") or "").startswith("gid://shopify/Product/")
        }
    )
    stock = stock_for(product_ids) if stock_for else product_inventory(product_ids)
    removed = 0
    for job in waiting:
        product_id = str(job.get("product_id") or "")
        if product_id not in stock or int(stock[product_id]) > 0:
            continue
        if delete_job(job["id"]):
            removed += 1
    return {"removed": removed, "checked": len(product_ids)}


def clear_batches() -> dict:
    """Empty the queue so a new selection can start. A running batch stays put."""
    if any(job.get("state") in _ACTIVE for job in all_jobs()):
        raise ValueError("A batch is still running.")
    return {"cleared": clear_jobs()}


def review_batch(run_id: str) -> dict:
    """The current batch has been looked at. The next one stays waiting."""
    rows = _run_rows(run_id)
    current = _current_rows(rows)
    if any(job.get("state") in _ACTIVE for job in current):
        raise ValueError("This batch is still running.")
    for job in current:
        update_job(job["id"], batch_reviewed=True)
    return {"run_id": run_id, "reviewed": True}


def release_next(run_id: str) -> dict:
    """Start the next batch after this one has been reviewed."""
    rows = _run_rows(run_id)
    current_number = _current_number(rows)
    current = [job for job in rows if int(job.get("batch_number") or 0) == current_number]
    if any(job.get("state") in _ACTIVE for job in current):
        raise ValueError("This batch is still running.")
    if not current or not all(job.get("batch_reviewed") for job in current):
        raise ValueError("Review this batch before the next one starts.")
    waiting = []
    for number in sorted({int(job.get("batch_number") or 0) for job in rows}):
        if number <= current_number:
            continue
        waiting = [job for job in rows if int(job.get("batch_number") or 0) == number and job.get("state") == "queued"]
        if waiting:
            break
    if not waiting:
        raise ValueError("No photos are waiting.")
    for job in waiting:
        update_job(job["id"], state="pending", batch_reviewed=False)
    start_workers([job["id"] for job in waiting], int(load_settings().get("concurrency") or 2))
    return {"run_id": run_id, "started": len(waiting)}


def repack_waiting(run_id: str, batch_size: int | None = None) -> dict:
    """Pack the photos still waiting into full batches. Finished batches stay put."""
    rows = _run_rows(run_id)
    size = _batch_size(batch_size if batch_size is not None else rows[0].get("batch_size") or 12)
    if size < 1:
        raise ValueError("Batch size has to be between 1 and 500.")
    finished = [job for job in rows if job.get("state") != "queued"]
    waiting = [job for job in rows if job.get("state") == "queued"]
    waiting.sort(
        key=lambda job: (
            int(job.get("batch_number") or 0),
            str(job.get("created_at") or ""),
            int(job.get("image_index") or 0),
            str(job.get("filename") or ""),
            str(job.get("id") or ""),
        )
    )
    start = max((int(job.get("batch_number") or 0) for job in finished), default=0) + 1
    count = start - 1 + ((len(waiting) + size - 1) // size if waiting else 0)
    for index, job in enumerate(waiting):
        update_job(job["id"], batch_number=start + index // size, batch_count=count, batch_size=size, batch_reviewed=False)
    for job in finished:
        update_job(job["id"], batch_count=count, batch_size=size)
    return {"run_id": run_id, "batches": count, "waiting": len(waiting), "batch_size": size, "first_waiting": start if waiting else None}


def _batch_size(value) -> int:
    if value in (None, ""):
        return 0
    try:
        size = int(value)
    except (TypeError, ValueError) as err:
        raise ValueError("Batch size has to be a number.") from err
    if size < 0 or size > 500:
        raise ValueError("Batch size has to be between 1 and 500.")
    return size


def _schedule(staged: list[dict], batch_size: int) -> list[str]:
    """Hold every batch after the first. Return the ids that should start now."""
    runnable = []
    seen = set()
    for job in staged:
        job_id = str(job.get("id") or "")
        if not job_id or job_id in seen or job.get("state") != "pending" or not job.get("original_file"):
            continue
        seen.add(job_id)
        runnable.append(job)
    if batch_size <= 0 or len(runnable) <= batch_size:
        return [job["id"] for job in runnable]
    run_id = new_id()
    count = (len(runnable) + batch_size - 1) // batch_size
    start_ids = []
    for index, job in enumerate(runnable):
        number = index // batch_size + 1
        fields = {
            "run_id": run_id,
            "batch_number": number,
            "batch_count": count,
            "batch_size": batch_size,
            "batch_reviewed": False,
        }
        if number == 1:
            start_ids.append(job["id"])
        else:
            fields["state"] = "queued"
        update_job(job["id"], **fields)
    return start_ids


def _job_tags(job: dict) -> list[str]:
    found = []
    for item in [job.get("tag"), *(job.get("tags") or [])]:
        text = str(item or "").strip()
        if text and text not in found:
            found.append(text)
    return found


def _run_rows(run_id: str) -> list[dict]:
    run_id = str(run_id or "").strip()
    if not run_id:
        raise ValueError("That batch is not in the queue.")
    rows = [job for job in all_jobs() if job.get("run_id") == run_id]
    if not rows:
        raise ValueError("That batch is not in the queue.")
    return rows


def _current_number(rows: list[dict]) -> int:
    numbers = sorted({int(job.get("batch_number") or 0) for job in rows if int(job.get("batch_number") or 0)})
    if not numbers:
        raise ValueError("That batch is not in the queue.")
    released = [
        number
        for number in numbers
        if any(int(job.get("batch_number") or 0) == number and job.get("state") != "queued" for job in rows)
    ]
    return max(released) if released else numbers[0]


def _current_rows(rows: list[dict]) -> list[dict]:
    number = _current_number(rows)
    return [job for job in rows if int(job.get("batch_number") or 0) == number]


def _run_summaries(jobs: list[dict]) -> list[dict]:
    grouped: dict[str, list[dict]] = {}
    for job in jobs:
        run_id = str(job.get("run_id") or "")
        if run_id:
            grouped.setdefault(run_id, []).append(job)
    summaries = []
    for run_id, rows in grouped.items():
        try:
            current = _current_number(rows)
        except ValueError:
            continue
        current_rows = [job for job in rows if int(job.get("batch_number") or 0) == current]
        summaries.append(
            {
                "id": run_id,
                "batch_number": current,
                "batch_count": int(rows[0].get("batch_count") or 0),
                "batch_size": int(rows[0].get("batch_size") or 0),
                "running": sum(1 for job in current_rows if job.get("state") in _ACTIVE),
                "waiting": sum(1 for job in rows if job.get("state") == "queued"),
                "reviewed": bool(current_rows) and all(job.get("batch_reviewed") for job in current_rows),
                "current_count": len(current_rows),
            }
        )
    summaries.sort(key=lambda item: (item["reviewed"], item["id"]))
    return summaries


def resume_pending() -> None:
    """Pick up photographs a restart interrupted. Failed photos stay failed until someone retries them."""
    for job in all_jobs():
        if job.get("state") in {"analyzing", "processing", "qa_review"} and job.get("original_file"):
            update_job(job["id"], state="pending")
    pending = [job["id"] for job in all_jobs() if job.get("state") == "pending" and job.get("original_file")]
    if pending:
        start_workers(pending, int(load_settings().get("concurrency") or 2))
