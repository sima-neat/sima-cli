import json
import os
import re
import shlex
import subprocess
from io import StringIO
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner
from rich.console import Console

from sima_cli.cli import main
from sima_cli.update import swu, swu_artifacts
from sima_cli.update.ab_state import parse_state, render_state

STATE = '''medium : /dev/mmcblk0
active slot : A
active version : 3.0.0_old
active os : eLxr 12
fallback slot : B
fallback version : 3.0.0_previous
fallback os : eLxr 12
running slot: A
  control block: valid A, valid B, upgrade_available: no, next-boot: A
normal boot
'''


def test_parse_state_keeps_running_next_boot_and_unknown_distinct():
    state = parse_state(STATE.replace('next-boot: A', 'next-boot: B').replace('upgrade_available: no', 'upgrade_available: yes'))
    assert state['running slot'] == 'A'
    assert state['next-boot'] == 'B'
    assert state['upgrade_available'] == 'yes'
    assert state['validity A'] == 'valid'
    assert parse_state('unexpected')['running slot'] == 'unknown'
    assert parse_state('unexpected')['upgrade_available'] == 'unknown'
    assert parse_state('rollback boot')['rollback'] == 'rollback'


ROLLBACK_STATE = '''medium             : /dev/mmcblk0
active slot        : B
active version     : 3.0.0_develop_B1768
active os          : eLxr 26.04.02
fallback slot      : A
fallback state     : invalid (retired by a rollback)
running slot       : B
next-boot slot (CB): B
slots valid        : B
upgrade_available  : no
rolled back        : yes (active slot is a rollback fallback)
boot mode          : normal boot
'''


def test_explicit_rollback_wins_over_normal_boot_mode():
    state = parse_state(ROLLBACK_STATE)
    assert state['rollback'] == 'rollback'
    assert state['rolled_back'] == 'yes'
    assert state['boot mode'] == 'normal boot'


def test_slot_table_colors_running_green_and_fallback_yellow():
    state = parse_state(STATE)
    state['bootcount'] = '0'
    with patch('rich.console.Console.print') as output:
        render_state(state)
    table = output.call_args_list[0].args[0]
    assert str(table.rows[0].style) == 'green'
    assert str(table.rows[1].style) == 'yellow'


def test_boot_state_panel_fits_its_content():
    state = parse_state(STATE)
    state['bootcount'] = '0'
    with patch('rich.console.Console.print') as output:
        render_state(state)
    panel = next(call.args[0] for call in output.call_args_list
                 if getattr(call.args[0], 'title', None) == 'Boot state')
    assert panel.expand is True
    assert panel.width == 72
    assert panel.renderable.columns[1].justify == 'right'


def test_rollback_inspection_after_restart_describes_full_recovery():
    state = parse_state(ROLLBACK_STATE)
    state['bootcount'] = '0'
    stream = StringIO()
    with patch('sima_cli.update.ab_state.Console', return_value=Console(file=stream, width=80)):
        render_state(state)
    output = stream.getvalue()
    assert 'Boot mode' in output and 'normal boot' in output
    assert 'Rolled back' in output and 'yes' in output
    assert 'Rollback detected' in output
    assert 'Slot A was retired' in output
    assert 'signed full-system update' in output
    assert 'Restart the board' not in output
    assert 'upgrade-flag clr' not in output
    assert 'cannot accept an OTA update' not in output


def test_inspect_never_checks_for_self_update_or_installs():
    with patch('sima_cli.cli.check_for_update') as update, patch('sima_cli.cli.check_artifactory_reachability') as reach, \
            patch('sima_cli.cli.handle_update', return_value=True) as handle:
        result = CliRunner().invoke(main, ['-i', 'update', '--ip', '192.0.2.1', '--inspect'])
    assert result.exit_code == 0, result.output
    update.assert_not_called()
    reach.assert_not_called()
    assert handle.call_args.kwargs['inspect'] is True


@pytest.mark.parametrize('args', [['--reboot'], ['-v', '3.0'], ['--dryrun'], ['--force'], ['--troot_only']])
def test_inspection_rejects_update_options(args):
    with patch('sima_cli.cli.handle_update') as handle:
        result = CliRunner().invoke(main, ['update', '--inspect'] + args)
    assert result.exit_code != 0
    handle.assert_not_called()


@pytest.mark.parametrize('version,modern', [('2.1.3', False), ('3.0.0_daily_B1', True), ('10.0.0', True)])
def test_remote_dispatch_uses_running_board_version(version, modern):
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', version, '', False, 'elxr')), \
            patch.object(swu, 'update_system') as install:
        assert swu.handle_update(None, ip='192.0.2.1') is modern
        assert install.called is modern


@pytest.mark.parametrize('version,expected', [
    ('3.0.1.9_pib_B0', (3, 0, 1)),
    ('"3.0.1.9_pib_B0"', (3, 0, 1)),
    ('3.0.1.9', (3, 0, 1)),
    ('3.0.0_daily_B1', (3, 0, 0)),
    ('2.1.3.9_pib_B0', (2, 1, 3)),
    ('3.0.1.9.2_pib_B0', None),
    ('3.0.1.bad_pib_B0', None),
])
def test_running_image_release_allows_one_numeric_pib_revision(version, expected):
    assert swu_artifacts.release_tuple(version, image_revision=True) == expected


def test_pib_revision_does_not_change_artifact_release_selection():
    assert swu_artifacts.release_tuple('3.0.1.9_pib_B0') is None


@pytest.mark.parametrize('ip', [None, '192.0.2.1'])
def test_pib_image_update_reaches_full_system_updater(ip):
    info_source = ('sima_cli.update.remote.get_remote_board_info' if ip
                   else 'sima_cli.update.local.get_local_board_info')
    with patch(info_source, return_value=('modalix', '3.0.1.9_pib_B0', '', False, 'elxr')), \
            patch.object(swu, 'update_system') as install:
        assert swu.handle_update(None, ip=ip, local_elxr=not ip) is True
    install.assert_called_once_with(
        None, 'modalix', ip=ip, passwd='edgeai', internal=False,
        auto_confirm=False, dryrun=False, reboot=False, signing_cert=None,
        allow_external_fallback=False, verbose=False, secure=False)


def test_secure_update_option_reaches_installer():
    with patch('sima_cli.cli.check_for_update', return_value=False), \
            patch('sima_cli.cli.is_devkit_running_elxr', return_value=False), \
            patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', '3.0.0', '', False, 'elxr')), \
            patch.object(swu, 'update_system') as install:
        result = CliRunner().invoke(main, ['update', '--ip', '192.0.2.1', '--secure', '-v', '3.0'])
    assert result.exit_code == 0, result.output
    assert install.call_args.kwargs['secure'] is True


@pytest.mark.parametrize('args', [['--swap'], ['--inspect'], ['--reset-overlay'], ['--spi-flash']])
def test_secure_rejected_without_installation(args):
    with patch('sima_cli.cli.handle_update') as handle, patch('sima_cli.cli.check_for_update', return_value=False):
        result = CliRunner().invoke(main, ['update', '--secure'] + args)
    assert result.exit_code != 0
    handle.assert_not_called()


def test_legacy_board_rejects_secure():
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', '2.1.3', '', False, 'elxr')), \
            patch.object(swu, 'update_system') as install:
        with pytest.raises(click.ClickException, match='does not support'):
            swu.handle_update(None, ip='192.0.2.1', secure=True)
    install.assert_not_called()


@pytest.mark.parametrize('ip', [None, '192.0.2.1'])
def test_pib_image_inspection_reaches_ab_tools(ip):
    info_source = ('sima_cli.update.remote.get_remote_board_info' if ip
                   else 'sima_cli.update.local.get_local_board_info')
    state = parse_state(STATE)
    with patch(info_source, return_value=('modalix', '3.0.1.9_pib_B0', '', False, 'elxr')), \
            patch.object(swu, 'Target') as target, \
            patch.object(swu, 'inspect_target', return_value=state) as inspect, \
            patch.object(swu, 'inspect_overlay') as overlay, \
            patch.object(swu, 'update_system') as install:
        assert swu.handle_update(None, ip=ip, inspect=True) is True
    inspect.assert_called_once_with(target.return_value)
    overlay.assert_called_once_with(target.return_value, state=state, details=False)
    target.return_value.close.assert_called_once_with()
    install.assert_not_called()


def test_legacy_pib_image_still_rejects_ab_inspection():
    with patch('sima_cli.update.local.get_local_board_info',
               return_value=('modalix', '2.1.3.9_pib_B0', '', False, 'elxr')), \
            patch.object(swu, 'Target') as target:
        with pytest.raises(click.ClickException, match='eLxr 3.0'):
            swu.handle_update(None, inspect=True)
    target.assert_not_called()


@pytest.mark.parametrize('option', ['troot_only'])
def test_partial_or_unsigned_option_rejected(option):
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', '3.0.0', '', False, 'elxr')), \
            patch.object(swu, 'update_system') as install:
        with pytest.raises(click.ClickException):
            swu.handle_update('3.0', ip='192.0.2.1', **{option: True})
        install.assert_not_called()


def test_legacy_to_ab_migration_is_not_sent_to_ota():
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', '2.1.3', '', False, 'elxr')):
        with pytest.raises(click.ClickException, match='convert-2-1-3-to-3-0-0'):
            swu.handle_update('3.0', ip='192.0.2.1')


def test_internal_swu_query_filters_and_sorts_real_artifacts():
    def item(version, created):
        return {'path': f'elxr/bsp/modalix/{version}/artifacts/palette', 'name': 'elxr-palette-modalix-3.0.0-agate-arm64.swu', 'created': created}
    with patch.object(swu_artifacts.requests, 'Session') as session, patch.object(swu_artifacts, 'get_auth_token', return_value='test'):
        session.return_value.post.return_value.json.return_value = {'results': [
            item('3.0.0_custom_B9', None), item('3.0.0_daily_B10', '2026-09-09T01:00:00-07:00'),
            item('3.0.0_daily_B11', '2026-09-09T09:00:00Z'), item('3.1.0_B1', None), item('13.0.0_B1', None),
        ]}
        builds = swu_artifacts.internal_bundles('modalix', '3.0')
        assert [b['version'] for b in builds] == ['3.0.0_daily_B11', '3.0.0_daily_B10', '3.0.0_custom_B9']
        assert builds[0]['url'].endswith('-agate-arm64.swu')
        query = session.return_value.post.call_args.kwargs['data']
        assert '"$match": "elxr-palette-modalix-*.swu"' in query


@pytest.mark.parametrize('requested', [None, '3.0'])
def test_internal_picker_preserves_full_build_and_timestamp(requested):
    builds = [{'version': '3.0.0_daily_B11', 'created': swu_artifacts._created('2026-09-09T09:00:00Z'), 'url': 'https://example/B11.swu'},
              {'version': '3.0.0_custom_B9', 'created': None, 'url': 'https://example/B9.swu'}]
    with patch.object(swu_artifacts, 'internal_bundles', return_value=builds), patch('InquirerPy.inquirer.fuzzy') as picker:
        picker.return_value.execute.return_value = builds[0]['url']
        assert swu_artifacts.resolve_bundle(requested, 'modalix', True) == builds[0]['url']
        choices = picker.call_args.kwargs['choices']
        assert '2026-09-09 09:00:00 UTC' in choices[0]['name']
        assert 'unknown' in choices[1]['name']


def test_no_matching_swu_is_failure():
    with patch.object(swu_artifacts, 'internal_bundles', return_value=[]):
        with pytest.raises(click.ClickException, match='No matching'):
            swu_artifacts.resolve_bundle('3.0', 'modalix', True)


@pytest.mark.parametrize('requested', ['3.0', '3.0.0'])
def test_external_release_uses_portal_swu_path(requested):
    with patch.object(swu_artifacts, '_portal_session') as session:
        source = swu_artifacts.resolve_bundle(requested, 'modalix')
    assert source == ('https://docs.sima.ai/pkg_downloads/SDK3.0.0/devkit/modalix/elxr/'
                      'elxr-palette-modalix-3.0.0-agate-arm64.swu')
    assert source.version == '3.0.0'
    session.assert_not_called()


@pytest.mark.parametrize('requested', ['qa', 'latest', '3.0.0_daily_B11', '../3.0.0'])
def test_external_release_requires_explicit_release(requested):
    with pytest.raises(click.ClickException, match='Specify an official release'):
        swu_artifacts.resolve_bundle(requested, 'modalix')


def test_external_release_size_uses_portal_login():
    with patch.object(swu_artifacts, '_portal_session') as login:
        response = login.return_value.head.return_value
        response.headers = {'Content-Length': '1234'}
        source = swu_artifacts.resolve_bundle('3.0.0', 'modalix')
        assert swu_artifacts.bundle_size(source) == 1234
    login.assert_called_once_with()
    login.return_value.head.assert_called_once_with(source, headers={}, timeout=30)


def test_installer_uses_signed_full_collection_and_progress_without_reboot():
    script = swu.install_script('/data/test/bundle.swu', '/etc/swupdate/public.pem')
    assert 'swupdate-progress -w &' in script
    assert '-e update,full' in script and '|| ca=/etc/swupdate/public.pem\n' in script
    assert 'simaai-ota' not in script and 'full-flash' not in script
    assert 'reboot' not in script
    assert script.index('swupdate-progress -w') < script.index('swupdate -v')


def test_installer_does_not_schedule_reboot_before_post_install_inspection():
    script = swu.install_script('/data/test/bundle.swu', '/etc/swupdate/public.pem')
    assert "nohup sh -c 'sleep 3; /sbin/reboot'" not in script


def test_clean_overlay_installer_sets_platform_environment():
    script = swu.install_script('/data/test/bundle.swu', '/etc/swupdate/public.pem',
                                clean_overlay=True)
    assert script.splitlines()[-1].endswith(
        '| SWUPDATE_CLEAN_OVERLAY=1 swupdate -v -i /dev/stdin -k "$ca" -e update,full')


@pytest.mark.parametrize('secure', [False, True])
def test_secure_installer_sets_platform_environment(secure):
    script = swu.install_script('/data/test/bundle.swu', '/etc/swupdate/public.pem', secure=secure)
    assert ('SWUPDATE_SECURE=1 swupdate -v ' in script) is secure


def _newc_member(name, data=b''):
    name_bytes = name.encode() + b'\0'
    fields = [0, 0o100644, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name_bytes), 0]
    header = b'070701' + b''.join(('%08x' % value).encode() for value in fields)
    result = header + name_bytes
    result += b'\0' * (-len(result) % 4)
    result += data
    result += b'\0' * (-len(data) % 4)
    return result


def test_bundle_overlay_cleanup_support_requires_platform_contract(tmp_path):
    supported = tmp_path / 'supported.swu'
    supported.write_bytes(
        _newc_member('update_modalix.sh', b'test "$SWUPDATE_CLEAN_OVERLAY" = 1') +
        _newc_member('TRAILER!!!'))
    unsupported = tmp_path / 'unsupported.swu'
    unsupported.write_bytes(
        _newc_member('update_modalix.sh', b'echo ordinary update') +
        _newc_member('TRAILER!!!'))
    assert swu.bundle_supports_overlay_cleanup(supported)
    assert not swu.bundle_supports_overlay_cleanup(unsupported)
    assert not swu.bundle_supports_overlay_cleanup(supported, b'SWUPDATE_SECURE')


@pytest.mark.parametrize('script,installed', [
    (b'secure=${SWUPDATE_SECURE:-0}', True), (b'echo ordinary update', False)])
def test_secure_update_requires_bundle_support(tmp_path, script, installed):
    contents = _newc_member('update_modalix.sh', script) + _newc_member('TRAILER!!!')
    target = run_install(tmp_path, secure=True, contents=contents,
                         raises=None if installed else 'does not support --secure')
    assert target.transfer.called is installed
    assert any('SWUPDATE_SECURE=1 swupdate ' in call.args[0]
               for call in target.run.call_args_list) is installed


def test_preserve_overlay_info_writes_verified_inventory(tmp_path):
    transferred = {}
    target = MagicMock()

    def transfer(local, remote, move=False):
        transferred[remote] = open(local, encoding='utf-8').read()

    target.transfer.side_effect = transfer
    report = {
        'package_builds': {'image': '1454', 'metadata': '1369'},
        'packages': {'requested': ['git:arm64 1:2.47', 'jq:arm64 1.7']},
        'entries': [
            {'path': '/opt/kerrigan/file', 'category': 'local software candidates'},
            {'path': '/usr/local/aws-cli/file', 'category': 'local software candidates'},
        ],
    }
    with patch.object(swu.time, 'strftime', return_value='20260916T120000Z'), \
            patch.object(swu.time, 'time_ns', return_value=123456789):
        destination, requested, roots = swu.preserve_overlay_info(
            target, report, {'running slot': 'B', 'raw': 'do not persist'}, 'bundle.swu')
    assert destination == ('/data/.overlay-backup/'
                           '20260916T120000Z-image-B1454-metadata-B1369-123456789')
    manifest = json.loads(transferred[destination + '/manifest.json'])
    assert manifest['contains_file_contents'] is False
    assert manifest['boot_state'] == {'running slot': 'B'}
    assert requested == ['git', 'jq']
    assert roots == ['/opt/kerrigan', '/usr/local/aws-cli']
    assert 'inventory metadata only' in transferred[destination + '/AFTER-REBOOT.txt']
    assert any('sha256sum -c SHA256SUMS' in call.args[0]
               for call in target.run.call_args_list)


def test_preserve_overlay_info_redacts_bundle_url_credentials(tmp_path):
    transferred = {}
    target = MagicMock()

    def transfer(local, remote, move=False):
        transferred[remote] = open(local, encoding='utf-8').read()

    target.transfer.side_effect = transfer
    with patch.object(swu.time, 'strftime', return_value='20260916T120000Z'), \
            patch.object(swu.time, 'time_ns', return_value=123456789):
        destination, _, _ = swu.preserve_overlay_info(
            target, {'package_builds': {}, 'packages': {}, 'entries': []}, {},
            'https://user:password@example.test/build/bundle.swu?token=secret#fragment')
    manifest = json.loads(transferred[destination + '/manifest.json'])
    assert manifest['selected_bundle'] == 'https://example.test/build/bundle.swu'
    assert 'password' not in transferred[destination + '/manifest.json']
    assert 'secret' not in transferred[destination + '/manifest.json']


def test_yes_auto_selects_remote_clean_overlay_update(tmp_path):
    report = {
        'package_builds': {'image': '1454', 'metadata': '1369'},
        'packages': {'changed': ['base:arm64 1454 -> 1369']}, 'entries': [],
    }
    backup = ('/data/.overlay-backup/test', ['git'], ['/opt/kerrigan'])
    with patch.object(swu, 'inspect_overlay', return_value=report), \
            patch.object(swu.click, 'confirm') as confirm, \
            patch.object(swu, 'bundle_supports_overlay_cleanup', return_value=True) as supported, \
            patch.object(swu, 'preserve_overlay_info', return_value=backup) as preserve, \
            patch.object(swu, 'print_overlay_recovery_guidance') as guidance:
        target = run_install(tmp_path)
    confirm.assert_not_called()
    supported.assert_called_once()
    preserve.assert_called_once()
    assert preserve.call_args.args[0] is target
    guidance.assert_called_once_with(*backup)
    assert any('SWUPDATE_CLEAN_OVERLAY=1 swupdate ' in call.args[0]
               for call in target.run.call_args_list)


def test_matching_selected_build_keeps_overlay_package_state(tmp_path):
    report = {
        'package_builds': {'image': '1454', 'metadata': '1454'},
        'packages': {'additional': ['git:arm64 1']}, 'entries': [],
    }
    with patch.object(swu, 'inspect_overlay', return_value=report), \
            patch.object(swu, 'preserve_overlay_info') as preserve:
        target = run_install(tmp_path, auto_confirm=True,
                             source_version='3.0.0_daily_develop_B1454')
    preserve.assert_not_called()
    assert not any('SWUPDATE_CLEAN_OVERLAY=1' in call.args[0]
                   for call in target.run.call_args_list)


def test_same_release_different_image_flavor_resets_overlay(tmp_path):
    report = {
        'package_builds': {'image': '3.0.0', 'metadata': '3.0.0'},
        'package_flavors': {'image': 'securepalette', 'metadata': 'securepalette'},
        'entries': [{'path': '/var/lib/dpkg/status'}],
    }
    backup = ('/data/.overlay-backup/test', [], [])
    with patch.object(swu, 'inspect_overlay', return_value=report), \
            patch.object(swu, 'bundle_supports_overlay_cleanup', return_value=True), \
            patch.object(swu, 'preserve_overlay_info', return_value=backup) as preserve, \
            patch.object(swu, 'print_overlay_recovery_guidance'):
        target = run_install(tmp_path, source_version='3.0.0',
                             source_name='elxr-palette-modalix-3.0.0-agate-arm64.swu')
    preserve.assert_called_once()
    assert any('SWUPDATE_CLEAN_OVERLAY=1 swupdate ' in call.args[0]
               for call in target.run.call_args_list)


def test_same_release_same_flavor_keeps_overlay():
    report = {'package_builds': {'image': '3.0.0', 'metadata': '3.0.0'},
              'package_flavors': {'image': 'securepalette', 'metadata': 'securepalette'},
              'entries': [{'path': '/var/lib/dpkg/status'}]}
    source = swu_artifacts.BundleSource(
        'https://example.test/elxr-securepalette-modalix-3.0.0-arm64.swu', '3.0.0')
    assert swu._overlay_reset_reason(report, source) is None


def test_new_selected_build_resets_overlay_package_state(tmp_path):
    report = {
        'package_builds': {'image': '1454', 'metadata': '1454'},
        'packages': {'additional': ['git:arm64 1']}, 'entries': [],
    }
    backup = ('/data/.overlay-backup/test', ['git'], [])
    with patch.object(swu, 'inspect_overlay', return_value=report), \
            patch.object(swu, 'bundle_supports_overlay_cleanup', return_value=True), \
            patch.object(swu, 'preserve_overlay_info', return_value=backup) as preserve, \
            patch.object(swu, 'print_overlay_recovery_guidance'):
        target = run_install(tmp_path, auto_confirm=True,
                             source_version='3.0.0_daily_develop_B1455')
    preserve.assert_called_once()
    assert any('SWUPDATE_CLEAN_OVERLAY=1' in call.args[0]
               for call in target.run.call_args_list)


def test_new_selected_build_prompts_for_overlay_reset(tmp_path):
    report = {
        'package_builds': {'image': '1454', 'metadata': '1454'},
        'packages': {'additional': ['git:arm64 1']}, 'entries': [],
    }
    with patch.object(swu, 'inspect_overlay', return_value=report), \
            patch.object(swu.click, 'confirm', return_value=False) as confirm:
        run_install(tmp_path, auto_confirm=False,
                    source_version='3.0.0_daily_develop_B1455')
    reset_prompt = confirm.call_args_list[0].args[0]
    assert reset_prompt == 'Reset OverlayFS and continue?'
    assert confirm.call_args_list[0].kwargs['default'] is True


def test_overlay_reset_panel_is_compact():
    with patch('rich.console.Console.print') as output:
        swu._print_overlay_reset_panel(
            'The selected image is B1455, but the overlay package metadata is B1454.')
    panel = output.call_args.args[0]
    assert panel.title == 'Overlay reset required'
    assert panel.expand is True
    assert panel.width == 72
    assert 'After the upgrade, reinstall the packages and software' in str(panel.renderable)


def test_declining_mismatch_reset_keeps_normal_update(tmp_path):
    report = {
        'package_builds': {'image': '1454', 'metadata': '1369'},
        'packages': {'changed': ['base:arm64 1454 -> 1369']}, 'entries': [],
    }
    with patch.object(swu, 'inspect_overlay', return_value=report), \
            patch.object(swu.click, 'confirm', return_value=False), \
            patch.object(swu, 'preserve_overlay_info') as preserve:
        target = run_install(tmp_path, auto_confirm=False)
    preserve.assert_not_called()
    assert not any('SWUPDATE_CLEAN_OVERLAY=1' in call.args[0]
                   for call in target.run.call_args_list)


def test_clean_reset_rejects_unsupported_bundle_before_backup(tmp_path):
    report = {
        'package_builds': {'image': '1454', 'metadata': '1369'},
        'packages': {'changed': ['base:arm64 1454 -> 1369']}, 'entries': [],
    }
    with patch.object(swu, 'inspect_overlay', return_value=report), \
            patch.object(swu.click, 'confirm', return_value=True), \
            patch.object(swu, 'bundle_supports_overlay_cleanup', return_value=False), \
            patch.object(swu, 'preserve_overlay_info') as preserve:
        with pytest.raises(click.ClickException, match='does not support'):
            run_install(tmp_path, auto_confirm=False)
    preserve.assert_not_called()


def run_install(tmp_path, *, fail=False, dryrun=False, root='/data', ip='192.0.2.1',
                key_directory=None, auto_confirm=True, source_version=None, reboot=False,
                source_name='bundle.swu', before_state=STATE, after_state=None,
                secure=False, contents=b'signed bundle fixture', raises=None):
    bundle = tmp_path / source_name
    bundle.write_bytes(contents)
    source = (swu_artifacts.BundleSource(str(bundle), source_version)
              if source_version else str(bundle))
    target = MagicMock()
    lifecycle = []
    def run(script, **kwargs):
        if 'MemAvailable:' in script:
            return 'tmpfs\n6291456 8388608'
        if 'swupdate -v' in script and fail:
            raise click.ClickException('install failed')
        if 'swupdate -v' in script:
            lifecycle.append('install')
        if 'mktemp' in script:
            return root + '/sima-cli-update.ABC12345'
        if 'df -Pk' in script:
            return '999999999'
        if "nohup sh -c 'sleep 3; /sbin/reboot'" in script:
            lifecycle.append('reboot')
        return ''
    target.run.side_effect = run
    target.lifecycle = lifecycle
    def inspect(*args, **kwargs):
        lifecycle.append('inspect')
        return parse_state(after_state or STATE.replace('next-boot: A', 'next-boot: B')
                           .replace('upgrade_available: no', 'upgrade_available: yes'))
    with patch.object(swu, 'Target', return_value=target), patch.object(swu, 'preflight', return_value=parse_state(before_state)), \
            patch.object(swu, 'resolve_bundle', return_value=source) as resolve, patch.object(swu, 'inspect_target', side_effect=inspect), \
            patch.object(swu, '_select_staging_root', return_value=root), \
            patch.object(swu, 'prepare_key', return_value=(key_directory + '/public.pem' if key_directory else '/tmp/test-signing-cert.pem', key_directory)), \
            patch.object(swu.tempfile, 'TemporaryDirectory') as cache, \
            patch.object(swu, '_reboot_and_verify') as reboot_verify:
        cache.return_value.__enter__.return_value = str(tmp_path)
        if fail:
            with pytest.raises(click.ClickException, match='install failed'):
                swu.update_system('3.0', 'modalix', ip=ip, auto_confirm=auto_confirm, reboot=True)
            reboot_verify.assert_not_called()
        elif raises:
            with pytest.raises(click.ClickException, match=raises):
                swu.update_system('3.0', 'modalix', ip=ip, auto_confirm=auto_confirm, secure=secure)
        else:
            swu.update_system('3.0', 'modalix', ip=ip, auto_confirm=auto_confirm,
                              dryrun=dryrun, reboot=reboot, secure=secure)
    assert resolve.call_args.kwargs["auto_confirm"] is auto_confirm
    return target


def test_remote_install_stages_under_data_and_checks_transfer(tmp_path):
    target = run_install(tmp_path)
    assert target.transfer.call_args.args[1] == '/data/sima-cli-update.ABC12345/bundle.swu'
    assert any('-e update,full' in c.args[0] for c in target.run.call_args_list)
    assert any('rm -rf' in c.args[0] for c in target.run.call_args_list)


def test_remote_reboot_is_handed_off_after_post_install_inspection(tmp_path):
    target = run_install(tmp_path, ip='192.0.2.1', reboot=True)
    installer = next(call.args[0] for call in target.run.call_args_list if 'swupdate -v' in call.args[0])
    reboot = next(call.args[0] for call in target.run.call_args_list
                  if "nohup sh -c 'sleep 3; /sbin/reboot'" in call.args[0])
    target.transfer.assert_called_once()
    assert "nohup sh -c 'sleep 3; /sbin/reboot'" not in installer
    assert "nohup sh -c 'sleep 3; /sbin/reboot'" in reboot
    assert target.lifecycle == ['install', 'inspect', 'reboot']


def test_failed_installer_retains_staging_and_never_reboots(tmp_path):
    target = run_install(tmp_path, fail=True)
    assert not any(c.args[0].startswith('rm -rf') for c in target.run.call_args_list)


def test_dryrun_does_not_transfer_or_install(tmp_path):
    target = run_install(tmp_path, dryrun=True)
    target.transfer.assert_not_called()
    assert not any('mktemp' in c.args[0] or '-e update,full' in c.args[0] for c in target.run.call_args_list)


def test_pending_upgrade_preflight_stops_install():
    with patch.object(swu, 'inspect_target', return_value=parse_state(STATE.replace('upgrade_available: no', 'upgrade_available: yes'))):
        with pytest.raises(click.ClickException, match='pending'):
            swu.preflight(MagicMock(), '/tmp/test-signing-cert.pem')


def test_progress_uses_real_artifact_percentage():
    with patch.object(swu, 'Progress') as progress:
        with swu.InstallProgress() as display:
            display('[ ==== ] 2 of 4 37% (rootfs.ext4.gz), dwl 0% of 0 bytes')
        kwargs = progress.return_value.update.call_args.kwargs
        assert kwargs['completed'] == 37
        assert '2/4' in kwargs['description']
        assert 'rootfs.ext4.gz' in kwargs['description']


def test_low_staging_space_fails_before_install():
    target = MagicMock()
    target.run.return_value = '1'
    with pytest.raises(click.ClickException, match='Insufficient'):
        swu._check_space(target, 1000)


def test_signature_key_argument_is_shell_quoted():
    import shlex
    key = '/data/key name;touch injected.pem'
    script = swu.install_script('/data/bundle name.swu', key)
    lines = script.splitlines()
    assert shlex.split(lines[lines.index('bundle=' + shlex.quote('/data/bundle name.swu'))]) == ['bundle=/data/bundle name.swu']
    assert shlex.split(next(line for line in lines if line.startswith('[ -s "$ca" ] || ca=')))[-1] == 'ca=' + key


@pytest.fixture
def signed(tmp_path):
    """Keys ca/other, and bundle(*how) whose sw-description is signed by `openssl cms -sign <how>`."""
    # The installer runs on the board's OpenSSL 3; LibreSSL (macOS) lacks -no-CApath.
    if not subprocess.run(['openssl', 'version'], capture_output=True, text=True).stdout.startswith('OpenSSL 3'):
        pytest.skip('needs OpenSSL 3')
    for name in ('ca', 'other'):
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=' + name,
                        '-days', '1', '-keyout', tmp_path / f'{name}.key', '-out', tmp_path / f'{name}.crt'],
                       check=True, capture_output=True)
    def bundle(*how, signer='ca', desc=b'software = {};', installed=None):
        (tmp_path / 'desc').write_bytes(desc)
        subprocess.run(['openssl', 'cms', '-sign', '-binary', '-noattr', '-outform', 'DER', '-in', tmp_path / 'desc',
                        '-out', tmp_path / 'sig', '-signer', tmp_path / f'{signer}.crt',
                        '-inkey', tmp_path / f'{signer}.key', *how], check=True, capture_output=True)
        path = tmp_path / 'bundle.swu'
        path.write_bytes(_newc_member('sw-description', installed or desc)
                         + _newc_member('sw-description.sig', (tmp_path / 'sig').read_bytes())
                         + _newc_member('rootfs.ext4.gz', b'payload') + _newc_member('TRAILER!!!'))
        return path
    return bundle


def _run_installer(tmp_path, bundle, key, code=0, factory=False, override=False, recovery_state=None):
    """Run the real installer script with stand-in board tools; swupdate records its arguments and input."""
    for name, body in {
        'pgrep': 'exit 1', 'flock': 'exit 0',
        'simaai-ab-info': 'cat ' + shlex.quote(str(tmp_path / 'ab-info')),
        'simaai-trootctl': ('printf \'control block : blank/invalid -> factory (boots slot A)\\nrunning slot: A\\nnormal boot\\n\''
                           if factory else 'echo "upgrade_available: no"'),
        'swupdate-progress': f'echo "[ ==== ] 1 of 2 50% (rootfs.ext4.gz)"; touch {tmp_path}/shown; exec sleep 20',
        'swupdate': (f'echo "$@" > {tmp_path}/args; cat > {tmp_path}/fed; '
                     f'until [ -e {tmp_path}/shown ]; do sleep 0.05; done; echo "installer finished"; exit {code}'),
    }.items():
        path = tmp_path / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)
    (tmp_path / 'tmp').mkdir(exist_ok=True)
    script = swu.install_script(str(bundle), key and str(key), override=override, recovery_state=recovery_state)
    result = subprocess.run(['sh', '-c', script.replace('/run/lock/sima-cli-swupdate.lock', str(tmp_path / 'lock'))],
                            env={**os.environ, 'PATH': f'{tmp_path}:{os.environ["PATH"]}', 'TMPDIR': str(tmp_path / 'tmp')},
                            capture_output=True, text=True, timeout=10)
    assert not any((tmp_path / 'tmp').iterdir()), 'temporary directory left behind'
    return result


@pytest.mark.parametrize('factory', [False, True])
@pytest.mark.parametrize('code', [0, 23])
def test_installer_feeds_swupdate_the_verified_bundle_and_keeps_its_exit_code(tmp_path, signed, monkeypatch, code, factory):
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'absent.crt'))
    bundle = signed()
    result = _run_installer(tmp_path, bundle, tmp_path / 'ca.crt', code, factory)
    assert result.returncode == code, result.stderr
    assert 'installer finished' in result.stdout
    assert '1 of 2 50%' in result.stdout
    assert (tmp_path / 'fed').read_bytes() == bundle.read_bytes()
    assert (tmp_path / 'args').read_text() == f'-v -i /dev/stdin -k {tmp_path}/ca.crt -e update,full\n'


def test_installer_trusts_the_board_ca_unless_a_certificate_is_given(tmp_path, signed, monkeypatch):
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'ca.crt'))
    bundle = signed()
    result = _run_installer(tmp_path, bundle, tmp_path / 'other.crt')
    assert result.returncode == 0, result.stderr
    assert f'-k {tmp_path}/ca.crt ' in (tmp_path / 'args').read_text()
    result = _run_installer(tmp_path, bundle, tmp_path / 'ca.crt', override=True)
    assert result.returncode == 0, result.stderr
    (tmp_path / 'args').unlink()
    result = _run_installer(tmp_path, bundle, tmp_path / 'other.crt', override=True)
    assert result.returncode == 1 and 'does not verify against' in result.stderr
    assert not (tmp_path / 'args').exists()


def test_installer_trusts_an_intermediate_ca(tmp_path, signed, monkeypatch):
    # ca.crt -> inter.crt -> leaf.crt; the board CA file may hold the intermediate alone.
    for name, issuer, ext in (('inter', 'ca', 'basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign\n'),
                              ('leaf', 'inter', 'keyUsage=critical,digitalSignature\nextendedKeyUsage=emailProtection\n')):
        (tmp_path / 'ext').write_text(ext)
        for args in (['req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=' + name,
                      '-keyout', tmp_path / f'{name}.key', '-out', tmp_path / f'{name}.csr'],
                     ['x509', '-req', '-in', tmp_path / f'{name}.csr', '-CA', tmp_path / f'{issuer}.crt',
                      '-CAkey', tmp_path / f'{issuer}.key', '-set_serial', '2', '-days', '1',
                      '-extfile', tmp_path / 'ext', '-out', tmp_path / f'{name}.crt']):
            subprocess.run(['openssl', *args], check=True, capture_output=True)
    bundle = signed(signer='leaf')
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'inter.crt'))
    result = _run_installer(tmp_path, bundle, None)
    assert result.returncode == 0, result.stderr
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'other.crt'))
    result = _run_installer(tmp_path, bundle, None)
    assert result.returncode == 1 and 'does not verify against' in result.stderr
    assert 'pass that CA with --signing-cert' in result.stderr


@pytest.mark.parametrize('eku, ok', [('codeSigning', True), ('serverAuth', False)])
def test_installer_accepts_code_signing_but_not_other_signer_purposes(tmp_path, signed, monkeypatch, eku, ok):
    if 'Invalid purpose' in subprocess.run(['openssl', 'verify', '-purpose', 'codesign', '/dev/null'],
                                           capture_output=True, text=True).stderr:
        pytest.skip('needs OpenSSL 3.2+ (the board has 3.5)')
    (tmp_path / 'ext').write_text('keyUsage=critical,digitalSignature\nextendedKeyUsage=' + eku + '\n')
    for args in (['req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=leaf',
                  '-keyout', tmp_path / 'leaf.key', '-out', tmp_path / 'leaf.csr'],
                 ['x509', '-req', '-in', tmp_path / 'leaf.csr', '-CA', tmp_path / 'ca.crt', '-CAkey', tmp_path / 'ca.key',
                  '-set_serial', '2', '-days', '1', '-extfile', tmp_path / 'ext', '-out', tmp_path / 'leaf.crt']):
        subprocess.run(['openssl', *args], check=True, capture_output=True)
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'ca.crt'))
    result = _run_installer(tmp_path, signed(signer='leaf'), None)
    assert result.returncode == (0 if ok else 1), result.stderr
    assert ok or 'unsuitable certificate purpose' in result.stderr


@pytest.mark.parametrize('how, want', [
    ({'how': ('-nodetach',)}, 'must be a detached sha256 signature'),
    ({'how': ('-md', 'md5')}, 'must be a detached sha256 signature'),
    ({'how': ('-md', 'sha1')}, 'must be a detached sha256 signature'),
    ({'signer': 'other'}, 'does not verify against'),
    ({'installed': b'software = { evil };'}, 'does not verify against'),
])
def test_installer_refuses_bundles_that_do_not_verify(tmp_path, signed, monkeypatch, how, want):
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'ca.crt'))
    result = _run_installer(tmp_path, signed(*how.pop('how', ()), **how), None)
    assert result.returncode == 1 and want in result.stderr, result.stderr
    assert not (tmp_path / 'args').exists()


@pytest.mark.parametrize('content, want', [
    (b'', 'member 1 is not cpio newc'),
    (b'070701' + b'x' * 200, 'member 1 is not cpio newc'),
    (_newc_member('sw-description', b'x') + _newc_member('TRAILER!!!'), 'member 2 must be sw-description.sig'),
    (_newc_member('rootfs.ext4.gz', b'x'), 'member 1 must be sw-description'),
    (_newc_member('sw-description', b'x' * (1024 * 1024 + 1)), 'member 1 must be sw-description'),
], ids=['empty', 'junk', 'no-sig', 'wrong-first', 'over-1MiB'])
def test_installer_refuses_malformed_bundles(tmp_path, signed, monkeypatch, content, want):
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'ca.crt'))
    signed()
    (tmp_path / 'bad.swu').write_bytes(content)
    result = _run_installer(tmp_path, tmp_path / 'bad.swu', None)
    assert result.returncode == 1 and want in result.stderr, result.stderr
    assert not (tmp_path / 'args').exists()


def test_installer_refuses_without_a_certificate(tmp_path, signed, monkeypatch):
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'absent.crt'))
    result = _run_installer(tmp_path, signed(), None)
    assert result.returncode == 1 and 'No certificate to verify the bundle against' in result.stdout
    assert not (tmp_path / 'args').exists()


def test_explicit_long_swu_url_is_not_treated_as_filesystem_path():
    url = 'https://example.com/bundle.swu?token=' + 'a' * 1000
    assert swu_artifacts.resolve_bundle(url, 'modalix') == url


def test_remote_cli_dryrun_keeps_version_search_and_skips_legacy():
    with patch('sima_cli.cli.check_for_update', return_value=False), \
            patch('sima_cli.cli.internal_resource_exists', return_value=True), \
            patch('sima_cli.cli.check_artifactory_reachability', return_value=True), \
            patch('sima_cli.cli.handle_update', return_value=True) as handle, \
            patch('sima_cli.cli.perform_update') as legacy:
        result = CliRunner().invoke(main, ['-i', 'update', '--ip', '192.0.2.1', '-v', '3.0', '--dryrun'])
    assert result.exit_code == 0, result.output
    assert handle.call_args.args[0] == '3.0'
    assert handle.call_args.kwargs['dryrun'] is True
    assert handle.call_args.kwargs['internal'] is True
    legacy.assert_not_called()


def test_local_elxr_dispatches_to_swu():
    with patch('sima_cli.update.local.get_local_board_info', return_value=('modalix', '3.0.0', '', False, 'ELXR')), \
            patch.object(swu, 'update_system') as install:
        assert swu.handle_update('3.0', internal=True, local_elxr=True)
        assert install.call_args.kwargs['ip'] is None


@pytest.mark.parametrize('outcome', ['committed', 'rollback', 'wrong_version'])
def test_reboot_checks_health_and_version_without_committing_it(outcome):
    state = parse_state(STATE.replace('active slot : A', 'active slot : B').replace('running slot: A', 'running slot: B'))
    state['active version'] = '3.0.0_new' if outcome != 'wrong_version' else '3.0.0_unexpected'
    state['rollback'] = 'rollback' if outcome == 'rollback' else 'normal'
    target, peer = MagicMock(), MagicMock()
    with patch.object(swu, 'Target', return_value=peer), patch.object(swu, 'inspect_target', return_value=state), \
            patch.object(swu.time, 'sleep'), patch.object(swu.time, 'monotonic', side_effect=[0, 1]):
        if outcome == 'committed':
            swu._reboot_and_verify(target, parse_state(STATE), '192.0.2.1', 'test', expected='3.0.0_new')
        else:
            with pytest.raises(click.ClickException):
                swu._reboot_and_verify(target, parse_state(STATE), '192.0.2.1', 'test', expected='3.0.0_new')
    target.run.assert_not_called()
    target.close.assert_called_once()
    peer.run.assert_not_called()


FACTORY_STATE = STATE.replace(
    'control block: valid A, valid B, upgrade_available: no, next-boot: A',
    'control block       : blank/invalid -> factory (boots slot A)',
).replace('normal boot', 'boot mode: normal boot')


def test_factory_control_block_is_explicit_without_inventing_slot_validity():
    state = parse_state(FACTORY_STATE)
    assert state['factory'] is True
    assert state['next-boot'] == 'A (factory default)'
    assert state['validity A'] == state['validity B'] == 'not recorded'
    assert state['upgrade_available'] == 'unknown'
    assert parse_state('control block: invalid')['factory'] is False


def test_factory_preflight_allows_first_update_and_uses_actual_root_device():
    target = MagicMock()
    with patch.object(swu, 'inspect_target', return_value=parse_state(FACTORY_STATE)):
        state = swu.preflight(target, '/tmp/test-signing-cert.pem')
    assert state['factory'] is True
    command = target.run.call_args.args[0]
    assert 'findmnt -n -o SOURCE /' in command
    assert '/sys/class/block/$dev/dm/name' in command
    assert 'test -b /dev/mapper/rootfs' not in command


def test_factory_mode_does_not_override_a_pending_flag():
    with patch.object(swu, 'inspect_target', return_value=parse_state(FACTORY_STATE + '\nupgrade_available: yes')):
        with pytest.raises(click.ClickException, match='pending'):
            swu.preflight(MagicMock(), '/tmp/test-signing-cert.pem')


@pytest.mark.parametrize('family,branch', [('daily', 'develop'), ('custom', 'develop'), ('pre-release', 'master'), ('release', 'master')])
def test_artifactory_daily_prefix_is_not_part_of_on_device_build_identity(family, branch):
    state = parse_state(STATE.replace('active slot : A', 'active slot : B').replace('running slot: A', 'running slot: B'))
    state['active version'] = f'3.0.0_{branch}_B1211'
    target, peer = MagicMock(), MagicMock()
    with patch.object(swu, 'Target', return_value=peer), patch.object(swu, 'inspect_target', return_value=state), \
            patch.object(swu.time, 'sleep'), patch.object(swu.time, 'monotonic', side_effect=[0, 1]):
        swu._reboot_and_verify(target, parse_state(STATE), '192.0.2.1', 'test', expected=f'3.0.0_{family}_{branch}_B1211')


def test_bare_release_version_accepts_full_on_device_build_name():
    state = parse_state(STATE.replace('active slot : A', 'active slot : B').replace('running slot: A', 'running slot: B'))
    state['active version'] = '3.0.1_master_B2798'
    target, peer = MagicMock(), MagicMock()
    with patch.object(swu, 'Target', return_value=peer), patch.object(swu, 'inspect_target', return_value=state), \
            patch.object(swu.time, 'sleep'), patch.object(swu.time, 'monotonic', side_effect=[0, 1]):
        swu._reboot_and_verify(target, parse_state(STATE), '192.0.2.1', 'test', expected='3.0.1')


def test_bare_release_version_rejects_a_different_version_build():
    state = parse_state(STATE.replace('active slot : A', 'active slot : B').replace('running slot: A', 'running slot: B'))
    state['active version'] = '3.0.2_master_B2798'
    target, peer = MagicMock(), MagicMock()
    with patch.object(swu, 'Target', return_value=peer), patch.object(swu, 'inspect_target', return_value=state), \
            patch.object(swu.time, 'sleep'), patch.object(swu.time, 'monotonic', side_effect=[0, 1]):
        with pytest.raises(click.ClickException, match='expected 3.0.1'):
            swu._reboot_and_verify(target, parse_state(STATE), '192.0.2.1', 'test', expected='3.0.1')


@pytest.mark.parametrize('local', [False, True])
@pytest.mark.parametrize('requested', [
    '3.0', '/tmp/bundle.swu', './bundle.swu', 'bundle.swu',
    'https://example.com/bundle.swu?token=test#download',
    'https://example.com/bundle%2Eswu?token=test',
])
def test_elxr_2_rejects_swu_before_any_install_or_download(local, requested):
    info_method = ('sima_cli.update.local.get_local_board_info' if local else
                   'sima_cli.update.remote.get_remote_board_info')
    with patch(info_method, return_value=('modalix', '2.1.3', '', False, 'elxr')), \
            patch.object(swu, 'update_system') as install, patch.object(swu, 'resolve_bundle') as resolve:
        with pytest.raises(click.ClickException, match='eLxr 2.1.3.*does not support'):
            swu.handle_update(requested, ip=None if local else '192.0.2.1', local_elxr=local)
    install.assert_not_called()
    resolve.assert_not_called()


@pytest.mark.parametrize('options', [{'reboot': True}, {'signing_cert': '/tmp/cert.pem'}])
def test_elxr_2_rejects_modern_update_options_with_detected_version(options):
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', '2.0.0', '', False, 'elxr')):
        with pytest.raises(click.ClickException, match='eLxr 2.0.0.*does not support'):
            swu.handle_update(None, ip='192.0.2.1', **options)


@pytest.mark.parametrize('args', [['-v', '3.0'], ['https://example.com/bundle.swu?token=test'], ['./bundle.swu']])
def test_host_rejects_elxr_2_swu_without_legacy_fallback(args):
    with patch('sima_cli.cli.check_for_update', return_value=False), \
            patch('sima_cli.cli.internal_resource_exists', return_value=True), \
            patch('sima_cli.cli.check_artifactory_reachability', return_value=True), \
            patch('sima_cli.cli.is_devkit_running_elxr', return_value=False), \
            patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', '2.1.3', '', False, 'elxr')), \
            patch('sima_cli.cli.resolve_version') as resolve, \
            patch('sima_cli.cli.perform_update') as legacy, patch.object(swu, 'update_system') as install:
        result = CliRunner().invoke(main, ['-i', 'update', '--ip', '192.0.2.1'] + args)
    assert result.exit_code == 1, result.output
    assert 'eLxr 2.1.3' in result.output
    assert 'does not support the SWUpdate command' in result.output
    assert 'recovery/provisioning' not in result.output
    assert swu.ELXR_3_CONVERSION_DOC_URL in result.output
    resolve.assert_not_called()
    legacy.assert_not_called()
    install.assert_not_called()


@pytest.mark.parametrize('fwtype,requested', [
    ('elxr', None), ('elxr', '2.1.3'),
    ('yocto', '2.1.3'), ('yocto', 'https://example.com/firmware.tar.gz'),
])
def test_supported_legacy_updates_keep_their_dispatch(fwtype, requested):
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', '2.1.2', '', False, fwtype)), \
            patch.object(swu, 'update_system') as install:
        assert swu.handle_update(requested, ip='192.0.2.1') is False
    install.assert_not_called()


@pytest.mark.parametrize('ram_ok,tmp_space,data_space,expected', [
    (True, 2000, 1000, '/tmp'),
    (False, 2000, 1000, '/data'),
    (True, 0, 1000, '/data'),
    (False, 2000, 0, '/media/nvme/swupdate'),
])
def test_staging_storage_order_and_exhaustion(ram_ok, tmp_space, data_space, expected):
    target = MagicMock()
    target.run.return_value = 'tmpfs'
    available = {'/tmp': tmp_space, '/data': data_space, '/media/nvme/swupdate': 1000}
    with patch.object(swu, '_available_space', side_effect=lambda target, root: available[root] + swu.SPACE_MARGIN), \
            patch.object(swu, 'expand_tmpfs', return_value=False), \
            patch.object(swu, 'check_tmpfs_memory', side_effect=None if ram_ok else click.ClickException('low RAM')) as memory:
        assert swu._select_staging_root(target, 1000) == expected
    memory.assert_called_once_with(target.run, 2000 + swu.SPACE_MARGIN)


@pytest.mark.parametrize('filesystem,size', [('ext4', 1000), ('tmpfs', 0)])
def test_non_ram_or_unknown_size_falls_back_to_data(filesystem, size):
    target = MagicMock()
    target.run.return_value = filesystem
    with patch.object(swu, '_available_space', return_value=1024**3), \
            patch.object(swu, 'check_tmpfs_memory') as memory:
        assert swu._select_staging_root(target, size) == '/data'
    memory.assert_not_called()


def test_staging_dryrun_does_not_mount_nvme():
    target = MagicMock()
    target.run.return_value = 'ext4'
    with patch.object(swu, '_available_space', side_effect=[0, 1024**3]):
        assert swu._select_staging_root(target, 1000, dryrun=True) == '/media/nvme/swupdate'
    assert not any('mount -o' in call.args[0] or 'mkdir' in call.args[0] for call in target.run.call_args_list)


@pytest.mark.parametrize('ip', [None, '192.0.2.1'])
def test_nvme_staged_bundle_removed_after_success(tmp_path, ip):
    target = run_install(tmp_path, root='/media/nvme/swupdate', ip=ip)
    staging = '/media/nvme/swupdate/sima-cli-update.ABC12345'
    assert target.transfer.call_args.args[1] == staging + '/bundle.swu'
    commands = [call.args[0] for call in target.run.call_args_list]
    install_index = next(i for i, command in enumerate(commands) if '-e update,full' in command)
    cleanup_index = commands.index('rm -rf -- ' + staging)
    assert cleanup_index > install_index


def test_nvme_staging_directory_created_after_mount():
    target = MagicMock()
    with patch.object(swu, '_available_space', side_effect=[0, 1024**3]):
        assert swu._select_staging_root(target, 1000) == '/media/nvme/swupdate'
    mount_script = next(call.args[0] for call in target.run.call_args_list if 'remount,rw' in call.args[0])
    assert mount_script.rindex('findmnt') < mount_script.index('mkdir -p /media/nvme/swupdate')


def test_downloaded_key_is_provisioned_in_private_tmp_directory():
    target = MagicMock()
    target.run.side_effect = ['', '150', '/tmp/sima-cli-key.ABC12345', '']
    with patch.object(swu, 'load_certificate', return_value=('public certificate', 100, 200)) as load:
        assert swu.prepare_key(target, internal=True) == ('/tmp/sima-cli-key.ABC12345/public.pem', '/tmp/sima-cli-key.ABC12345')
    load.assert_called_once_with('https://debian.neat.sima.ai/daily/swupdate-signing-cert.pem')
    command = target.run.call_args.args[0]
    assert 'public certificate' in command
    assert 'umask 077' in command
    assert '> /tmp/sima-cli-key.ABC12345/public.pem' in command


def test_certificate_dryrun_validates_clock_without_provisioning():
    target = MagicMock()
    target.run.side_effect = ['', '150']
    with patch.object(swu, 'load_certificate', return_value=('public certificate', 100, 200)):
        assert swu.prepare_key(target, dryrun=True, internal=True) == (None, None)
    target.run.assert_called_with('date -u +%s')


@pytest.mark.parametrize('signing_cert', [None, './custom.pem'])
def test_board_certificate_skips_the_channel_download(signing_cert):
    target = MagicMock()
    target.run.side_effect = ['yes'] if signing_cert is None else ['150']
    with patch.object(swu, 'load_certificate', return_value=('public certificate', 100, 200)) as load:
        assert swu.prepare_key(target, dryrun=True, signing_cert=signing_cert) == (None, None)
    assert load.called == (signing_cert is not None)


def test_key_write_failure_cleans_temporary_directory():
    target = MagicMock()
    target.run.side_effect = ['', '150', '/tmp/sima-cli-key.ABC12345', click.ClickException('write failed'), '']
    with patch.object(swu, 'load_certificate', return_value=('public certificate', 100, 200)):
        with pytest.raises(click.ClickException, match='write failed'):
            swu.prepare_key(target, internal=True)
    assert target.run.call_args.args[0] == 'rm -rf -- /tmp/sima-cli-key.ABC12345'


@pytest.mark.parametrize('ip', [None, '192.0.2.1'])
@pytest.mark.parametrize('fail', [False, True])
def test_temporary_key_used_and_cleaned_for_local_and_remote_updates(tmp_path, ip, fail):
    directory = '/tmp/sima-cli-key.ABC12345'
    target = run_install(tmp_path, ip=ip, fail=fail, key_directory=directory)
    commands = [call.args[0] for call in target.run.call_args_list]
    assert any('|| ca=' + directory + '/public.pem\n' in command for command in commands)
    assert 'rm -rf -- ' + directory in commands


CURRENT_CONTROL_STATE = '''running slot        : B
next-boot slot (CB) : B
slots valid         : A,B
upgrade_available   : no
rolled back         : no
boot mode: normal boot
'''


def test_current_troot_output_parses_spaced_fields_and_slot_validity():
    state = parse_state(CURRENT_CONTROL_STATE)
    assert state['running slot'] == state['next-boot'] == 'B'
    assert state['upgrade_available'] == 'no'
    assert state['validity A'] == state['validity B'] == 'valid'
    assert state['control block'] == 'initialized'
    pending = parse_state(CURRENT_CONTROL_STATE.replace('running slot        : B', 'running slot        : A').replace('upgrade_available   : no', 'upgrade_available   : yes'))
    assert pending['running slot'] == 'A'
    assert pending['next-boot'] == 'B'
    assert pending['upgrade_available'] == 'yes'


def test_overlay_inspection_supplements_identity_without_inventing_fallback_version():
    from sima_cli.update.ab_state import inspect_target
    target = MagicMock()
    target.run.side_effect = [
        'running system: not on an A/B medium (netboot?)\n' + CURRENT_CONTROL_STATE,
        'boot retries: 0',
        'active slot: B\nfallback slot: A\nmedium: /dev/mmcblk0\nactive version: 3.0.0_fix_recovery_B1230\nactive os: eLxr 26.04.02',
        '',
    ]
    state = inspect_target(target, display=False)
    assert state['active slot'] == state['running slot'] == 'B'
    assert state['active version'] == '3.0.0_fix_recovery_B1230'
    assert state['medium'] == '/dev/mmcblk0'
    assert 'fallback version' not in state


def test_current_pending_flag_blocks_preflight():
    state = parse_state('active slot: B\n' + CURRENT_CONTROL_STATE.replace('upgrade_available   : no', 'upgrade_available   : yes'))
    with patch.object(swu, 'inspect_target', return_value=state):
        with pytest.raises(click.ClickException, match='pending'):
            swu.preflight(MagicMock(), '/tmp/test-signing-cert.pem')


@pytest.mark.parametrize('running', ['A', 'B'])
def test_recovery_preflight_allows_full_update_after_restart(running):
    raw = ROLLBACK_STATE
    if running == 'A':
        raw = re.sub(r'\b[AB]\b', lambda m: 'A' if m[0] == 'B' else 'B', raw)
    state = parse_state(raw)
    with patch.object(swu, 'inspect_target', return_value=state):
        assert swu.preflight(MagicMock(), None) == state


@pytest.mark.parametrize('old,new,message', [
    ('normal boot', 'rollback boot', 'Restart the board once'),
    ('normal boot', 'unknown', 'Cannot verify the rollback state'),
    ('slots valid        : B', 'slots valid        : A,B', 'Cannot verify the rollback state'),
    ('next-boot slot (CB): B', 'next-boot slot (CB): A', 'Cannot verify the rollback state'),
    ('upgrade_available  : no', 'upgrade_available  : yes', 'upgrade-flag clr'),
    ('upgrade_available  : no', '', 'Cannot verify the upgrade flag'),
])
def test_rollback_inspect_and_preflight_agree_on_blocker(old, new, message):
    state = parse_state(ROLLBACK_STATE.replace(old, new))
    stream = StringIO()
    with patch('sima_cli.update.ab_state.Console', return_value=Console(file=stream, width=80)):
        render_state(state)
    assert message in stream.getvalue()
    target = MagicMock()
    with patch.object(swu, 'inspect_target', return_value=state):
        with pytest.raises(click.ClickException, match=message):
            swu.preflight(target, None)
    assert not any('upgrade-flag clr' in call.args[0] for call in target.run.call_args_list)


def test_first_rollback_boot_requires_restart_before_flag_clear():
    state = parse_state(ROLLBACK_STATE.replace('normal boot', 'rollback boot')
                        .replace('upgrade_available  : no', 'upgrade_available  : yes'))
    with patch.object(swu, 'inspect_target', return_value=state):
        with pytest.raises(click.ClickException, match='Restart the board once') as error:
            swu.preflight(MagicMock(), None)
    assert 'upgrade-flag clr' not in str(error.value)


@pytest.mark.parametrize('token', [None, '', '  '])
@pytest.mark.parametrize('operation', ['query', 'size'])
def test_missing_artifactory_login_has_actionable_error_before_network(token, operation):
    with patch.object(swu_artifacts, 'get_auth_token', return_value=token), \
            patch.object(swu_artifacts.requests, 'Session') as session:
        with pytest.raises(click.ClickException, match='sima-cli -i login'):
            if operation == 'query':
                swu_artifacts.internal_bundles('modalix', None)
            else:
                swu_artifacts.bundle_size('https://example.com/bundle.swu', internal=True)
    session.assert_not_called()

@pytest.mark.parametrize('force', [False, True])
def test_force_controls_signed_update_mirror_permission(force):
    with patch('sima_cli.update.remote.get_remote_board_info', return_value=('modalix', '3.0.0', '', False, 'elxr')), patch.object(swu, 'update_system') as install:
        assert swu.handle_update(None, ip='192.0.2.1', internal=True, force=force)
    assert install.call_args.kwargs['allow_external_fallback'] is force


def test_extraction_space_accounts_for_bundle_already_in_tmp():
    # Reproduce the reported board: the SWU fits, but its extracted members do not.
    target = MagicMock()
    with patch.object(swu, '_available_space', return_value=1479737344), \
            patch.object(swu, 'expand_tmpfs', return_value=False) as expand:
        with pytest.raises(click.ClickException, match='SWUpdate extraction'):
            swu._check_extraction_space(target, 1576512000)
    expand.assert_called_once_with(target.run, 1576512000 + swu.SPACE_MARGIN, dryrun=False)


def test_extraction_space_can_expand_tmp_with_memory_guard():
    target = MagicMock()
    target.run.return_value = 'tmpfs\n6291456 8388608'
    with patch.object(swu, '_available_space', return_value=0), \
            patch.object(swu, 'expand_tmpfs', return_value=True) as expand:
        swu._check_extraction_space(target, 1000)
    expand.assert_called_once_with(target.run, 1000 + swu.SPACE_MARGIN, dryrun=False)


def test_extraction_space_checked_after_transfer_before_install(tmp_path):
    target = run_install(tmp_path)
    calls = target.mock_calls
    transfer = next(i for i, call in enumerate(calls) if call[0] == 'transfer')
    check = next(i for i, call in enumerate(calls) if i > transfer and call[0] == 'run'
                 and 'df -Pk /tmp' in call.args[0])
    install = next(i for i, call in enumerate(calls) if call[0] == 'run' and 'swupdate -v' in call.args[0])
    assert transfer < check < install


def test_tmp_staging_requires_bundle_and_extraction_capacity():
    target = MagicMock()
    target.run.side_effect = lambda cmd: 'tmpfs' if cmd == 'findmnt -n -M /tmp -o FSTYPE' else 'tmpfs\n6291456 8388608' if 'MemAvailable' in cmd else ''
    with patch.object(swu, '_available_space', return_value=1000 + swu.SPACE_MARGIN), \
            patch.object(swu, 'expand_tmpfs', return_value=False), \
            patch.object(swu, 'STAGING_ROOTS', ('/tmp',)):
        with pytest.raises(click.ClickException, match='No staging storage'):
            swu._select_staging_root(target, 1000)


def test_insufficient_extraction_space_prevents_swupdate(tmp_path):
    with patch.object(swu, '_available_space', side_effect=lambda target, root: 0 if root == '/tmp' else 10**10), \
            patch.object(swu, 'expand_tmpfs', return_value=False), \
            patch.object(swu, 'install_script') as install:
        with pytest.raises(click.ClickException, match='SWUpdate extraction'):
            run_install(tmp_path)
    install.assert_not_called()


@pytest.mark.parametrize('exit_code', [0, 1])
def test_device_installer_cleans_only_its_download_after_success(tmp_path, signed, monkeypatch, exit_code):
    """Execute the shell without a client cleanup call or a real firmware update."""
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'ca.crt'))
    staging = tmp_path / 'sima-cli-update.ABC12345'
    staging.mkdir()
    (staging / 'bundle.swu').write_bytes(signed().read_bytes())
    original = tmp_path / 'user-bundle.swu'
    original.write_bytes(b'firmware')
    other = tmp_path / 'sima-cli-update.OTHER123'
    other.mkdir()
    (other / 'bundle.swu').write_bytes(b'other update')
    tools = tmp_path / 'bin'
    tools.mkdir()
    for name, body in {
        'flock': 'exit 0',
        'pgrep': 'exit 1',
        'simaai-trootctl': "echo 'upgrade_available : no'",
        'swupdate': 'exit ' + str(exit_code),
        'swupdate-progress': 'exit 0',
    }.items():
        executable = tools / name
        executable.write_text('#!/bin/sh\n' + body + '\n')
        executable.chmod(0o755)
    # Use an isolated filesystem fixture while exercising the real shell logic.
    with patch.object(swu, 'STAGING_PATTERN', re.escape(str(staging))):
        script = swu.install_script(str(staging / 'bundle.swu'), None, staging=str(staging))
    script = script.replace('/run/lock/sima-cli-swupdate.lock', str(tmp_path / 'update.lock'))
    result = subprocess.run(['sh', '-c', script], env={**os.environ, 'PATH': f'{tools}:{os.environ["PATH"]}'},
                            capture_output=True, text=True)
    assert result.returncode == exit_code, result.stderr
    assert staging.exists() is (exit_code != 0)
    assert original.read_bytes() == b'firmware'
    assert (other / 'bundle.swu').read_bytes() == b'other update'


@pytest.mark.parametrize('directory,bundle', [
    ('/data', '/data/bundle.swu'),
    ('/data/sima-cli', '/data/sima-cli/bundle.swu'),
    ('/data/sima-cli-update.ABC12345/..', '/data/sima-cli-update.ABC12345/../bundle.swu'),
    ('/data/sima-cli-update.ABC12345', '/data/user-bundle.swu'),
])
def test_installer_rejects_cleanup_outside_owned_staging(directory, bundle):
    with pytest.raises(ValueError, match='current update staging'):
        swu.install_script(bundle, None, staging=directory)


@pytest.mark.parametrize('ip', [None, '192.0.2.1'])
def test_update_passes_owned_staging_to_device_cleanup(tmp_path, ip):
    target = run_install(tmp_path, ip=ip)
    install = next(c.args[0] for c in target.run.call_args_list if 'swupdate -v' in c.args[0])
    assert install.index('swupdate -v') < install.index('rm -rf -- /data/sima-cli-update.ABC12345')


@pytest.mark.parametrize('running', ['A', 'B'])
@pytest.mark.parametrize('layout', ['compact', 'current'])
@pytest.mark.parametrize('outcome', ['pending', 'wrong-slot', 'not-pending', 'unknown', 'query-failed'])
def test_device_reboot_requires_verified_pending_activation(tmp_path, running, layout, outcome):
    """Run the device shell with fake firmware tools; never invoke a real reboot."""
    import os
    import shlex
    import subprocess

    expected = 'B' if running == 'A' else 'A'
    next_slot = running if outcome == 'wrong-slot' else expected
    flag = 'no' if outcome == 'not-pending' else 'yes'
    after = (f'control block: valid A, valid B, upgrade_available: {flag}, next-boot: {next_slot}\n'
             if layout == 'compact' else
             f'next-boot slot (CB) : {next_slot}\nupgrade_available : {flag}\n')
    if outcome == 'unknown':
        after = 'unrecognized state\n'
    scheduled = tmp_path / 'scheduled'
    tools = tmp_path / 'bin'
    tools.mkdir()
    for name, body in {
        'simaai-trootctl': (
            'exit 7' if outcome == 'query-failed' else "printf '%s' " + shlex.quote(after)),
        # Intercept the handoff itself, including its absolute reboot command.
        'nohup': 'touch ' + shlex.quote(str(scheduled)),
    }.items():
        executable = tools / name
        executable.write_text('#!/bin/sh\n' + body + '\n')
        executable.chmod(0o755)
    script = swu.reboot_script(expected)
    result = subprocess.run(['sh', '-c', script + '\nwait\n'],
                            env={**os.environ, 'PATH': str(tools) + ':/usr/bin:/bin'},
                            capture_output=True, text=True, timeout=5)
    assert (result.returncode == 0) is (outcome == 'pending'), result.stdout + result.stderr
    assert scheduled.exists() is (outcome == 'pending')


def test_release_reboot_verification_rejects_a_different_build():
    state = parse_state(STATE.replace('active slot : A', 'active slot : B').replace('running slot: A', 'running slot: B'))
    state['active version'] = '3.0.0_master_B2478'
    target, peer = MagicMock(), MagicMock()
    with patch.object(swu, 'Target', return_value=peer), patch.object(swu, 'inspect_target', return_value=state), \
            patch.object(swu.time, 'sleep'), patch.object(swu.time, 'monotonic', side_effect=[0, 1]):
        with pytest.raises(click.ClickException, match='expected 3.0.0_release_master_B2479'):
            swu._reboot_and_verify(target, parse_state(STATE), '192.0.2.1', 'test', expected='3.0.0_release_master_B2479')


@pytest.mark.parametrize('metadata,version,expected', [
    ('3.0.0', '3.0.0', None),
    ('3.0.0', '3.0.1', 'selected image is 3.0.1'),
    ('2372', '3.0.0', 'overlay package metadata is B2372'),
    ('3.0.0', '3.0.0_master_B2501', 'selected image is B2501'),
])
def test_official_release_overlay_identity(metadata, version, expected):
    from sima_cli.update.swu_artifacts import BundleSource
    report = {'package_builds': {'image': '3.0.0', 'metadata': metadata},
              'entries': [{'path': '/var/lib/dpkg/status'}]}
    reason = swu._overlay_reset_reason(report, BundleSource('https://example.test/image.swu', version))
    if expected is None:
        assert reason is None
    else:
        assert expected in reason
        assert 'B3.0.' not in reason


RECOVERY_PENDING = (CURRENT_CONTROL_STATE.replace('slot (CB) : B', 'slot (CB) : A')
                    .replace('upgrade_available   : no', 'upgrade_available   : yes'))


def test_rollback_recovery_only_installs_full_and_rechecks_snapshot(tmp_path):
    target = run_install(tmp_path, before_state=ROLLBACK_STATE, after_state=RECOVERY_PENDING)
    script = next(c.args[0] for c in target.run.call_args_list if 'swupdate -v' in c.args[0])
    assert script.index('flock -n') < script.index('current=$(simaai-ab-info)') < script.index('swupdate -v')
    assert '-e update,full' in script
    assert 'update,os' not in script and 'update,firmware' not in script


@pytest.mark.parametrize('field,value', [('slots valid         : A,B', 'slots valid         : B'),
                                         ('rolled back         : no', 'rolled back         : yes')])
def test_incomplete_recovery_stops_before_reboot(tmp_path, field, value):
    with pytest.raises(click.ClickException, match='both slots were restored'):
        run_install(tmp_path, before_state=ROLLBACK_STATE, after_state=RECOVERY_PENDING.replace(field, value), reboot=True)


@pytest.mark.parametrize('changed', [False, True])
def test_installer_rechecks_rollback_under_lock(tmp_path, signed, monkeypatch, changed):
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'absent.crt'))
    (tmp_path / 'ab-info').write_text(RECOVERY_PENDING if changed else ROLLBACK_STATE)
    result = _run_installer(tmp_path, signed(), tmp_path / 'ca.crt', recovery_state=ROLLBACK_STATE)
    if changed:
        assert result.returncode != 0 and 'A/B state changed' in result.stdout
        assert not (tmp_path / 'args').exists()
    else:
        assert result.returncode == 0, result.stderr
        assert '-e update,full' in (tmp_path / 'args').read_text()


def _noisy_target(tmp_path, monkeypatch, body):
    """A local Target whose sudo and inspector both warn on stderr."""
    from sima_cli.update.swu_target import Target
    tools = tmp_path / 'noisy'
    tools.mkdir()
    for name, script in {
        'sudo': 'echo "sudo: unable to resolve host modalix" >&2; shift 3; cat >/dev/null; exec "$@"',
        'simaai-ab-info': 'echo "inspector warning" >&2; ' + body,
    }.items():
        (tools / name).write_text('#!/bin/sh\n' + script + '\n')
        (tools / name).chmod(0o755)
    monkeypatch.setenv('PATH', f'{tools}:{os.environ["PATH"]}')
    return Target()


def test_recovery_recheck_ignores_stderr_warnings(tmp_path, signed, monkeypatch):
    from sima_cli.update.ab_state import inspect_target
    monkeypatch.setattr(swu, 'BOARD_CA', str(tmp_path / 'absent.crt'))
    (tmp_path / 'ab-info').write_text(ROLLBACK_STATE)
    target = _noisy_target(tmp_path, monkeypatch, 'cat ' + shlex.quote(str(tmp_path / 'ab-info')))
    state = inspect_target(target, display=False)
    assert state['raw'] == ROLLBACK_STATE.rstrip('\n')
    result = _run_installer(tmp_path, signed(), tmp_path / 'ca.crt', recovery_state=state['raw'])
    assert result.returncode == 0, result.stdout + result.stderr
    assert '-e update,full' in (tmp_path / 'args').read_text()


def test_failed_state_inspection_keeps_its_diagnostics(tmp_path, monkeypatch):
    from sima_cli.update.ab_state import inspect_target
    target = _noisy_target(tmp_path, monkeypatch, 'exit 3')
    with pytest.raises(click.ClickException, match=r'(?s)exit 3.*inspector warning'):
        inspect_target(target, display=False)


def test_rollback_rejects_partial_request_before_install():
    with patch('sima_cli.update.local.get_local_board_info',
               return_value=('modalix', '3.0.1.9_pib_B0', '', False, 'elxr')), \
            patch.object(swu, 'inspect_target', return_value=parse_state(ROLLBACK_STATE)), \
            patch.object(swu, 'update_system') as install:
        with pytest.raises(click.ClickException, match='full-system updates only'):
            swu.handle_update('recovery.swu', local_elxr=True, troot_only=True, auto_confirm=True)
    install.assert_not_called()
