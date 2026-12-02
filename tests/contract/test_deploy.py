"""The two deploy protocols hold together (no VM, no network, no Docker needed).

`update` builds on the VM, `ship` builds here and sends the images over. Both end in the same place:
`__ctrl__/remote/start-prod.sh`, split into the stages `build`, `up` and `all`. These tests cover the
parts that are easy to get wrong and expensive to find out about at deploy time:

- the stage machine actually does what each stage promises, checked by running the real script with a
  stubbed `docker` on PATH. In particular `up` must **not** clear the image tags: on a `ship` deploy
  those are the images that were just loaded, and untagging them leaves `up --pull never` nothing to
  start. That bug was real, and this is the test that would have caught it;
- `ship` works its names out from the kit (folder, compose files) rather than being told them, so the
  same file is correct in every kit — including one with a backend and no frontend;
- the remote paths survive the shell. `$HOME` is not expanded by SFTP and `shlex.quote` stops bash
  expanding it either, which broke the first ship.

Run from the repository root: `python tests/contract/test_deploy.py` (or with pytest).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT.name
CTRL = ROOT / "__ctrl__"
sys.path.insert(0, str(CTRL))

from lib import ship  # noqa: E402

START_PROD = CTRL / "remote" / "start-prod.sh"
STUB_DOCKER = """#!/usr/bin/env bash
# Stands in for docker and prints every call, so a test can see which steps a stage took.
#
# `image inspect` answers **yes, it exists**, which matters: the untag loop is guarded by it, so a
# stub that said no would skip the loop and the test could never tell where the loop sits. That is
# not hypothetical — the first version of this stub said no, and happily passed with the bug in.
case "$1 $2" in
  "image inspect") exit 0 ;;
  "network inspect") exit 0 ;;
esac
echo "DOCKER: $*"
exit 0
"""


# ---- what ship works out for itself -----------------------------------------------------------


def test_ship_takes_its_names_from_the_kit():
    assert ship.KIT_NAME == KIT, f"the kit name comes from the folder: {ship.KIT_NAME} != {KIT}"
    assert ship.STAGE_VAR == re.sub(r"[^A-Z0-9]+", "_", KIT.upper()) + "_STAGE"
    assert ship.TAR_NAME == f"{KIT}-images.tar.gz"
    # The stage variable has to be the one the start script reads, or `ship` would start nothing.
    assert ship.STAGE_VAR in START_PROD.read_text(encoding="utf-8"), (
        f"{ship.STAGE_VAR} is not the variable {START_PROD.name} switches on"
    )


def test_ship_finds_the_images_this_kit_builds():
    files = ship.compose_files(ROOT, {"compose_files": ["compose.yml"]})
    images, services = ship.discover(ROOT, files)
    assert images, "no <kit>-<service>:prod image found in the compose files"
    assert len(images) == len(services)
    for tag, service in zip(images, services, strict=True):
        assert tag == f"{KIT}-{service}:prod"
        # Every image it would save must be one the compose files really build.
        assert tag in (ROOT / files[0]).read_text(encoding="utf-8") or any(
            tag in (ROOT / f).read_text(encoding="utf-8") for f in files
        )


def test_an_unknown_kit_is_refused_with_a_reason():
    with tempfile.TemporaryDirectory() as tmp:
        empty = Path(tmp)
        (empty / "compose.yml").write_text("services:\n  db:\n    image: postgres:18\n", encoding="utf-8")
        try:
            ship.discover(empty, ["compose.yml"])
        except ship.ShipError as exc:
            assert "prod" in str(exc), exc
        else:
            raise AssertionError("a compose file with none of this kit's images should be refused")


def test_the_remote_paths_survive_the_shell():
    server = {"remote_dir": "~/projects/demo", "project": "demo"}
    tar = ship.remote_tar_path(server)
    assert tar.endswith(f".ctrl-jobs/{ship.TAR_NAME}")
    assert tar.startswith("$HOME/"), "remote scripts expand $HOME; SFTP is handed a resolved path instead"
    # The load script must receive an already-resolved path: quoting it stops bash expanding $HOME,
    # which is exactly how the first ship failed ("gzip: $HOME/...: No such file or directory").
    script = ship.load_script("/home/ubuntu/projects/demo/.ctrl-jobs/x.tar.gz", "/home/ubuntu/projects/demo", False)
    assert "$HOME" not in script, "a path with $HOME in it would be quoted and never expand"
    assert "docker load" in script and "rm -f" in script
    # The confirmation after the load must list *this* kit's images. It greps, and the pattern was
    # hard-coded to one kit when the file was made kit-agnostic: every other kit then reported an
    # empty list after a load that had in fact worked.
    assert f'"^{KIT}-"' in script, f"the load script should list {KIT}'s own images: {script}"
    assert "rm -f" not in ship.load_script("/tmp/x.tar.gz", "/tmp", True), "--keep-tar leaves the tar"


def test_the_example_env_names_every_variable_compose_demands():
    """A variable compose requires must at least appear in the example env.

    Not that it must have a value: `ACME_EMAIL` is deliberately shipped empty, because the example
    cannot carry a real address and `${ACME_EMAIL:?...}` is what stops a deploy going out without one.
    The failure this catches is a required variable the example never mentions, so the first person to
    copy it gets `required variable X is missing a value` from compose and no idea what X should be.
    That was real: xerxes asked for TOKEN_PRIVATE_KEY and TOKEN_PUBLIC_KEY and its example named
    neither.
    """
    examples = sorted((CTRL / "safe").glob("*env.env.example"))
    if not examples:
        print("    (skipped: no example env in __ctrl__/safe)")
        return
    defined = set()
    for example in examples:
        for line in example.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                defined.add(line.split("=", 1)[0].strip())

    # `${VAR?msg}` and `${VAR:?msg}` are required; `${VAR:-default}` and `${VAR-default}` are not.
    required: set[str] = set()
    for name in ("compose.yml", "compose.traefik.yml", "compose.minio.yml"):
        path = ROOT / name
        if path.is_file():
            required |= set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*):?\?", path.read_text(encoding="utf-8")))

    missing = sorted(required - defined)
    assert not missing, (
        f"{', '.join(missing)} must be set for compose to render, and "
        f"{examples[0].name} does not mention them"
    )


# ---- the stage machine ------------------------------------------------------------------------


def _sandbox(tmp: Path) -> Path:
    """A throwaway copy of the kit: only the start script and the compose files it reads.

    Copied rather than run in place because the script writes a `.env` when there is none, and a test
    has no business leaving one in the checkout.
    """
    (tmp / "__ctrl__").mkdir(parents=True)
    shutil.copytree(CTRL / "remote", tmp / "__ctrl__" / "remote")
    for name in ("compose.yml", "compose.minio.yml"):
        if (ROOT / name).is_file():
            shutil.copyfile(ROOT / name, tmp / name)
    (tmp / ".env").write_text("DOMAIN=example.test\nACME_EMAIL=a@example.test\n", encoding="utf-8")
    return tmp


def _run_stage(stage: str) -> str:
    bash = shutil.which("bash")
    if not bash:
        return ""
    with tempfile.TemporaryDirectory() as raw:
        tmp = _sandbox(Path(raw))
        stub = tmp / "stub"
        stub.mkdir()
        (stub / "docker").write_text(STUB_DOCKER, encoding="utf-8", newline="\n")
        (stub / "docker").chmod(0o755)
        env = {**os.environ, ship.STAGE_VAR: stage, "PATH": f"{stub}{os.pathsep}{os.environ['PATH']}"}
        done = subprocess.run(
            [bash, "__ctrl__/remote/start-prod.sh"],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return done.stdout + done.stderr


def test_the_build_stage_builds_and_starts_nothing():
    out = _run_stage("build")
    if not out:
        print("    (skipped: no bash on PATH)")
        return
    assert "build" in out and "DOCKER: compose" in out, out
    assert "up -d" not in out, "a build-only run must start nothing — a failed build is not an outage"
    assert "images built" in out
    # Here the untag belongs: BuildKit may refuse to overwrite a tag that already exists.
    assert "rmi" in out, "the build stage clears the app tags before building"


def test_the_up_stage_starts_without_building_and_keeps_the_loaded_tags():
    out = _run_stage("up")
    if not out:
        print("    (skipped: no bash on PATH)")
        return
    assert "up -d" in out, out
    assert not re.search(r"DOCKER: compose .*\bbuild\b", out), "the up stage must not build"
    # The one that matters for `ship`: these tags were just loaded from the tar.
    assert "rmi" not in out, "the up stage must not untag the images ship just loaded"


def test_the_default_stage_does_both():
    out = _run_stage("all")
    if not out:
        print("    (skipped: no bash on PATH)")
        return
    assert re.search(r"DOCKER: compose .*\bbuild\b", out), out
    assert "up -d" in out, out


def test_an_unknown_stage_is_refused():
    out = _run_stage("sideways")
    if not out:
        print("    (skipped: no bash on PATH)")
        return
    assert "must be all, build or up" in out, out
    assert "DOCKER:" not in out, "nothing should run for a stage the script does not know"


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except AssertionError as exc:
                failures += 1
                print("FAIL", name, exc)
    sys.exit(1 if failures else 0)
