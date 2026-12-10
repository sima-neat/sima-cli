from typing import Any, Optional


# The licenses sima-neat/models marks "downloadable": false in artifact-browser/licenses.json.
# Used only for a catalog whose licenses carry no `downloadable`, which Models published before it added the field.
# Remove this list once no branch has such a catalog.
_BLOCKED_LICENSES = frozenset({
    "LicenseRef-MagicLeap-Noncommercial-Research",
    "LicenseRef-OpenStereo-Academic",
})


def download_block_reason(license: Any) -> Optional[str]:
    spdx = license.get("spdx") if isinstance(license, dict) else None
    if not isinstance(spdx, str) or not spdx:
        return "The catalog does not identify the model's license."
    if not license.get("downloadable", spdx not in _BLOCKED_LICENSES):
        return f"The {spdx} license does not permit redistribution."
    return None
