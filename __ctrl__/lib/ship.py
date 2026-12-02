"""Build the production images **here** and carry them to the VM.

Why this exists beside `update`. `update` builds on the VM, which is the ordinary way round and stays
the right one for a server that can build. This one cannot, for two reasons that are not going away:

- **One core and 3 GB of RAM.** A release build of ~400 crates on that is tens of minutes of the same
  core the shop is meant to be served from, and tight enough on memory to risk the OOM killer.
- **crates.io is not reachable from it.** It resolves to an IPv6 Fastly address that accepts the
  connection and never answers, so any dependency the build cache does not already hold hangs until
  cargo's 300-second timeout, ten times over, and the build dies (`CRATES_MIRROR` in
  `backend/Dockerfile` is the other way out of that, and this one does not need it at all).

So: compile on a machine that is fast and can reach crates.io, ship the two images, and let the VM do
only what it is good at — running them.

    build here  ->  docker save | gzip  ->  sftp  ->  docker load  ->  start-prod.sh (stage `up`)

The last step is the `up` stage that `start-prod.sh` already has: it pulls the third-party images
(postgres, redis, traefik, nginx, minio — all reachable from the VM) and brings the stack up with
`--pull never` for ours, which is exactly what a loaded image needs.

**The build reads the VM's own `.env`**, not the one in this checkout. It has to: the client bakes
`PUBLIC_API_BASE_URL` (from `DOMAIN`) into the wasm at build time, so a frontend built against a dev
`.env` would be a shop that calls the wrong API.
"""

from __future__ import annotations

import gzip
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import paramiko

from .config import expand_path
from .ssh import echo, remote_home_path

# Every kit built from the rust-dioxus template names its own images `<kit>-<service>:prod` and keeps
# its production env in `__ctrl__/safe/`, so nothing here is written for one kit: the names are read
# off the compose file and the folder. The same file drops into any of them unchanged.
KIT_NAME = Path(__file__).resolve().parents[2].name
STAGE_VAR = re.sub(r"[^A-Z0-9]+", "_", KIT_NAME.upper()) + "_STAGE"
TAR_NAME = f"{KIT_NAME}-images.tar.gz"
# Bake and the default attestations fail with `image "…:prod": already exists`; the VM's start script
# turns them off for the same reason.
#
# `CRATES_MIRROR` is emptied on purpose. The build below reads the **VM's** `.env` — it has to, for
# `DOMAIN` — and that file sets a crates.io mirror because the VM cannot reach crates.io. This machine
# can, and cannot reach that mirror: the first ship attempt died fetching `lru-slab` from a host this
# side of the world does not resolve. A shell variable outranks the env file in compose interpolation,
# so setting it empty here puts the local build back on crates.io. Any other VM-only build knob added
# to that file belongs in this dict too.
BUILD_ENV = {"COMPOSE_BAKE": "false", "BUILDX_NO_DEFAULT_ATTESTATIONS": "1", "CRATES_MIRROR": ""}


class ShipError(RuntimeError):
    pass


def _docker() -> str:
    exe = shutil.which("docker")
    if not exe:
        raise ShipError("docker was not found on PATH: Docker Desktop has to be running to build the images")
    return exe


def compose_files(project_root: Path, server: dict[str, Any]) -> list[str]:
    """The compose files the VM runs, so the images are built from the same definition it will start."""
    files = list(server.get("compose_files") or ["compose.yml"])
    # The VM's start script adds the bundled MinIO overlay unless storage is external; it has no build
    # of its own, but keeping the file list identical keeps the two sides honest.
    overlay = "compose.minio.yml"
    if (project_root / overlay).is_file() and overlay not in files:
        files.append(overlay)
    return [f for f in files if (project_root / f).is_file()]


def discover(project_root: Path, files: list[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(image tags, service names)` this kit builds, read from its compose files.

    A kit tags what it builds `<kit>-<service>:prod` — `mazyar-shop-backend:prod`, and a frontend too
    where there is one (xerxes has none, and then nothing here looks for one). Reading the tags instead
    of hard-coding them is what lets this file be the same in every kit.
    """
    tags: list[str] = []
    services: list[str] = []
    pattern = re.compile(rf"image:\s*({re.escape(KIT_NAME)}-([a-z0-9][a-z0-9-]*):prod)")
    for name in files:
        path = project_root / name
        if not path.is_file():
            continue
        for tag, service in pattern.findall(path.read_text(encoding="utf-8", errors="replace")):
            if tag not in tags:
                tags.append(tag)
                services.append(service)
    if not tags:
        raise ShipError(
            f"no `{KIT_NAME}-<service>:prod` image in {', '.join(files) or 'the compose files'}: "
            "ship builds the images a kit tags that way"
        )
    return tuple(tags), tuple(services)


def build_images(project_root: Path, env_file: Path, files: list[str], services: tuple[str, ...]) -> None:
    """`docker compose build <services>`, with the VM's env so the client gets the right API URL."""
    argv = [_docker(), "compose", "--env-file", str(env_file)]
    for f in files:
        argv += ["-f", f]
    argv += ["build", *services]
    echo(f"[ship] building here: {' '.join(shlex.quote(a) for a in argv[1:])}")
    env = {**os.environ, **BUILD_ENV}
    started = time.time()
    code = subprocess.call(argv, cwd=str(project_root), env=env)
    if code != 0:
        raise ShipError(f"the local build failed (exit {code})")
    echo(f"[ship] built in {time.time() - started:.0f}s")


def image_ids(images: tuple[str, ...]) -> dict[str, str]:
    """`{image: id}` for the images that exist here. A missing one is left out."""
    out: dict[str, str] = {}
    for image in images:
        done = subprocess.run(
            [_docker(), "image", "inspect", image, "--format", "{{.Id}}"],
            capture_output=True,
            text=True,
        )
        if done.returncode == 0 and done.stdout.strip():
            out[image] = done.stdout.strip()
    return out


def save_images(dest: Path, images: tuple[str, ...]) -> int:
    """`docker save` the images into one gzipped tar. Returns the file size in bytes.

    Gzip is worth the seconds: the layer that changes every build is the two release binaries, and they
    compress to roughly a third over a link that is the slow part of this whole exercise.
    """
    missing = [i for i in images if i not in image_ids(images)]
    if missing:
        raise ShipError(f"not built here yet: {', '.join(missing)} (drop --no-build)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    echo(f"[ship] saving {', '.join(images)} -> {dest.name}")
    started = time.time()
    with subprocess.Popen(
        [_docker(), "save", *images], stdout=subprocess.PIPE
    ) as proc, gzip.open(dest, "wb", compresslevel=6) as out:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
        if proc.wait() != 0:
            raise ShipError("docker save failed")
    size = dest.stat().st_size
    echo(f"[ship] saved {size / 1024 / 1024:.0f} MB in {time.time() - started:.0f}s")
    return size


def upload(client: paramiko.SSHClient, local: Path, remote: str) -> None:
    """SFTP with a progress line: this is the slow step, and a silent ten minutes looks like a hang."""
    total = local.stat().st_size
    started = time.time()
    last = [0.0]

    def progress(sent: int, _total: int) -> None:
        now = time.time()
        if now - last[0] < 5 and sent < total:
            return
        last[0] = now
        done = sent / total * 100 if total else 100
        rate = sent / max(now - started, 0.001) / 1024 / 1024
        echo(f"[ship] upload {done:5.1f}%  {sent / 1024 / 1024:6.0f}/{total / 1024 / 1024:.0f} MB  {rate:.2f} MB/s")

    sftp = client.open_sftp()
    try:
        sftp.put(str(local), remote, callback=progress)
    finally:
        sftp.close()
    echo(f"[ship] uploaded in {time.time() - started:.0f}s")


def load_script(remote_tar: str, remote_dir: str, keep_tar: bool) -> str:
    """Load the images on the VM and report what it ended up with."""
    cleanup = "" if keep_tar else f'rm -f {shlex.quote(remote_tar)}\n'
    return f"""
cd "{remote_dir}"
echo "==> docker load"
gunzip -c {shlex.quote(remote_tar)} | docker load
{cleanup}echo "==> images now on the VM"
docker images --format '{{{{.Repository}}}}:{{{{.Tag}}}} {{{{.ID}}}} {{{{.Size}}}}' | grep '^mazyar-shop-' || true
"""


def local_env_file(server: dict[str, Any], override: str | None = None) -> Path:
    """The env the images are built with: the VM's own, from `__ctrl__/safe/`.

    `override` is for building a kit that has no VM yet (`--build-only --env-file ...`): the build is
    still worth proving, and the only thing the env decides is what a client bakes in.
    """
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise ShipError(f"missing env file {path}")
        return path
    env_rel = server.get("env_file")
    if not env_rel:
        raise ShipError("servers.json has no env_file for this server, and the build needs its DOMAIN")
    path = Path(expand_path(env_rel))
    if not path.is_file():
        raise ShipError(
            f"missing env file {path}: the client would be built against the wrong API URL. "
            "Copy the .example beside it and fill it in, or pass --env-file to build without a VM."
        )
    return path


def remote_tar_path(server: dict[str, Any]) -> str:
    remote_dir = remote_home_path(server.get("remote_dir") or f"~/projects/{server.get('project')}")
    return f"{remote_dir}/.ctrl-jobs/{TAR_NAME}"
