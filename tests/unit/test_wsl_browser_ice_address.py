"""On WSL2, Insight's browser WebRTC candidate must be the distro address Windows can reach."""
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

_Addr = namedtuple("_Addr", "family address")


class _RouteProbe:
    """Stands in for the UDP socket used to read the default route's source address."""

    def __init__(self, source=None, error=None):
        self.source = source
        self.error = error
        self.closed = False

    def connect(self, _address):
        if self.error:
            raise self.error

    def getsockname(self):
        return (self.source, 40123)

    def close(self):
        self.closed = True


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


def _reachable(tmp_path, interfaces, route_source):
    sys_net, addrs = _host(tmp_path, interfaces)
    with patch.object(neat, "_is_wsl", return_value=True), \
         patch.object(neat, "SYS_CLASS_NET", sys_net), \
         patch.object(psutil, "net_if_addrs", return_value=addrs), \
         patch.object(neat, "_default_route_source_ipv4", return_value=route_source):
        return neat._wsl_windows_reachable_ipv4()


NAT_MODE = [
    ("lo", 1, False, "127.0.0.1"),
    ("eth0", 2, True, WSL_ADDRESS),
    ("docker0", 4, False, "172.17.0.1"),
    ("br-921a89a7800b", 5, False, "172.20.0.1"),
]


def test_reachable_address_is_empty_off_wsl():
    with patch.object(neat, "_is_wsl", return_value=False), \
         patch.object(neat, "_network_adapter_ipv4s") as adapters, \
         patch.object(neat, "_default_route_source_ipv4") as route:
        assert neat._wsl_windows_reachable_ipv4() == ""
    adapters.assert_not_called()
    route.assert_not_called()


def test_nat_mode_uses_eth0(tmp_path):
    assert _reachable(tmp_path, NAT_MODE, route_source=WSL_ADDRESS) == WSL_ADDRESS


@pytest.mark.parametrize("tunnel", [
    ("tailscale0", 3, False, VPN_ADDRESS),
    ("cloudex0", 3, False, TUNNEL_ADDRESS),
    ("wg-anything", 3, False, TUNNEL_ADDRESS),
])
def test_a_vpn_owning_the_default_route_is_never_chosen(tmp_path, tunnel):
    # A full-tunnel VPN takes the default route; its address is unreachable from
    # Windows whatever the interface is called.
    assert _reachable(tmp_path, NAT_MODE + [tunnel], route_source=tunnel[3]) == WSL_ADDRESS


def test_mirrored_mode_prefers_the_adapter_carrying_the_default_route(tmp_path):
    mirrored = [
        ("eth0", 2, True, "192.168.56.1"),
        ("eth1", 3, True, "10.0.0.42"),
    ]
    assert _reachable(tmp_path, mirrored, route_source="10.0.0.42") == "10.0.0.42"


def test_without_a_default_route_the_first_adapter_is_used(tmp_path):
    assert _reachable(tmp_path, NAT_MODE, route_source="") == WSL_ADDRESS


def test_no_adapter_address_writes_nothing(tmp_path):
    no_ipv4 = [("lo", 1, False, "127.0.0.1"), ("eth0", 2, True, None), ("docker0", 4, False, "172.17.0.1")]
    assert _reachable(tmp_path, no_ipv4, route_source="172.17.0.1") == ""


def test_default_route_source_reads_the_probe_and_closes_it():
    probe = _RouteProbe(source=WSL_ADDRESS)
    with patch.object(neat.socket, "socket", return_value=probe):
        assert neat._default_route_source_ipv4() == WSL_ADDRESS
    assert probe.closed


def test_default_route_source_is_empty_without_a_route():
    probe = _RouteProbe(error=OSError("Network is unreachable"))
    with patch.object(neat.socket, "socket", return_value=probe):
        assert neat._default_route_source_ipv4() == ""
    assert probe.closed


def test_write_replaces_a_stale_wsl_address(tmp_path):
    (tmp_path / "browser-ice-address").write_text("172.20.0.5\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=True):
        assert neat.write_insight_browser_ice_address(tmp_path) == WSL_ADDRESS
    assert (tmp_path / "browser-ice-address").read_text() == f"{WSL_ADDRESS}\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["browser-ice-address"]


def test_write_leaves_a_provisioned_address_alone_off_wsl(tmp_path):
    (tmp_path / "browser-ice-address").write_text("54.12.34.56\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=""), \
         patch.object(neat, "_docker_engine_runs_in_this_distro") as engine_probe:
        assert neat.write_insight_browser_ice_address(tmp_path) == ""
    assert (tmp_path / "browser-ice-address").read_text() == "54.12.34.56\n"
    engine_probe.assert_not_called()


def test_write_leaves_the_file_alone_with_docker_desktop(tmp_path):
    # Docker Desktop publishes ports on the Windows side; whatever the user set stays.
    (tmp_path / "browser-ice-address").write_text("192.168.1.50\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS), \
         patch.object(neat, "_docker_engine_runs_in_this_distro", return_value=False):
        assert neat.write_insight_browser_ice_address(tmp_path) == ""
    assert (tmp_path / "browser-ice-address").read_text() == "192.168.1.50\n"


class _DockerInfo:
    def __init__(self, returncode, stdout):
        self.returncode = returncode
        self.stdout = stdout


@pytest.mark.parametrize("result, local", [
    (_DockerInfo(0, "Ubuntu 24.04.5 LTS\n"), True),
    (_DockerInfo(0, "Docker Desktop\n"), False),
    (_DockerInfo(1, ""), False),
    (_DockerInfo(0, "\n"), False),
    (FileNotFoundError("docker"), False),
])
def test_engine_probe_accepts_only_a_confirmed_local_engine(result, local):
    outcome = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
    with patch.object(neat.subprocess, "run", **outcome) as run:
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
