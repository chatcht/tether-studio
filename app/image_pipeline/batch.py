"""Several photographs. One failure stays on that photograph."""
from __future__ import annotations

import threading

from .errors import PipelineError
from .pipeline import execute_job, process_bytes


def run_batch(items: list[dict], settings: dict | None = None, offline: bool = False, chat=None, editor=None, vision=None) -> list[dict]:
    results = []
    for item in items:
        try:
            results.append(
                process_bytes(
                    item.get("blob") or b"",
                    filename=str(item.get("filename") or ""),
                    metadata=item.get("metadata") or {},
                    settings=settings,
                    directive=item.get("directive"),
                    chat=item.get("chat") or chat,
                    editor=item.get("editor") or editor,
                    vision=item.get("vision") if item.get("vision") is not None else vision,
                    offline=offline,
                )
            )
        except PipelineError as err:
            results.append({"state": "failed", "error_code": err.code, "error": str(err), "filename": item.get("filename") or ""})
        except Exception as err:
            results.append({"state": "failed", "error_code": "failed", "error": str(err)[:240], "filename": item.get("filename") or ""})
    return results


def start_workers(job_ids: list[str], limit: int = 2) -> None:
    gate = threading.Semaphore(max(1, limit))

    def run(job_id: str) -> None:
        with gate:
            try:
                execute_job(job_id)
            except Exception:
                return

    for job_id in job_ids:
        threading.Thread(target=run, args=(job_id,), daemon=True).start()
