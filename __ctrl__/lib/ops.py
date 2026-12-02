"""Remote VM ops: update, reset, disk prune, ACME + volume backup/restore."""

from __future__ import annotations

import shlex
import time
from typing import Any

import paramiko

from .actions import start_stack
from .ship import STAGE_VAR
from .ssh import connect, echo, remote_home_path, run_command
from .actions import _bash_quote


def _compose_args(server: dict[str, Any]) -> str:
    files = server.get("compose_files") or []
    if not files:
        return ""
    return " ".join(f"-f {shlex.quote(f)}" for f in files)


def _run_script(
    client: paramiko.SSHClient,
    server: dict[str, Any],
    script: str,
    *,
    timeout: int = 7200,
) -> dict[str, Any]:
    remote_dir = remote_home_path(
        server.get("remote_dir") or f"~/projects/{server.get('project')}"
    )
    wrapped = f"""
set -euo pipefail
export COMPOSE_PROGRESS=plain
export BUILDKIT_PROGRESS=plain
cd "{remote_dir}"
pwd
{script}
"""
    code, out, err = run_command(
        client,
        f"bash -lc {_bash_quote(wrapped)}",
        timeout=timeout,
        get_pty=False,
    )
    combined = (out or "").rstrip()
    if err and err.strip():
        combined = (combined + "\n" + err.strip()).strip()
    return {
        "status": "success" if code == 0 else "failed",
        "output": combined,
        "error": "" if code == 0 else f"exit code {code}",
    }


JOB_DIR = ".ctrl-jobs"


def _section(title: str, text: str) -> str:
    """One labelled block in the combined log an `update` reports at the end."""
    return f"\n\n===== {title} =====\n{text}"


# Run once the swap is done: the images the old containers held are untagged by then, so this is what actually
# reclaims the space. It matters on this VM, whose disk sits around 84% full.
_PRUNE_REPLACED = """
echo "==> reclaim the replaced images"
docker image prune -f || true
df -h . | tail -1
"""

# Markers the poll script prints, so the controller can tell log text from job state.
_DONE = "__CTRL_JOB_DONE__"
_SIZE = "__CTRL_JOB_SIZE__"
_BUSY = "__CTRL_JOB_BUSY__"
_STARTED = "__CTRL_JOB_STARTED__"


def _launch_script(name: str, command: str) -> str:
    """Shell that starts `command` detached under a lock, or reports that it is already running."""
    log = f"{JOB_DIR}/{name}.log"
    done = f"{JOB_DIR}/{name}.done"
    lock = f"{JOB_DIR}/{name}.lock"
    # The inner shell holds the lock for as long as the job runs, so `flock -n ... true` below is a reliable
    # "is one already going?" test. `|| exit 0` means a loser writes no .done file and so cannot be mistaken
    # for a finished job.
    inner = (
        f'exec 9>"{lock}"\n'
        "flock -n 9 || exit 0\n"
        f"{command}\n"
        "rc=$?\n"
        f'printf "%s\\n" "$rc" > "{done}"\n'
    )
    return f"""
mkdir -p {shlex.quote(JOB_DIR)}
touch {shlex.quote(lock)}
if ! flock -n {shlex.quote(lock)} -c true; then
  echo "{_BUSY}"
else
  rm -f {shlex.quote(done)}
  : > {shlex.quote(log)}
  setsid nohup bash -c {_bash_quote(inner)} >> {shlex.quote(log)} 2>&1 < /dev/null &
  disown || true
  echo "{_STARTED}"
fi
"""


def _poll_script(name: str, offset: int) -> str:
    """Shell that prints whatever the job logged after `offset` bytes, plus its state."""
    log = f"{JOB_DIR}/{name}.log"
    done = f"{JOB_DIR}/{name}.done"
    return f"""
size=$(wc -c < {shlex.quote(log)} 2>/dev/null || echo 0)
if [ "$size" -gt {offset} ]; then
  tail -c +{offset + 1} {shlex.quote(log)} 2>/dev/null || true
fi
echo "{_SIZE} $size"
if [ -f {shlex.quote(done)} ]; then
  echo "{_DONE} $(cat {shlex.quote(done)} 2>/dev/null || echo 1)"
fi
"""


def _raw_remote(
    client: paramiko.SSHClient,
    server: dict[str, Any],
    script: str,
    *,
    timeout: int,
) -> tuple[int, str]:
    """One short remote shell, returning (exit code, combined output). Raises if the channel is unusable."""
    remote_dir = remote_home_path(
        server.get("remote_dir") or f"~/projects/{server.get('project')}"
    )
    wrapped = f'cd "{remote_dir}"\n{script}'
    code, out, err = run_command(
        client, f"bash -lc {_bash_quote(wrapped)}", timeout=timeout, get_pty=False
    )
    return code, (out or "") + (err or "")


def run_detached(
    client: paramiko.SSHClient,
    server: dict[str, Any],
    name: str,
    command: str,
    *,
    timeout: int = 7200,
    poll_seconds: int = 10,
) -> dict[str, Any]:
    """Run a long remote command so neither a dropped SSH session nor a second invocation can disturb it.

    Returns the usual {status, output, error}. On a timeout the job is **left running** — killing a half-finished
    `docker compose up` is worse than waiting — and the message says how to follow it.
    """
    sid = server.get("id", "?")
    live = client

    def remote(script: str, *, timeout: int = 120) -> tuple[int, str]:
        """Short remote shell that survives the link going away: reconnect and try again.

        The first attempt uses the session we were handed; every later one opens a fresh session, which is the
        whole point — the job on the VM does not care that the old one died.
        """
        nonlocal live
        last: Exception | None = None
        for attempt in range(4):
            try:
                if attempt:
                    live = connect(server)
                return _raw_remote(live, server, script, timeout=timeout)
            # Any socket, paramiko or EOF failure here is the link, not the job, and is worth retrying.
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt == 0:
                    echo(f"[{sid}] ssh dropped ({type(exc).__name__}); reconnecting...")
                if attempt < 3:
                    time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"ssh to {sid} failed after 4 attempts: {last}") from last

    code, out = remote(_launch_script(name, command))
    if code != 0:
        return {"status": "failed", "output": out.strip(), "error": f"could not start job '{name}'"}
    if _BUSY in out:
        echo(f"[{sid}] a '{name}' job is already running on the VM — following it instead of starting another")

    offset = 0
    deadline = time.time() + timeout
    while True:
        try:
            _code, out = remote(_poll_script(name, offset))
        # `remote` already reconnected four times, so reaching here means the VM is unreachable, not that the
        # job failed. Say so: the job may well still be running.
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "failed",
                "output": "",
                "error": (
                    f"lost the VM while following '{name}': {exc}. The job may still be running; check with "
                    f"`mazyar-shop-ctrl status` and `exec --in-project {sid} 'tail {JOB_DIR}/{name}.log'`"
                ),
            }

        finished: str | None = None
        for line in out.splitlines():
            if line.startswith(_SIZE):
                offset = int(line.split()[-1])
            elif line.startswith(_DONE):
                finished = line.split()[-1]
            else:
                echo(line)

        if finished is not None:
            if finished == "0":
                return {"status": "success", "output": "", "error": ""}
            return {
                "status": "failed",
                "output": "",
                "error": f"'{name}' exited {finished} (full log on the VM: {JOB_DIR}/{name}.log)",
            }

        if time.time() > deadline:
            return {
                "status": "failed",
                "output": "",
                "error": (
                    f"'{name}' is still running after {timeout}s and was left alone. Follow it with: "
                    f"mazyar-shop-ctrl exec --in-project {sid} 'tail -f {JOB_DIR}/{name}.log'"
                ),
            }
        time.sleep(poll_seconds)


def backup_acme(
    client: paramiko.SSHClient, server: dict[str, Any]
) -> dict[str, Any]:
    if not server.get("has_acme"):
        return {
            "status": "success",
            "output": f"[{server.get('id')}] has_acme=false — skip",
            "error": "",
        }
    acme = server.get("acme_path", "./letsencrypt/acme.json")
    vol = server.get("acme_volume")  # optional docker volume name
    project = server.get("project", "project")
    script = f"""
BACKUP_ROOT="$HOME/projects/.foxg-ssl-backups/{project}"
mkdir -p "$BACKUP_ROOT"
"""
    if vol:
        script += f"""
if docker volume inspect {shlex.quote(vol)} >/dev/null 2>&1; then
  docker run --rm -v {shlex.quote(vol)}:/certificates:ro -v "$BACKUP_ROOT":/out alpine \\
    sh -c 'cp -a /certificates/acme.json /out/acme.json && chmod 600 /out/acme.json'
  echo "Backed up ACME from volume {vol} -> $BACKUP_ROOT/acme.json"
elif [[ -f {shlex.quote(acme)} ]] && [[ -s {shlex.quote(acme)} ]]; then
  cp -a {shlex.quote(acme)} "$BACKUP_ROOT/acme.json"
  chmod 600 "$BACKUP_ROOT/acme.json"
  echo "Backed up ACME from {acme} -> $BACKUP_ROOT/acme.json"
else
  echo "WARNING: no ACME source found (volume={vol} path={acme})"
  exit 1
fi
"""
    else:
        script += f"""
if [[ -f {shlex.quote(acme)} ]] && [[ -s {shlex.quote(acme)} ]]; then
  cp -a {shlex.quote(acme)} "$BACKUP_ROOT/acme.json"
  chmod 600 "$BACKUP_ROOT/acme.json"
  echo "Backed up ACME from {acme} -> $BACKUP_ROOT/acme.json ($(wc -c <"$BACKUP_ROOT/acme.json") bytes)"
else
  echo "WARNING: missing/empty {acme}"
  exit 1
fi
"""
    script += 'date -u +%Y-%m-%dT%H:%M:%SZ >"$BACKUP_ROOT/last-backup.txt" || true\n'
    return _run_script(client, server, script, timeout=300)


def restore_acme(
    client: paramiko.SSHClient, server: dict[str, Any]
) -> dict[str, Any]:
    if not server.get("has_acme"):
        return {
            "status": "success",
            "output": f"[{server.get('id')}] has_acme=false — skip",
            "error": "",
        }
    acme = server.get("acme_path", "./letsencrypt/acme.json")
    vol = server.get("acme_volume")
    project = server.get("project", "project")
    script = f"""
BACKUP_ROOT="$HOME/projects/.foxg-ssl-backups/{project}"
BACKUP="$BACKUP_ROOT/acme.json"
if [[ ! -f "$BACKUP" ]] || [[ ! -s "$BACKUP" ]]; then
  echo "No ACME backup at $BACKUP"
  exit 1
fi
"""
    if vol:
        script += f"""
docker volume create {shlex.quote(vol)} >/dev/null 2>&1 || true
docker run --rm -v {shlex.quote(vol)}:/certificates -v "$BACKUP_ROOT":/in alpine \\
  sh -c 'cp -a /in/acme.json /certificates/acme.json && chmod 600 /certificates/acme.json'
echo "Restored ACME into volume {vol}"
"""
    else:
        script += f"""
mkdir -p "$(dirname {shlex.quote(acme)})"
if [[ -f {shlex.quote(acme)} ]] && [[ -s {shlex.quote(acme)} ]]; then
  cp -a {shlex.quote(acme)} "{acme}.bak.$(date +%Y%m%d-%H%M%S)"
fi
cp -a "$BACKUP" {shlex.quote(acme)}
chmod 600 {shlex.quote(acme)}
echo "Restored ACME -> {acme}"
"""
    return _run_script(client, server, script, timeout=300)


def backup_data(
    client: paramiko.SSHClient, server: dict[str, Any]
) -> dict[str, Any]:
    volumes = server.get("data_volumes") or []
    if not volumes:
        return {
            "status": "success",
            "output": f"[{server.get('id')}] no data_volumes configured — skip",
            "error": "",
        }
    project = server.get("project", "project")
    loop = "\n".join(
        f"""
if docker volume inspect {shlex.quote(vol)} >/dev/null 2>&1; then
  echo "Backing up {vol}..."
  docker run --rm -v {shlex.quote(vol)}:/data:ro -v "$DEST":/out alpine \\
    sh -c 'tar czf /out/{vol}.tar.gz -C /data .'
  echo "  -> $DEST/{vol}.tar.gz"
else
  echo "SKIP missing volume {vol}"
fi
"""
        for vol in volumes
    )
    script = f"""
BACKUP_ROOT="$HOME/projects/.foxg-data-backups/{project}"
STAMP="$(date -u +%Y%m%d-%H%M%S)"
DEST="$BACKUP_ROOT/$STAMP"
mkdir -p "$DEST"
{loop}
ln -sfn "$DEST" "$BACKUP_ROOT/latest"
echo "Data backup: $DEST"
ls -lah "$DEST"
"""
    return _run_script(client, server, script, timeout=3600)


def restore_data(
    client: paramiko.SSHClient,
    server: dict[str, Any],
    *,
    stamp: str | None = None,
) -> dict[str, Any]:
    volumes = server.get("data_volumes") or []
    if not volumes:
        return {
            "status": "success",
            "output": f"[{server.get('id')}] no data_volumes configured — skip",
            "error": "",
        }
    project = server.get("project", "project")
    stamp_q = shlex.quote(stamp or "latest")
    loop = "\n".join(
        f"""
TAR="$SRC/{vol}.tar.gz"
if [[ -f "$TAR" ]]; then
  echo "Restoring {vol}..."
  docker volume rm -f {shlex.quote(vol)} >/dev/null 2>&1 || true
  docker volume create {shlex.quote(vol)} >/dev/null
  docker run --rm -v {shlex.quote(vol)}:/data -v "$SRC":/in:ro alpine \\
    sh -c 'rm -rf /data/..?* /data/.[!.]* /data/* 2>/dev/null; tar xzf /in/{vol}.tar.gz -C /data'
  echo "  OK {vol}"
else
  echo "SKIP missing $TAR"
fi
"""
        for vol in volumes
    )
    script = f"""
BACKUP_ROOT="$HOME/projects/.foxg-data-backups/{project}"
SRC="$BACKUP_ROOT"/{stamp_q}
if [[ ! -d "$SRC" ]]; then
  echo "Missing backup dir $SRC"
  exit 1
fi
echo "Restoring data from $SRC (stack should be stopped)"
{loop}
echo "DONE"
"""
    return _run_script(client, server, script, timeout=3600)


def disk_df(client: paramiko.SSHClient, server: dict[str, Any]) -> dict[str, Any]:
    return _run_script(
        client,
        server,
        """
df -h /
echo
docker system df || true
echo
docker system df -v 2>/dev/null | head -n 80 || true
""",
        timeout=120,
    )


def disk_prune(
    client: paramiko.SSHClient,
    server: dict[str, Any],
    *,
    builder: bool = False,
    images: bool = False,
    system: bool = False,
    volumes: bool = False,
) -> dict[str, Any]:
    parts: list[str] = ["echo '==> disk before';", "docker system df || true"]
    if builder:
        parts.append("echo '==> docker builder prune -af'")
        parts.append("docker builder prune -af")
    if images:
        parts.append("echo '==> docker image prune -af (dangling + unused)'")
        parts.append("docker image prune -af")
    if system:
        if volumes:
            parts.append("echo '==> WARNING: docker system prune -a --volumes -f'")
            parts.append("docker system prune -a --volumes -f")
        else:
            parts.append("echo '==> docker system prune -a -f (no volumes)'")
            parts.append("docker system prune -a -f")
    if not (builder or images or system):
        parts.append("echo 'Nothing selected — use --builder / --images / --system [--volumes]'")
    parts += ["echo '==> disk after'", "docker system df || true"]
    return _run_script(client, server, "\n".join(parts), timeout=1800)


def update_stack(
    client: paramiko.SSHClient,
    server: dict[str, Any],
    *,
    skip_verification: bool = False,
    stop_first: bool = False,
    timeout: int = 7200,
) -> dict[str, Any]:
    """Refresh a running deploy. Keeps volumes, base images and the BuildKit cache.

    **The build happens before anything is stopped.** The old containers go on serving while the new images are
    built, and the swap at the end is `docker compose up -d`, which recreates only what changed — seconds per
    container instead of the whole build. A build that fails now leaves the running stack untouched.

    That is the fix for what happened on 2026-11-27: this function used to stop production first and then build
    over a link that drops, so one dropped SSH session took the shop down and left it down. Both long steps now
    run detached and under a lock (`run_detached`), so a drop costs nothing and a second `update` follows the
    first job instead of racing it.

    `stop_first=True` restores the old order for the rare case where the build needs the RAM the stack is using.
    It costs the full build as downtime, so it is not the default.

    One caveat on this VM: 1 vCPU. During an online build the site stays up but is slower, because the compiler
    and the containers share that core. Still better than being down for the same minutes.
    """
    sid = server.get("id", "?")
    start_cmd = server.get("start_cmd") or "bash __ctrl__/remote/start-prod.sh"
    stop = server.get("stop_cmd") or "bash __ctrl__/remote/stop-prod.sh"

    echo(f"[{sid}] update: backup ACME (if any)...")
    if server.get("has_acme"):
        acme_r = backup_acme(client, server)
        if acme_r["status"] != "success":
            echo(f"[{sid}] ACME backup warning: {acme_r.get('error') or acme_r.get('output')}")

    # Pull the new code and put the certificates back before anything is built: the build reads .env and the
    # compose files from the checkout, and `up` needs acme.json in place.
    script = f"""
echo "==> [{sid}] UPDATE (keep volumes + base images + BuildKit cache)"
echo "==> git fetch + reset to origin (discard uncommitted VM edits)"
git fetch origin
branch="$(git rev-parse --abbrev-ref HEAD)"
git reset --hard "origin/${{branch}}"
git --no-pager log --oneline -1
echo "==> disk"
df -h . | tail -1
"""
    if server.get("has_acme") and not server.get("acme_volume"):
        acme = server.get("acme_path", "./letsencrypt/acme.json")
        project = server.get("project", "project")
        script += f"""
echo "==> restore ACME if local missing"
BACKUP="$HOME/projects/.mazyar-shop-ssl-backups/{project}/acme.json"
if [[ (! -f {shlex.quote(acme)} || ! -s {shlex.quote(acme)} ) && -s "$BACKUP" ]]; then
  mkdir -p "$(dirname {shlex.quote(acme)})"
  cp -a "$BACKUP" {shlex.quote(acme)}
  chmod 600 {shlex.quote(acme)}
  echo "  restored {acme}"
fi
"""
    prepared = _run_script(client, server, script, timeout=900)
    if prepared["status"] != "success":
        return prepared
    log = (prepared.get("output") or "").strip()

    # Refresh .env so Iran NPM_REGISTRY / secrets match __ctrl__/safe/* before the build reads it.
    if server.get("env_file"):
        from .actions import push_env

        echo(f"[{sid}] update: refresh .env...")
        env_r = push_env(client, server)
        if env_r["status"] != "success":
            echo(f"[{sid}] env refresh warning: {env_r.get('error') or env_r.get('output')}")

    if stop_first:
        echo(f"[{sid}] update: stopping first (--stop-first): the shop is down until the build finishes")
        stopped = _run_script(client, server, f"{stop} || true", timeout=600)
        log += _section("stop", stopped.get("output") or "")

    echo(f"[{sid}] update: building (the running stack keeps serving)...")
    built = run_detached(
        client,
        server,
        "build",
        f"{STAGE_VAR}=build {start_cmd}",
        timeout=timeout,
    )
    if built["status"] != "success":
        built["output"] = log
        built["error"] = (
            f"{built.get('error')} — nothing was swapped"
            + ("; the stack is stopped, run `start` once the cause is fixed" if stop_first
               else "; the running stack was left alone")
        )
        return built

    echo(f"[{sid}] update: swapping containers...")
    swapped = run_detached(
        client,
        server,
        "up",
        f"{STAGE_VAR}=up {start_cmd}",
        timeout=1800,
    )
    if swapped["status"] != "success":
        swapped["output"] = log
        return swapped

    # The images the old containers were using are untagged now, so this is the point at which they can go.
    # Matters on this VM: the disk sits around 84% full.
    pruned = _run_script(client, server, _PRUNE_REPLACED, timeout=600)
    log += _section("prune", pruned.get("output") or "")

    if not skip_verification:
        status_cmd = server.get("status_cmd") or "docker compose ps"
        checked = _run_script(
            client,
            server,
            f"""
echo "==> containers"
{status_cmd} || true
""",
            timeout=300,
        )
        log += _section("status", checked.get("output") or "")

    return {"status": "success", "output": log.strip(), "error": ""}

def reset_stack(
    client: paramiko.SSHClient,
    server: dict[str, Any],
    *,
    volumes: bool = False,
    app_images: bool = True,
    all_images: bool = False,
    build_cache: bool = True,
    pull: bool = True,
    start_after: bool = True,
    skip_verification: bool = False,
) -> dict[str, Any]:
    """Destructive reset with selectable scopes. Volumes wipe DB data."""
    sid = server.get("id", "?")
    compose = _compose_args(server)
    stop = server.get("stop_cmd") or (
        f"docker compose {compose} down --remove-orphans".strip()
        if compose
        else "docker compose down --remove-orphans"
    )
    data_vols = server.get("data_volumes") or []
    apps = server.get("app_images") or []

    if server.get("has_acme"):
        backup_acme(client, server)

    script = f"""
echo "==> [{sid}] RESET volumes={volumes} app_images={app_images} all_images={all_images} build_cache={build_cache}"
echo "==> stop"
{stop} || true
"""
    if build_cache:
        script += """
echo "==> docker builder prune -af"
docker builder prune -af || true
"""
    if volumes and data_vols:
        for vol in data_vols:
            script += f"""
if docker volume inspect {shlex.quote(vol)} >/dev/null 2>&1; then
  docker volume rm {shlex.quote(vol)} && echo "  removed volume {vol}" || true
fi
"""
    elif volumes and not data_vols:
        script += """
echo "==> no data_volumes in servers.json — skip volume wipe (e.g. front)"
"""
    if all_images:
        script += """
echo "==> docker image prune -af (ALL unused images)"
docker image prune -af || true
"""
    elif app_images and apps:
        for img in apps:
            script += f"""
if docker image inspect {shlex.quote(img)} >/dev/null 2>&1; then
  docker rmi {shlex.quote(img)} && echo "  removed {img}" || true
fi
"""
        script += "docker image prune -f >/dev/null || true\n"

    if pull:
        script += """
echo "==> git fetch + hard reset to origin (required unless --no-pull)"
git fetch origin
branch="$(git rev-parse --abbrev-ref HEAD)"
echo "  branch=${branch} -> origin/${branch}"
git reset --hard "origin/${branch}"
git log -1 --oneline
"""
    else:
        script += """
echo "==> skip git pull (--no-pull)"
"""

    r = _run_script(client, server, script, timeout=3600)
    if r["status"] != "success":
        return r
    if server.get("has_acme"):
        restore_acme(client, server)
    if start_after:
        echo(f"[{sid}] reset: starting stack...")
        start_r = start_stack(client, server, skip_verification=skip_verification)
        start_r["output"] = (
            (r.get("output") or "")
            + "\n\n===== start =====\n"
            + (start_r.get("output") or "")
        ).strip()
        return start_r
    return r


def ship_images(
    client: paramiko.SSHClient,
    server: dict[str, Any],
    tar: Any,
    *,
    keep_tar: bool = False,
    start: bool = True,
    timeout: int = 3600,
) -> dict[str, Any]:
    """Upload the saved images, load them on the VM and bring the stack up.

    The counterpart of `lib/ship.py`, which did the building and saving here. The VM side is small on
    purpose: `docker load`, then the `up` stage of `start-prod.sh` — the stage that pulls only the
    third-party images and brings everything up with `--pull never` for ours, which is exactly what a
    loaded image needs. Nothing here compiles, so the one core and the blocked crates.io stop mattering.

    `.env` is refreshed first, like `update` does, so the containers start with the current secrets.
    """
    from pathlib import Path

    from .ship import load_script, remote_tar_path, upload

    sid = server.get("id", "?")
    tar = Path(tar)
    if not tar.is_file():
        return {"status": "failed", "error": f"missing {tar}", "output": ""}

    if server.get("env_file"):
        from .actions import push_env

        echo(f"[{sid}] ship: refresh .env...")
        env_r = push_env(client, server)
        if env_r["status"] != "success":
            echo(f"[{sid}] env refresh warning: {env_r.get('error') or env_r.get('output')}")

    remote_tar = remote_tar_path(server)
    remote_dir = remote_home_path(server.get("remote_dir") or f"~/projects/{server.get('project')}")
    mkdir = _run_script(client, server, f'mkdir -p "{remote_dir}/.ctrl-jobs"', timeout=120)
    if mkdir["status"] != "success":
        return mkdir

    # SFTP speaks no shell, so the `$HOME/...` form that every remote *script* here uses is a literal
    # path to it and the put fails with "No such file". Ask the VM what $HOME is and substitute.
    sftp_tar = remote_tar
    if "$HOME" in remote_tar:
        code, home, _ = run_command(client, 'printf %s "$HOME"', timeout=30)
        if code != 0 or not home.strip():
            return {"status": "failed", "error": "could not read $HOME on the VM", "output": ""}
        sftp_tar = remote_tar.replace("$HOME", home.strip())

    size = tar.stat().st_size
    size_mb = size / 1024 / 1024
    # The upload is the slow half of a ship (minutes, not seconds), so a tar that is already there in
    # full is not sent again — which is what makes a retry after a failed load cost nothing.
    code, remote_size, _ = run_command(client, f'stat -c %s {shlex.quote(sftp_tar)} 2>/dev/null || echo 0', timeout=60)
    if code == 0 and remote_size.strip() == str(size):
        echo(f"[{sid}] ship: {tar.name} is already on the VM ({size_mb:.0f} MB); not uploading again")
    else:
        echo(f"[{sid}] ship: uploading {tar.name} ({size_mb:.0f} MB) -> {sftp_tar}")
        try:
            upload(client, tar, sftp_tar)
        except Exception as exc:  # noqa: BLE001 - any transport failure is the same story here
            return {"status": "failed", "error": f"upload failed: {exc}", "output": ""}

    echo(f"[{sid}] ship: docker load...")
    # The resolved path, not the `$HOME/...` form: the script quotes it, and quoting stops expansion.
    loaded = _run_script(client, server, load_script(sftp_tar, remote_dir, keep_tar), timeout=1800)
    if loaded["status"] != "success" or not start:
        return loaded

    # The images are in place; `up` only pulls third-party images and recreates what changed. Detached
    # and locked, like `update`, so a dropped link cannot leave the stack half-swapped.
    start_cmd = server.get("start_cmd") or "bash __ctrl__/remote/start-prod.sh"
    echo(f"[{sid}] ship: starting the stack (stage up)...")
    started = run_detached(
        client,
        server,
        "up",
        f"{STAGE_VAR}=up {start_cmd}",
        timeout=timeout,
    )
    started["output"] = ((loaded.get("output") or "") + "\n\n===== up =====\n" + (started.get("output") or "")).strip()
    return started
