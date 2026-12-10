import pytest

from sima_cli.models.licenses import download_block_reason


@pytest.mark.parametrize("spdx", ["CC-BY-4.0", "LicenseRef-OpenMDW-1.1", "Apache-2.0", "LicenseRef-Not-Yet-Known"])
def test_license_not_blocked_is_downloadable(spdx):
    assert download_block_reason({"spdx": spdx}) is None


@pytest.mark.parametrize("spdx", ["LicenseRef-OpenStereo-Academic", "LicenseRef-MagicLeap-Noncommercial-Research"])
def test_blocked_license_is_refused(spdx):
    assert download_block_reason({"spdx": spdx}) == f"The {spdx} license does not permit redistribution."


@pytest.mark.parametrize("license", [None, {}, {"spdx": ""}, {"spdx": 3}, "MIT"])
def test_unidentified_license_is_refused(license):
    assert download_block_reason(license) == "The catalog does not identify the model's license."


@pytest.mark.parametrize("spdx", ["LicenseRef-Not-Yet-Known", "LicenseRef-OpenStereo-Academic"])
def test_catalog_decision_replaces_the_built_in_list(spdx):
    assert download_block_reason({"spdx": spdx, "downloadable": True}) is None
    assert download_block_reason({"spdx": spdx, "downloadable": False}) == (
        f"The {spdx} license does not permit redistribution.")
