"""On WSL2, Insight's browser WebRTC candidate must be the distro address Windows can reach."""
from pathlib import Path
from unittest.mock import patch

import pytest

from sima_cli.sdk import neat
from sima_cli.sdk import network_doctor

WSL_ADDRESS = "172.28.174.62"
TUNNEL_ADDRESS = "10.252.180.1"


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


def test_reachable_address_is_empty_off_wsl():
    with patch.object(neat, "_is_wsl", return_value=False), \
         patch.object(neat.socket, "socket") as make_socket:
        assert neat._wsl_windows_reachable_ipv4() == ""
    make_socket.assert_not_called()


def test_reachable_address_is_the_default_route_source_on_wsl():
    probe = _RouteProbe(source=WSL_ADDRESS)
    with patch.object(neat, "_is_wsl", return_value=True), \
         patch.object(neat.socket, "socket", return_value=probe):
        assert neat._wsl_windows_reachable_ipv4() == WSL_ADDRESS
    assert probe.closed


@pytest.mark.parametrize("probe", [
    _RouteProbe(error=OSError("Network is unreachable")),
    _RouteProbe(source="0.0.0.0"),
    _RouteProbe(source="127.0.0.1"),
])
def test_reachable_address_is_empty_without_a_usable_route(probe):
    with patch.object(neat, "_is_wsl", return_value=True), \
         patch.object(neat.socket, "socket", return_value=probe):
        assert neat._wsl_windows_reachable_ipv4() == ""
    assert probe.closed


def test_write_replaces_a_stale_wsl_address(tmp_path):
    (tmp_path / "browser-ice-address").write_text("172.20.0.5\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS):
        assert neat.write_insight_browser_ice_address(tmp_path) == WSL_ADDRESS
    assert (tmp_path / "browser-ice-address").read_text() == f"{WSL_ADDRESS}\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["browser-ice-address"]


def test_write_leaves_a_provisioned_address_alone_off_wsl(tmp_path):
    (tmp_path / "browser-ice-address").write_text("54.12.34.56\n")
    with patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=""):
        assert neat.write_insight_browser_ice_address(tmp_path) == ""
    assert (tmp_path / "browser-ice-address").read_text() == "54.12.34.56\n"


def test_setup_on_wsl_keeps_devkit_address_for_container_and_windows_address_for_browser(tmp_path):
    with patch.object(neat, "_is_port_available", return_value=True), \
         patch.object(neat, "_ensure_certificates", return_value=(tmp_path / "cert.pem", tmp_path / "key.pem")), \
         patch.object(neat, "_detect_webrtc_host_ip", return_value=TUNNEL_ADDRESS), \
         patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS):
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
         patch.object(neat, "_wsl_windows_reachable_ipv4", return_value=WSL_ADDRESS):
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
