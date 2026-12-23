"""Originals stay. Each run records what happened, and the same inputs are not rendered twice."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from pathlib import Path

from .paths import root
from .settings import config_hash

_lock = threading.Lock()

STATES = (
    "pending",
    "queued",
    "analyzing",
    "processing",
    "qa_review",
    "approved",
    "manual_review",
    "failed",
    "skipped",
)

FINISHED = {"approved", "manual_review", "skipped"}


def _db_path() -> Path:
    return root() / "jobs.json"


def _read() -> dict:
    path = _db_path()
    if not path.is_file():
        return {"jobs": {}, "keys": {}}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {"jobs": {}, "keys": {}}
    if not isinstance(data, dict):
        return {"jobs": {}, "keys": {}}
    data.setdefault("jobs", {})
    data.setdefault("keys", {})
    return data


def _write(data: dict) -> None:
    _db_path().write_text(json.dumps(data, indent=2))


def checksum(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def idempotency_key(digest: str, settings: dict, operator_preset: str) -> str:
    raw = "|".join((digest, config_hash(settings), operator_preset or ""))
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def store_original(blob: bytes, ext: str) -> tuple[str, str]:
    digest = checksum(blob)
    suffix = ext if ext.startswith(".") else f".{ext}" if ext else ".img"
    relative = f"originals/{digest}{suffix}"
    path = root() / relative
    if not path.is_file():
        path.write_bytes(blob)
    return digest, relative


def begin(key: str, factory) -> tuple[dict, bool]:
    """Return the job and whether execution should still run."""
    with _lock:
        data = _read()
        job_id = data["keys"].get(key)
        existing = data["jobs"].get(job_id) if job_id else None
        if isinstance(existing, dict):
            state = existing.get("state")
            if state == "failed":
                existing["state"] = "pending"
                existing["error"] = ""
                existing["error_code"] = ""
                existing["updated_at"] = _now()
                _write(data)
                return json.loads(json.dumps(existing)), True
            if state == "pending":
                return json.loads(json.dumps(existing)), True
            return json.loads(json.dumps(existing)), False
        job = factory()
        data["jobs"][job["id"]] = job
        data["keys"][key] = job["id"]
        _write(data)
        return json.loads(json.dumps(job)), True


def claim(job_id: str) -> dict | None:
    with _lock:
        data = _read()
        job = data["jobs"].get(job_id)
        if not isinstance(job, dict) or job.get("state") not in {"pending", "failed"}:
            return None
        job["state"] = "analyzing"
        job["updated_at"] = _now()
        _write(data)
        return json.loads(json.dumps(job))


def update_job(job_id: str, **fields) -> dict:
    with _lock:
        data = _read()
        job = data["jobs"].get(job_id)
        if not isinstance(job, dict):
            raise KeyError(job_id)
        job.update(fields)
        job["updated_at"] = _now()
        _write(data)
        return json.loads(json.dumps(job))


def get_job(job_id: str) -> dict:
    with _lock:
        job = _read()["jobs"].get(job_id)
    if not isinstance(job, dict):
        raise KeyError(job_id)
    return json.loads(json.dumps(job))


def delete_job(job_id: str) -> bool:
    """Remove one photo from the queue. The original file stays on disk."""
    with _lock:
        data = _read()
        job = (data.get("jobs") or {}).pop(str(job_id), None)
        if not isinstance(job, dict):
            return False
        keys = data.get("keys") or {}
        for key, value in list(keys.items()):
            if value == job_id:
                keys.pop(key, None)
        _write(data)
        return True


def clear_jobs() -> int:
    """Drop the queue. Original files stay on disk."""
    with _lock:
        data = _read()
        count = len(data.get("jobs") or {})
        data["jobs"] = {}
        data["keys"] = {}
        _write(data)
        return count


def all_jobs() -> list[dict]:
    with _lock:
        jobs = list(_read()["jobs"].values())
    jobs.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return jobs


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def now() -> str:
    return _now()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def public_job(job: dict) -> dict:
    shown = dict(job)
    shown.pop("directive_override", None)
    job_id = job.get("id") or ""
    shown["original_url"] = f"/normalize-file/{job_id}/original" if job.get("original_file") else ""
    shown["output_url"] = f"/normalize-file/{job_id}/output" if job.get("output_file") else ""
    return shown


def resolve_file(job_id: str, which: str) -> Path:
    job = get_job(job_id)
    relative = job.get("original_file") if which == "original" else job.get("output_file")
    if which not in {"original", "output"} or not relative:
        raise KeyError(job_id)
    path = (root() / relative).resolve()
    base = root().resolve()
    if base != path and base not in path.parents:
        raise KeyError(job_id)
    if not path.is_file():
        raise KeyError(job_id)
    return path
