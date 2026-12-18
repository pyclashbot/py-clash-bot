"""Offline tests for build-version derivation and MSI version mapping."""

from __future__ import annotations

import re
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace

import pytest
from packaging.version import Version

from scripts.build_version import (
    DEFAULT_VERSION,
    detect_version,
    git_short_sha,
    main,
    msi_product_version,
    resolve_version,
    version_for_sha,
    write_version_file,
)

SHA = "ca4becf8"


def _runner(
    returncode: int = 0,
    stdout: str = "",
    exc: Exception | None = None,
    root: Path | None = None,
):
    def run(args, *, timeout):
        assert args[:2] == ["git", "-C"]
        assert args[3:6] == ["rev-parse", "--short=8", "HEAD"]
        if root is not None:
            assert args[2] == str(root)
        assert timeout > 0
        if exc is not None:
            raise exc
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    return run


def test_git_short_sha_queries_the_requested_root():
    root = Path("/some/repo")
    assert git_short_sha(root, _runner(stdout="ca4becf8\n", root=root)) == "ca4becf8"


def test_dev_version_includes_short_sha():
    assert version_for_sha(SHA) == f"v0.0.0+g{SHA}"


@pytest.mark.parametrize("sha", [None, "", "123", "not-a-sha!"])
def test_missing_or_invalid_sha_falls_back(sha):
    assert version_for_sha(sha) == DEFAULT_VERSION


def test_explicit_target_version_is_unchanged():
    assert resolve_version("v3.4.0rc2", sha=SHA) == "v3.4.0rc2"
    assert (
        detect_version(
            Path("/does/not/exist"),
            "v3.4.0rc2",
            _runner(exc=AssertionError("git must not be called for an explicit version")),
        )
        == "v3.4.0rc2"
    )


def test_detect_version_uses_git_short_sha(tmp_path):
    runner = _runner(stdout="ca4becf8\n", root=tmp_path)
    assert detect_version(tmp_path, runner=runner) == "v0.0.0+gca4becf8"


def test_detect_version_falls_back_outside_git(tmp_path):
    assert detect_version(tmp_path, runner=_runner(returncode=128, stdout="")) == "v0.0.0"


@pytest.mark.parametrize("exc", [FileNotFoundError("git"), TimeoutExpired(["git"], 10)])
def test_git_short_sha_returns_none_on_runner_failure(exc):
    assert git_short_sha(Path("."), _runner(exc=exc)) is None


def test_git_short_sha_rejects_non_sha_output():
    assert git_short_sha(Path("."), _runner(stdout="fatal: nope\n")) is None


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("v3.4.0", "3.4.0"),
        ("v3.4.0rc2", "3.4.0"),
        ("v0.0.0", "0.0.0"),
    ],
)
def test_msi_product_version_matches_previous_tagged_behaviour(version, expected):
    # cx_Freeze bdist_msi does Version(product_version).base_version.
    assert msi_product_version(version) == Version(version).base_version == expected


def test_msi_product_version_maps_sha_to_valid_numeric_version():
    version = version_for_sha(SHA)
    msi_version = msi_product_version(version)

    assert msi_version == "0.202.19436"
    assert re.fullmatch(r"\d+\.\d+\.\d+", msi_version)
    major, minor, build = (int(part) for part in msi_version.split("."))
    assert 0 <= major <= 255
    assert 0 <= minor <= 255
    assert 0 <= build <= 65535
    # cx_Freeze finalize_options applies Version(...).base_version; it must be a no-op.
    assert Version(msi_version).base_version == msi_version


@pytest.mark.parametrize("sha", ["000000000000", "ffffff000000", "abcdef123456", "1234567890ab"])
def test_msi_product_version_stays_inside_msi_field_limits(sha):
    msi_version = msi_product_version(version_for_sha(sha))
    major, minor, build = (int(part) for part in msi_version.split("."))
    assert 0 <= major <= 255
    assert 0 <= minor <= 255
    assert 0 <= build <= 65535
    assert Version(msi_version).base_version == msi_version


def test_msi_product_version_differs_for_different_sha_prefixes():
    assert msi_product_version(version_for_sha("ca4becf8")) != msi_product_version(version_for_sha("ca4bed00"))
    assert msi_product_version(version_for_sha("abcdef12")) != msi_product_version(version_for_sha("12345678"))


def test_write_version_file_writes_exact_version(tmp_path):
    path = write_version_file(tmp_path, "v0.0.0+gca4becf8")
    assert path == tmp_path / "pyclashbot" / "__version__"
    assert path.read_text(encoding="utf-8") == "v0.0.0+gca4becf8"


def test_cli_prints_app_and_msi_versions(capsys):
    assert main(["--target-version", "v3.4.0rc2"]) == 0
    assert capsys.readouterr().out.strip() == "v3.4.0rc2"

    assert main(["--target-version", "v3.4.0rc2", "--msi"]) == 0
    assert capsys.readouterr().out.strip() == "3.4.0"

    assert main(["--target-version", f"v0.0.0+g{SHA}", "--github-env"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"version=v0.0.0+g{SHA}",
        "sha=",
        "msi_version=0.202.19436",
    ]
