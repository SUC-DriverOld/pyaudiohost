"""Release validation and real Git tag/retry behavior without publishing anything."""

import os
import runpy
import subprocess
import tarfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest


@pytest.fixture
def release():
    script = Path(__file__).resolve().parents[1] / ".github/scripts/release.py"
    return SimpleNamespace(**runpy.run_path(str(script)))


def write_project(root, version):
    (root / "pyaudiohost").mkdir(exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "pyaudiohost"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / "pyaudiohost/__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "uv.lock").write_text(
        f'[[package]]\nname = "pyaudiohost"\nversion = "{version}"\nsource = {{ editable = "." }}\n',
        encoding="utf-8",
    )


def distributions(root, version, *, wheel_version=None, runtime_version=None, sdist_version=None):
    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    (dist / ".gitignore").write_text("*\n", encoding="utf-8")

    def metadata(value):
        return f"Metadata-Version: 2.4\nName: pyaudiohost\nVersion: {value}\n\n".encode()

    with ZipFile(dist / f"pyaudiohost-{version}-py3-none-any.whl", "w") as archive:
        archive.writestr(
            f"pyaudiohost-{version}.dist-info/METADATA", metadata(wheel_version or version)
        )
        archive.writestr(
            "pyaudiohost/__init__.py", f'__version__ = "{runtime_version or version}"\n'
        )
    with tarfile.open(dist / f"pyaudiohost-{version}.tar.gz", "w:gz") as archive:
        data = metadata(sdist_version or version)
        info = tarfile.TarInfo(f"pyaudiohost-{version}/PKG-INFO")
        info.size = len(data)
        archive.addfile(info, BytesIO(data))
    return dist


@pytest.mark.parametrize("value", ["0.1.0", "1.0.0", "10.20.30"])
def test_stable_three_part_versions_are_accepted(release, value):
    assert release.version_tuple(value) == tuple(map(int, value.split(".")))


@pytest.mark.parametrize(
    "value",
    ["v0.1.0", "1.0", "1.0.0rc1", "01.0.0", "1.0.0\n", " 1.0.0", "１.0.0", "$(exit 1)"],
)
def test_invalid_or_shell_input_is_rejected(release, value):
    with pytest.raises(ValueError, match="Version must"):
        release.version_tuple(value)


def test_prepare_updates_all_versions_and_workflow_outputs(release, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_project(tmp_path, "0.1.0")
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def uv_version(command, *, check):
        assert command == ["uv", "version", "1.0.0", "--no-sync"] and check
        for name in ("pyproject.toml", "uv.lock"):
            path = Path(name)
            path.write_text(path.read_text().replace("0.1.0", "1.0.0"), encoding="utf-8")

    monkeypatch.setattr(release.subprocess, "run", uv_version)
    release.prepare("1.0.0")
    release.verify("1.0.0")
    assert output.read_text() == "version=1.0.0\ntag=v1.0.0\n"


def test_prepare_rejects_downgrades_before_running_uv(release, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    write_project(tmp_path, "1.0.0")
    with pytest.raises(ValueError, match="older"):
        release.prepare("0.9.0")
    release.verify("1.0.0")


@pytest.mark.parametrize(
    "options",
    [{}, {"wheel_version": "0.0.1"}, {"runtime_version": "0.0.1"}, {"sdist_version": "0.0.1"}],
)
def test_distribution_versions_must_agree(release, tmp_path, monkeypatch, options):
    monkeypatch.chdir(tmp_path)
    write_project(tmp_path, "0.1.0")
    dist = distributions(tmp_path, "0.1.0", **options)
    if options:
        with pytest.raises(ValueError, match="version|metadata"):
            release.verify("0.1.0", dist)
    else:
        release.verify("0.1.0", dist)
        (dist / "stale.whl").write_bytes(b"stale")
        with pytest.raises(ValueError, match="exactly one"):
            release.verify("0.1.0", dist)


@pytest.fixture
def repository(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    work, remote = tmp_path / "work", tmp_path / "remote.git"
    work.mkdir()
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(remote)], check=True)
    monkeypatch.chdir(work)

    def git(*args):
        return subprocess.check_output(["git", *args])

    git("init", "--initial-branch=main")
    git("config", "user.name", "Release Test")
    git("config", "user.email", "release@example.invalid")
    write_project(work, "0.1.0")
    git("add", ".")
    git("commit", "-m", "Initial version")
    git("remote", "add", "origin", str(remote))
    git("push", "origin", "main")
    source = git("rev-parse", "HEAD").decode().strip()
    monkeypatch.setenv("SOURCE_SHA", source)
    monkeypatch.setenv("DEFAULT_BRANCH", "main")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    return SimpleNamespace(root=work, remote=remote, source=source, git=git)


def release_patch(repo, version):
    write_project(repo.root, version)
    patch = repo.git("diff", "--binary")
    repo.git("reset", "--hard", repo.source)
    (repo.root / ".release").mkdir()
    (repo.root / ".release/release.patch").write_bytes(patch)
    return distributions(repo.root, version)


@pytest.mark.parametrize("version", ["0.1.0", "0.2.0"])
def test_tag_push_is_atomic_and_same_run_retry_reuses_tested_commit(release, repository, version):
    repo = repository
    dist = release_patch(repo, version)
    release.tag(version, dist)
    commit = repo.git("rev-parse", f"v{version}^{{}}")
    assert repo.git("--git-dir", str(repo.remote), "rev-parse", "refs/heads/main") == commit
    assert repo.git("--git-dir", str(repo.remote), "rev-parse", f"v{version}^{{}}") == commit
    repo.git("checkout", "--detach", repo.source)
    release.tag(version, dist)
    assert repo.git("rev-parse", "HEAD") == commit
    release.verify(version, dist)


def test_another_run_cannot_reuse_the_release_tag(release, repository, monkeypatch):
    dist = release_patch(repository, "0.2.0")
    release.tag("0.2.0", dist)
    monkeypatch.setenv("GITHUB_RUN_ID", "456")
    with pytest.raises(ValueError, match="another run"):
        release.tag("0.2.0", dist)


def test_failed_branch_push_does_not_create_remote_tag(release, repository):
    repo = repository
    dist = release_patch(repo, "0.2.0")
    (repo.root / "new.txt").write_text("New work\n", encoding="utf-8")
    repo.git("add", "new.txt")
    repo.git("commit", "-m", "Advance default branch")
    repo.git("push", "origin", "HEAD:main")
    repo.git("checkout", "--detach", repo.source)
    with pytest.raises(subprocess.CalledProcessError):
        release.tag("0.2.0", dist)
    assert not repo.git("--git-dir", str(repo.remote), "tag", "--list", "v0.2.0")
