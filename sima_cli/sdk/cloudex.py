"""Docker preflight checks for opt-in CloudEx tunnel access."""

import json
import subprocess


def container_has_cloudex_permissions(container_name: str) -> bool:
    """Inspect immutable settings, including when the container is stopped."""
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{json .HostConfig}}", container_name],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Cannot inspect CloudEx permissions for '{container_name}'; "
            "leaving existing containers unchanged."
        )
    try:
        config = json.loads(result.stdout)
        if not isinstance(config, dict):
            raise ValueError("HostConfig must be an object")
    except (ValueError, TypeError) as exc:
        raise RuntimeError(f"Cannot read CloudEx permissions for '{container_name}'.") from exc
    if config.get("Privileged"):
        return True
    added = {cap[4:] if cap.startswith("CAP_") else cap for cap in config.get("CapAdd") or []}
    dropped = {cap[4:] if cap.startswith("CAP_") else cap for cap in config.get("CapDrop") or []}
    # Docker applies explicit additions after drops; --cap-drop=ALL with
    # --cap-add=NET_ADMIN is a valid restricted configuration.
    network_admin = (
        "NET_ADMIN" not in dropped if "ALL" in added else "NET_ADMIN" in added
    )
    tun = any(
        device.get("PathInContainer") == "/dev/net/tun"
        and {"r", "w"} <= set(device.get("CgroupPermissions", ""))
        for device in config.get("Devices") or []
    )
    return bool(network_admin and tun)


def validate_cloudex_tun_device(image: str) -> None:
    """Check the daemon's device, which may be in a VM or on a remote host."""
    result = subprocess.run(
        ["docker", "run", "--rm", "--network=none", "--entrypoint", "/bin/sh",
         "--device=/dev/net/tun:/dev/net/tun", image, "-c", "test -c /dev/net/tun"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Cannot enable --enable-cloudex-inside-sdk: /dev/net/tun is not available "
            "to containers on the active Docker daemon. Enable TUN on the Docker host "
            "(or its Linux VM) and retry. Existing containers have not been removed. "
            + (result.stderr or result.stdout or "").strip()
        )
