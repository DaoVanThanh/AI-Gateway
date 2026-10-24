#!/usr/bin/env bash
set -euo pipefail
: "${PGDATABASE:?source gateway database}"
: "${PGTARGETDATABASE:?existing EMPTY restore target}"
: "${PGSCHEMA:?gateway schema}"
[[ "$PGTARGETDATABASE" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ && "$PGSCHEMA" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || exit 2
[[ "$PGTARGETDATABASE" != "$PGDATABASE" && "$PGTARGETDATABASE" != postgres && "$PGTARGETDATABASE" != template* ]] || exit 2
[[ -f "${1:?backup file}" ]] || exit 2
count=$(PGDATABASE="$PGTARGETDATABASE" psql -X -At -v ON_ERROR_STOP=1 -c "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r','p','v','m','S','f');")
[[ "$count" == 0 ]] || { echo 'Restore target is not empty' >&2; exit 2; }
# --schema selects objects inside the schema, excluding the schema TOC entry.
# Create that namespace without changing ownership/grants on an existing schema.
PGDATABASE="$PGTARGETDATABASE" psql -X -v ON_ERROR_STOP=1 -c "CREATE SCHEMA IF NOT EXISTS \"$PGSCHEMA\";"
pg_restore --schema="$PGSCHEMA" --dbname="$PGTARGETDATABASE" --no-owner --no-privileges --exit-on-error --single-transaction "$1"
printf '{"event":"gateway_restore","outcome":"success"}\n'
