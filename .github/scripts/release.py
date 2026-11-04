"""Validate release versions and keep source/distribution metadata in agreement."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import tarfile
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 in the test matrix.
    import tomli as tomllib


VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", re.ASCII)
RUNTIME_VERSION = re.compile(r'^__version__ = "([^"]+)"$', re.MULTILINE)


def version_tuple(value):
    if not VERSION.fullmatch(value):
        raise ValueError("Version must have the form 0.1.0, without v, suffixes or leading zeros")
    return tuple(map(int, value.split(".")))


def read_toml(path):
    return tomllib.loads(Path(path).read_text(encoding="utf-8"))


def runtime_version(source):
    matches = RUNTIME_VERSION.findall(source)
    if len(matches) != 1:
        raise ValueError("Expected exactly one __version__ assignment")
    return matches[0]


def verify(version, dist=None):
    version_tuple(version)
    project = read_toml("pyproject.toml")["project"]
    runtime = runtime_version(Path("pyaudiohost/__init__.py").read_text(encoding="utf-8"))
    locked = [
        package["version"]
        for package in read_toml("uv.lock")["package"]
        if package["name"] == "pyaudiohost" and package["source"] == {"editable": "."}
    ]
    if project["name"] != "pyaudiohost" or project["version"] != version:
        raise ValueError("pyproject.toml does not match the requested package/version")
    if runtime != version or locked != [version]:
        raise ValueError("Runtime version and uv.lock must match the requested version")
    if dist is None:
        return
    directory = Path(dist)
    wheel = directory / f"pyaudiohost-{version}-py3-none-any.whl"
    sdist = directory / f"pyaudiohost-{version}.tar.gz"
    if {path for path in directory.iterdir() if path.name != ".gitignore"} != {wheel, sdist}:
        raise ValueError("Expected exactly one universal wheel and one source distribution")
    with ZipFile(wheel) as archive:
        metadata = archive.read(f"pyaudiohost-{version}.dist-info/METADATA")
        packaged_version = runtime_version(archive.read("pyaudiohost/__init__.py").decode())
        if packaged_version != version:
            raise ValueError("The wheel's runtime version differs from its metadata")
        verify_metadata(metadata, version)
    with (
        tarfile.open(sdist) as archive,
        archive.extractfile(f"pyaudiohost-{version}/PKG-INFO") as stream,
    ):
        verify_metadata(stream.read(), version)


def verify_metadata(data, version):
    metadata = BytesParser().parsebytes(data)
    if metadata["Name"] != "pyaudiohost" or metadata["Version"] != version:
        raise ValueError("Distribution metadata does not match the requested package/version")


def prepare(version):
    requested = version_tuple(version)
    current = read_toml("pyproject.toml")["project"]["version"]
    verify(current)
    if requested < version_tuple(current):
        raise ValueError(f"Requested version {version} is older than the source version {current}")
    runtime_path = Path("pyaudiohost/__init__.py")
    source = runtime_path.read_text(encoding="utf-8")
    subprocess.run(["uv", "version", version, "--no-sync"], check=True)
    runtime_path.write_text(
        RUNTIME_VERSION.sub(f'__version__ = "{version}"', source), encoding="utf-8"
    )
    verify(version)
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as stream:
            stream.write(f"version={version}\ntag=v{version}\n")


def git_output(*args):
    return subprocess.check_output(["git", *args])


def git_run(*args):
    subprocess.run(["git", *args], check=True)


def tag(version, dist):
    """Push a version commit/tag, or verify a previous attempt from this same run."""
    version_tuple(version)
    source, branch, run_id = (
        os.environ[name] for name in ("SOURCE_SHA", "DEFAULT_BRANCH", "GITHUB_RUN_ID")
    )
    release_tag = f"v{version}"
    annotation = f"Release {release_tag} (workflow run {run_id})"
    patch = Path(".release/release.patch")
    exists = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/tags/{release_tag}"], check=False
    )
    if exists.returncode == 0:
        actual = (
            git_output("for-each-ref", "--format=%(contents:subject)", f"refs/tags/{release_tag}")
            .decode()
            .strip()
        )
        if actual != annotation:
            raise ValueError("Existing tag belongs to another run; choose a new version")
        if git_output("diff", "--binary", source, release_tag) != patch.read_bytes():
            raise ValueError("Existing tag does not match this run's tested version changes")
        git_run("checkout", "--detach", release_tag)
    elif exists.returncode == 1:
        if patch.stat().st_size:
            git_run("apply", str(patch))
        verify(version, dist)
        git_run("config", "user.name", "github-actions[bot]")
        git_run("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
        git_run("add", "pyproject.toml", "pyaudiohost/__init__.py", "uv.lock")
        if git_output("diff", "--cached"):
            git_run("commit", "-m", f"chore: release {release_tag}")
        git_run("tag", "-a", release_tag, "-m", annotation)
        git_run(
            "push", "--atomic", "origin", f"HEAD:refs/heads/{branch}", f"refs/tags/{release_tag}"
        )
    else:
        raise ValueError("Could not inspect the release tag")
    verify(version, dist)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "verify", "tag"))
    parser.add_argument("version")
    parser.add_argument("--dist")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.version)
        elif args.command == "tag":
            if not args.dist:
                raise ValueError("tag requires --dist")
            tag(args.version, args.dist)
        else:
            verify(args.version, args.dist)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Release validation failed: {error}\n")


if __name__ == "__main__":
    main()
