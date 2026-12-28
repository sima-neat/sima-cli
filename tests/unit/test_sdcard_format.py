from unittest.mock import patch

import click
import pytest

from sima_cli.storage import sdcard


@pytest.mark.parametrize("system,board,message", [
    ("Windows", False, "This command only supports Desktop Linux."),
    ("Darwin", False, "This command only supports Desktop Linux."),
    ("Linux", True, "This command does not run on the DevKit"),
])
def test_sdcard_format_refuses_non_linux_before_mkfs_lookup(system, board, message):
    with patch.object(sdcard.platform, "system", return_value=system), \
            patch.object(sdcard, "is_sima_board", return_value=board), \
            patch.object(sdcard, "find_mkfs_ext4", return_value=None) as find_mkfs, \
            patch.object(sdcard, "list_removable_devices") as list_devices:
        with pytest.raises(click.ClickException, match=message):
            sdcard.sdcard_format()

    find_mkfs.assert_not_called()
    list_devices.assert_not_called()
