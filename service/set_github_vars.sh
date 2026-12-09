#!/usr/bin/env bash
# Sets the GitHub Actions repository variables used by .github/workflows/sandbox-image.yml and
# sandbox-image-promote.yml, from the gitignored .env file (or the environment, which takes precedence). The
# workflows need no secrets: they push with GitHub's OIDC identity.
#
#   service/set_github_vars.sh [--dry-run] [--env-file .env] [--repo OWNER/NAME]
#
# Variables (repository level, so the sandbox-production environment sees them too):
#   VERCEL_TEAM_ID        team_...
#   VERCEL_TEAM_SLUG      team slug as in the dashboard URL
#   VERCEL_PROJECT_SLUG   Vercel project that owns the image repository
#
# A value missing locally is left as it is on GitHub if already set there; otherwise the script stops before
# writing anything. .env is parsed as KEY=VALUE lines, never sourced. Needs gh logged in with admin access to the
# repository.
set -euo pipefail

dry_run=0
env_file=.env
repo=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) dry_run=1 ;;
    --env-file) env_file="$2"; shift ;;
    --repo) repo="$2"; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

if [[ -z "$repo" ]]; then
  url=$(git -c safe.directory='*' remote get-url origin)
  repo=$(sed -E 's#^(git@github\.com:|https://github\.com/)##; s#\.git$##' <<<"$url")
fi

# Value of KEY from the environment, else from the env file (last match wins, surrounding quotes removed).
value() {
  local key=$1 v=${!1:-}
  if [[ -z "$v" && -f "$env_file" ]]; then
    v=$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$env_file" | tail -1 | sed -E "s/^[^=]*=//; s/^[\"']//; s/[\"'][[:space:]]*$//; s/[[:space:]]+$//") || true
  fi
  printf '%s' "$v"
}

existing_vars=$(gh variable list --repo "$repo" --json name --jq '.[].name')

declare -A vars
errors=()
for key in VERCEL_TEAM_ID VERCEL_TEAM_SLUG VERCEL_PROJECT_SLUG; do
  v=$(value "$key")
  case "$key" in
    VERCEL_TEAM_ID) [[ -z "$v" || "$v" == team_* ]] || { errors+=("$key must start with team_"); continue; } ;;
  esac
  if [[ -n "$v" ]]; then
    vars[$key]=$v
  elif grep -qx "$key" <<<"$existing_vars"; then
    echo "keep     $key (not set locally; already set on GitHub)"
  else
    errors+=("$key is not set in the environment or $env_file, nor on GitHub")
  fi
done

if [[ ${#errors[@]} -gt 0 ]]; then
  printf 'error: %s\n' "${errors[@]}" >&2
  echo "Nothing was changed." >&2
  exit 1
fi

for key in VERCEL_TEAM_ID VERCEL_TEAM_SLUG VERCEL_PROJECT_SLUG; do
  [[ -n "${vars[$key]:-}" ]] || continue
  if [[ $dry_run -eq 1 ]]; then
    echo "would set variable $key=${vars[$key]} on $repo"
  else
    gh variable set "$key" --repo "$repo" --body "${vars[$key]}"
  fi
done
