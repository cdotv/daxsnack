#!/bin/bash
set -euo pipefail

root=${1:?"usage: harden_permissions.sh APP_ROOT [LOG_DIR]"}
log_dir=${2:-}

if [[ -f "$root/.env" ]]; then
    chmod 600 "$root/.env"
fi

if [[ -d "$root/data" ]]; then
    find "$root/data" -type d -exec chmod 700 {} +
    # StreamHealth sets mode 600 before atomically renaming each temporary
    # snapshot. Its temporary name can disappear between find and chmod.
    find "$root/data" ! -path "$root/data/stream_health/*.json.*.tmp" \
        -type f -exec chmod 600 {} +
    if command -v setfacl >/dev/null 2>&1; then
        find "$root/data" -type d -exec setfacl -m 'u::rwx,g::---,o::---,m::---,d:u::rwx,d:g::---,d:o::---,d:m::---' {} +
    fi
fi

if [[ -n "$log_dir" && -d "$log_dir" ]]; then
    chmod 700 "$log_dir"
    find "$log_dir" -maxdepth 1 -type f -exec chmod 600 {} +
    if command -v setfacl >/dev/null 2>&1; then
        setfacl -m 'u::rwx,g::---,o::---,m::---,d:u::rwx,d:g::---,d:o::---,d:m::---' "$log_dir"
    fi
fi
