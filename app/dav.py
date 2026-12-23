"""WebDAV helpers for Capture One over /dav."""
from __future__ import annotations

import urllib.parse
import time
from pathlib import Path

from .folder import ensure_network_share

_DAV_LOCKS: dict[str, str] = {}

def dav_target(url_path: str) -> Path:
    raw = urllib.parse.unquote(urllib.parse.urlparse(url_path).path)
    if raw != "/dav" and not raw.startswith("/dav/"):
        raise ValueError("That path is outside the folder.")
    parts = []
    for part in raw[4:].split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("That path is outside the folder.")
        parts.append(part)
    root = ensure_network_share().resolve()
    path = root.joinpath(*parts).resolve()
    if path != root and root not in path.parents:
        raise ValueError("That path is outside the folder.")
    return path

def dav_href(path: Path) -> str:
    root = ensure_network_share().resolve()
    resolved = path.resolve()
    if resolved == root:
        return "/dav/"
    rel = resolved.relative_to(root).as_posix()
    quoted = "/".join(urllib.parse.quote(part) for part in rel.split("/"))
    if path.is_dir():
        quoted += "/"
    return "/dav/" + quoted

def dav_escape(value: str) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def dav_http_date(stamp: float) -> str:
    return time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(stamp))

def dav_prop(path: Path) -> str:
    is_dir = path.is_dir()
    try:
        stat = path.stat()
        size = 0 if is_dir else stat.st_size
        modified = stat.st_mtime
    except OSError:
        size, modified = 0, time.time()
    root = ensure_network_share().resolve()
    name = "tether-studio" if path.resolve() == root else path.name
    kind = "<D:collection/>" if is_dir else ""
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(modified))
    return (
        "<D:response>"
        f"<D:href>{dav_escape(dav_href(path))}</D:href>"
        "<D:propstat><D:prop>"
        f"<D:displayname>{dav_escape(name)}</D:displayname>"
        f"<D:resourcetype>{kind}</D:resourcetype>"
        f"<D:getcontentlength>{size}</D:getcontentlength>"
        f"<D:getlastmodified>{dav_http_date(modified)}</D:getlastmodified>"
        f"<D:creationdate>{created}</D:creationdate>"
        "</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
        "</D:response>"
    )
