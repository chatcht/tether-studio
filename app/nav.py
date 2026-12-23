"""Shared page bar.

Add a page to ``PAGES`` and it is served and linked from every page.
Put page-specific controls in ``<template id="chrome-extra">`` and they
land on the right of the bar. ``data-no-chrome`` on the body skips it.
"""
from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import STATIC

PAGES = (
    ("/", "Home", "home.html", "Vendor progress and thin copy."),
    ("/setup", "Setup", "setup.html", "Connect Shopify and OpenRouter, or continue in mock/offline mode."),
    ("/shoot-list", "Shoot list", "shoot-list.html", "What still needs a photo, and whether the first frame is on a person or a flat."),
    ("/tether", "Tether", "tether.html", "Shoot, name, and send frames. Phone is the narrow folder."),
    ("/edits", "Edits", "edits.html", "The white-background queue, and a place to try prompts."),
    ("/normalize", "Normalize", "normalize.html", "Consistent scale and placement for product photos."),
    ("/retouch", "Retouch", "oneshot.html", "Retouch a checked set, or fix each photo with one prompt."),
    ("/studio", "Studio", "studio.html", "Direct a product shoot and render the photo."),
    ("/editorial", "Search", "find.html", "Filter the saved read, then edit a photo or send it out."),
    ("/pair", "Pair", "pair.html", "Mark each photo as the main product, a reference, or an add in."),
    ("/face-card", "Face card", "face-card.html", "Swap a reference face onto product photos, then crop and upload them."),
)

# Modes of one nav page. The empty key is the page itself.
MODES = {
    "/shoot-list": (
        ("", "Needs a photo"),
        ("type", "Shot type"),
    ),
    "/edits": (
        ("", "Queue"),
        ("try", "Try prompts"),
    ),
    "/retouch": (
        ("", "Retouch"),
        ("fix", "Fix"),
    ),
}

_MODE_FILE = {
    ("/shoot-list", ""): "shoot-list.html",
    ("/shoot-list", "type"): "index.html",
    ("/edits", ""): "edits.html",
    ("/edits", "try"): "prompt-lab.html",
    ("/editorial", ""): "find.html",
    ("/retouch", ""): "oneshot.html",
    ("/retouch", "fix"): "pair.html",
}

_REDIRECTS = {
    "/shots": "/shoot-list?mode=type",
    "/prompt-lab": "/edits?mode=try",
    "/find": "/editorial?mode=read",
    "/phone": "/tether?mode=phone",
}

_EXTRA = re.compile(r"<template\s+id=\"chrome-extra\">(.*?)</template>", re.S)
_BODY = re.compile(r"<body([^>]*)>", re.I)

_STYLE = """<style id="app-chrome-style">
.app-chrome {
  position: sticky;
  top: 0;
  z-index: 30;
  display: flex;
  align-items: center;
  gap: 16px;
  min-height: 48px;
  padding: 0 16px;
  background: #14161b;
  border-bottom: 1px solid #2c313a;
  color: #e8eaed;
  font-family: ui-sans-serif, system-ui, sans-serif;
}
.app-home {
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  color: #e8eaed;
  text-decoration: none;
  border-radius: 6px;
  flex: none;
}
.app-home:hover { background: #22262e; }
.app-home[aria-current="page"] { background: #22262e; }
.app-mark {
  color: #e8eaed;
  text-decoration: none;
  font-size: 13px;
  font-weight: 650;
  letter-spacing: 0.04em;
  flex: none;
}
.app-nav { display: flex; flex-wrap: wrap; gap: 2px; margin: 0; font-size: 13px; }
.app-nav a, .app-chrome-extra a {
  color: #9aa0ab;
  text-decoration: none;
  padding: 6px 10px;
  border-radius: 6px;
}
.app-nav a:hover, .app-chrome-extra a:hover { color: #e8eaed; background: #22262e; }
.app-nav a[aria-current="page"] { color: #e8eaed; background: #22262e; box-shadow: inset 0 -2px 0 #8eb4ff; }
.app-chrome-extra { margin-left: auto; display: flex; align-items: center; gap: 8px; }
.app-chrome .modes { margin-left: 0; }
.app-chrome [hidden] { display: none !important; }
.app-modes {
  display: flex;
  flex-wrap: wrap;
  gap: 2px;
  padding: 8px 16px;
  background: #14161b;
  border-bottom: 1px solid #2c313a;
  font-family: ui-sans-serif, system-ui, sans-serif;
  font-size: 13px;
}
.app-modes a {
  color: #9aa0ab;
  text-decoration: none;
  padding: 6px 10px;
  border-radius: 6px;
}
.app-modes a:hover { color: #e8eaed; background: #22262e; }
.app-modes a[aria-current="page"] { color: #e8eaed; background: #22262e; }
@media (max-width: 860px) {
  .app-chrome { flex-wrap: wrap; padding: 8px 12px; }
}
</style>
"""


def page_file(path: str) -> Path | None:
    for href, _label, name, *_rest in PAGES:
        if href == path:
            return STATIC / name
    return None


def redirect_target(path: str) -> str | None:
    cleaned = path.rstrip("/") or "/"
    return _REDIRECTS.get(cleaned) or _REDIRECTS.get(path)


def page_for(path: str, query: str = "") -> Path | None:
    cleaned = path.rstrip("/") or "/"
    mode = (parse_qs(query).get("mode") or [""])[0]
    name = _MODE_FILE.get((cleaned, mode))
    if name is None and (cleaned, "") in _MODE_FILE:
        name = _MODE_FILE[(cleaned, "")]
    if name:
        return STATIC / name
    return page_file(cleaned)


def mode_bar_html(path: str, mode: str = "") -> str:
    modes = MODES.get(path)
    if not modes:
        return ""
    keys = {key for key, _label in modes}
    current_key = mode if mode in keys else ""
    links = []
    for key, label in modes:
        href = path if not key else f"{path}?mode={key}"
        current = ' aria-current="page"' if key == current_key else ""
        links.append(f'<a href="{html.escape(href)}"{current}>{html.escape(label)}</a>')
    return f'<div class="app-modes" role="navigation" aria-label="This page">{"".join(links)}</div>'


_HOME_ICON = (
    '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">'
    '<path fill="currentColor" d="M8 1.6 1.5 7.2V14h4.2V9.4h4.6V14H14.5V7.2L8 1.6z"/>'
    "</svg>"
)


def chrome_html(path: str, extra: str = "") -> str:
    links = []
    for href, label, _name, *_rest in PAGES:
        current = ' aria-current="page"' if href == path else ""
        links.append(f'<a href="{html.escape(href)}"{current}>{html.escape(label)}</a>')
    slot = f'<div class="app-chrome-extra">{extra}</div>' if extra else ""
    here = ' aria-current="page"' if path == "/" else ""
    return (
        '<div class="app-chrome">'
        f'<a class="app-home" href="/"{here} aria-label="Home">{_HOME_ICON}</a>'
        '<a class="app-mark" href="/">Tether Studio</a>'
        f'<nav class="app-nav" aria-label="Pages">{"".join(links)}</nav>'
        f"{slot}</div>"
    )


def apply_chrome(raw: bytes, url_path: str) -> bytes:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    if "data-no-chrome" in text or 'class="app-chrome"' in text or not _BODY.search(text):
        return raw
    extra = ""
    found = _EXTRA.search(text)
    if found:
        extra = found.group(1).strip()
        text = text[: found.start()] + text[found.end() :]
    parsed = urlparse(url_path)
    path = parsed.path.rstrip("/") or "/"
    mode = (parse_qs(parsed.query).get("mode") or [""])[0]
    block = chrome_html(path, extra) + mode_bar_html(path, mode)
    if "app-chrome-style" not in text and "</head>" in text:
        text = text.replace("</head>", _STYLE + "</head>", 1)
    text = _BODY.sub(lambda match: f"<body{match.group(1)}>\n{block}", text, count=1)
    return text.encode("utf-8")
