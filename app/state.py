"""Process-wide lock shared by cache and file writes."""
from __future__ import annotations

import threading

_lock = threading.Lock()
