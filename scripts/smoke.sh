#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export TETHER_SHOPIFY_MODE="${TETHER_SHOPIFY_MODE:-mock}"
export TETHER_AUTH_DISABLED="${TETHER_AUTH_DISABLED:-1}"
echo "Running synthetic smoke with TETHER_SHOPIFY_MODE=$TETHER_SHOPIFY_MODE"
python3 -m unittest tests.test_rc_smoke -v
echo "Smoke passed."
