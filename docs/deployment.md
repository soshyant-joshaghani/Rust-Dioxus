# Deployment

## Web and API

```bat
__ctrl__\rust-dioxus-ctrl.bat prod start
__ctrl__\rust-dioxus-ctrl.bat prod stop
```

`prod start` builds `compose.yml`: backend, worker, the web client, Postgres, Redis, Traefik and the nightly database backup. The web client image (`frontend/Dockerfile`) runs `dx bundle --platform web --release` with `PUBLIC_API_BASE_URL=https://api.<DOMAIN>/api/v1` and serves the result with nginx on :5000. The API applies migrations on start, so there is no separate prestart step.

Set these in `.env` before the first start:

| Variable | Value |
|----------|-------|
| `DOMAIN` | The domain your DNS points at. Every URL and CORS origin follows it. |
| `ACME_EMAIL` | Where Let's Encrypt writes if a certificate cannot be renewed. |
| `SECRET_KEY` | At least 32 random characters: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `FIRST_SUPERUSER_PASSWORD`, `POSTGRES_PASSWORD` | Your own. The API refuses to start with an example one. |

Remote commands use `__ctrl__/servers.json` and the example files under `__ctrl__/safe/`. Real keys stay gitignored.

## What is public

Ports 80 and 443, nothing else.

**Client address.** The API trusts `X-Forwarded-For` only from the right and only `TRUSTED_PROXY_HOPS` entries deep (default `1` in `compose.yml`: Traefik). Set `2` when a CDN sits in front of Traefik. Too high lets a caller choose their own address and so dodge the per-address sign-in limit; too low makes every caller look like the proxy. Test it: sign in with a wrong password from two machines and check the log lines carry two addresses. There is no Traefik dashboard, and `/docs`, `/sdoc` and the OpenAPI document answer 404 unless `EXPOSE_API_DOCS=true`.

## Database console

Adminer runs only when you start it, and listens only on the VM itself.

On the VM:

```bash
docker compose --profile admin up -d adminer
```

On your machine, then open http://localhost:8081 and log in with server `db` and the `POSTGRES_*` values:

```bash
ssh -L 8081:127.0.0.1:8081 <user>@<VM IP>
```

On the VM, when you are done:

```bash
docker compose --profile admin rm -sf adminer
```

## Backups

`db-backup` writes `backups/<database>-<UTC time>.dump` when it starts and once a day, and deletes dumps older than `BACKUP_KEEP_DAYS` (14). **A dump that stays on the VM is not a backup**, so copy them somewhere else:

```bash
scp "<user>@<VM IP>:projects/rust-dioxus/backups/*.dump" .
```

To restore, on the VM. This replaces the current data:

```bash
docker compose stop backend worker
docker compose exec -T db sh -c 'pg_restore --clean --if-exists --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < backups/<file>.dump
docker compose start backend worker
```

## Desktop and mobile

Native clients ship as packages, not through compose. Build them on the matching host OS, with the production API baked in:

```bat
__ctrl__\rust-dioxus-ctrl.bat frontend publish windows --api https://api.example.com/api/v1
__ctrl__\rust-dioxus-ctrl.bat frontend publish android --api https://api.example.com/api/v1 --package-types aab
```

```bash
__ctrl__/rust-dioxus-ctrl.sh frontend publish macos --api https://api.example.com/api/v1
__ctrl__/rust-dioxus-ctrl.sh frontend publish linux --api https://api.example.com/api/v1
__ctrl__/rust-dioxus-ctrl.sh frontend publish ios --api https://api.example.com/api/v1
```

Artifacts land in `frontend/dist/<platform>`. `BACKEND_CORS_ORIGINS` only matters for the web client; native clients call the API from Rust, not from a browser origin.

Signing: Android release signing goes in `Dioxus.toml` `[bundle.android]` (jks file, key alias, passwords). Windows code signing uses `[bundle.windows]` (`certificate_thumbprint`). macOS and iOS use `--codesign` with your Apple team. Installers need the matching host: Windows packages build on Windows, macOS and iOS on a Mac, Linux packages on Linux. Android builds on any of them.

## ship (build here, run there)

`update` builds on the VM. `ship` is the other way round: it builds the images **on your machine**,
carries them over, and lets the VM only run them.

```bat
__ctrl__\rust-dioxus-ctrl.bat ship
```

    build here  ->  docker save | gzip  ->  sftp  ->  docker load  ->  start-prod.sh (stage `up`)

Reach for it when the VM is the weak link — few cores, little RAM, or a network that cannot reach
crates.io (the shop VM this was built for has one core, 3 GB and no route to the registry, where the
same release build takes about 24 minutes on a desktop). Nothing compiles on the VM, so neither
limit applies.

| Flag | When |
|------|------|
| *(none)* | Build, save, upload, load, start. |
| `--no-build` | Ship the images already built here. |
| `--no-save` | Reuse the tar already written. |
| `--no-start` | Load the images on the VM and stop there. |
| `--keep-tar` | Leave the tar on the VM after loading. |

Two things it gets right that are easy to get wrong by hand:

- **It builds with the VM's `.env`** (`__ctrl__/safe/<server>-env.env`), because a client bakes its API
  base URL into the bundle at build time. Build with the checkout's dev `.env` and you ship a frontend
  that calls the wrong API. A package-registry mirror set for the VM is deliberately *not* carried
  over: that is the VM's workaround, and your machine usually needs the opposite.
- **It skips an upload already done.** A tar of the same size on the VM is not sent again, so retrying
  after a failed load costs seconds instead of the whole transfer.

The images it ships are whatever the compose files tag `rust-dioxus-<service>:prod`, so nothing here needs a
list of its own. The final step is the `up` stage of `start-prod.sh` (`RUST_DIOXUS_STAGE`), which pulls the
third-party images and brings the stack up with `--pull never` for ours — exactly what a loaded image
needs. It runs detached under the same lock as `update`.

