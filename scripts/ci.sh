#!/usr/bin/env bash
# Exercise the local workflow with synthetic data.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export TETHER_SHOPIFY_MODE="${TETHER_SHOPIFY_MODE:-mock}"
export TETHER_AUTH_DISABLED="${TETHER_AUTH_DISABLED:-1}"

if [[ -f scripts/check-install.sh ]]; then
  bash scripts/check-install.sh
else
  python3 -c "import app.main"
  command -v magick >/dev/null
  echo "ok: minimal install check"
fi

python3 -m unittest discover -s tests -q
bash scripts/smoke.sh
bash scripts/backup-restore.sh
echo "CI checks passed."
