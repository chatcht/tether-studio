"""Where originals, outputs, and settings are stored."""
from __future__ import annotations

from pathlib import Path

from ..config import DATA

_override: str | None = None


def set_root(path: Path | str | None) -> None:
    global _override
    _override = str(path) if path else None


def root() -> Path:
    path = Path(_override) if _override else DATA / "normalize"
    path.mkdir(parents=True, exist_ok=True)
    (path / "originals").mkdir(exist_ok=True)
    (path / "outputs").mkdir(exist_ok=True)
    return path
