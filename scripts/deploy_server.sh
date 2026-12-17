#!/usr/bin/env bash
# Deploy one part of DocuFlow on the single server (docker-compose.prod.yml), with rollback.
# Run by the "Deploy (Oracle)" workflows over SSH, from the docuflow-backend checkout:
#
#   scripts/deploy_server.sh backend  ghcr.io/adithyad24/docuflow-backend:<sha>
#   scripts/deploy_server.sh frontend ghcr.io/adithyad24/docuflow-frontend:<sha>
#
# GIT_REF=<sha>  (backend only) first checks out that commit, so compose/Caddy changes ship too.
# SKIP_PULL=1    uses images already on the host (CI builds them locally).
#
# The image in use is recorded in .deploy.env. If the new release isn't healthy within
# HEALTH_TIMEOUT seconds, the previous image (and commit) is restored and the script fails.
# Database migrations are expand -> contract (docs/runbooks/deploy.md), so the previous
# backend runs fine on the migrated schema.
set -euo pipefail

# The whole body is one block: bash parses it fully before running, so the `git checkout`
# below can replace this file without corrupting the run in progress.
{
component="${1:?usage: deploy_server.sh backend|frontend IMAGE}"
image="${2:?usage: deploy_server.sh backend|frontend IMAGE}"
cd "$(dirname "$0")/.."

case "$component" in
  backend)  var=BACKEND_IMAGE;  services=(postgres redis s3 clamav migrate api realtime worker beat) ;;
  frontend) var=FRONTEND_IMAGE; services=(web caddy) ;;
  *) echo "unknown component: $component" >&2; exit 2 ;;
esac

[[ -f .env.production ]] || { echo ".env.production is missing (scripts/oracle/setup-server.sh)" >&2; exit 1; }
touch .deploy.env
exec 9>/tmp/docuflow-deploy.lock
flock -w 600 9 || { echo "another deploy is still running" >&2; exit 1; }

compose() { docker compose -f docker-compose.prod.yml --env-file .env.production --env-file .deploy.env "$@"; }
get() { grep -E "^$1=" .deploy.env | tail -n1 | cut -d= -f2- || true; }
put() {
  grep -vE "^$1=" .deploy.env > .deploy.env.tmp || true
  if [[ -n "$2" ]]; then echo "$1=$2" >> .deploy.env.tmp; fi
  mv .deploy.env.tmp .deploy.env
}
domain=$(grep -E '^DOMAIN=' .env.production | cut -d= -f2- | tr -d '"' | awk '{print $1}')
timeout="${HEALTH_TIMEOUT:-240}"

healthy() {
  local deadline=$((SECONDS + timeout))
  while ((SECONDS < deadline)); do
    if [[ "$component" == backend ]]; then
      compose exec -T api curl -fsS -o /dev/null http://localhost:8000/health/ready 2>/dev/null && return 0
    else
      curl -fsk -o /dev/null --resolve "$domain:443:127.0.0.1" "https://$domain/" && return 0
    fi
    sleep 3
  done
  return 1
}

release() {  # image [git ref]
  put "$var" "$1"
  if [[ -n "${2:-}" ]]; then git checkout -q --detach "$2" || return 1; fi
  if [[ -z "${SKIP_PULL:-}" ]]; then compose pull --quiet "${services[@]}" || return 1; fi
  compose up -d --no-build "${services[@]}" || return 1
  # nginx resolves api/realtime once at startup; recreated containers get new IPs, so reload it.
  if [[ "$component" == backend ]] && [[ -n "$(compose ps -q --status running web 2>/dev/null)" ]]; then
    compose exec -T web nginx -s reload || true
  fi
}

previous_image=$(get "$var")
previous_ref=$(git rev-parse HEAD)
if [[ "$component" == backend && -n "${GIT_REF:-}" ]]; then
  git fetch -q origin
fi

echo "deploying $component: ${previous_image:-<none>} -> $image"
if release "$image" "${GIT_REF:-}" && healthy; then
  echo "deployed $image"
  docker image prune -f >/dev/null
  exit 0
fi

echo "::error::$component $image is not healthy; rolling back to ${previous_image:-<none>}" >&2
compose ps >&2 || true
compose logs --tail 40 "${services[@]}" >&2 || true
if [[ -n "$previous_image" ]]; then
  release "$previous_image" "$([[ "$component" == backend && -n "${GIT_REF:-}" ]] && echo "$previous_ref")" \
    && healthy && echo "rolled back to $previous_image" >&2
else
  put "$var" ""
fi
exit 1
}
