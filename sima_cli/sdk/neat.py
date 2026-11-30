import http.client
import ipaddress
import json
import os
import platform
import random
import secrets
import shutil
import socket
import ssl
import subprocess
import time
import webbrowser
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import click
from rich.console import Console
from rich.panel import Panel

from sima_cli.utils.net import get_local_ip_candidates
from sima_cli.sdk.browser_ca import publish_browser_ca


NEAT_PORT_MAP_SCHEMA = "sima.neat.port-map.v1"
NEAT_PORT_SEARCH_START = 18000
NEAT_PORT_SEARCH_END = 30000
NEAT_DOCKER_RETRY_LIMIT = 3
NEAT_MEDIAMTX_RTSP_TRANSPORTS = "tcp"
NEAT_WEBRTC_UDP_SEARCH_START = 40000
NEAT_WEBRTC_UDP_SEARCH_END = 65535
DEFAULT_INSIGHT_VIDEO_CHANNELS = 4
MAX_INSIGHT_VIDEO_CHANNELS = 80
NEAT_WEBRTC_UDP_PORTS_PER_CHANNEL = 2
EDGEMATIC_STUDIO_CONTAINER_PORT = 8088
# Named in the setup summary, not published: the sidecar hands the browser a
# container-side port, so these only work identity-mapped.
EDGEMATIC_STUDIO_TERMINAL_PORT_RANGE = "8761-8770"
CODE_UI_SECRET_BYTES = 32
CODE_UI_CREDENTIAL_CACHE_FILE = "sdk-code-ui-tokens.json"
INSIGHT_BROWSER_ICE_ADDRESS_FILE = "browser-ice-address"
# The address sima-cli last wrote, to tell its own value from one set by hand.
GENERATED_BROWSER_ICE_ADDRESS_FILE = ".browser-ice-address.sima-cli"
SYS_CLASS_NET = Path("/sys/class/net")
WSLINFO = "/bin/wslinfo"
console = Console()


@dataclass
class NeatRunConfig:
    port_map: Dict
    port_args: List[str]
    config_host_dir: str
    cert_host_dir: str
    port_map_host_path: str
    cert_file_host_path: str
    key_file_host_path: str
    webrtc_host_ip: str = ""
    browser_ice_address: str = ""
    code_ui_token: str = ""
    code_server_without_password: bool = False
    code_ui_supported: bool = True
    code_ui_backend: str = "openvscode"
    code_ui_container_name: str = ""
    code_ui_base_url: str = ""
    edgematic_studio_installed: bool = False


def _can_bind_tcp(port: int) -> bool:
    if not _can_bind_socket(socket.AF_INET, socket.SOCK_STREAM, "0.0.0.0", port):
        return False
    if socket.has_ipv6 and not _can_bind_socket(socket.AF_INET6, socket.SOCK_STREAM, "::", port):
        return False
    return True


def _can_bind_udp(port: int) -> bool:
    if not _can_bind_socket(socket.AF_INET, socket.SOCK_DGRAM, "0.0.0.0", port):
        return False
    if socket.has_ipv6 and not _can_bind_socket(socket.AF_INET6, socket.SOCK_DGRAM, "::", port):
        return False
    return True


def _can_bind_socket(family: socket.AddressFamily, sock_type: socket.SocketKind, host: str, port: int) -> bool:
    with socket.socket(family, sock_type) as sock:
        if family == socket.AF_INET6 and hasattr(socket, "IPV6_V6ONLY"):
            # Check IPv6 separately. A dual-stack bind can fail on some systems
            # after an IPv4 probe even when the port is actually free.
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        if sock_type == socket.SOCK_STREAM:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _is_port_available(port: int, protocol: str) -> bool:
    if protocol == "tcp":
        return _can_bind_tcp(port)
    if protocol == "udp":
        return _can_bind_udp(port)
    raise ValueError(f"Unsupported protocol: {protocol}")


def _allocate_single_port(preferred: int, protocol: str, reserved: set) -> int:
    preferred_key = (protocol, preferred)
    if preferred_key not in reserved and _is_port_available(preferred, protocol):
        reserved.add(preferred_key)
        return preferred

    for _ in range(2000):
        candidate = random.randint(NEAT_PORT_SEARCH_START, NEAT_PORT_SEARCH_END)
        candidate_key = (protocol, candidate)
        if candidate_key in reserved:
            continue
        if _is_port_available(candidate, protocol):
            reserved.add(candidate_key)
            return candidate

    raise RuntimeError(f"Could not allocate a free {protocol.upper()} host port")


def _is_range_available(start: int, end: int, protocol: str, reserved: set) -> bool:
    return all((protocol, port) not in reserved and _is_port_available(port, protocol) for port in range(start, end + 1))


def _reserve_range(start: int, end: int, protocol: str, reserved: set) -> None:
    reserved.update((protocol, port) for port in range(start, end + 1))


def _allocate_port_range(preferred_start: int, preferred_end: int, protocol: str, reserved: set) -> Tuple[int, int]:
    size = preferred_end - preferred_start + 1
    if _is_range_available(preferred_start, preferred_end, protocol, reserved):
        _reserve_range(preferred_start, preferred_end, protocol, reserved)
        return preferred_start, preferred_end

    max_start = NEAT_PORT_SEARCH_END - size + 1
    candidates = list(range(NEAT_PORT_SEARCH_START, max_start + 1))
    random.shuffle(candidates)
    for start in candidates:
        end = start + size - 1
        if _is_range_available(start, end, protocol, reserved):
            _reserve_range(start, end, protocol, reserved)
            return start, end

    raise RuntimeError(f"Could not allocate a contiguous {size}-port {protocol.upper()} host range")


def _allocate_first_available_port_range(
    search_start: int,
    search_end: int,
    size: int,
    protocol: str,
    reserved: set,
    label: str,
) -> Tuple[int, int]:
    run_start = None
    run_length = 0

    for port in range(search_start, search_end + 1):
        available = (protocol, port) not in reserved and _is_port_available(port, protocol)
        if available:
            if run_start is None:
                run_start = port
            run_length += 1
            if run_length == size:
                end = port
                _reserve_range(run_start, end, protocol, reserved)
                return run_start, end
            continue

        run_start = None
        run_length = 0

    raise RuntimeError(
        f"Could not allocate a contiguous {size}-port {protocol.upper()} range for {label} "
        f"between {search_start} and {search_end}."
    )


def allocate_neat_ports(
    no_insight: bool = False,
    reserved_ports: Optional[set] = None,
    insight_video_channels: int = DEFAULT_INSIGHT_VIDEO_CHANNELS,
    publish_edgematic_studio_port: bool = False,
) -> Tuple[Dict, List[str]]:
    if not isinstance(insight_video_channels, int) or isinstance(insight_video_channels, bool):
        raise ValueError("Insight video channels must be an integer")
    if not 1 <= insight_video_channels <= MAX_INSIGHT_VIDEO_CHANNELS:
        raise ValueError(
            f"Insight video channels must be between 1 and {MAX_INSIGHT_VIDEO_CHANNELS}"
        )

    reserved = set(reserved_ports or set())

    port_map = {
        "schema": NEAT_PORT_MAP_SCHEMA,
    }

    port_args = []

    if not no_insight:
        video_container_end = 9000 + insight_video_channels - 1
        metadata_container_end = 9100 + insight_video_channels - 1
        webrtc_port_count = insight_video_channels * NEAT_WEBRTC_UDP_PORTS_PER_CHANNEL
        port_map["insightVideoChannels"] = insight_video_channels
        port_map["cert"] = {
            "mount": "/sdk-cert",
            "certFile": "/sdk-cert/neat-sdk.pem",
            "keyFile": "/sdk-cert/neat-sdk-key.pem",
        }
        web_ssh = _allocate_single_port(8022, "tcp", reserved)
        rtsp_tcp = _allocate_single_port(8554, "tcp", reserved)
        main_ui = _allocate_single_port(9900, "tcp", reserved)
        code_ui = _allocate_single_port(9999, "tcp", reserved)
        code_ui_https = _allocate_single_port(10000, "tcp", reserved)
        video_ui = _allocate_single_port(8081, "tcp", reserved)
        webrtc_whip = _allocate_single_port(8889, "tcp", reserved)
        webrtc_whip_ice = _allocate_single_port(8189, "udp", reserved)
        video_udp_start, video_udp_end = _allocate_port_range(9000, video_container_end, "udp", reserved)
        metadata_udp_start, metadata_udp_end = _allocate_port_range(9100, metadata_container_end, "udp", reserved)
        webrtc_udp_start, webrtc_udp_end = _allocate_first_available_port_range(
            NEAT_WEBRTC_UDP_SEARCH_START,
            NEAT_WEBRTC_UDP_SEARCH_END,
            webrtc_port_count,
            "udp",
            reserved,
            "WebRTC",
        )

        port_map.update(
            {
                "mainUI": {"protocol": "tcp", "host": main_ui, "container": 9900},
                "codeUI": {"protocol": "tcp", "host": code_ui, "container": 9999},
                "codeUIHttps": {"protocol": "tcp", "host": code_ui_https, "container": 10000, "scheme": "https"},
                "videoUI": {"protocol": "tcp", "host": video_ui, "container": 8081},
                "webrtcWhip": {"protocol": "tcp", "host": webrtc_whip, "container": 8889},
                # Identity-mapped on purpose, like webRTC below: MediaMTX writes
                # this port into the ICE candidate in its SDP answer and Docker
                # forwards a remapped port without rewriting it, so the browser
                # would send media to a host port nothing had opened. Insight
                # reads this value back and binds the same number.
                "webrtcWhipIce": {"protocol": "udp", "host": webrtc_whip_ice, "container": webrtc_whip_ice},
                "webSSH": {"protocol": "tcp", "host": web_ssh, "container": 8022},
                "rtsp": {
                    "tcp": {"host": rtsp_tcp, "container": 8554},
                },
                "videoUDP": {
                    "protocol": "udp",
                    "containerStart": 9000,
                    "containerEnd": video_container_end,
                    "hostStart": video_udp_start,
                    "hostEnd": video_udp_end,
                },
                "metadataUDP": {
                    "protocol": "udp",
                    "containerStart": 9100,
                    "containerEnd": metadata_container_end,
                    "hostStart": metadata_udp_start,
                    "hostEnd": metadata_udp_end,
                },
                "webRTC": {
                    "protocol": "udp",
                    "containerStart": webrtc_udp_start,
                    "containerEnd": webrtc_udp_end,
                    "hostStart": webrtc_udp_start,
                    "hostEnd": webrtc_udp_end,
                },
            }
        )
        port_args.extend(
            [
                f"{web_ssh}:8022/tcp",
                f"{main_ui}:9900/tcp",
                f"{code_ui}:9999/tcp",
                f"{code_ui_https}:10000/tcp",
                f"{video_ui}:8081/tcp",
                f"{webrtc_whip}:8889/tcp",
                f"{webrtc_whip_ice}:{webrtc_whip_ice}/udp",
                f"{rtsp_tcp}:8554/tcp",
                f"{video_udp_start}-{video_udp_end}:9000-{video_container_end}/udp",
                f"{metadata_udp_start}-{metadata_udp_end}:9100-{metadata_container_end}/udp",
                f"{webrtc_udp_start}-{webrtc_udp_end}:{webrtc_udp_start}-{webrtc_udp_end}/udp",
            ]
        )

    # Settled before create, on by default: port maps are immutable afterwards.
    # --no-insight excludes it either way; Studio drives the Insight APIs.
    if publish_edgematic_studio_port and not no_insight:
        edgematic_studio = _allocate_single_port(EDGEMATIC_STUDIO_CONTAINER_PORT, "tcp", reserved)
        port_map["edgematicStudio"] = {
            "protocol": "tcp",
            "host": edgematic_studio,
            "container": EDGEMATIC_STUDIO_CONTAINER_PORT,
        }
        port_args.append(f"{edgematic_studio}:{EDGEMATIC_STUDIO_CONTAINER_PORT}/tcp")
    return port_map, port_args


def _is_usable_ipv4(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return bool(addr.version == 4 and not addr.is_loopback and not addr.is_multicast and not addr.is_unspecified)


def _collect_physical_ipv4s_for_certs() -> List[str]:
    hosts = []
    try:
        import psutil
    except Exception:
        return hosts

    blocked_prefixes = ("lo", "docker", "br-", "veth", "virbr", "tun", "tap", "utun", "wg", "tailscale", "zt", "vmnet", "vboxnet")
    for iface, addrs in psutil.net_if_addrs().items():
        name = iface.lower()
        if name.startswith(blocked_prefixes):
            continue
        for addr in addrs:
            if addr.family == socket.AF_INET and _is_usable_ipv4(addr.address):
                hosts.append(addr.address)
    return hosts


def _collect_all_ipv4s_for_certs() -> List[str]:
    """Every usable IPv4 on the host, INCLUDING VPN/tunnel interfaces.

    Unlike the advertised-URL selection (which deliberately prefers a physical
    interface), a certificate SAN should be inclusive: list every address the
    browser might connect to so HTTPS is trusted whether or not a VPN is up.
    Without this, a cert minted while a VPN was connected covers only the VPN IP
    (and vice versa), so toggling the VPN flips between "secure" and "not secure".
    """
    hosts = []
    try:
        import psutil
    except Exception:
        return hosts

    for _iface, addrs in psutil.net_if_addrs().items():
        for addr in addrs:
            if addr.family == socket.AF_INET and _is_usable_ipv4(addr.address):
                hosts.append(addr.address)
    return hosts


def _collect_cert_hosts(devkit_env: Optional[dict]) -> List[str]:
    hosts = ["localhost", "127.0.0.1"]
    if devkit_env and devkit_env.get("host_ip"):
        hosts.append(devkit_env["host_ip"])

    try:
        for _iface, ip in get_local_ip_candidates():
            if _is_usable_ipv4(ip):
                hosts.append(ip)
    except Exception:
        pass
    hosts.extend(_collect_physical_ipv4s_for_certs())
    # Include VPN/tunnel IPv4s too so the cert stays valid across VPN on/off.
    hosts.extend(_collect_all_ipv4s_for_certs())

    seen = set()
    return [host for host in hosts if host and not (host in seen or seen.add(host))]


def _detect_webrtc_host_ip(devkit_env: Optional[dict]) -> str:
    if devkit_env and devkit_env.get("host_ip"):
        return devkit_env["host_ip"]

    try:
        for _iface, ip in get_local_ip_candidates():
            if _is_usable_ipv4(ip):
                return ip
    except Exception:
        pass

    physical_ips = _collect_physical_ipv4s_for_certs()
    return physical_ips[0] if physical_ips else ""


def _detect_browser_host_ip() -> str:
    """Return the host IP to advertise/open for local browser access.

    DevKit sync may legitimately use a VPN/tunnel IP as the WebRTC/ICE host.
    Browser access to Docker-published SDK ports should prefer a physical host
    address so local setup output is not broken by VPN routing.
    """
    physical_ips = _collect_physical_ipv4s_for_certs()
    if physical_ips:
        return physical_ips[0]

    try:
        for iface, ip in get_local_ip_candidates():
            name = (iface or "").lower()
            if name.startswith(("lo", "docker", "br-", "veth", "virbr", "tun", "tap", "utun", "wg", "tailscale", "zt", "vmnet", "vboxnet")):
                continue
            if _is_usable_ipv4(ip):
                return ip
    except Exception:
        pass

    return "localhost"


def _is_wsl() -> bool:
    if os.getenv("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(errors="ignore").lower()
    except OSError:
        return False


def _os_release_ids() -> set:
    ids = set()
    path = Path("/etc/os-release")
    if not path.exists():
        return ids
    try:
        for line in path.read_text().splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key in {"ID", "ID_LIKE"}:
                ids.update(part.strip().strip('"').lower() for part in value.split())
    except OSError:
        pass
    return ids


def _os_release_value(name: str) -> str:
    path = Path("/etc/os-release")
    if not path.exists():
        return ""
    try:
        for line in path.read_text().splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key == name:
                return value.strip().strip('"')
    except OSError:
        # Best-effort OS detection: if /etc/os-release is unreadable, fall back to empty value.
        pass
    return ""


def _manual_mkcert_instructions() -> str:
    system = platform.system()
    if system == "Darwin":
        return "Install mkcert with: brew install mkcert"
    if system == "Windows":
        return "Install mkcert with: winget install FiloSottile.mkcert"
    if system == "Linux":
        return (
            "Install mkcert with: sudo apt-get update && sudo apt-get install -y mkcert libnss3-tools. "
            "On Ubuntu 20.04, enable universe first with: sudo add-apt-repository universe"
        )
    return "Install mkcert from https://github.com/FiloSottile/mkcert"


def _run_install_command(command: List[str]) -> None:
    subprocess.run(command, check=True)


def _install_mkcert_linux() -> None:
    ids = _os_release_ids()
    if not ({"ubuntu", "debian"} & ids):
        raise RuntimeError(f"Automatic mkcert install is only supported on Ubuntu/Debian Linux. {_manual_mkcert_instructions()}")

    if "ubuntu" in ids and _os_release_value("VERSION_ID") == "20.04":
        if not shutil.which("add-apt-repository"):
            _run_install_command(["sudo", "apt-get", "update"])
            _run_install_command(["sudo", "apt-get", "install", "-y", "software-properties-common"])
        _run_install_command(["sudo", "add-apt-repository", "-y", "universe"])

    _run_install_command(["sudo", "apt-get", "update"])
    _run_install_command(["sudo", "apt-get", "install", "-y", "mkcert", "libnss3-tools"])


def _install_mkcert(yes_to_all: bool, noninteractive: bool) -> str:
    click.secho(
        "⚠️  mkcert is required for Neat SDK local HTTPS certificates. Installing it may install host packages and modify the local trust store.",
        fg="yellow",
    )
    if not yes_to_all:
        if noninteractive:
            click.secho("ℹ️  Non-interactive mode: accepting default mkcert installation.", fg="cyan")
        else:
            response = input("Install mkcert now? [Y/n]: ").strip().lower()
            if response in {"n", "no"}:
                raise RuntimeError(f"mkcert is required. {_manual_mkcert_instructions()}")

    system = platform.system()
    if system == "Darwin":
        if not shutil.which("brew"):
            raise RuntimeError(f"Homebrew is required to install mkcert automatically. {_manual_mkcert_instructions()}")
        _run_install_command(["brew", "install", "mkcert"])
    elif system == "Linux":
        if _is_wsl():
            click.secho("⚠️  WSL detected. mkcert trust installed inside WSL may not trust certificates in Windows browsers.", fg="yellow")
        _install_mkcert_linux()
    elif system == "Windows":
        if shutil.which("winget"):
            _run_install_command(["winget", "install", "FiloSottile.mkcert"])
        elif shutil.which("choco"):
            _run_install_command(["choco", "install", "mkcert", "-y"])
        else:
            raise RuntimeError(f"No supported Windows mkcert installer found. {_manual_mkcert_instructions()}")
    else:
        raise RuntimeError(f"Automatic mkcert install is not supported on this platform. {_manual_mkcert_instructions()}")

    mkcert = shutil.which("mkcert")
    if not mkcert:
        raise RuntimeError(f"mkcert installation completed, but mkcert was not found on PATH. {_manual_mkcert_instructions()}")
    return mkcert


def _ensure_mkcert(yes_to_all: bool, noninteractive: bool) -> str:
    mkcert = shutil.which("mkcert")
    if mkcert:
        return mkcert
    return _install_mkcert(yes_to_all=yes_to_all, noninteractive=noninteractive)


def _run_mkcert_with_fallback(command: List[str], fallback_reason: str) -> bool:
    try:
        subprocess.run(command, check=True)
        return True
    except subprocess.CalledProcessError as e:
        click.secho(
            f"⚠️  mkcert could not {fallback_reason}: {e}. Falling back to a self-signed certificate.",
            fg="yellow",
        )
        return False


def _generate_self_signed_cert(cert_file: Path, key_file: Path, hosts: List[str]) -> None:
    openssl = shutil.which("openssl")
    if not openssl:
        raise RuntimeError(
            "mkcert trust-store setup failed and openssl is not available to generate a fallback self-signed certificate."
        )

    cn = hosts[0] if hosts else "localhost"
    san_entries = []
    for host in hosts:
        try:
            ipaddress.ip_address(host)
            san_entries.append(f"IP:{host}")
        except ValueError:
            san_entries.append(f"DNS:{host}")
    san = ",".join(san_entries or ["DNS:localhost"])

    subprocess.run([
        openssl,
        "req",
        "-x509",
        "-nodes",
        "-newkey",
        "rsa:2048",
        "-days",
        "825",
        "-keyout",
        str(key_file),
        "-out",
        str(cert_file),
        "-subj",
        f"/CN={cn}",
        "-addext",
        f"subjectAltName={san}",
    ], check=True)


def _ensure_certificates(cert_dir: Path, devkit_env: Optional[dict], yes_to_all: bool, noninteractive: bool) -> Tuple[Path, Path]:
    cert_dir.mkdir(parents=True, exist_ok=True)
    # Optional CA cleanup must not prevent issuing the HTTPS certificate.
    with suppress(OSError):
        (cert_dir / "sima-sdk-rootCA.pem").unlink(missing_ok=True)
    cert_file = cert_dir / "neat-sdk.pem"
    key_file = cert_dir / "neat-sdk-key.pem"
    hosts = _collect_cert_hosts(devkit_env)
    try:
        mkcert = _ensure_mkcert(yes_to_all=yes_to_all, noninteractive=noninteractive)
    except (RuntimeError, subprocess.CalledProcessError) as e:
        click.secho(
            f"⚠️  mkcert could not be installed: {e}. Falling back to a self-signed certificate.",
            fg="yellow",
        )
        _generate_self_signed_cert(cert_file, key_file, hosts)
        return cert_file, key_file

    if _run_mkcert_with_fallback([mkcert, "-install"], "install the local CA into the trust store"):
        subprocess.run(
            [mkcert, "-cert-file", str(cert_file), "-key-file", str(key_file), *hosts],
            check=True,
        )
        publish_browser_ca(cert_dir, mkcert)
    else:
        _generate_self_signed_cert(cert_file, key_file, hosts)
    return cert_file, key_file


def _cert_san_hosts(cert_file: Path) -> Optional[List[str]]:
    """Return the SAN entries of ``cert_file`` (both ``DNS:`` names and
    ``IP Address:`` addresses), or ``None`` when the cert can't be read (no
    openssl / parse error) so callers treat it as "unknown -> re-issue".
    """
    try:
        result = subprocess.run(
            ["openssl", "x509", "-noout", "-ext", "subjectAltName", "-in", str(cert_file)],
            capture_output=True, text=True, check=False,
        )
        text = result.stdout or ""
        if result.returncode != 0 or ("IP Address" not in text and "DNS" not in text):
            result = subprocess.run(
                ["openssl", "x509", "-noout", "-text", "-in", str(cert_file)],
                capture_output=True, text=True, check=False,
            )
            text = result.stdout or ""
    except OSError:
        return None
    # Parse the comma/newline-separated SAN entries as exact tokens (not
    # substrings) so 192.168.1.5 is not treated as covered by
    # IP Address:192.168.1.50.
    hosts = []
    for token in text.replace("\n", ",").split(","):
        token = token.strip()
        if token.startswith("IP Address:"):
            hosts.append(token[len("IP Address:"):].strip())
        elif token.startswith("DNS:"):
            hosts.append(token[len("DNS:"):].strip())
    return hosts


def _cert_covers_host(cert_file: Path, host_ip: str) -> bool:
    """Return True if the cert's SAN lists ``host_ip``. False on any failure
    (no openssl / parse error) so the caller re-issues to be safe."""
    if not host_ip:
        return False
    san = _cert_san_hosts(cert_file)
    return san is not None and host_ip in san


def _cert_covers_hosts(cert_file: Path, hosts: List[str]) -> bool:
    """Return True only if the cert's SAN covers **every** host in ``hosts``.

    On a re-point the set of host addresses can grow (e.g. a VPN/tunnel IP
    appears) while the primary host IP is unchanged. Checking the full expected
    list -- not just the primary IP -- ensures an older cert missing a newly
    discovered address is re-issued rather than skipped. Returns False on any
    failure so the caller re-issues to be safe; an empty ``hosts`` is treated as
    "nothing to verify -> covered" (the caller's no-host-IP guard already handles
    the do-nothing case).
    """
    wanted = [host for host in hosts if host]
    if not wanted:
        return True
    san = _cert_san_hosts(cert_file)
    if san is None:
        return False
    san_set = set(san)
    return all(host in san_set for host in wanted)


def _container_sdk_cert_dir(container_name: str) -> Optional[Path]:
    """Return the host directory bind-mounted to ``/sdk-cert`` in the running
    container, or ``None`` if it can't be determined.

    The ``/sdk-cert`` mount is fixed at ``docker run`` time to the workspace used
    *then*. We must re-issue into that exact directory, not one reconstructed
    from the current invocation's workspace -- otherwise a user re-running setup
    from a different workspace would write the new cert into an unmounted dir
    while the container keeps serving the old mounted one.
    """
    try:
        result = subprocess.run(
            ["docker", "inspect", "-f",
             '{{range .Mounts}}{{if eq .Destination "/sdk-cert"}}{{.Source}}{{end}}{{end}}',
             container_name],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    source = (result.stdout or "").strip()
    return Path(source) if source else None


def refresh_neat_certificates(
    workspace: str,
    container_name: str,
    devkit_env: Optional[dict],
    *,
    yes_to_all: bool = False,
    noninteractive: bool = False,
) -> bool:
    """Re-issue the mounted ``/sdk-cert`` certificate to cover the current host IP.

    On a DevKit re-point (or a host network change) the routed host IP changes,
    but the HTTPS cert mounted into the Neat container was signed once at
    container creation with the *old* IP in its SAN -- so the browser shows
    "Your connection is not private" on the new IP. The host owns the trusted
    mkcert CA, so the cert must be reissued *here* (not inside the container) to
    stay trusted; neat-insight is restarted separately (devkit.sh's refresh hook)
    to pick up the rewritten file from the bind-mounted cert dir.

    (Re)generates when the cert is **missing** (e.g. the user deleted it) or its
    SAN doesn't cover **every** currently expected host -- the primary host IP
    *and* all alternate addresses (e.g. VPN/tunnel IPs) -- so an older cert that
    covers only the primary IP is still refreshed. No-op (returns False) only when
    there is no usable host IP, or a valid cert already covers the full host list.
    Returns True when a cert was generated.
    """
    host_ip = (devkit_env or {}).get("host_ip", "")
    # Use the directory actually bind-mounted to /sdk-cert in the container, so a
    # re-issue lands where neat-insight reads it even if the current invocation's
    # workspace differs from the one the container was created with. Fall back to
    # the workspace-derived path (e.g. container not running / no mount).
    cert_dir = _container_sdk_cert_dir(container_name) \
        or (Path(workspace) / f".{container_name}" / "sdk-cert")
    if not host_ip:
        publish_browser_ca(cert_dir)
        return False
    cert_file = cert_dir / "neat-sdk.pem"
    # Re-issue unless the existing cert already covers the full set of hosts we
    # would issue for now (primary host IP + all alternate IPv4s incl. VPN/tunnel),
    # not just the primary host_ip -- otherwise a newly discovered address is
    # silently left out on a re-run.
    expected_hosts = _collect_cert_hosts(devkit_env)
    if cert_file.exists() and _cert_covers_hosts(cert_file, expected_hosts):
        publish_browser_ca(cert_dir)
        return False
    action = "Re-issuing" if cert_file.exists() else "Generating"
    print(f"🔐 {action} Neat SDK certificate for host IP {host_ip} ...")
    _ensure_certificates(
        cert_dir, devkit_env, yes_to_all=yes_to_all, noninteractive=noninteractive
    )
    return True


def _write_port_map(config_dir: Path, port_map: Dict) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "neat-port-map.json"
    path.write_text(json.dumps(port_map, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _write_insight_url_routing(config_dir: Path) -> None:
    """SDK setup starts in direct mode; hosted provisioning applies proxy later."""
    (config_dir / "url-routing").write_text("direct\n", encoding="utf-8")


def _wsl_networking_mode() -> str:
    """Return WSL's networking mode as wslinfo reports it ("nat", "mirrored", ...), or "" if unknown."""
    try:
        result = subprocess.run(
            [WSLINFO, "--networking-mode"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except FileNotFoundError:
        # WSL init links wslinfo at every boot since WSL 2.0.4, and stable WSL
        # releases before it offer only NAT networking.
        return "nat"
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip().lower()


def _network_adapter_ipv4s() -> List[str]:
    """Usable IPv4s on interfaces backed by a network device, in interface order.

    In WSL2 these are the Hyper-V adapters (hv_netvsc). VPN and tunnel
    interfaces (CloudEx WireGuard, Tailscale, OpenVPN), Docker bridges and veth
    pairs are virtual and have no device link, whatever they are named.
    """
    try:
        import psutil
    except Exception:
        return []

    adapters = []
    for iface, addrs in psutil.net_if_addrs().items():
        sys_iface = SYS_CLASS_NET / iface
        if not (sys_iface / "device").exists():
            continue
        try:
            ifindex = int((sys_iface / "ifindex").read_text().strip())
        except (OSError, ValueError):
            continue
        for addr in addrs:
            if addr.family == socket.AF_INET and _is_usable_ipv4(addr.address):
                adapters.append((ifindex, addr.address))
    return [address for _ifindex, address in sorted(adapters)]


def _wsl_windows_reachable_ipv4() -> str:
    """Return the IPv4 a Windows browser reaches this WSL2 distro at in NAT mode, or "".

    In NAT mode WSL2 forwards only TCP from Windows localhost into the distro,
    so a Windows browser can send WebRTC UDP to Docker-published ports only at
    the address of the distro's network adapter (eth0). A CloudEx or VPN tunnel
    address, which DevKit setup may choose as CONTAINER_HOST_IP, is routable
    inside the distro but not from Windows, even when the tunnel owns the
    default route, so only adapter addresses are considered.

    Any other mode returns "". In mirrored mode the adapters carry the Windows
    host's own addresses, which reach the distro only with hostAddressLoopback
    enabled (off by default), while 127.0.0.1 always does.
    """
    if not _is_wsl() or _wsl_networking_mode() != "nat":
        return ""
    adapter_ips = _network_adapter_ipv4s()
    return adapter_ips[0] if adapter_ips else ""


def _docker_engine_runs_in_this_distro() -> bool:
    """Return True when `docker info` reports an engine other than Docker Desktop.

    Docker Desktop runs its engine in its own WSL backend and publishes ports on
    the Windows side, so they may have no listener at this distro's adapter
    address. Anything not confirmed as a local engine counts as False.
    """
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.OperatingSystem}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    operating_system = (result.stdout or "").strip()
    return result.returncode == 0 and bool(operating_system) and "docker desktop" not in operating_system.lower()


def write_insight_browser_ice_address(config_dir: Path) -> str:
    """On WSL2 in NAT mode, point Insight's browser WebRTC candidates at the Windows-reachable address.

    Insight reads browser-ice-address at startup and advertises it to browsers
    (Video Viewer and webcam publishing) instead of CONTAINER_HOST_IP, which
    stays the DevKit-facing address. The WSL2 address can change when WSL
    restarts, so this runs before every container start, not only at create.
    Only an engine running inside the distro publishes ports on that address.

    Anywhere else nothing is written, and an address this function wrote
    earlier is removed, so a switch to mirrored mode or Docker Desktop returns
    Insight to its default. A value someone has changed since is kept.
    Returns the address written, or "" when nothing was written.
    """
    path = config_dir / INSIGHT_BROWSER_ICE_ADDRESS_FILE
    record = config_dir / GENERATED_BROWSER_ICE_ADDRESS_FILE
    address = _wsl_windows_reachable_ipv4()
    if not address or not _docker_engine_runs_in_this_distro():
        _remove_generated_browser_ice_address(path, record)
        return ""
    config_dir.mkdir(parents=True, exist_ok=True)
    # Record the address before writing it, together with the generated address
    # it replaces, so a failed or interrupted write leaves no generated address
    # unrecorded. The record never holds more than these two.
    owned = {address}
    current = _read_stripped(path)
    if current in _generated_browser_ice_addresses(record):
        owned.add(current)
    _replace_file(record, "".join(f"{owned_address}\n" for owned_address in sorted(owned)))
    _replace_file(path, f"{address}\n")
    return address


def _read_stripped(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _generated_browser_ice_addresses(record: Path) -> List[str]:
    try:
        return record.read_text(encoding="utf-8").split()
    except FileNotFoundError:
        return []


def _replace_file(path: Path, content: str) -> None:
    """Replace path atomically: Insight must never see browser-ice-address half-written."""
    staged = path.with_name(f".{path.name.lstrip('.')}.tmp")
    staged.write_text(content, encoding="utf-8")
    staged.replace(path)


def _remove_generated_browser_ice_address(path: Path, record: Path) -> None:
    """Remove a browser ICE address sima-cli wrote, unless it was changed since."""
    if not record.exists():
        return
    if _read_stripped(path) in _generated_browser_ice_addresses(record):
        path.unlink()
    record.unlink()


def _generate_code_ui_token() -> str:
    # OpenVSCode images pass the token as `--connection-token "<token>"` and read a value that
    # starts with "-" as an option: the server then rejects the token or prints usage and exits.
    # token_urlsafe starts with "-" in 1 of 64 tokens, so draw again until it does not.
    while True:
        token = secrets.token_urlsafe(CODE_UI_SECRET_BYTES)
        if not token.startswith("-"):
            return token


def _sima_cli_home() -> Path:
    return Path(os.environ.get("SIMA_CLI_HOME", str(Path.home() / ".sima-cli"))).expanduser()


def _code_ui_token_cache_path() -> Path:
    return _sima_cli_home() / CODE_UI_CREDENTIAL_CACHE_FILE


def _read_code_ui_token_cache() -> Dict:
    path = _code_ui_token_cache_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_code_ui_token_cache(
    container_name: str,
    base_url: str,
    secret: str,
    backend: str = "openvscode",
) -> Path:
    cache_dir = _sima_cli_home()
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        cache_dir.chmod(0o700)
    except OSError:
        pass

    cache = _read_code_ui_token_cache()
    entries = cache.setdefault("containers", {})
    if not isinstance(entries, dict):
        entries = {}
        cache["containers"] = entries
    host_port = int(base_url.rsplit(":", 1)[1])
    code_ui = {"host": host_port, "backend": backend}
    if backend == "code-server":
        code_ui.update({
            "password": secret,
            "url": f"{base_url}/?folder=/workspace",
        })
    else:
        code_ui.update({
            "token": secret,
            "url": f"{base_url}/?tkn={secret}&folder=/workspace",
        })
    entries[container_name] = {"codeUI": code_ui, "updated_at": int(time.time())}

    path = _code_ui_token_cache_path()
    path.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


def finalize_code_ui_auth(config: NeatRunConfig) -> None:
    """Persist credentials using the detected server's authentication contract."""
    if not config.code_ui_token or not config.code_ui_container_name or not config.code_ui_base_url:
        return
    _write_code_ui_token_cache(
        config.code_ui_container_name,
        config.code_ui_base_url,
        config.code_ui_token,
        config.code_ui_backend,
    )


def reserved_ports_from_neat_port_map(port_map: Dict) -> set:
    reserved = set()
    for entry in port_map.values():
        if not isinstance(entry, dict):
            continue
        protocol = entry.get("protocol")
        if protocol not in {"tcp", "udp"}:
            continue
        if "host" in entry:
            reserved.add((protocol, int(entry["host"])))
            continue
        if "hostStart" in entry and "hostEnd" in entry:
            reserved.update(
                (protocol, port)
                for port in range(int(entry["hostStart"]), int(entry["hostEnd"]) + 1)
            )
    rtsp = port_map.get("rtsp")
    if isinstance(rtsp, dict):
        for protocol, entry in rtsp.items():
            if protocol in {"tcp", "udp"} and isinstance(entry, dict) and "host" in entry:
                reserved.add((protocol, int(entry["host"])))
    return reserved


def prepare_neat_container_run(
    workspace: str,
    container_name: str,
    devkit_env: Optional[dict] = None,
    yes_to_all: bool = False,
    noninteractive: bool = False,
    no_insight: bool = False,
    minimal: bool = False,
    reserved_ports: Optional[set] = None,
    insight_video_channels: int = DEFAULT_INSIGHT_VIDEO_CHANNELS,
    publish_edgematic_studio_port: bool = False,
    code_server_without_password: bool = False,
) -> NeatRunConfig:
    no_insight = no_insight or minimal
    container_dir = Path(workspace) / f".{container_name}"
    config_dir = container_dir / "insight-config"
    cert_dir = container_dir / "sdk-cert"
    port_map, port_args = allocate_neat_ports(
        no_insight=no_insight,
        reserved_ports=reserved_ports,
        insight_video_channels=insight_video_channels,
        publish_edgematic_studio_port=publish_edgematic_studio_port,
    )
    if no_insight:
        return NeatRunConfig(
            port_map=port_map,
            port_args=port_args,
            config_host_dir="",
            cert_host_dir="",
            port_map_host_path="",
            cert_file_host_path="",
            key_file_host_path="",
            webrtc_host_ip="",
            code_server_without_password=code_server_without_password,
        )
    webrtc_host_ip = _detect_webrtc_host_ip(devkit_env)
    cert_file, key_file = _ensure_certificates(
        cert_dir,
        devkit_env=devkit_env,
        yes_to_all=yes_to_all,
        noninteractive=noninteractive,
    )
    code_ui_token = ""
    code_ui_url = ""
    code_ui = port_map.get("codeUI")
    if isinstance(code_ui, dict) and not code_server_without_password:
        code_ui_token = _generate_code_ui_token()
        code_ui_https = port_map.get("codeUIHttps")
        code_ui_url = f"http://localhost:{int(code_ui['host'])}"
        if isinstance(code_ui_https, dict):
            code_ui_url = f"https://localhost:{int(code_ui_https['host'])}"
    port_map_path = _write_port_map(config_dir, port_map)
    _write_insight_url_routing(config_dir)
    browser_ice_address = write_insight_browser_ice_address(config_dir)
    return NeatRunConfig(
        port_map=port_map,
        port_args=port_args,
        config_host_dir=str(config_dir),
        cert_host_dir=str(cert_dir),
        port_map_host_path=str(port_map_path),
        cert_file_host_path=str(cert_file),
        key_file_host_path=str(key_file),
        webrtc_host_ip=webrtc_host_ip,
        browser_ice_address=browser_ice_address,
        code_ui_token=code_ui_token,
        code_ui_container_name=container_name,
        code_ui_base_url=code_ui_url if isinstance(code_ui, dict) else "",
        code_server_without_password=code_server_without_password,
    )


def append_neat_docker_args(docker_cmd: List[str], config: NeatRunConfig) -> None:
    if config.port_args or config.config_host_dir:
        docker_cmd.extend(["-e", f"MTX_RTSPTRANSPORTS={NEAT_MEDIAMTX_RTSP_TRANSPORTS}"])
    if config.webrtc_host_ip:
        docker_cmd.extend(["-e", f"CONTAINER_HOST_IP={config.webrtc_host_ip}"])
    if config.code_server_without_password:
        docker_cmd.extend(["-e", "CODE_SERVER_WITHOUT_PASSWORD=1"])
    elif config.code_ui_token:
        docker_cmd.extend(["-e", f"CODE_SERVER_PASSWORD={config.code_ui_token}"])
        docker_cmd.extend(["-e", f"OPENVSCODE_SERVER_TOKEN={config.code_ui_token}"])
    cert_config = config.port_map.get("cert")
    if config.cert_host_dir and isinstance(cert_config, dict):
        docker_cmd.extend(["-e", f"CODE_SERVER_CERT={cert_config['certFile']}"])
        docker_cmd.extend(["-e", f"CODE_SERVER_CERT_KEY={cert_config['keyFile']}"])
        docker_cmd.extend(["-e", f"OPENVSCODE_SERVER_CERT={cert_config['certFile']}"])
        docker_cmd.extend(["-e", f"OPENVSCODE_SERVER_CERT_KEY={cert_config['keyFile']}"])
        code_ui_https = config.port_map.get("codeUIHttps")
        if isinstance(code_ui_https, dict):
            docker_cmd.extend(["-e", f"CODE_SERVER_HTTPS_PORT={code_ui_https['container']}"])
            docker_cmd.extend(["-e", f"OPENVSCODE_SERVER_HTTPS_PORT={code_ui_https['container']}"])
    editor_mappings = set()
    if config.code_server_without_password:
        for name in ("codeUI", "codeUIHttps"):
            entry = config.port_map.get(name)
            if isinstance(entry, dict):
                editor_mappings.add(f"{entry['host']}:{entry['container']}/{entry['protocol']}")
    for mapping in config.port_args:
        if mapping in editor_mappings:
            mapping = f"127.0.0.1:{mapping}"
        docker_cmd.extend(["-p", mapping])
    if config.config_host_dir:
        docker_cmd.extend(["-v", f"{config.config_host_dir}:/home/docker/.insight-config"])
    if config.cert_host_dir:
        docker_cmd.extend(["-v", f"{config.cert_host_dir}:/sdk-cert"])


def _code_ui_url(config: NeatRunConfig, display_host: str) -> str:
    port_map = config.port_map
    if not config.code_ui_supported or "codeUI" not in port_map:
        return ""

    display_entry = port_map.get("codeUIHttps") if config.cert_host_dir else None
    if not isinstance(display_entry, dict):
        display_entry = port_map["codeUI"]
    if config.code_server_without_password:
        display_host = "localhost"
    scheme = display_entry.get("scheme", "http")
    code_url = f"{scheme}://{display_host}:{display_entry['host']}"
    token = config.code_ui_token or port_map["codeUI"].get("token")
    if config.code_ui_backend == "code-server":
        code_url = f"{code_url}/?folder=/workspace"
    elif token:
        code_url = f"{code_url}/?tkn={token}&folder=/workspace"
    return code_url


def _wait_for_code_ui(code_url: str, timeout: float = 60.0) -> bool:
    """Wait for HTTP readiness on the published editor endpoint, not just TCP."""
    endpoint = urlsplit(code_url)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname:
        return False
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        kwargs = {"timeout": min(2.0, remaining)}
        connection_type = http.client.HTTPConnection
        if endpoint.scheme == "https":
            connection_type = http.client.HTTPSConnection
            # SDK certificates are self-signed. This token-free readiness probe
            # does not authenticate or change the browser's certificate policy.
            kwargs["context"] = ssl._create_unverified_context()
        connection = connection_type(endpoint.hostname, endpoint.port, **kwargs)
        try:
            # Do not send the URL's access token or follow redirects. Auth/login
            # responses also establish that the editor HTTP server is serving.
            connection.request("GET", "/")
            response = connection.getresponse()
            if 200 <= response.status < 400 or response.status in (401, 403):
                return True
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.5, remaining))


def _open_code_ui_if_browser_available(code_url: str) -> bool:
    if not code_url:
        return False
    try:
        webbrowser.get()
    except webbrowser.Error:
        return False
    with console.status("Waiting for the VS Code browser interface..."):
        ready = _wait_for_code_ui(code_url)
    if not ready:
        console.print(
            "[yellow]VS Code did not respond within 60 seconds. "
            "Browser launch skipped; try the URL below once startup completes.[/yellow]"
        )
        return False
    try:
        return bool(webbrowser.open(code_url))
    except Exception:
        return False


def _print_code_ui_panel(config: NeatRunConfig, code_url: str, opened: bool) -> None:
    if not code_url:
        return
    status = "Opened in your browser." if opened else "Open this URL in your browser."
    if config.code_server_without_password:
        security_lines = ["Password authentication disabled; editor ports bind to 127.0.0.1. Access through your authenticated gateway."]
    elif config.code_ui_backend == "code-server":
        security_lines = [
            f"[yellow]Password:[/yellow] {config.code_ui_token}",
            "Enter this password when code-server prompts you.",
            "Run neat inside the SDK to show the access details again.",
            "[yellow]Security:[/yellow] Keep this password private; the URL contains no credential.",
        ]
    else:
        security_lines = [
            "[yellow]Security:[/yellow] Do not share this URL. It contains a Code UI access token.",
        ]
    console.print(
        Panel(
            "\n".join(
                [
                    f"[bold]{status}[/bold]",
                    f"[cyan]{code_url}[/cyan]",
                    "",
                    *security_lines,
                ]
            ),
            title="VS Code Browser Access",
            border_style="cyan",
            expand=False,
        )
    )


def print_neat_setup_summary(config: NeatRunConfig) -> None:
    port_map = config.port_map
    rows = []
    display_host = _detect_browser_host_ip()
    web_scheme = "https" if config.cert_host_dir else "http"
    code_url = _code_ui_url(config, display_host)
    if "mainUI" in port_map:
        rows.append(("mainUI", f"{web_scheme}://{display_host}:{port_map['mainUI']['host']}"))
    if code_url:
        rows.append(("codeUI", code_url))
        if config.code_ui_backend == "code-server" and config.code_ui_token:
            rows.append(("codeUIPassword", config.code_ui_token))
        if "codeUIHttps" in port_map:
            editor_host = "localhost" if config.code_server_without_password else display_host
            rows.append(("codeUIHttp", f"http://{editor_host}:{port_map['codeUI']['host']}"))
    show_edgematic_studio = "edgematicStudio" in port_map
    studio_url = ""
    if show_edgematic_studio:
        # Studio serves plain HTTP; web_scheme tracks the Insight/Code UI certs.
        studio_url = f"http://{display_host}:{port_map['edgematicStudio']['host']}"
        if config.edgematic_studio_installed:
            rows.append(("edgematicStudio", studio_url))
        else:
            # --edgematic-studio-port, or a failed install, leaves nothing behind the mapping.
            rows.append(("edgematicStudio", f"{studio_url} (port published; Studio not installed)"))
    if "videoUI" in port_map:
        rows.append(("videoUI", f"{web_scheme}://{display_host}:{port_map['videoUI']['host']}"))
    if "webSSH" in port_map:
        rows.append(("webSSH", f"http://{display_host}:{port_map['webSSH']['host']}"))
    if "rtsp" in port_map:
        rows.append(("rtsp", f"rtsp://{display_host}:{port_map['rtsp']['tcp']['host']}"))
    if "videoUDP" in port_map:
        rows.append(
            ("videoUDP", "{}-{}/udp -> {}-{}/udp".format(
                port_map["videoUDP"]["hostStart"],
                port_map["videoUDP"]["hostEnd"],
                port_map["videoUDP"]["containerStart"],
                port_map["videoUDP"]["containerEnd"],
            ))
        )
    if "metadataUDP" in port_map:
        rows.append(
            ("metadataUDP", "{}-{}/udp -> {}-{}/udp".format(
                port_map["metadataUDP"]["hostStart"],
                port_map["metadataUDP"]["hostEnd"],
                port_map["metadataUDP"]["containerStart"],
                port_map["metadataUDP"]["containerEnd"],
            ))
        )
    if "webRTC" in port_map:
        rows.append(
            ("webRTC", "{}-{}/udp -> {}-{}/udp".format(
                port_map["webRTC"]["hostStart"],
                port_map["webRTC"]["hostEnd"],
                port_map["webRTC"]["containerStart"],
                port_map["webRTC"]["containerEnd"],
            ))
        )
    if config.webrtc_host_ip:
        rows.append(("iceHost", config.webrtc_host_ip))
    if config.browser_ice_address:
        rows.append(("browserIceHost", config.browser_ice_address))
    if config.port_map_host_path:
        rows.append(("config", config.port_map_host_path))
    if config.cert_host_dir:
        rows.append(("certs", config.cert_host_dir))

    print("🔌 Neat SDK port map:")
    if not rows:
        print("   No Neat SDK ports are mapped.")
        return

    name_width = max(len("Name"), *(len(name) for name, _ in rows))
    print(f"   {'Name'.ljust(name_width)} | Endpoint / Value")
    print(f"   {'-' * name_width}-+-{'-' * len('Endpoint / Value')}")
    for name, value in rows:
        print(f"   {name.ljust(name_width)} | {value}")
    if show_edgematic_studio and config.edgematic_studio_installed:
        print(
            "   Note: Edgematic Studio's device terminal is unavailable here — the browser connects "
            f"straight to a sidecar on container ports {EDGEMATIC_STUDIO_TERMINAL_PORT_RANGE}, which are not published."
        )
    if config.code_server_without_password:
        print("   Note: Editor URLs are local to this host; use the authenticated gateway for remote editor access. Other service URLs use the shown host address.")
    elif display_host == "localhost":
        print("   Note: Use localhost for local access, or replace it with this machine's external IP/DNS name for remote access.")
    else:
        print("   Note: Use the shown host IP for remote access, or replace it with localhost/127.0.0.1 for local access.")
    opened = _open_code_ui_if_browser_available(code_url)
    _print_code_ui_panel(config, code_url, opened)
    if show_edgematic_studio and config.edgematic_studio_installed:
        _print_edgematic_studio_panel(studio_url)


def _print_edgematic_studio_panel(studio_url: str) -> None:
    # Nothing restarts Studio with the container, so say how to bring it back.
    console.print(
        Panel(
            "\n".join(
                [
                    "[bold]Open this URL in your browser.[/bold]",
                    f"[cyan]{studio_url}[/cyan]",
                    "",
                    "Sign in to your coding agent from Studio's settings before the first chat.",
                    "If the page does not load, for example after a container restart,",
                    "run activate-edgematic-studio in the SDK container shell.",
                ]
            ),
            title="Edgematic Studio",
            border_style="cyan",
            expand=False,
        )
    )


def is_docker_port_collision_error(error_text: str) -> bool:
    normalized = (error_text or "").lower()
    markers = (
        "port is already allocated",
        "bind: address already in use",
        "ports are not available",
        "failed to bind",
        "listen tcp",
        "listen udp",
    )
    return any(marker in normalized for marker in markers)
