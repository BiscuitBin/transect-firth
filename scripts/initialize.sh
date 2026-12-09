#!/bin/sh
set -eu

project_root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "$project_root"

# Clear repo-redirecting git variables so hooks or outer shells cannot point git elsewhere.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
    GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_GRAFT_FILE GIT_REPLACE_REF_BASE \
    GIT_NAMESPACE GIT_PREFIX GIT_SUPER_PREFIX

git rev-parse --is-inside-work-tree >/dev/null

# Sync this worktree's own .venv to uv.lock without rewriting the lockfile.
# Preserve UV_PYTHON, UV_CACHE_DIR, and UV_PYTHON_INSTALL_DIR.
unset VIRTUAL_ENV UV_PROJECT UV_WORKING_DIR UV_NO_PROJECT UV_NO_DEV \
    UV_NO_DEFAULT_GROUPS UV_NO_GROUP UV_NO_SYNC UV_ISOLATED UV_SYSTEM_PYTHON \
    UV_NO_CONFIG UV_CONFIG_FILE

# Verify the running uv binary matches pyproject.toml's pin independent of uv config discovery.
sh "$project_root/scripts/check_uv_version.sh"

UV_PROJECT_ENVIRONMENT="$project_root/.venv"
export UV_PROJECT_ENVIRONMENT
uv sync --locked

# Warm UV_CACHE_DIR with the build backend and locked runtime dependencies so
# offline builds, lock checks, and wheel smoke tests work from a cold cache,
# even if `.venv` already existed. Everything goes into a temporary directory
# outside the worktree.
tmp_base=${TMPDIR:-/tmp}
warm_dir=$(mktemp -d "${tmp_base%/}/transect-firth-init.XXXXXX")
trap 'rm -rf "$warm_dir"' EXIT
(
    unset UV_PROJECT_ENVIRONMENT
    uv build --offline --no-create-gitignore --out-dir "$warm_dir/dist" >/dev/null 2>&1 \
        || uv build --no-create-gitignore --out-dir "$warm_dir/dist" >/dev/null
)
UV_PROJECT_ENVIRONMENT="$warm_dir/venv" \
    uv sync --locked --offline --no-default-groups --no-install-project >/dev/null 2>&1 \
    || UV_PROJECT_ENVIRONMENT="$warm_dir/venv" \
        uv sync --locked --no-default-groups --no-install-project >/dev/null

# Install the worktree-safe commit hook and prepare hook caches for offline checks.
uv run --frozen python scripts/install_hooks.py

printf '\n%s\n' 'Ready. Next: just check.'
printf '%s\n' 'Nothing has been formatted, staged, committed, tagged, or pushed.'
