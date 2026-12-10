#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "$0")/../.." && pwd)"
STAGE="${RUST_DIOXUS_STAGE:-all}"
case "$STAGE" in
  all | build | up) ;;
  *) echo "RUST_DIOXUS_STAGE must be all, build or up (got '$STAGE')" >&2; exit 2 ;;
esac

if [[ ! -f .env ]]; then
  cp -n .env.example .env 2>/dev/null || true
fi

# Bake + default attestations can fail with: image "…:prod": already exists
# (same issue foxg-front / fast-game work around). Prefer classic compose build.
export COMPOSE_BAKE=false
export BUILDX_NO_DEFAULT_ATTESTATIONS=1

if [[ "$STAGE" != build ]]; then
  source "$(dirname "$0")/lib/ensure-letsencrypt.sh"
fi
docker network inspect traefik-public >/dev/null 2>&1 || docker network create traefik-public


COMPOSE_ARGS=(-f compose.yml)
# Optional bundled MinIO when this kit ships compose.minio.yml. Skip with:
#   FAST_SVELTE_STORAGE=external bash __ctrl__/remote/start-prod.sh
if [[ -f compose.minio.yml && "${FAST_SVELTE_STORAGE:-bundled}" != "external" ]]; then
  COMPOSE_ARGS+=(-f compose.minio.yml)
  if ! grep -qE '^DOMAIN=' .env 2>/dev/null; then
    echo "WARNING: .env has no DOMAIN=… — Traefik MinIO host labels need it"
    echo "  (e.g. DOMAIN=example.com). Public object URLs will break."
  fi
fi

# Build first (sole builders), then up without --build so shared-tag
# services (prestart/worker) do not race a registry pull.
if [[ "$STAGE" == all || "$STAGE" == build ]]; then
  # Clear app tags so export can always write (BuildKit may refuse overwrite).
  for img in rust-dioxus-backend:prod rust-dioxus-frontend:prod; do
    if docker image inspect "$img" >/dev/null 2>&1; then
      docker rmi -f "$img" || true
    fi
  done
  docker compose "${COMPOSE_ARGS[@]}" build backend frontend
fi

if [[ "$STAGE" == build ]]; then
  echo "rust-dioxus images built; nothing started (RUST_DIOXUS_STAGE=build)."
  exit 0
fi
# `up --pull never` below downloads nothing, so the third-party images (traefik, postgres, redis, minio,
# adminer, nginx) are fetched here. --ignore-buildable skips the ones this kit builds itself, which on a
# `ship` deploy were loaded from a tar and exist only locally. Retried because registries are flaky from
# some networks; an image already pulled is kept.
pulled=0
for i in 1 2 3 4 5 6; do
  if docker compose "${COMPOSE_ARGS[@]}" pull --ignore-buildable; then pulled=1; break; fi
  echo "docker pull attempt $i failed, retrying in 15 s"; sleep 15
done
[[ "$pulled" == 1 ]] || { echo "Could not pull the base images (check the Docker registry mirror / network)."; exit 1; }

# Adminer runs only on demand (compose profile `admin`). `up` leaves a service whose profile is off
# as it is, so one still running from an earlier deploy, published to the internet, is removed here.
docker compose "${COMPOSE_ARGS[@]}" --profile admin rm --stop --force adminer >/dev/null 2>&1 || true

docker compose "${COMPOSE_ARGS[@]}" up -d --pull never
echo
echo "rust-dioxus production stack started (includes Redis queue worker)."
if [[ -f compose.minio.yml && "${FAST_SVELTE_STORAGE:-bundled}" != "external" ]]; then
  echo "Object storage: bundled MinIO (compose.minio.yml)."
  echo "DNS A records required: minio.\${DOMAIN} and (optional) minio-console.\${DOMAIN}"
elif [[ -f compose.minio.yml ]]; then
  echo "Object storage: external (FAST_SVELTE_STORAGE=external — no compose.minio.yml)."
fi
echo "DOMAIN and ACME_EMAIL come from .env; point DNS there. Database dumps land in ./backups."
