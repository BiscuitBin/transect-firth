#!/bin/sh
set -eu

project_root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$project_root"

git rev-parse --is-inside-work-tree >/dev/null

# Sync this worktree's own .venv to uv.lock without rewriting the lockfile.
unset VIRTUAL_ENV
UV_PROJECT_ENVIRONMENT="$project_root/.venv"
export UV_PROJECT_ENVIRONMENT
uv sync --locked

# Warm UV_CACHE_DIR with the build backend so offline builds and lock checks work
# from a cold cache, even if `.venv` already existed. Everything goes into a
# temporary directory outside the worktree.
tmp_base=${TMPDIR:-/tmp}
warm_dir=$(mktemp -d "${tmp_base%/}/transect-firth-init.XXXXXX")
trap 'rm -rf "$warm_dir"' EXIT
(
    unset UV_PROJECT_ENVIRONMENT
    uv build --offline --no-create-gitignore --out-dir "$warm_dir/dist" >/dev/null 2>&1 \
        || uv build --no-create-gitignore --out-dir "$warm_dir/dist" >/dev/null
)

printf '\n%s\n' 'Ready. Next: just check.'
printf '%s\n' 'Nothing has been formatted, staged, committed, tagged, or pushed.'
