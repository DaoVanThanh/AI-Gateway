#!/usr/bin/env bash
set -euo pipefail
# PostgreSQL client credentials come only from PG* environment or .pgpass.
: "${PGDATABASE:?set the dedicated gateway database}"
: "${PGSCHEMA:?set the gateway schema}"
[[ "$PGDATABASE" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ && "$PGSCHEMA" =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || exit 2
[[ "$PGDATABASE" != postgres && "$PGDATABASE" != template* ]] || exit 2
backup_dir="${BACKUP_DIR:-/backups}"
mkdir -p "$backup_dir"
umask 077
prefix="${PGDATABASE}_${PGSCHEMA}_"
run_backup() {
    local final="$backup_dir/$prefix$(date -u +%Y%m%dT%H%M%S%N).dump"
    local partial="$final.partial"
    if pg_dump --format=custom --no-owner --no-privileges --schema="$PGSCHEMA" --file="$partial" &&
       pg_restore --list "$partial" >/dev/null 2>&1 && [[ -s "$partial" ]]; then
        mv -- "$partial" "$final"
        # Rotate only this database/schema's completed copies, after success.
        mapfile -t copies < <(find "$backup_dir" -maxdepth 1 -type f -name "${prefix}*.dump" | sort -r)
        if (( ${#copies[@]} > 7 )); then
            for old in "${copies[@]:7}"; do rm -- "$old"; done
        fi
        printf '{"event":"gateway_backup","outcome":"success"}\n'
    else
        rm -f -- "$partial"
        printf '{"event":"gateway_backup","outcome":"failure"}\n' >&2
        return 1
    fi
}
if [[ "${1:-once}" == daily ]]; then
    # A failed run (Postgres not up yet at boot) retries in 10 minutes instead of waiting a day.
    while true; do
        if run_backup; then sleep 86400; else sleep 600; fi
    done
else
    run_backup
fi
