"""HTTP server: pages, JSON API, uploads, WebDAV.

Pages are ``app.nav.PAGES``. ``app.index.ROUTES`` lists the rest.
"""
from __future__ import annotations

import urllib.parse
import json
import uuid
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from .camera import (
    camera_log,
    camera_status,
    queue_camera_setting,
    queue_camera_trigger,
    start_tether,
)
from .classify import classify, load_saved, store_saved
from .config import DATA, ENV_PATH, IMAGE_TYPES, MODELS, ROOT, STATIC, TETHER_DIR
from .dav import _DAV_LOCKS, dav_prop, dav_target
from .home import home_dashboard
from .oneshot import oneshot_decide, oneshot_file, oneshot_library, oneshot_master, oneshot_stream
from .nav import apply_chrome, page_for, redirect_target
from .normalize import decide as normalize_decide
from .normalize import file_for as normalize_file
from .normalize import list_jobs as normalize_list
from .normalize import publish as normalize_publish
from .normalize import release_next as normalize_release_next
from .normalize import reprocess as normalize_reprocess
from .normalize import clear_batches as normalize_clear_batches
from .normalize import review_batch as normalize_review_batch
from .normalize import submit as normalize_submit
from .normalize import update_current_settings as normalize_save_settings
from .pair import (
    delete_pair_prompt,
    pair_add_product,
    pair_chats,
    pair_crop,
    pair_mark_seen,
    pair_file,
    pair_make,
    pair_original,
    pair_product,
    pair_prompts,
    pair_swap_product,
    save_pair_prompt,
)
from .editorial import (
    editorial_add_blog,
    editorial_add_collection,
    editorial_add_product,
    editorial_blogs,
    editorial_collections,
    editorial_digest,
    editorial_edit,
    editorial_file,
    editorial_search,
    editorial_tag,
)
from .edits import (
    crop_edit_image,
    delete_edit,
    edit_disk,
    edit_full_path,
    edit_prompt_choices,
    edit_settings,
    lab_file,
    list_edits,
    load_edits,
    mark_edit,
    prompt_lab_series,
    accept_named_edits,
    queue_edits,
    queue_fix,
    rename_edit,
    edit_display_name,
    use_original_edit,
    run_prompt_lab,
    save_edit_prompt,
    upload_edit,
)
from .face import (
    delete_face_prompt,
    face_add_product,
    face_crop,
    face_file,
    face_make,
    face_original,
    face_prompts,
    rename_face_prompt,
    save_face_prompt,
)
from .find import find_assign_model, find_choose_folder, find_file, find_library, find_merge_models, find_search, find_start
from .folder import (
    _folder_cache,
    assign_folder_shot,
    assign_uploaded_shot,
    folder_file,
    folder_root,
    list_folder_children,
    mark_folder_capture,
    name_folder_photos,
    pick_folder_dialog,
    read_folder_label,
    read_uploaded_label,
    save_folder_source,
    scan_folder,
    scan_uploaded_barcode,
    store_arrived,
)
from .auth import ROLE_OPERATOR, authorize, data_root_is_isolated, deploy_mode, production_auth_ready
from .connections import (
    ProviderError,
    connection_status,
    save_openrouter_key,
    save_shopify_credentials,
    set_shopify_mode,
)
from .http_util import openrouter_key, shopify_admin_store, shopify_config
from .photos import capture_one_index, grid_preview, parse_multipart, preview_cache, thumb_preview
from .products import (
    catalog_images,
    compose_shoot_list,
    fetch_products,
    is_accessory,
    remember_removed,
    search_products,
)
from .state import _lock
from .studio import studio_catalog, studio_file, studio_product, studio_session, studio_turn
from .tether import (
    adopt_label,
    assign_tether_shot,
    barcode_read,
    begin_series,
    hide_tether_shot,
    load_reference,
    load_tether_map,
    mark_shot,
    mark_tether_capture,
    release_removed_series,
    scan_barcode,
    scan_tether_inbox,
    tether_file,
    tether_public_shot,
)

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        print(f"{self.address_string()} {fmt % args}")

    def require_auth(self) -> bool:
        """Gate the request. False means a 401/403 was already sent."""
        parsed = urllib.parse.urlparse(self.path)
        principal, err = authorize(
            self.command,
            parsed.path,
            self.headers.get("Authorization"),
            self.headers.get("X-Tether-Token"),
        )
        self.tether_principal = principal
        if err is None:
            return True
        self.close_connection = True
        code = 401 if principal is None else 403
        payload = {"error": err}
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Connection", "close")
        if code == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="Tether", charset="UTF-8"')
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)
        return False

    def dav_request(self) -> bool:
        path = urllib.parse.urlparse(self.path).path
        return path == "/dav" or path.startswith("/dav/")

    def discard_body(self) -> None:
        self.transfer_body(None)

    def transfer_body(self, out) -> int:
        encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in encoding:
            total = 0
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size = int(line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                left = size
                while left:
                    chunk = self.rfile.read(min(1024 * 1024, left))
                    if not chunk:
                        break
                    if out is not None:
                        out.write(chunk)
                    total += len(chunk)
                    left -= len(chunk)
                self.rfile.readline()
            return total
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > 2_000_000_000:
            raise ValueError("That file is too large.")
        total = 0
        left = length
        while left:
            chunk = self.rfile.read(min(1024 * 1024, left))
            if not chunk:
                break
            if out is not None:
                out.write(chunk)
            total += len(chunk)
            left -= len(chunk)
        return total

    def dav_xml(self, code: int, body: str) -> None:
        raw = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("DAV", "1, 2")
        self.end_headers()
        self.wfile.write(raw)

    def dav_empty(self, code: int) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("DAV", "1, 2")
        self.end_headers()

    def dav_status(self) -> Path | None:
        try:
            path = dav_target(self.path)
        except ValueError as err:
            self.send_error(403, str(err))
            return None
        if urllib.parse.urlparse(self.path).path == "/dav":
            self.send_response(301)
            self.send_header("Location", "/dav/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        return path

    def do_OPTIONS(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("DAV", "1, 2")
        self.send_header("Allow", "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, MOVE, COPY, PROPFIND, PROPPATCH, LOCK, UNLOCK")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PROPFIND(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        self.discard_body()
        path = self.dav_status()
        if path is None:
            return
        if not path.exists():
            self.send_error(404)
            return
        depth = (self.headers.get("Depth") or "1").lower()
        rows = [dav_prop(path)]
        if depth != "0" and path.is_dir():
            try:
                children = sorted(path.iterdir(), key=lambda item: item.name.lower())
            except OSError:
                children = []
            for child in children:
                if child.name.startswith("."):
                    continue
                rows.append(dav_prop(child))
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:multistatus xmlns:D="DAV:">'
            + "".join(rows)
            + "</D:multistatus>"
        )
        self.dav_xml(207, body)

    def do_PROPPATCH(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        self.discard_body()
        path = self.dav_status()
        if path is None:
            return
        self.dav_xml(207, '<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:"><D:response>' + dav_prop(path) + "</D:response></D:multistatus>")

    def do_LOCK(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        self.discard_body()
        path = self.dav_status()
        if path is None:
            return
        token = _DAV_LOCKS.get(str(path)) or f"opaquelocktoken:{uuid.uuid4()}"
        _DAV_LOCKS[str(path)] = token
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:prop xmlns:D="DAV:"><D:lockdiscovery><D:activelock>'
            "<D:locktype><D:write/></D:locktype>"
            "<D:lockscope><D:exclusive/></D:lockscope>"
            "<D:depth>Infinity</D:depth>"
            f"<D:timeout>Second-3600</D:timeout>"
            f"<D:locktoken><D:href>{token}</D:href></D:locktoken>"
            "</D:activelock></D:lockdiscovery></D:prop>"
        )
        raw = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Lock-Token", f"<{token}>")
        self.send_header("DAV", "1, 2")
        self.end_headers()
        self.wfile.write(raw)

    def do_UNLOCK(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        path = self.dav_status()
        if path is None:
            return
        _DAV_LOCKS.pop(str(path), None)
        self.dav_empty(204)

    def do_MKCOL(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        self.discard_body()
        path = self.dav_status()
        if path is None:
            return
        if path.exists():
            self.send_error(405)
            return
        path.mkdir(parents=True)
        self.dav_empty(201)

    def do_DELETE(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        path = self.dav_status()
        if path is None:
            return
        if not path.exists():
            self.send_error(404)
            return
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                self.send_error(409)
                return
        else:
            path.unlink()
        self.dav_empty(204)

    def do_MOVE(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        source = self.dav_status()
        if source is None:
            return
        dest_url = self.headers.get("Destination") or ""
        try:
            dest = dav_target(dest_url)
        except ValueError as err:
            self.send_error(403, str(err))
            return
        if not source.exists():
            self.send_error(404)
            return
        if dest.exists() and (self.headers.get("Overwrite") or "T").upper() == "F":
            self.send_error(412)
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        source.replace(dest)
        self.dav_empty(204 if dest.exists() else 201)

    def do_PUT(self) -> None:
        if not self.require_auth():
            return
        if not self.dav_request():
            self.send_error(404)
            return
        path = self.dav_status()
        if path is None:
            return
        if path.is_dir():
            self.discard_body()
            self.send_error(409)
            return
        existed = path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".partial")
        try:
            with temporary.open("wb") as out:
                total = self.transfer_body(out)
            temporary.replace(path)
        except ValueError as err:
            temporary.unlink(missing_ok=True)
            self.send_error(413, str(err))
            return
        except OSError:
            temporary.unlink(missing_ok=True)
            self.send_error(500)
            return
        print(f"dav put {path.name} {total} bytes", flush=True)
        with _lock:
            _folder_cache["at"] = 0.0
        self.dav_empty(204 if existed else 201)

    def serve_dav(self, body: bool) -> None:
        path = self.dav_status()
        if path is None:
            return
        if not path.exists():
            self.send_error(404)
            return
        if path.is_dir():
            self.dav_empty(200)
            return
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("DAV", "1, 2")
        self.end_headers()
        if not body:
            return
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def do_HEAD(self) -> None:
        if not self.require_auth():
            return
        if self.dav_request():
            self.serve_dav(False)
            return
        self.send_error(501)

    def send_json(self, code: int, payload: dict | list) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def start_ndjson(self) -> None:
        import socket

        self.close_connection = True
        self.protocol_version = "HTTP/1.1"
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def write_ndjson(self, payload: dict) -> None:
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
        self.wfile.write(f"{len(raw):X}\r\n".encode())
        self.wfile.write(raw)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def finish_ndjson(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def do_GET(self) -> None:
        if not self.require_auth():
            return
        if self.dav_request():
            self.serve_dav(True)
            return
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in {"/oneshot", "/oneshot/"}:
            target = "/retouch" + (f"?{parsed.query}" if parsed.query else "")
            self.send_response(301)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        folded = redirect_target(parsed.path)
        if folded:
            self.send_response(301)
            self.send_header("Location", folded)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        page = page_for(parsed.path, parsed.query)
        if page is not None:
            self.serve_file(page, "text/html; charset=utf-8")
            return
        if parsed.path == "/api/health":
            self.send_json(
                200,
                {
                    "ok": True,
                    "deployMode": deploy_mode(),
                    "authReady": production_auth_ready(),
                    "dataIsolated": data_root_is_isolated(str(DATA), str(ROOT)),
                    "role": (getattr(self, "tether_principal", None).role if getattr(self, "tether_principal", None) else None),
                },
            )
            return
        if parsed.path == "/api/home":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                self.send_json(200, home_dashboard(query.get("season", ["30D"])[0]))
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/find":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                self.send_json(200, find_library(
                    query.get("offset", ["0"])[0],
                    query.get("limit", ["50"])[0],
                    query.get("shot", [""])[0],
                    query.get("pose", [""])[0],
                    query.get("crop", [""])[0],
                    query.get("model", [""])[0],
                    query.get("piece", [""])[0],
                    query.get("action", [""])[0],
                    query.get("sort", ["newest"])[0],
                    query.get("unread", [""])[0],
                ))
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/find/search":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                self.send_json(200, find_search(
                    query.get("q", [""])[0],
                    query.get("offset", ["0"])[0],
                    query.get("limit", ["50"])[0],
                    query.get("sort", ["relevance"])[0],
                ))
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path.startswith("/find-file/"):
            image_id = parsed.path.removeprefix("/find-file/").split("/", 1)[0]
            query = urllib.parse.parse_qs(parsed.query)
            full = query.get("full", ["0"])[0] in {"1", "true"}
            try:
                path = find_file(image_id, full)
                content = IMAGE_TYPES.get(path.suffix.lower(), "image/jpeg")
                self.serve_file(path, content, cache_seconds=3600)
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/editorial":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                self.send_json(200, editorial_search(query.get("q", [""])[0], query.get("tag", [""])[0]))
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/editorial/blogs":
            try:
                self.send_json(200, editorial_blogs())
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/editorial/collections":
            text = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
            try:
                self.send_json(200, editorial_collections(text))
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path.startswith("/editorial-file/") or parsed.path.startswith("/editorial-thumb/"):
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) != 3:
                self.send_json(404, {"error": "That photo is missing."})
                return
            try:
                path = editorial_file(parts[1], parts[2])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            if parts[0] == "editorial-thumb":
                self.serve_thumb(editorial_digest(parts[1], parts[2]), path)
                return
            self.serve_file(path, "image/jpeg" if path.suffix.lower() in {".jpg", ".jpeg"} else IMAGE_TYPES.get(path.suffix.lower(), "image/jpeg"))
            return
        if parsed.path == "/api/pair/prompts":
            self.send_json(200, {"prompts": pair_prompts()})
            return
        if parsed.path == "/api/pair/chats":
            self.send_json(200, {"chats": pair_chats()})
            return
        if parsed.path == "/api/face/prompts":
            self.send_json(200, {"prompts": face_prompts()})
            return
        if parsed.path == "/api/pair/product":
            product_id = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            try:
                self.send_json(200, {"product": pair_product(product_id)})
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path.startswith("/pair-file/"):
            try:
                path = pair_file(parsed.path.rsplit("/", 1)[-1])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            self.serve_file(path, "image/jpeg")
            return
        if parsed.path.startswith("/pair-full/"):
            try:
                path = pair_original(parsed.path.rsplit("/", 1)[-1])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            self.serve_file(path, "image/jpeg")
            return
        if parsed.path.startswith("/face-file/"):
            try:
                path = face_file(parsed.path.rsplit("/", 1)[-1])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            self.serve_file(path, "image/jpeg")
            return
        if parsed.path.startswith("/face-full/"):
            try:
                path = face_original(parsed.path.rsplit("/", 1)[-1])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            self.serve_file(path, "image/jpeg")
            return
        if parsed.path == "/api/studio":
            self.send_json(200, studio_catalog())
            return
        if parsed.path == "/api/studio/session":
            session_id = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            try:
                self.send_json(200, {"session": studio_session(session_id)})
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
            return
        if parsed.path == "/api/studio/product":
            product_id = urllib.parse.parse_qs(parsed.query).get("id", [""])[0]
            try:
                self.send_json(200, {"product": studio_product(product_id)})
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path.startswith("/studio-file/"):
            try:
                path = studio_file(parsed.path.rsplit("/", 1)[-1])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            if not path.is_file():
                self.send_json(404, {"error": "That image is missing."})
                return
            self.serve_file(path, "image/jpeg")
            return
        if parsed.path == "/api/oneshot":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                force = query.get("refresh", ["0"])[0] == "1"
                self.send_json(200, oneshot_library(force=force))
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path.startswith("/oneshot-file/"):
            try:
                path = oneshot_file(parsed.path.rsplit("/", 1)[-1])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            self.serve_file(path, "image/jpeg")
            return
        if parsed.path.startswith("/oneshot-master/"):
            try:
                path = oneshot_master(parsed.path.rsplit("/", 1)[-1])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            self.serve_file(path, "image/tiff")
            return
        if parsed.path == "/api/prompt-lab":
            try:
                self.send_json(200, prompt_lab_series())
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path.startswith("/prompt-lab-file/"):
            try:
                path = lab_file(parsed.path.rsplit("/", 1)[-1])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            if not path.is_file():
                self.send_json(404, {"error": "That test is missing."})
                return
            self.serve_file(path, "image/jpeg")
            return
        if parsed.path == "/api/edits/prompts":
            self.send_json(200, {"prompts": edit_prompt_choices()})
            return
        if parsed.path == "/api/edits/settings":
            self.send_json(200, edit_settings())
            return
        if parsed.path == "/api/edits":
            chosen = folder_root()
            self.send_json(200, {
                "edits": list_edits(),
                "folder": {"path": str(chosen), "name": chosen.name} if chosen else None,
            })
            return
        if parsed.path.startswith("/edit-full/"):
            shot_id = parsed.path.rsplit("/", 1)[-1]
            full = edit_full_path(shot_id)
            path = full if full.is_file() else None
            if path is None:
                item = load_edits().get(shot_id) or {}
                path = edit_disk(item, load_edits()) if item else None
            if path is None or not path.is_file():
                self.send_json(404, {"error": "Edit not found"})
                return
            self.serve_file(path, "image/jpeg")
            return
        if parsed.path.startswith("/edit-original/"):
            shot_id = parsed.path.rsplit("/", 1)[-1]
            try:
                path, _name = edit_display_name(shot_id)
            except ValueError:
                self.send_json(404, {"error": "Original not found"})
                return
            if not path.is_file():
                self.send_json(404, {"error": "Original not found"})
                return
            suffix = path.suffix.lower()
            if suffix in IMAGE_TYPES:
                self.serve_file(path, IMAGE_TYPES[suffix])
                return
            preview = preview_cache(shot_id, path)
            if preview is None or not preview.is_file():
                self.send_json(404, {"error": "Original not found"})
                return
            self.serve_file(preview, "image/jpeg")
            return
        if parsed.path.startswith("/edit-file/"):
            shot_id = parsed.path.rsplit("/", 1)[-1]
            edits = load_edits()
            item = edits.get(shot_id) or {}
            path = edit_disk(item, edits) if item else None
            if path is None or not path.is_file():
                self.send_json(404, {"error": "Edit not found"})
                return
            suffix = path.suffix.lower()
            self.serve_file(path, IMAGE_TYPES.get(suffix, "image/jpeg"))
            return
        if parsed.path == "/watch-folder.py":
            self.serve_file(ROOT / "watch-folder.py", "text/plain; charset=utf-8")
            return
        if parsed.path.startswith("/edit-thumb/"):
            shot_id = parsed.path.rsplit("/", 1)[-1]
            edits = load_edits()
            item = edits.get(shot_id) or {}
            path = edit_disk(item, edits) if item else None
            if path is None or not path.is_file():
                self.send_json(404, {"error": "Edit not found"})
                return
            self.serve_thumb(f"edit-{shot_id}", path)
            return
        if parsed.path.startswith("/folder-preview/"):
            shot_id = parsed.path.rsplit("/", 1)[-1]
            path = folder_file(shot_id)
            if path is None:
                self.send_json(404, {"error": "Photo not found"})
                return
            self.serve_thumb(shot_id, path)
            return
        if parsed.path.startswith("/folder-file/"):
            shot_id = parsed.path.rsplit("/", 1)[-1]
            path = folder_file(shot_id)
            if path is None:
                self.send_json(404, {"error": "Photo not found"})
                return
            suffix = path.suffix.lower()
            if suffix in IMAGE_TYPES:
                self.serve_file(path, IMAGE_TYPES[suffix])
                return
            preview = preview_cache(shot_id, path)
            if preview is None:
                self.send_json(404, {"error": "Photo not found"})
                return
            self.serve_file(preview, "image/jpeg")
            return
        if parsed.path.startswith("/tether-preview/"):
            shot_id = parsed.path.rsplit("/", 1)[-1]
            shot = load_tether_map().get(shot_id)
            path = tether_file(shot) if shot else None
            if path is None or not path.is_file():
                self.send_json(404, {"error": "Photo not found"})
                return
            self.serve_grid(shot_id, path)
            return
        if parsed.path.startswith("/tether-file/"):
            shot_id = parsed.path.rsplit("/", 1)[-1]
            shot = load_tether_map().get(shot_id)
            path = tether_file(shot) if shot else None
            if path is None or path.suffix.lower() not in IMAGE_TYPES:
                self.send_json(404, {"error": "Photo not found"})
                return
            self.serve_file(path, IMAGE_TYPES[path.suffix.lower()])
            return
        if parsed.path == "/api/tether":
            try:
                shots = scan_tether_inbox()
            except Exception as err:
                self.send_json(502, {"error": str(err)})
                return
            release_removed_series(shots)
            rows = [tether_public_shot(row) for row in shots.values()]
            rows.sort(key=lambda row: row.get("created") or "", reverse=True)
            self.send_json(
                200,
                {
                    "camera": camera_status(),
                    "reference": load_reference(),
                    "count": len(rows),
                    "shots": rows,
                },
            )
            return
        if parsed.path == "/api/tether/folder":
            try:
                payload = scan_folder()
            except Exception as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"reference": load_reference(), **payload})
            return
        if parsed.path == "/api/tether/folder/browse":
            raw = urllib.parse.parse_qs(parsed.query).get("path", [""])[0]
            try:
                listing = list_folder_children(raw)
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, listing)
            return
        if parsed.path == "/api/tether/products":
            text = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
            try:
                rows = search_products(text)
            except Exception as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"products": rows})
            return
        if parsed.path == "/api/status":
            cfg = shopify_config()
            status = connection_status(probe=False)
            self.send_json(
                200,
                {
                    "openrouter": bool(openrouter_key()),
                    "shopify": bool(cfg.get("SHOPIFY_STORE") and cfg.get("SHOPIFY_CLIENT_ID") and cfg.get("SHOPIFY_CLIENT_SECRET")),
                    "adminStore": shopify_admin_store(cfg),
                    "keyFile": str(ENV_PATH),
                    "models": MODELS,
                    "connections": status,
                },
            )
            return
        if parsed.path == "/api/connections":
            principal = getattr(self, "tether_principal", None)
            status = connection_status(probe=False)
            self.send_json(
                200,
                {
                    "role": getattr(principal, "role", None),
                    "status": status,
                },
            )
            return
        if parsed.path == "/api/products":
            try:
                force = urllib.parse.parse_qs(parsed.query).get("refresh", ["0"])[0] == "1"
                products = [p for p in fetch_products(force=force) if not is_accessory(p)]
            except Exception as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"count": len(products), "products": products})
            return
        if parsed.path == "/api/shoot-list":
            try:
                force = urllib.parse.parse_qs(parsed.query).get("refresh", ["0"])[0] == "1"
                products = compose_shoot_list(force=force)
            except Exception as err:
                self.send_json(502, {"error": str(err)})
                return
            vendors = sorted({p["vendor"] for p in products}, key=str.lower)
            tags = sorted({tag for p in products for tag in p.get("tags") or []}, key=str.lower)
            self.send_json(
                200,
                {
                    "count": len(products),
                    "products": products,
                    "vendors": vendors,
                    "tags": tags,
                },
            )
            return
        if parsed.path == "/api/saved":
            saved = load_saved()
            rows = list(saved.values())
            rows.sort(key=lambda row: (str(row.get("vendor") or "").lower(), str(row.get("title") or "").lower()))
            self.send_json(200, {"count": len(rows), "saved": rows})
            return
        if parsed.path == "/api/normalize/shopify":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                in_stock = query.get("in_stock", ["1"])[0] != "0"
                self.send_json(200, catalog_images(query.get("q", [""])[0], query.get("tag", [""])[0], query.get("product_type", [""])[0], in_stock=in_stock))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/normalize":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                self.send_json(
                    200,
                    normalize_list(
                        query.get("composition", [""])[0],
                        query.get("vendor", [""])[0],
                        query.get("status", [""])[0],
                        query.get("reason", [""])[0],
                        query.get("tag", [""])[0],
                        query.get("product_type", [""])[0],
                    ),
                )
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path.startswith("/normalize-file/"):
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) != 3:
                self.send_json(404, {"error": "That photo is missing."})
                return
            try:
                path = normalize_file(parts[1], parts[2])
            except ValueError as err:
                self.send_json(404, {"error": str(err)})
                return
            content = IMAGE_TYPES.get(path.suffix.lower(), "image/jpeg")
            self.serve_file(path, content, cache_seconds=0)
            return
        self.send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self.require_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if parsed.path in {"/api/tether/folder/local-read", "/api/tether/folder/local-assign", "/api/tether/folder/session", "/api/tether/folder/arrive", "/api/tether/folder/scan"}:
            self.handle_local_upload(parsed.path, length)
            return
        if parsed.path == "/api/pair" and "multipart/form-data" in (self.headers.get("Content-Type") or "").lower():
            self.handle_pair_upload(length)
            return
        if parsed.path == "/api/normalize" and "multipart/form-data" in (self.headers.get("Content-Type") or "").lower():
            self.handle_normalize_upload(length)
            return
        if length > 2_000_000:
            self.send_json(413, {"error": "Request too large"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode() or "{}")
        except json.JSONDecodeError:
            self.send_json(400, {"error": "Bad JSON"})
            return
        if parsed.path == "/api/connections/shopify":
            try:
                principal = getattr(self, "tether_principal", None)
                if getattr(principal, "role", None) != ROLE_OPERATOR and getattr(principal, "subject", "") != "auth-disabled":
                    self.send_json(403, {"error": "Operator role required for setup."})
                    return
                self.send_json(200, save_shopify_credentials(body))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": "Could not save Shopify settings."})
            return
        if parsed.path == "/api/connections/openrouter":
            try:
                principal = getattr(self, "tether_principal", None)
                if getattr(principal, "role", None) != ROLE_OPERATOR and getattr(principal, "subject", "") != "auth-disabled":
                    self.send_json(403, {"error": "Operator role required for setup."})
                    return
                self.send_json(200, save_openrouter_key(body))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": "Could not save OpenRouter settings."})
            return
        if parsed.path == "/api/connections/mode":
            try:
                principal = getattr(self, "tether_principal", None)
                if getattr(principal, "role", None) != ROLE_OPERATOR and getattr(principal, "subject", "") != "auth-disabled":
                    self.send_json(403, {"error": "Operator role required for setup."})
                    return
                self.send_json(200, set_shopify_mode(body))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": "Could not save mode."})
            return
        if parsed.path == "/api/connections/probe":
            try:
                principal = getattr(self, "tether_principal", None)
                if getattr(principal, "role", None) != ROLE_OPERATOR and getattr(principal, "subject", "") != "auth-disabled":
                    self.send_json(403, {"error": "Operator role required for setup."})
                    return
                provider = str(body.get("provider") or "").strip().lower()
                synthetic = bool(body.get("synthetic"))
                forced = {}
                if synthetic:
                    if provider == "openrouter":
                        forced = {"openrouter": {"state": str(body.get("state") or "ok")}}
                    else:
                        forced = {"shopify": {"state": str(body.get("state") or "mock")}}
                status = connection_status(probe=True, synthetic=forced)
                self.send_json(200, {"status": status})
            except ProviderError as err:
                self.send_json(502, err.as_dict())
            except Exception as err:
                self.send_json(502, {"error": "Probe failed."})
            return
        if parsed.path == "/api/find/folder":
            try:
                self.send_json(200, find_choose_folder(str(body.get("path") or ""), bool(body.get("pick"))))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/find/assign":
            try:
                self.send_json(200, find_assign_model(str(body.get("id") or ""), str(body.get("model") or "")))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/find/merge":
            try:
                merged = find_merge_models(str(body.get("keep") or ""), str(body.get("drop") or ""))
                self.send_json(200, merged)
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/find/batch":
            try:
                self.send_json(200, find_start(body.get("offset"), body.get("limit"), body.get("sort") or "newest", body.get("reader") or "setup", body.get("unread") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except Exception as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/tether/assign":
            try:
                existing = load_tether_map().get(str(body.get("id") or "")) or {}
                shot = assign_tether_shot(
                    str(body.get("id") or ""),
                    str(body.get("productId") or ""),
                    str(body.get("sku") or ""),
                    stem_prefix="label" if existing.get("role") == "label" else "",
                )
                begin_series(shot["id"])
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(
                200,
                {
                    "shot": tether_public_shot(load_tether_map().get(shot["id"]) or shot),
                    "reference": load_reference(),
                },
            )
            return
        if parsed.path == "/api/tether/folder/pick":
            try:
                chosen = pick_folder_dialog(str(body.get("path") or "").strip())
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"path": chosen or ""})
            return
        if parsed.path == "/api/tether/folder":
            raw = str(body.get("path") or "").strip()
            if not raw:
                save_folder_source("")
                with _lock:
                    _folder_cache["at"] = 0.0
                    _folder_cache["payload"] = None
                self.send_json(200, scan_folder(force=True))
                return
            path = Path(raw).expanduser()
            if not path.is_dir():
                self.send_json(400, {"error": "That folder does not exist."})
                return
            save_folder_source(str(path.resolve()))
            with _lock:
                _folder_cache["at"] = 0.0
            try:
                payload = scan_folder(force=True)
            except Exception as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"reference": load_reference(), **payload})
            return
        if parsed.path == "/api/tether/folder/mark":
            try:
                shot = mark_folder_capture(str(body.get("id") or ""), body)
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, shot)
            return
        if parsed.path == "/api/tether/folder/read":
            try:
                payload = read_folder_label(str(body.get("id") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"reference": load_reference(), **payload})
            return
        if parsed.path == "/api/tether/folder/name":
            ids = body.get("ids")
            if not isinstance(ids, list):
                self.send_json(400, {"error": "Choose the photos to name."})
                return
            try:
                payload = name_folder_photos(ids, str(body.get("productId") or ""), str(body.get("sku") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"reference": load_reference(), **payload})
            return
        if parsed.path == "/api/tether/folder/assign":
            try:
                payload = assign_folder_shot(
                    str(body.get("id") or ""),
                    str(body.get("productId") or ""),
                    str(body.get("sku") or ""),
                    start_series=True,
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"reference": load_reference(), **payload})
            return
        if parsed.path == "/api/tether/connect":
            camera_log("connect", "Connect camera pressed.")
            start_tether(force=True)
            self.send_json(200, {"camera": camera_status()})
            return
        if parsed.path == "/api/tether/trigger":
            try:
                queue_camera_trigger()
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"camera": camera_status()})
            return
        if parsed.path == "/api/tether/camera":
            try:
                queue_camera_setting(str(body.get("id") or ""), str(body.get("value") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"camera": camera_status()})
            return
        if parsed.path == "/api/tether/mark":
            try:
                shot = mark_tether_capture(str(body.get("id") or ""), body)
            except (ValueError, TypeError) as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, shot)
            return
        if parsed.path == "/api/oneshot/decision":
            try:
                result = oneshot_decide(str(body.get("id") or ""), str(body.get("decision") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/oneshot/run":
            events = oneshot_stream(
                str(body.get("kind") or ""),
                str(body.get("id") or ""),
                body,
            )
            try:
                first = next(events)
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except Exception as err:
                self.send_json(502, {"error": str(err)})
                return
            try:
                self.start_ndjson()
                self.write_ndjson(first)
                for event in events:
                    self.write_ndjson(event)
                self.finish_ndjson()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            return
        if parsed.path == "/api/prompt-lab/run":
            try:
                record = run_prompt_lab(
                    str(body.get("shotId") or ""),
                    str(body.get("prompt") or ""),
                    str(body.get("promptKey") or ""),
                    str(body.get("name") or ""),
                    str(body.get("productId") or ""),
                    body.get("imageIndex"),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"run": record})
            return
        if parsed.path == "/api/edits/settings":
            try:
                prompt = save_edit_prompt(str(body.get("prompt") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {**edit_settings(), "prompt": prompt})
            return
        if parsed.path == "/api/edits/delete":
            try:
                delete_edit(str(body.get("id") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"edits": list_edits()})
            return
        if parsed.path == "/api/edits/crop":
            shot_id = str(body.get("id") or "")
            try:
                edit = crop_edit_image(shot_id, body.get("crop"))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"edit": edit})
            return
        if parsed.path == "/api/edits/upload":
            shot_id = str(body.get("id") or "")
            try:
                upload_edit(shot_id)
            except ValueError as err:
                self.send_json(400, {"error": str(err), "edits": list_edits()})
                return
            except RuntimeError as err:
                mark_edit(shot_id, shopifyStatus="failed", shopifyNote=str(err))
                self.send_json(502, {"error": str(err), "edits": list_edits()})
                return
            self.send_json(200, {"edits": list_edits()})
            return
        if parsed.path == "/api/edits/rename":
            try:
                result = rename_edit(
                    str(body.get("id") or ""),
                    str(body.get("productId") or ""),
                    str(body.get("sku") or ""),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err), "edits": list_edits()})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/edits/original":
            try:
                result = use_original_edit(str(body.get("id") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err), "edits": list_edits()})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/edits/fix":
            try:
                result = queue_fix(
                    str(body.get("id") or ""),
                    str(body.get("fix") or ""),
                    str(body.get("text") or ""),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err), "edits": list_edits()})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/edits/pass":
            ids = body.get("ids")
            if not isinstance(ids, list) or not ids:
                self.send_json(400, {"error": "No named photos to move."})
                return
            try:
                result = accept_named_edits([str(item) for item in ids])
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/edits":
            ids = body.get("ids")
            if not isinstance(ids, list) or not ids:
                self.send_json(400, {"error": "Choose a frame to edit."})
                return
            try:
                result = queue_edits(
                    [str(item) for item in ids],
                    str(body.get("prompt") or ""),
                    str(body.get("promptName") or ""),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/tether/hide":
            shot_id = str(body.get("id") or "")
            try:
                hide_tether_shot(shot_id)
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"ok": True})
            return
        if parsed.path == "/api/tether/label":
            shot_id = str(body.get("id") or "")
            stored = load_tether_map().get(shot_id)
            path = tether_file(stored) if stored else None
            if path is None or path.suffix.lower() not in IMAGE_TYPES:
                self.send_json(400, {"error": "That frame has no JPEG to scan."})
                return
            try:
                code = scan_barcode(path)
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            if not code:
                mark_shot(shot_id, barcodeChecked=True, note="No barcode in this frame.")
            else:
                try:
                    adopt_label(shot_id, barcode_read(code))
                    mark_shot(shot_id, barcodeChecked=True)
                except ValueError as err:
                    self.send_json(400, {"error": str(err)})
                    return
            shot = load_tether_map().get(shot_id) or {}
            self.send_json(200, {"shot": tether_public_shot(shot), "reference": load_reference()})
            return
        if parsed.path == "/api/editorial/edit":
            try:
                image = editorial_edit(
                    str(body.get("kind") or ""),
                    str(body.get("id") or ""),
                    str(body.get("instruction") or ""),
                    str(body.get("sourceProductId") or ""),
                    body.get("imageIndex"),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, {"image": image})
            return
        if parsed.path == "/api/editorial/product":
            try:
                result = editorial_add_product(
                    str(body.get("kind") or ""),
                    str(body.get("id") or ""),
                    str(body.get("productId") or ""),
                    str(body.get("sourceProductId") or ""),
                    body.get("imageIndex"),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/editorial/collection":
            try:
                result = editorial_add_collection(
                    str(body.get("kind") or ""),
                    str(body.get("id") or ""),
                    str(body.get("collectionId") or ""),
                    str(body.get("sourceProductId") or ""),
                    body.get("imageIndex"),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/editorial/blog":
            try:
                result = editorial_add_blog(
                    str(body.get("kind") or ""),
                    str(body.get("id") or ""),
                    str(body.get("blogId") or ""),
                    str(body.get("title") or ""),
                    str(body.get("sourceProductId") or ""),
                    body.get("imageIndex"),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/editorial/tag":
            try:
                result = editorial_tag(
                    str(body.get("kind") or ""),
                    str(body.get("id") or ""),
                    str(body.get("tag") or ""),
                    str(body.get("untag") or ""),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/pair/prompts":
            try:
                prompts = save_pair_prompt(str(body.get("name") or ""), str(body.get("text") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"prompts": prompts})
            return
        if parsed.path == "/api/pair/chats/seen":
            try:
                chat = pair_mark_seen(str(body.get("id") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"chat": chat})
            return
        if parsed.path == "/api/pair/prompts/delete":
            try:
                prompts = delete_pair_prompt(str(body.get("id") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"prompts": prompts})
            return
        if parsed.path == "/api/pair":
            try:
                chat = body.get("chat") if isinstance(body.get("chat"), dict) else None
                result = pair_make(body.get("images"), str(body.get("prompt") or ""), chat=chat)
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/pair/crop":
            try:
                result = pair_crop(str(body.get("id") or ""), body.get("crop"))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/pair/swap":
            try:
                result = pair_swap_product(
                    str(body.get("id") or ""),
                    str(body.get("productId") or ""),
                    str(body.get("mediaId") or ""),
                )
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/pair/product":
            try:
                result = pair_add_product(str(body.get("id") or ""), str(body.get("productId") or ""), str(body.get("alt") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/face/prompts":
            try:
                prompts = save_face_prompt(str(body.get("text") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"prompts": prompts})
            return
        if parsed.path == "/api/face/prompts/delete":
            try:
                prompts = delete_face_prompt(str(body.get("id") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"prompts": prompts})
            return
        if parsed.path == "/api/face/prompts/rename":
            try:
                prompts = rename_face_prompt(str(body.get("id") or ""), str(body.get("name") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            self.send_json(200, {"prompts": prompts})
            return
        if parsed.path == "/api/face":
            try:
                result = face_make(body.get("face"), body.get("main"), str(body.get("prompt") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/face/crop":
            try:
                result = face_crop(str(body.get("id") or ""), body.get("crop"))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/face/product":
            try:
                result = face_add_product(str(body.get("id") or ""), str(body.get("productId") or ""))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
                return
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
                return
            self.send_json(200, result)
            return
        if parsed.path == "/api/studio/turn":
            try:
                self.send_json(200, {"session": studio_turn(body)})
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/normalize/settings":
            try:
                self.send_json(200, {"settings": normalize_save_settings(body)})
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            return
        if parsed.path == "/api/normalize/decision":
            try:
                self.send_json(200, {"job": normalize_decide(str(body.get("id") or ""), str(body.get("decision") or ""))})
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            return
        if parsed.path == "/api/normalize/reprocess":
            try:
                self.send_json(200, {"job": normalize_reprocess(str(body.get("id") or ""), str(body.get("preset") or ""))})
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/normalize/batch":
            action = str(body.get("action") or "")
            run_id = str(body.get("run_id") or "")
            try:
                if action == "review":
                    self.send_json(200, normalize_review_batch(run_id))
                elif action == "next":
                    self.send_json(200, normalize_release_next(run_id))
                elif action == "clear":
                    self.send_json(200, normalize_clear_batches())
                else:
                    self.send_json(400, {"error": "Choose review, the next batch, or clear."})
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            return
        if parsed.path == "/api/normalize/publish":
            try:
                self.send_json(200, {"job": normalize_publish(str(body.get("id") or ""))})
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/normalize":
            items = body.get("items") if isinstance(body.get("items"), list) else []
            meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else body
            try:
                self.send_json(200, normalize_submit(items, [], meta, bool(body.get("wait"))))
            except ValueError as err:
                self.send_json(400, {"error": str(err)})
            except RuntimeError as err:
                self.send_json(502, {"error": str(err)})
            return
        if parsed.path == "/api/shoot-list/remove":
            product_id = str(body.get("productId") or "")
            if not product_id:
                self.send_json(400, {"error": "Missing product"})
                return
            removed = remember_removed(product_id)
            self.send_json(200, {"removed": len(removed)})
            return
        if parsed.path == "/api/save":
            try:
                saved = store_saved(body.get("items") or [])
            except Exception as err:
                self.send_json(502, {"error": str(err)})
                return
            requested = body.get("items") or []
            flats = 0
            if isinstance(requested, list):
                for item in requested:
                    if not isinstance(item, dict) or item.get("label") != "flat":
                        continue
                    stored = saved.get(str(item.get("productId") or ""))
                    if stored and stored.get("label") == "flat":
                        flats += 1
            self.send_json(200, {"count": len(saved), "flats": flats})
            return
        if parsed.path != "/api/classify":
            self.send_json(404, {"error": "Not found"})
            return
        try:
            result = classify(str(body.get("productId") or ""), str(body.get("model") or ""))
        except ValueError as err:
            self.send_json(400, {"error": str(err)})
            return
        except RuntimeError as err:
            self.send_json(502, {"error": str(err)})
            return
        except Exception:
            self.send_json(502, {"error": "Classification failed."})
            return
        self.send_json(200, result)

    def handle_normalize_upload(self, length: int) -> None:
        if length <= 0 or length > 160_000_000:
            self.send_json(413, {"error": "Those photos are too large."})
            return
        try:
            fields = parse_multipart(self.headers.get("Content-Type") or "", self.rfile.read(length))
        except ValueError as err:
            self.send_json(400, {"error": str(err)})
            return
        try:
            metadata = json.loads((fields.get("metadata") or ("", b"{}"))[1].decode() or "{}")
        except json.JSONDecodeError:
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        files = []
        for name, (filename, blob) in fields.items():
            if blob and (name == "file" or name.startswith("file")):
                files.append((filename or "photo.jpg", blob))
        if not files:
            self.send_json(400, {"error": "Choose a photo."})
            return
        try:
            self.send_json(200, normalize_submit([], files, metadata, False))
        except ValueError as err:
            self.send_json(400, {"error": str(err)})
        except RuntimeError as err:
            self.send_json(502, {"error": str(err)})

    def handle_pair_upload(self, length: int) -> None:
        if length <= 0 or length > 120_000_000:
            self.send_json(413, {"error": "Those photos are too large."})
            return
        try:
            fields = parse_multipart(self.headers.get("Content-Type") or "", self.rfile.read(length))
        except ValueError as err:
            self.send_json(400, {"error": str(err)})
            return
        prompt = (fields.get("prompt") or ("", b""))[1].decode()
        try:
            images = json.loads((fields.get("images") or ("", b"[]"))[1].decode() or "[]")
        except json.JSONDecodeError:
            self.send_json(400, {"error": "Choose an image."})
            return
        chat = None
        raw_chat = (fields.get("chat") or ("", b""))[1].decode()
        if raw_chat.strip():
            try:
                parsed_chat = json.loads(raw_chat)
            except json.JSONDecodeError:
                parsed_chat = None
            if isinstance(parsed_chat, dict):
                chat = parsed_chat
        uploads = {
            name[5:]: (filename, blob)
            for name, (filename, blob) in fields.items()
            if name.startswith("file-") and blob
        }
        try:
            result = pair_make(images, prompt, uploads, chat)
        except ValueError as err:
            self.send_json(400, {"error": str(err)})
            return
        except RuntimeError as err:
            self.send_json(502, {"error": str(err)})
            return
        self.send_json(200, result)

    def handle_local_upload(self, path: str, length: int) -> None:
        limit = 200_000_000 if path in {"/api/tether/folder/session", "/api/tether/folder/arrive"} else 80_000_000
        if length <= 0 or length > limit:
            self.send_json(413, {"error": "That file is too large to read from this computer."})
            return
        try:
            fields = parse_multipart(self.headers.get("Content-Type") or "", self.rfile.read(length))
        except ValueError as err:
            self.send_json(400, {"error": str(err)})
            return
        filename, blob = fields.get("file") or ("", b"")
        if not blob:
            self.send_json(400, {"error": "No file was sent from this computer."})
            return
        suffix = Path(filename).suffix.lower() or ".jpg"
        try:
            if path == "/api/tether/folder/arrive":
                self.send_json(
                    200,
                    store_arrived(
                        (fields.get("computer") or ("", b""))[1].decode(),
                        (fields.get("relative") or ("", b""))[1].decode() or filename,
                        blob,
                    ),
                )
                return
            if path == "/api/tether/folder/session":
                upload = TETHER_DIR / "uploads"
                upload.mkdir(parents=True, exist_ok=True)
                saved = upload / f"session-{uuid.uuid4().hex[:10]}{suffix or '.db'}"
                try:
                    saved.write_bytes(blob)
                    index = capture_one_index(saved)
                finally:
                    saved.unlink(missing_ok=True)
                self.send_json(200, {"files": index})
                return
            if path == "/api/tether/folder/scan":
                try:
                    found = scan_uploaded_barcode(blob)
                except ValueError as err:
                    self.send_json(400, {"error": str(err)})
                    return
                except RuntimeError as err:
                    self.send_json(502, {"error": str(err)})
                    return
                self.send_json(200, found)
                return
            if path == "/api/tether/folder/local-read":
                self.send_json(200, read_uploaded_label(blob, suffix))
                return
            label_tag = (fields.get("labelTag") or ("", b""))[1] == b"1"
            self.send_json(
                200,
                assign_uploaded_shot(
                    blob,
                    suffix,
                    (fields.get("productId") or ("", b""))[1].decode(),
                    (fields.get("sku") or ("", b""))[1].decode(),
                    label_tag,
                ),
            )
        except ValueError as err:
            self.send_json(400, {"error": str(err)})
        except RuntimeError as err:
            self.send_json(502, {"error": str(err)})

    def serve_thumb(self, shot_id: str, path: Path) -> None:
        preview = thumb_preview(shot_id, path)
        if preview is None:
            self.send_json(404, {"error": "Photo not found"})
            return
        self.serve_file(preview, "image/jpeg", cache_seconds=86400)

    def serve_grid(self, shot_id: str, path: Path) -> None:
        preview = grid_preview(shot_id, path)
        if preview is not None:
            self.serve_file(preview, "image/jpeg", cache_seconds=86400)
            return
        suffix = path.suffix.lower()
        if suffix in IMAGE_TYPES:
            self.serve_file(path, IMAGE_TYPES[suffix])
            return
        embedded = preview_cache(shot_id, path)
        if embedded is None:
            self.send_json(404, {"error": "Photo not found"})
            return
        self.serve_file(embedded, "image/jpeg")

    def serve_file(self, path: Path, content_type: str, cache_seconds: int = 0) -> None:
        if not path.is_file():
            self.send_json(404, {"error": "UI missing"})
            return
        raw = path.read_bytes()
        if content_type.startswith("text/html"):
            raw = apply_chrome(raw, self.path)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        if cache_seconds:
            self.send_header("Cache-Control", f"private, max-age={cache_seconds}")
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)
