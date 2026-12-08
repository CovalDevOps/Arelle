#!/usr/bin/env bash
# Sets the GitHub Actions repository variables and secret used by .github/workflows/sandbox-image.yml and
# sandbox-image-promote.yml, from the gitignored .env file (or the environment, which takes precedence).
#
#   service/set_github_vars.sh [--dry-run] [--env-file .env] [--repo OWNER/NAME]
#
# Variables (repository level, so the sandbox-production environment sees them too):
#   VERCEL_TEAM_ID        team_...
#   VERCEL_TEAM_SLUG      team slug as in the dashboard URL
#   VERCEL_PROJECT_SLUG   Vercel project that owns the image repository
#   VERCEL_CONFIG_STORE   ecfg_... A connection string is accepted, but only the store ID is stored: the
#                         connection string carries a read token and variables are not secret.
#   TAXONOMY_KEY_PREFIX   letters, digits, "_" and "-" only
# Secret:
#   VERCEL_TOKEN          passed to gh on stdin, never on the command line or printed.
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
existing_secrets=$(gh secret list --repo "$repo" --json name --jq '.[].name')

declare -A vars
errors=()
for key in VERCEL_TEAM_ID VERCEL_TEAM_SLUG VERCEL_PROJECT_SLUG VERCEL_CONFIG_STORE TAXONOMY_KEY_PREFIX; do
  v=$(value "$key")
  case "$key" in
    VERCEL_CONFIG_STORE)
      if [[ -n "$v" ]]; then
        [[ "$v" =~ ecfg_[A-Za-z0-9]+ ]] || { errors+=("$key has no ecfg_... store ID"); continue; }
        v=${BASH_REMATCH[0]}
      fi ;;
    VERCEL_TEAM_ID) [[ -z "$v" || "$v" == team_* ]] || { errors+=("$key must start with team_"); continue; } ;;
    TAXONOMY_KEY_PREFIX) [[ -z "$v" || "$v" =~ ^[A-Za-z0-9_-]+$ ]] || { errors+=("$key may contain only letters, digits, _ and -"); continue; } ;;
  esac
  if [[ -n "$v" ]]; then
    vars[$key]=$v
  elif grep -qx "$key" <<<"$existing_vars"; then
    echo "keep     $key (not set locally; already set on GitHub)"
  else
    errors+=("$key is not set in the environment or $env_file, nor on GitHub")
  fi
done

token=$(value VERCEL_TOKEN)
if [[ -z "$token" ]] && ! grep -qx VERCEL_TOKEN <<<"$existing_secrets"; then
  errors+=("VERCEL_TOKEN is not set in the environment or $env_file, nor on GitHub")
fi

if [[ ${#errors[@]} -gt 0 ]]; then
  printf 'error: %s\n' "${errors[@]}" >&2
  echo "Nothing was changed." >&2
  exit 1
fi

for key in VERCEL_TEAM_ID VERCEL_TEAM_SLUG VERCEL_PROJECT_SLUG VERCEL_CONFIG_STORE TAXONOMY_KEY_PREFIX; do
  [[ -n "${vars[$key]:-}" ]] || continue
  if [[ $dry_run -eq 1 ]]; then
    echo "would set variable $key=${vars[$key]} on $repo"
  else
    gh variable set "$key" --repo "$repo" --body "${vars[$key]}"
  fi
done

if [[ -n "$token" ]]; then
  if [[ $dry_run -eq 1 ]]; then
    echo "would set secret   VERCEL_TOKEN (${#token} characters) on $repo"
  else
    printf '%s' "$token" | gh secret set VERCEL_TOKEN --repo "$repo"
  fi
else
  echo "keep     VERCEL_TOKEN (not set locally; already set on GitHub)"
fi
