from typing import Any, Optional


# The licenses that artifact-browser/licenses.json in sima-neat/models marks "downloadable": false.
# sima-cli allows every other license, so a license the Model Browser adds needs no sima-cli release.
# Remove this module once the registry catalog carries the download decision (sima-neat/models#1186).
_BLOCKED_LICENSES = frozenset({
    "LicenseRef-MagicLeap-Noncommercial-Research",
    "LicenseRef-OpenStereo-Academic",
})


def download_block_reason(license: Any) -> Optional[str]:
    spdx = license.get("spdx") if isinstance(license, dict) else None
    if not isinstance(spdx, str) or not spdx:
        return "The catalog does not identify the model's license."
    if spdx in _BLOCKED_LICENSES:
        return f"The {spdx} license does not permit redistribution."
    return None
