#!/usr/bin/env bash
# Safely configure Git to use this repository's tracked .githooks dispatcher.
#
# Refuses to overwrite a non-empty existing core.hooksPath unless --force is given.
# In a linked worktree, requires --worktree (which needs extensions.worktreeConfig)
# or explicit --local so shared worktree configuration is never silently altered.

set -euo pipefail

scope="auto"
force=0

for arg in "$@"; do
  case "${arg}" in
    --local) scope="local" ;;
    --worktree) scope="worktree" ;;
    --force) force=1 ;;
    -h|--help)
      echo "Usage: scripts/install_hooks.sh [--local | --worktree] [--force]"
      exit 0
      ;;
    *)
      echo "Unknown option: ${arg}" >&2
      exit 2
      ;;
  esac
done

repo_root="$(git rev-parse --show-toplevel)"
git_dir="$(cd "${repo_root}" && git rev-parse --git-dir)"
git_common_dir="$(cd "${repo_root}" && git rev-parse --git-common-dir)"

is_linked_worktree=0
if [[ "$(cd "${git_dir}" && pwd)" != "$(cd "${git_common_dir}" && pwd)" ]]; then
  is_linked_worktree=1
fi

if [[ "${scope}" == "auto" ]]; then
  if [[ "${is_linked_worktree}" -eq 1 ]]; then
    if [[ "$(git config --bool extensions.worktreeConfig 2>/dev/null || echo false)" == "true" ]]; then
      scope="worktree"
    else
      echo "Refusing to modify shared core.hooksPath from a linked worktree without extensions.worktreeConfig." >&2
      echo "Enable worktree config or pass --local explicitly if you intend to set it for all worktrees." >&2
      exit 1
    fi
  else
    scope="local"
  fi
fi

config_flag="--${scope}"
existing="$(git config "${config_flag}" --get core.hooksPath 2>/dev/null || true)"
if [[ -n "${existing}" && "${existing}" != ".githooks" && "${force}" -ne 1 ]]; then
  echo "Existing core.hooksPath (${scope}) is '${existing}'. Pass --force to replace it." >&2
  exit 1
fi

chmod +x "${repo_root}/.githooks/pre-commit" "${repo_root}/.githooks/pre-push"
git config "${config_flag}" core.hooksPath .githooks
echo "Configured core.hooksPath=.githooks (${scope})"
