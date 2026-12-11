#!/bin/sh
# Gives the Langfuse trace tables, and any system-log table ClickHouse renamed
# aside when its TTL changed, a TTL of RETENTION_DAYS days. Runs as a one-shot
# compose service on every `up`, so the TTL is re-applied after a volume
# restore or a Langfuse upgrade that recreates a table. Idempotent: a table
# whose TTL already matches is left alone, because re-issuing MODIFY TTL
# rewrites every part of the table.
set -eu

DAYS="${RETENTION_DAYS:-}"
case "$DAYS" in
  ''|*[!0-9]*|0) echo "❌ RETENTION_DAYS must be a whole number of days above 0, got '$DAYS'"; exit 2 ;;
esac

q() {
  clickhouse-client --host "$CH_HOST" --user "$CH_USER" --password "$CH_PASSWORD" --query "$1"
}

# Langfuse creates its tables through migrations when langfuse-web starts, which
# can be minutes after ClickHouse is healthy on a first run or an upgrade.
TABLES="'traces','observations','scores','blob_storage_file_log'"
found=0
i=0
while [ "$i" -lt 120 ]; do
  found=$(q "SELECT count() FROM system.tables WHERE database = 'default' AND name IN ($TABLES)" 2>/dev/null || echo 0)
  [ "$found" = 4 ] && break
  i=$((i + 1))
  sleep 5
done
if [ "$found" != 4 ]; then
  echo "❌ Langfuse tables not present after 10 min ($found of 4); no TTL applied"
  exit 1
fi

apply() {
  db="$1"; table="$2"; column="$3"
  want="TTL $column + toIntervalDay($DAYS)"
  current=$(q "SELECT engine_full FROM system.tables WHERE database = '$db' AND name = '$table'")
  case "$current" in
    *"$want "*|*"$want") echo "ℹ️ $db.$table: $want already set" ;;
    *)
      q "ALTER TABLE $db.$table MODIFY TTL $column + INTERVAL $DAYS DAY"
      echo "✅ $db.$table: $want set"
      ;;
  esac
}

apply default traces "toDate(timestamp)"
apply default observations "toDate(start_time)"
apply default scores "toDate(timestamp)"
apply default blob_storage_file_log "toDate(created_at)"

# Old system-log tables ClickHouse renamed aside (query_log_0, ...) keep their
# data with no TTL; ageing them out on the same window empties them.
for table in $(q "SELECT name FROM system.tables WHERE database = 'system' AND match(name, '^(query_log|trace_log|metric_log|asynchronous_metric_log|part_log|processors_profile_log)_[0-9]+\$')"); do
  apply system "$table" event_date
done
for table in $(q "SELECT name FROM system.tables WHERE database = 'system' AND match(name, '^opentelemetry_span_log_[0-9]+\$')"); do
  apply system "$table" finish_date
done

echo "✅ ClickHouse retention: $DAYS days"
