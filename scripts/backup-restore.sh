#!/usr/bin/env bash
# Synthetic backup/restore check for a single-tenant data root.
# Uses a temp TETHER_DATA tree only — never production credentials or live stores.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

WORKDIR="$(mktemp -d /tmp/tether-backup-XXXXXX)"
DATA="$WORKDIR/data"
BACKUP="$WORKDIR/backup.tar.gz"
RESTORE="$WORKDIR/restore"
cleanup() { rm -rf "$WORKDIR"; }
trap cleanup EXIT

mkdir -p "$DATA/tether/inbox" "$DATA/mock-shopify"
printf '%s\n' '{"sku":"SYN-SKU-1001","note":"synthetic backup fixture"}' >"$DATA/tether/map.json"
printf '%s\n' '{"at":"2026-12-10T00:00:00Z","productId":"gid://shopify/Product/900001","skuHint":"SYN-SKU-1001"}' >"$DATA/mock-shopify/publishes.jsonl"
echo synthetic-frame >"$DATA/tether/inbox/SYN-SKU-1001.jpg"

tar -C "$WORKDIR" -czf "$BACKUP" data
mkdir -p "$RESTORE"
tar -C "$RESTORE" -xzf "$BACKUP"

diff -ru "$DATA" "$RESTORE/data" >/dev/null
test -f "$RESTORE/data/tether/map.json"
test -f "$RESTORE/data/mock-shopify/publishes.jsonl"
grep -q 'SYN-SKU-1001' "$RESTORE/data/tether/map.json"

echo "ok: backup/restore round-trip ($BACKUP -> $RESTORE/data)"
