#!/usr/bin/env python3
"""Send photos in a local folder to the computer running the tether.

Photos already in the folder are sent. After that, a photo is sent when it
is added or when its sidecar changes.
"""

from __future__ import annotations

import json
import socket
import sys
import time
import urllib.request
import uuid
from pathlib import Path

EXTS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".heic",
    ".tif",
    ".tiff",
    ".cr2",
    ".cr3",
    ".nef",
    ".arw",
    ".raf",
    ".dng",
    ".rw2",
    ".orf",
    ".xmp",
    ".cos",
    ".cosessiondb",
    ".cocatalogdb",
}
SKIP = {"cache", "proxies", "thumbnails", ".trash"}


def state_path(folder: Path) -> Path:
    home = Path.home() / ".tether-studio-watch"
    home.mkdir(exist_ok=True)
    key = str(folder.resolve()).replace("/", "_")[-80:]
    return home / f"{key}.json"


def walk(folder: Path) -> list[Path]:
    found: list[Path] = []
    stack = [(folder, 0)]
    while stack and len(found) < 5000:
        current, depth = stack.pop()
        try:
            children = list(current.iterdir())
        except OSError:
            continue
        for child in children:
            if child.name.startswith("."):
                continue
            try:
                is_dir = child.is_dir()
            except OSError:
                continue
            if is_dir:
                if depth < 6 and child.name.lower() not in SKIP:
                    stack.append((child, depth + 1))
                continue
            if child.suffix.lower() in EXTS:
                found.append(child)
    return found


def signature(path: Path) -> str | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def send(base: str, computer: str, folder: Path, path: Path) -> str:
    relative = path.relative_to(folder).as_posix()
    blob = path.read_bytes()
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("computer", computer), ("relative", relative)):
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    header = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    parts.append(header + blob + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    request = urllib.request.Request(
        base.rstrip("/") + "/api/tether/folder/arrive",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        payload = json.loads(response.read().decode())
    return str(payload.get("status") or "stored")


def main() -> None:
    if len(sys.argv) < 3:
        print("Usage: python3 watch-folder.py /path/to/folder http://host:4173")
        raise SystemExit(1)
    folder = Path(sys.argv[1]).expanduser().resolve()
    if not folder.is_dir():
        print(f"Not a folder: {folder}")
        raise SystemExit(1)
    base = sys.argv[2]
    computer = socket.gethostname()
    saved = state_path(folder)
    state: dict = {}
    if saved.is_file():
        try:
            state = json.loads(saved.read_text())
        except json.JSONDecodeError:
            state = {}
    known = dict(state.get("files") or {})
    # The first version of this script recorded the folder and did not send it.
    if state.get("seeded") and not state.get("uploaded"):
        known = {}
    waiting = 0
    for path in walk(folder):
        sig = signature(path)
        rel = path.relative_to(folder).as_posix()
        if sig and known.get(rel) != sig:
            waiting += 1
    state["uploaded"] = True
    state.pop("seeded", None)
    state["files"] = known
    saved.write_text(json.dumps(state))
    if waiting:
        print(f"Watching {folder} on {computer}. Sending {waiting} photos.")
    else:
        print(f"Watching {folder} on {computer}.")
    while True:
        for path in walk(folder):
            rel = path.relative_to(folder).as_posix()
            sig = signature(path)
            if not sig or known.get(rel) == sig:
                continue
            first = sig
            try:
                fresh = time.time() - path.stat().st_mtime < 5 and path.stat().st_size > 1_000_000
            except OSError:
                continue
            if fresh:
                time.sleep(1.0)
                sig = signature(path)
                if sig != first:
                    continue
            try:
                status = send(base, computer, folder, path)
            except Exception as err:
                print(f"Could not send {rel}: {err}")
                continue
            known[rel] = sig
            state["files"] = known
            saved.write_text(json.dumps(state))
            print(f"{status}: {rel}")
        time.sleep(1.5)


if __name__ == "__main__":
    main()
