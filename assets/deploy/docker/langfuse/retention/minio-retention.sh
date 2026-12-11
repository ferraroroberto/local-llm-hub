#!/bin/sh
# Expires Langfuse's raw ingestion event uploads (the events/ prefix of the
# langfuse bucket) after RETENTION_DAYS days with an S3 lifecycle rule. Runs as
# a one-shot compose service on every `up`; `mc ilm import` replaces the
# bucket's whole lifecycle config, so re-running it is idempotent.
set -eu

DAYS="${RETENTION_DAYS:-}"
case "$DAYS" in
  ''|*[!0-9]*|0) echo "❌ RETENTION_DAYS must be a whole number of days above 0, got '$DAYS'"; exit 2 ;;
esac

mc alias set langfuse "$S3_ENDPOINT" "$S3_ACCESS_KEY" "$S3_SECRET_KEY" >/dev/null
mc mb --ignore-existing langfuse/langfuse >/dev/null
printf '{"Rules":[{"ID":"langfuse-events-retention","Status":"Enabled","Filter":{"Prefix":"events/"},"Expiration":{"Days":%s}}]}\n' "$DAYS" \
  | mc ilm import langfuse/langfuse
mc ilm rule ls langfuse/langfuse
echo "✅ MinIO retention: events/ expire after $DAYS days"
