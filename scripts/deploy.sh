#!/usr/bin/env bash
# Despliega una versión de isamisa_be (MySQL + API) y vuelve a la anterior si falla.
#   scripts/deploy.sh <sha>
set -euo pipefail
cd "$(dirname "$0")/.."

tag=${1:?Uso: deploy.sh <etiqueta>}
[ -f .env ] || { echo "Falta $(pwd)/.env (copia .env.prod.example)" >&2; exit 1; }

env_get() { grep -E "^$1=" .env | cut -d= -f2- || true; }

set_tag() {
  if grep -qE '^API_TAG=' .env; then
    sed -i "s|^API_TAG=.*|API_TAG=$1|" .env
  else
    echo "API_TAG=$1" >> .env
  fi
}

previous=$(env_get API_TAG)
echo "→ api: ${previous:-ninguna} → $tag"
set_tag "$tag"

rollback() {
  echo "✗ api no quedó sana; vuelvo a ${previous:-la anterior}" >&2
  docker compose logs --tail=80 api >&2 || true
  if [ -n "$previous" ]; then
    set_tag "$previous"
    docker compose up -d --wait --wait-timeout 120 api || true
  fi
  exit 1
}

docker compose pull api || { set_tag "$previous"; exit 1; }
docker compose up -d --wait --wait-timeout 180 mysql
docker compose up -d --wait --wait-timeout 120 api || rollback
docker image prune -f >/dev/null

echo "✓ api en $tag"
docker compose ps
