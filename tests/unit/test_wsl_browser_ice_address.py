"""On WSL2 in NAT mode, Insight's browser WebRTC candidate must be the distro address Windows can reach."""
import socket
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest

from sima_cli.sdk import neat
from sima_cli.sdk import network_doctor

WSL_ADDRESS = "172.28.174.62"
TUNNEL_ADDRESS = "10.252.180.1"
VPN_ADDRESS = "100.101.102.103"
WINDOWS_HOST_ADDRESS = "192.168.1.23"

_Addr = namedtuple("_Addr", "family address")


def _host(tmp_path, interfaces):
    """Fake /sys/class/net and psutil for interfaces given as (name, ifindex, has_device, ipv4)."""
    sys_net = tmp_path / "sys-class-net"
    addrs = {}
    for name, ifindex, has_device, ipv4 in interfaces:
        (sys_net / name).mkdir(parents=True)
        (sys_net / name / "ifindex").write_text(f"{ifindex}\n")
        if has_device:
            (sys_net / name / "device").mkdir()
        addrs[name] = [_Addr(socket.AF_INET, ipv4)] if ipv4 else []
    return sys_net, addrs


def _reachable(tmp_path, interfaces, mode="nat"):
    sys_net, addrs = _host(tmp_path, interfaces)
    with patch.object(neat, "_is_wsl", return_value=True), \
         patch.object(neat, "_wsl_networking_mode", return_value=mode), \
         patch.object(neat, "SYS_CLASS_NET", sys_net), \
         patch.object(psutil, "net_if_addrs", return_value=addrs):
        return neat._wsl_windows_reachable_ipv4()


NAT_MODE = [
    ("lo", 1, False, "127.0.0.1"),
    ("eth0", 2, True, WSL_ADDRESS),
    ("docker0", 4, False, "172.17.0.1"),
    ("br-921a89a7800b", 5, False, "172.20.0.1"),
]


def test_reachable_address_is_empty_off_wsl():
    with patch.object(neat, "_is_wsl", return_value=False), \
         patch.object(neat, "_wsl_networking_mode") as mode, \
         patch.object(neat, "_network_adapter_ipv4s") as adapters:
        assert neat._wsl_windows_reachable_ipv4() == ""
    mode.assert_not_called()
    adapters.assert_not_called()


def test_nat_mode_uses_eth0(tmp_path):
    assert _reachable(tmp_path, NAT_MODE) == WSL_ADDRESS


@pytest.mark.parametrize("tunnel", [
    ("tailscale0", 3, False, VPN_ADDRESS),
    ("cloudex0", 3, False, TUNNEL_ADDRESS),
    ("wg-anything", 3, False, TUNNEL_ADDRESS),
])
def test_a_vpn_or_tunnel_is_never_chosen(tmp_path, tunnel):
    # A full-tunnel VPN can take the default route; its address is unreachable
    # from Windows whatever the interface is called.
    assert _reachable(tmp_path, NAT_MODE + [tunnel]) == WSL_ADDRESS


MIRRORED_MODE = [
    ("lo", 1, False, "127.0.0.1"),
    ("eth0", 2, True, WINDOWS_HOST_ADDRESS),
    ("eth1", 3, True, "10.0.0.42"),
    ("loopback0", 4, False, None),
]


@pytest.mark.parametrize("mode", ["mirrored", "bridged", "virtioproxy", "none", ""])
def test_only_nat_mode_has_a_known_reachable_address(tmp_path, mode):
    # In mirrored mode the adapters carry the Windows host's own addresses, which
    # reach the distro only with hostAddressLoopback=true (default false).
    assert _reachable(tmp_path, MIRRORED_MODE, mode=mode) == ""


def test_no_adapter_address_writes_nothing(tmp_path):
    no_ipv4 = [("lo", 1, False, "127.0.0.1"), ("eth0", 2, True, None), ("docker0", 4, False, "172.17.0.1")]
    assert _reachable(tmp_path, no_ipv4) == ""


class _Completed:
    """Stands in for the subprocess.CompletedProcess of a probe command."""

    def __init__(self, returncode, stdout):
        self.returncode = returncode
        self.stdout = stdout


def _run_probe(result):
    outcome = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
    return patch.object(neat.subprocess, "run", **outcome)


@pytest.mark.parametrize("result, mode", [
    (_Completed(0, "nat\n"), "nat"),
    (_Completed(0, "mirrored\n"), "mirrored"),
    (_Completed(0, "VirtioProxy\n"), "virtioproxy"),
    (_Completed(0, "bridged\n"), "bridged"),
    (_Completed(1, ""), ""),
    (PermissionError("wslinfo"), ""),
    # WSL before 2.0.4 has no wslinfo and offers only NAT networking.
    (FileNotFoundError("wslinfo"), "nat"),
])
def test_networking_mode_comes_from_wslinfo(result, mode):
    with _run_probe(result) as run:
        assert neat._wsl_networking_mode() == mode
    assert run.call_args.args[0] == ["/bin/wslinfo", "--networking-mode"]


def test_write_replaces_a_stale_wsl_address(tmp_path):
    (tmp_path / "browser-ice-address").write_text("172.20.0.5\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True):
        assert neat.write_insight_browser_ice_address(tmp_path) == WSL_ADDRESS
    assert (tmp_path / "browser-ice-address").read_text() == f"{WSL_ADDRESS}\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == [".browser-ice-address.sima-cli", "browser-ice-address"]


def test_write_leaves_a_provisioned_address_alone_off_wsl(tmp_path):
    (tmp_path / "browser-ice-address").write_text("54.12.34.56\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=""), \
         patch.object(neat, "_docker_engine_runs_in_this_distro") as engine_probe:
        assert neat.write_insight_browser_ice_address(tmp_path) == ""
    assert (tmp_path / "browser-ice-address").read_text() == "54.12.34.56\n"
    engine_probe.assert_not_called()


def test_write_leaves_a_user_value_alone_with_docker_desktop(tmp_path):
    # Docker Desktop publishes ports on the Windows side; whatever the user set stays.
    (tmp_path / "browser-ice-address").write_text("192.168.1.50\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=False):
        assert neat.write_insight_browser_ice_address(tmp_path) == ""
    assert (tmp_path / "browser-ice-address").read_text() == "192.168.1.50\n"


def _write_in_nat_mode(config_dir):
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True):
        assert neat.write_insight_browser_ice_address(config_dir) == WSL_ADDRESS


SWITCHED_AWAY_FROM_NAT = pytest.mark.parametrize("reachable, local_engine", [
    ("", True),  # mirrored or another networking mode
    (WSL_ADDRESS, False),  # Docker Desktop
], ids=["mirrored-mode", "docker-desktop"])


@SWITCHED_AWAY_FROM_NAT
def test_switching_away_removes_the_address_sima_cli_wrote(tmp_path, reachable, local_engine):
    _write_in_nat_mode(tmp_path)
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=reachable), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=local_engine):
        assert neat.write_insight_browser_ice_address(tmp_path) == ""
    # Without the file Insight falls back to CONTAINER_HOST_IP.
    assert list(tmp_path.iterdir()) == []


@SWITCHED_AWAY_FROM_NAT
def test_switching_away_keeps_a_value_changed_by_hand(tmp_path, reachable, local_engine):
    _write_in_nat_mode(tmp_path)
    (tmp_path / "browser-ice-address").write_text("127.0.0.1\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=reachable), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=local_engine):
        assert neat.write_insight_browser_ice_address(tmp_path) == ""
    assert sorted(p.name for p in tmp_path.iterdir()) == ["browser-ice-address"]
    assert (tmp_path / "browser-ice-address").read_text() == "127.0.0.1\n"


def test_a_failed_record_write_leaves_the_address_unchanged(tmp_path):
    _write_in_nat_mode(tmp_path)
    record = tmp_path / ".browser-ice-address.sima-cli"
    record.unlink()
    record.mkdir()  # the record cannot be replaced
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value="172.28.160.9"), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True), \
         pytest.raises(OSError):
        neat.write_insight_browser_ice_address(tmp_path)
    assert (tmp_path / "browser-ice-address").read_text() == f"{WSL_ADDRESS}\n"


def test_a_failed_address_write_keeps_the_replaced_address_recorded(tmp_path):
    _write_in_nat_mode(tmp_path)
    replace_file = neat._replace_file

    def address_write_fails(path, content):
        if path.name == "browser-ice-address":
            raise OSError("interrupted")
        replace_file(path, content)

    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value="172.28.160.9"), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True), \
         patch.object(neat, "_replace_file", side_effect=address_write_fails), \
         pytest.raises(OSError):
        neat.write_insight_browser_ice_address(tmp_path)
    assert (tmp_path / "browser-ice-address").read_text() == f"{WSL_ADDRESS}\n"

    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=""):
        neat.write_insight_browser_ice_address(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_the_record_keeps_only_the_current_and_replaced_addresses(tmp_path):
    for address in ["172.28.160.1", "172.28.160.2", "172.28.160.3"]:
        with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=address), \
             patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True):
            neat.write_insight_browser_ice_address(tmp_path)
    assert (tmp_path / ".browser-ice-address.sima-cli").read_text().split() == ["172.28.160.2", "172.28.160.3"]
    assert (tmp_path / "browser-ice-address").read_text() == "172.28.160.3\n"


def test_switching_away_after_the_file_was_deleted_by_hand(tmp_path):
    _write_in_nat_mode(tmp_path)
    (tmp_path / "browser-ice-address").unlink()
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=""):
        assert neat.write_insight_browser_ice_address(tmp_path) == ""
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("result, local", [
    (_Completed(0, "Ubuntu 24.04.5 LTS\n"), True),
    (_Completed(0, "Docker Desktop\n"), False),
    (_Completed(1, ""), False),
    (_Completed(0, "\n"), False),
    (FileNotFoundError("docker"), False),
])
def test_engine_probe_accepts_only_a_confirmed_local_engine(result, local):
    with _run_probe(result) as run:
        assert neat._docker_engine_runs_in_this_distro() is local
    assert run.call_args.args[0] == ["docker", "info", "--format", "{{.OperatingSystem}}"]


def test_setup_on_wsl_keeps_devkit_address_for_container_and_windows_address_for_browser(tmp_path):
    with patch.object(neat, "_is_port_available", return_value=True), \
         patch.object(neat, "_ensure_certificates", return_value=(tmp_path / "cert.pem", tmp_path / "key.pem")), \
         patch.object(neat, "_detect_webrtc_host_ip", return_value=TUNNEL_ADDRESS), \
         patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True):
        config = neat.prepare_neat_container_run(str(tmp_path), "sdk-latest")

    assert config.webrtc_host_ip == TUNNEL_ADDRESS
    assert config.browser_ice_address == WSL_ADDRESS
    assert (Path(config.config_host_dir) / "browser-ice-address").read_text() == f"{WSL_ADDRESS}\n"
    docker_cmd = []
    neat.append_neat_docker_args(docker_cmd, config)
    assert f"CONTAINER_HOST_IP={TUNNEL_ADDRESS}" in docker_cmd


def _inspect_with_config_mount(config_dir):
    return {"Mounts": [{"Source": str(config_dir), "Destination": network_doctor.INSIGHT_CONFIG_MOUNT}]}


def test_starting_an_existing_container_refreshes_the_wsl_address(tmp_path):
    (tmp_path / "browser-ice-address").write_text("172.20.0.5\n")
    with patch.object(network_doctor, "inspect_container", return_value=_inspect_with_config_mount(tmp_path)), \
         patch.object(network_doctor, "stale_saved_port_binding_conflicts", return_value=[]), \
         patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True):
        network_doctor.ensure_existing_neat_container_startable("sdk-latest")
    assert (tmp_path / "browser-ice-address").read_text() == f"{WSL_ADDRESS}\n"


def test_starting_an_existing_container_keeps_the_override_in_mirrored_mode(tmp_path):
    # Mirrored mode with the default hostAddressLoopback=false: the adapter holds
    # the Windows host's address, and only the loopback override works.
    (tmp_path / "browser-ice-address").write_text("127.0.0.1\n")
    sys_net, addrs = _host(tmp_path / "host", MIRRORED_MODE)
    with patch.object(network_doctor, "inspect_container", return_value=_inspect_with_config_mount(tmp_path)), \
         patch.object(network_doctor, "stale_saved_port_binding_conflicts", return_value=[]), \
         patch.object(neat, "_is_wsl", return_value=True), \
         patch.object(neat, "_wsl_networking_mode", return_value="mirrored"), \
         patch.object(neat, "SYS_CLASS_NET", sys_net), \
         patch.object(psutil, "net_if_addrs", return_value=addrs), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True):
        network_doctor.ensure_existing_neat_container_startable("sdk-latest")
    assert (tmp_path / "browser-ice-address").read_text() == "127.0.0.1\n"


def test_starting_an_existing_container_survives_an_unwritable_config(tmp_path, capsys):
    with patch.object(network_doctor, "inspect_container", return_value=_inspect_with_config_mount(tmp_path)), \
         patch.object(network_doctor, "stale_saved_port_binding_conflicts", return_value=[]), \
         patch.object(network_doctor, "write_insight_browser_ice_address", side_effect=PermissionError("denied")):
        network_doctor.ensure_existing_neat_container_startable("sdk-latest")
    assert "Could not update the Insight browser ICE address" in capsys.readouterr().out


def test_starting_a_container_without_insight_writes_nothing(tmp_path):
    with patch.object(network_doctor, "inspect_container", return_value={"Mounts": []}), \
         patch.object(network_doctor, "stale_saved_port_binding_conflicts", return_value=[]), \
         patch.object(network_doctor, "write_insight_browser_ice_address") as write:
        network_doctor.ensure_existing_neat_container_startable("sdk-latest")
    write.assert_not_called()
