"""
Images the tests build themselves: the keeper from this checkout, and PostIMAP
from its repository for as long as the version the tests need is not published.

An image is named after the content it was built from (`:src-<digest>`), so a
second run, or another worktree with the same source, starts at once, and two
worktrees with different sources never run each other's.

PostIMAP's source is `images.POSTIMAP_REF`, taken from a clone named `postimap`
beside this repository where there is one that has it, else from GitHub.
Two environment variables point a local run elsewhere:

    MAIL_VERDICT_TEST_POSTIMAP_REF     another branch, tag or commit
    MAIL_VERDICT_TEST_POSTIMAP_IMAGE   a finished image, nothing is built

Once a release carries it, `images.POSTIMAP_IMAGE` names that and nothing is
built any more (tests/setup/images.py says how).
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from docker.errors import BuildError, ImageNotFound
from testcontainers.core.image import DockerImage

import docker
from tests.setup.images import POSTIMAP_IMAGE, POSTIMAP_REF

_ROOT = Path(__file__).parents[2]
_POSTIMAP_URL = "https://github.com/frederikberg/postimap.git"
_LOG_LINES = 30


def keeper_image() -> str:
    """The image of `keeper/` as it is in this checkout, built if it is new."""
    source = _ROOT / "keeper"
    files = [source / "Dockerfile", source / "pyproject.toml", source / "uv.lock"]
    files += sorted(p for p in (source / "src").rglob("*.py"))
    digest = hashlib.sha256()
    for file in files:
        digest.update(f"{file.relative_to(source)}\0{file.stat().st_size}\0".encode())
        digest.update(file.read_bytes())
    return _build_once("mail-verdict-keeper", digest.hexdigest(), source)


def postimap_image() -> str:
    """The PostIMAP the tests run: a given or published image, or one built
    from its source."""
    finished = os.environ.get("MAIL_VERDICT_TEST_POSTIMAP_IMAGE") or POSTIMAP_IMAGE
    if finished:
        return finished
    commit = _postimap_commit()
    if _exists(tag := _tag("postimap", commit)):
        return tag
    with postimap_source() as source:
        return _build_once("postimap", commit, source)


@contextmanager
def postimap_source() -> Iterator[Path]:
    """PostIMAP's repository as it is at the version the tests run, in a
    folder that goes away afterwards."""
    with tempfile.TemporaryDirectory(prefix="postimap-") as name:
        folder = Path(name)
        clone, commit = _clone(), _postimap_commit()
        if clone is not None:
            archive = folder.with_suffix(".tar")
            try:
                _git("-C", str(clone), "archive", "--output", str(archive), commit)
                with tarfile.open(archive) as tar:
                    tar.extractall(folder, filter="data")
            finally:
                archive.unlink(missing_ok=True)
        else:
            _git("init", "--quiet", str(folder))
            _git("-C", str(folder), "fetch", "--quiet", "--depth", "1", _POSTIMAP_URL, commit)
            _git("-C", str(folder), "checkout", "--quiet", "FETCH_HEAD")
        yield folder


def _postimap_ref() -> str:
    return os.environ.get("MAIL_VERDICT_TEST_POSTIMAP_REF") or POSTIMAP_REF


def _clone() -> Path | None:
    """A clone beside this repository that has the wanted version."""
    git_dir = Path(_git(
        "-C", str(_ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir",
    ))
    clone = git_dir.parent.parent / "postimap"
    if not (clone / ".git").exists():
        return None
    wanted = f"{_postimap_ref()}^{{commit}}"
    known = subprocess.run(
        ["git", "-C", str(clone), "rev-parse", "--verify", "--quiet", wanted],
        capture_output=True,
    )
    return clone if known.returncode == 0 else None


def _postimap_commit() -> str:
    """The commit the wanted version is at right now."""
    ref, clone = _postimap_ref(), _clone()
    if clone is not None:
        return _git("-C", str(clone), "rev-parse", f"{ref}^{{commit}}")
    listed = _git("ls-remote", _POSTIMAP_URL, ref, f"{ref}^{{}}").splitlines()
    if not listed:
        raise RuntimeError(
            f"PostIMAP has no branch or tag '{ref}': neither a clone named 'postimap' beside "
            f"this repository nor {_POSTIMAP_URL} knows it. Name another version in "
            "MAIL_VERDICT_TEST_POSTIMAP_REF, or a finished image in "
            "MAIL_VERDICT_TEST_POSTIMAP_IMAGE."
        )
    # An annotated tag is listed twice, the commit it points at last.
    return listed[-1].split()[0]


def _git(*arguments: str) -> str:
    done = subprocess.run(["git", *arguments], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(arguments)} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def _tag(name: str, digest: str) -> str:
    return f"{name}:src-{digest[:12]}"


def _exists(tag: str) -> bool:
    try:
        docker.from_env().images.get(tag)
    except ImageNotFound:
        return False
    return True


def _build_once(name: str, digest: str, context: Path) -> str:
    tag = _tag(name, digest)
    if _exists(tag):
        return tag
    print(f"Building {tag} ...", flush=True)
    try:
        DockerImage(path=str(context), tag=tag, clean_up=False).build()
    except BuildError as error:
        said = "".join(str(line.get("stream", line.get("error", ""))) for line in error.build_log)
        last = "\n".join(said.splitlines()[-_LOG_LINES:])
        raise RuntimeError(f"building {tag} failed: {error.msg}\n{last}") from error
    return tag
