#!/bin/sh
set -eu

project_root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
pyproject="$project_root/pyproject.toml"

if [ "${1:-}" = "--pyproject" ]; then
    if [ "$#" -lt 2 ]; then
        printf '%s\n' 'check-uv-version: --pyproject requires a path' >&2
        exit 2
    fi
    pyproject="$2"
fi

if [ ! -f "$pyproject" ]; then
    printf 'check-uv-version: pyproject.toml not found: %s\n' "$pyproject" >&2
    exit 2
fi

expected=$(
    awk '
        /^\[tool\.uv\][[:space:]]*$/ { in_uv = 1; next }
        /^\[/ { in_uv = 0 }
        in_uv && /^[[:space:]]*required-version[[:space:]]*=[[:space:]]*"==[^"]+"/ {
            line = $0
            sub(/^[^"]*"==/, "", line)
            sub(/".*$/, "", line)
            print line
            exit
        }
    ' "$pyproject"
)

if [ -z "$expected" ]; then
    printf 'check-uv-version: missing exact [tool.uv] required-version pin in %s\n' "$pyproject" >&2
    exit 2
fi

if ! command -v uv >/dev/null 2>&1; then
    printf '%s\n' 'check-uv-version: uv executable not found on PATH' >&2
    exit 2
fi

uv_line=$(uv --version)
actual=$(printf '%s\n' "$uv_line" | awk '{print $2}')

if [ "$actual" != "$expected" ]; then
    printf 'check-uv-version: expected uv %s (from %s), found %s (%s)\n' \
        "$expected" "$pyproject" "$actual" "$uv_line" >&2
    exit 2
fi
