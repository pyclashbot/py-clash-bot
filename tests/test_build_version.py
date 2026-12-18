"""Offline tests for build-version derivation."""

from __future__ import annotations

import pytest

from scripts.build_version import resolve_version, write_version_file


def test_explicit_target_version_is_unchanged():
    assert resolve_version("v3.4.0rc2", "ca4becf8") == "v3.4.0rc2"


def test_sha_derives_dev_version_and_truncates_full_sha():
    assert resolve_version(None, "ca4becf8") == "v0.0.0+gca4becf8"
    full_sha = "CA4BECF8" + "0" * 32
    assert resolve_version(None, full_sha) == "v0.0.0+gca4becf8"


def test_no_target_or_sha_falls_back():
    assert resolve_version(None, None) == "v0.0.0"


@pytest.mark.parametrize("sha", ["abc", "not-a-sha", "ca4becf8g", "0" * 41])
def test_bad_sha_is_rejected(sha):
    with pytest.raises(ValueError, match="SHA"):
        resolve_version(None, sha)


def test_write_version_file_writes_exact_version(tmp_path):
    path = write_version_file(tmp_path, "v0.0.0+gca4becf8")
    assert path == tmp_path / "pyclashbot" / "__version__"
    assert path.read_text(encoding="utf-8") == "v0.0.0+gca4becf8"
