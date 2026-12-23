"""Process entry: workers and the listening socket."""
from __future__ import annotations

import os
import threading
from http.server import ThreadingHTTPServer

from .auth import data_root_is_isolated, deploy_mode, production_auth_ready
from .camera import tether_supervisor
from .config import DATA, ENV_PATH, HOST, PORT, ROOT, TETHER_INBOX, TETHER_LIVE
from .edits import edit_worker
from .folder import ensure_network_share, folder_series_worker
from .handler import Handler
from .http_util import lan_urls, openrouter_key
from .nav import PAGES
from .normalize import resume_pending
from .tether import series_worker

def main() -> None:
    if not production_auth_ready():
        raise SystemExit(
            "TETHER_DEPLOY_MODE=production requires TETHER_OPERATOR_TOKEN. "
            "Refusing to start without an operator boundary."
        )
    DATA.mkdir(exist_ok=True)
    TETHER_INBOX.mkdir(parents=True, exist_ok=True)
    TETHER_LIVE.mkdir(parents=True, exist_ok=True)
    ensure_network_share()
    if os.getenv("TETHER_AUTO_CONNECT") == "1":
        threading.Thread(target=tether_supervisor, daemon=True).start()
    threading.Thread(target=series_worker, daemon=True).start()
    threading.Thread(target=folder_series_worker, daemon=True).start()
    threading.Thread(target=edit_worker, daemon=True).start()
    resume_pending()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Tether Studio listening on http://{HOST}:{PORT}")
    print(f"Deploy mode: {deploy_mode()}")
    if not data_root_is_isolated(str(DATA), str(ROOT)):
        print("Data root is inside the checkout; set TETHER_DATA outside the repo for production.")
    for url in lan_urls():
        names = "  ".join(f"{label.lower()}: {url}{href}" for href, label, _name, *_rest in PAGES if href != "/")
        print(f"LAN: {url}  {names}")
    print(f"OpenRouter key file: {ENV_PATH}")
    if not openrouter_key():
        print("Key is empty. Paste it into that file, then run from the page.")
    server.serve_forever()
