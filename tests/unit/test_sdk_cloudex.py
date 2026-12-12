"""CloudEx permission checks and lifecycle regressions; no Docker daemon required."""

import json
from contextlib import ExitStack, contextmanager
from unittest.mock import Mock, patch

import pytest

from sima_cli.sdk.cloudex import container_has_cloudex_permissions, validate_cloudex_tun_device
from sima_cli.sdk.install import setup_and_start
from sima_cli.sdk.utils import confirm_to_remove_exiting_container

NEAT = "ghcr.io/sima-neat/sdk:latest"
OTHER = "ghcr.io/sima-neat/yocto:latest"
NAME = "ghcr.io-sima-neat-sdk-latest"
DEVICE = {"PathInContainer": "/dev/net/tun", "CgroupPermissions": "rwm"}


@pytest.mark.parametrize("config,expected", [
    ({}, False),
    ({"CapAdd": ["NET_ADMIN"]}, False),
    ({"Devices": [DEVICE]}, False),
    ({"CapAdd": ["NET_ADMIN"], "Devices": [DEVICE]}, True),
    ({"CapAdd": ["CAP_NET_ADMIN"], "Devices": [DEVICE]}, True),
    ({"CapAdd": ["ALL"], "Devices": [DEVICE]}, True),
    ({"CapAdd": ["NET_ADMIN"], "CapDrop": ["ALL"], "Devices": [DEVICE]}, True),
    ({"CapAdd": ["ALL"], "CapDrop": ["NET_ADMIN"], "Devices": [DEVICE]}, False),
    ({"CapAdd": ["NET_ADMIN"], "Devices": [{**DEVICE, "CgroupPermissions": "r"}]}, False),
    ({"Privileged": True}, True),
])
def test_inspects_permissions_even_when_container_is_stopped(config, expected):
    with patch("sima_cli.sdk.cloudex.subprocess.run", return_value=Mock(returncode=0, stdout=json.dumps(config))) as run:
        assert container_has_cloudex_permissions(NAME) is expected
    assert run.call_args.args[0] == ["docker", "inspect", "--format", "{{json .HostConfig}}", NAME]


@pytest.mark.parametrize("result", [
    Mock(returncode=1, stdout=""), Mock(returncode=0, stdout="invalid"),
    Mock(returncode=0, stdout="null"),
])
def test_permission_inspection_fails_closed(result):
    with patch("sima_cli.sdk.cloudex.subprocess.run", return_value=result):
        with pytest.raises(RuntimeError, match="Cannot .*CloudEx permissions"):
            container_has_cloudex_permissions(NAME)


def test_tun_check_uses_daemon_device_and_isolated_probe():
    with patch("sima_cli.sdk.cloudex.subprocess.run", return_value=Mock(returncode=0)) as run:
        validate_cloudex_tun_device(NEAT)
    command = run.call_args.args[0]
    assert "--network=none" in command
    assert "--rm" in command
    assert "--device=/dev/net/tun:/dev/net/tun" in command
    assert command[-3:] == [NEAT, "-c", "test -c /dev/net/tun"]
    assert "--privileged" not in command


def test_tun_check_reports_option_and_preserves_containers_on_failure():
    with patch("sima_cli.sdk.cloudex.subprocess.run", return_value=Mock(returncode=1, stderr="no such device", stdout="")):
        with pytest.raises(RuntimeError, match="--enable-cloudex-inside-sdk.*not been removed.*no such device"):
            validate_cloudex_tun_device(NEAT)


@contextmanager
def setup_environment(images=(NEAT,), permissions=True, kept=None, probe_error=None, existing=True):
    """Mock external effects but drive the real setup preflight and container loop."""
    with ExitStack() as stack:
        def mock(name, **kwargs):
            return stack.enter_context(patch("sima_cli.sdk.install." + name, **kwargs))
        for name in (
            "ensure_simasdkbridge_network", "syscheck", "ensure_colima_resources_for_neat_sdk",
            "_setup_devkit_share", "_setup_sdk_extensions", "_refresh_mpk_config_json",
            "configure_container_user", "_link_agent_sessions", "ensure_codex_vscode_extension_installed",
        ):
            mock(name, return_value=None)
        stack.enter_context(patch("sima_cli.sdk.neat.refresh_neat_certificates"))
        mock("get_local_sima_images", return_value=list(images))
        mock("prompt_image_selection", return_value=list(images))
        mock("get_container_status", return_value={NAME: "running"})
        mock("get_workspace", return_value="/unused/workspace")
        mock("sdk_image_uses_automatic_container_build", return_value=False)
        mock("_container_exists", return_value=existing)
        mock("is_container_running", return_value=True)
        mock("check_os", return_value="linux")
        mock("detect_current_user", return_value=("developer", 1000, 1000))
        inspect = mock("container_has_cloudex_permissions", return_value=permissions)
        probe = mock("validate_cloudex_tun_device", side_effect=probe_error)
        confirm = mock(
            "confirm_to_remove_exiting_container",
            side_effect=(lambda name, **kwargs: kept.get(name)) if isinstance(kept, dict) else None,
            return_value=None if isinstance(kept, dict) else kept,
        )
        start = mock("start_docker_container")
        stack.enter_context(patch("sima_cli.sdk.install.subprocess.run", return_value=Mock(returncode=0)))
        output = mock("Console.print")
        yield start, confirm, inspect, probe, output


def warnings(output):
    return [call.args[0] for call in output.call_args_list
            if getattr(call.args[0], "title", "") == "Warning: CloudEx network permissions"]


def test_setup_reuses_already_enabled_container_without_recreation():
    with setup_environment(kept=NAME) as (start, confirm, inspect, probe, output):
        setup_and_start(enable_cloudex_inside_sdk=True)
        start.assert_not_called()
        probe.assert_not_called()
        inspect.assert_called_once_with(NAME)
        assert confirm.call_count == 1
        assert confirm.call_args.kwargs["decision_only"] is True
        assert warnings(output)


@pytest.mark.parametrize("options", [{}, {"yes_to_all": True}, {"noninteractive": True}])
def test_start_preserves_cloudex_on_recreation(options, capsys):
    with setup_environment() as (start, confirm, inspect, probe, output):
        setup_and_start(start_only=True, **options)
        assert start.call_args.kwargs["enable_cloudex_inside_sdk"] is True
        assert confirm.call_args.kwargs["recreate"] is True
        assert confirm.call_args.kwargs["yes_to_all"] is bool(options)
        probe.assert_called_once_with(NEAT)
    assert "Preserving CloudEx inside SDK permissions" in capsys.readouterr().out


def test_start_does_not_enable_cloudex_for_default_container():
    with setup_environment(permissions=False) as (start, confirm, inspect, probe, output):
        setup_and_start(start_only=True, yes_to_all=True)
        assert start.call_args.kwargs["enable_cloudex_inside_sdk"] is False
        probe.assert_not_called()
        assert not warnings(output)


def test_start_does_not_grant_cloudex_to_new_container():
    with setup_environment(existing=False) as (start, confirm, inspect, probe, output):
        setup_and_start(start_only=True, yes_to_all=True)
        assert start.call_args.kwargs["enable_cloudex_inside_sdk"] is False
        inspect.assert_not_called()
        probe.assert_not_called()
        assert not warnings(output)


def test_setup_without_flag_does_not_inherit_cloudex_on_recreation():
    with setup_environment() as (start, confirm, inspect, probe, output):
        setup_and_start(yes_to_all=True)
        assert start.call_args.kwargs["enable_cloudex_inside_sdk"] is False
        inspect.assert_not_called()
        probe.assert_not_called()
        assert not warnings(output)


def test_missing_permissions_on_kept_image_fail_before_any_selected_container_is_removed():
    with setup_environment(images=(OTHER, NEAT), permissions=False, kept={NAME: NAME}) as (start, confirm, inspect, probe, output):
        with pytest.raises(RuntimeError, match="choose to recreate.*No selected containers"):
            setup_and_start(enable_cloudex_inside_sdk=True)
        start.assert_not_called()
        assert all(call.kwargs.get("decision_only") for call in confirm.call_args_list)
        assert not warnings(output)
        probe.assert_not_called()


def test_missing_daemon_tun_fails_before_any_selected_container_is_removed():
    with setup_environment(images=(OTHER, NEAT), probe_error=RuntimeError("missing /dev/net/tun")) as (start, confirm, inspect, probe, output):
        with pytest.raises(RuntimeError, match="missing /dev/net/tun"):
            setup_and_start(enable_cloudex_inside_sdk=True, yes_to_all=True)
        start.assert_not_called()
        assert all(call.kwargs.get("decision_only") for call in confirm.call_args_list)
        assert not warnings(output)


def test_no_neat_selection_has_no_permission_warning():
    with setup_environment(images=(OTHER,)) as (start, confirm, inspect, probe, output):
        with pytest.raises(RuntimeError, match="requires a Neat SDK image"):
            setup_and_start(enable_cloudex_inside_sdk=True)
        confirm.assert_not_called()
        assert not warnings(output)


@pytest.mark.parametrize("automatic,response,expected", [
    (True, None, None), (False, "", None), (False, "n", NAME),
])
def test_decision_only_never_removes_or_runs_rescue(automatic, response, expected):
    rescue = Mock()
    with patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(stdout=NAME)) as run, \
         patch("builtins.input", return_value=response):
        assert confirm_to_remove_exiting_container(
            NAME, yes_to_all=automatic, before_remove=rescue, decision_only=True,
        ) == expected
    rescue.assert_not_called()
    assert run.call_count == 1
    assert run.call_args.args[0][:3] == ["docker", "ps", "-a"]


def test_preapproved_recreation_still_allows_keep_after_failed_rescue():
    with patch("sima_cli.sdk.utils.subprocess.run", return_value=Mock(stdout=NAME)) as run, \
         patch("builtins.input", return_value="n") as prompt:
        assert confirm_to_remove_exiting_container(
            NAME, recreate=True, before_remove=lambda name: False,
        ) == NAME
    assert run.call_count == 1
    prompt.assert_called_once_with("⚠️  Remove it anyway? [y/N]: ")
