#!/usr/bin/env bash
# Reproducible install check for a single-tenant Tether host.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

fail=0
need() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "MISSING: $1"
    fail=1
  else
    echo "ok: $1 ($("$1" --version 2>&1 | head -1))"
  fi
}

need python3
need magick

python3 - <<'PY'
import importlib
import sys
mods = ["app.main", "app.handler", "app.normalize", "app.http_util"]
for name in mods:
    importlib.import_module(name)
print("ok: python imports", ", ".join(mods))
print("python", sys.version.split()[0])
PY

if [[ ! -f .env.example ]]; then
  echo "MISSING: .env.example"
  fail=1
else
  echo "ok: .env.example"
fi

if [[ ! -f server.py ]]; then
  echo "MISSING: server.py"
  fail=1
else
  echo "ok: operator entry point server.py"
fi

if [[ "$fail" -ne 0 ]]; then
  echo "Install check failed."
  exit 1
fi
echo "Install check passed."
