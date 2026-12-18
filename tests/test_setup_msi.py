"""Offline tests for MSI ProductVersion mapping."""

from __future__ import annotations

import pytest
from packaging.version import Version

from scripts.setup_msi import msi_product_version


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("v3.4.0", "3.4.0"),
        ("v3.4.0rc2", "3.4.0"),
        ("v0.0.0", "0.0.0"),
    ],
)
def test_tagged_version_maps_to_base_version(version, expected):
    assert msi_product_version(version) == Version(version).base_version == expected


@pytest.mark.parametrize("version", ["v0.0.0+gca4becf8", "v0.0.0+gabcdef123456", "v0.0.0+000000ffffff"])
def test_dev_version_maps_deterministically_within_msi_limits(version):
    mapped = msi_product_version(version)
    assert mapped == msi_product_version(version)
    major, minor, build = (int(part) for part in mapped.split("."))
    assert 0 <= major <= 255
    assert 0 <= minor <= 255
    assert 0 <= build <= 65535
    # cx_Freeze bdist_msi applies Version(product_version).base_version; it is a no-op here.
    assert Version(mapped).base_version == mapped


def test_dev_mapping_uses_first_six_hex_digits():
    # Only 24 bits fit in 0.minor.build; SHAs sharing a 6-hex prefix share a ProductVersion.
    assert msi_product_version("v0.0.0+gca4becf8") == "0.202.19436"
    assert msi_product_version("v0.0.0+gca4becff") == "0.202.19436"
