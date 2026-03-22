"""ADB-based local device discovery."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class DiscoveredDevice:
    serial: str
    status: str
    model: Optional[str] = None
    device_name: Optional[str] = None
    transport_id: Optional[str] = None


class AdbDiscoveryError(RuntimeError):
    pass


def discover_devices(adb_path: str) -> list[DiscoveredDevice]:
    try:
        result = subprocess.run(
            [adb_path, "devices", "-l"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except FileNotFoundError as exc:
        raise AdbDiscoveryError(f"ADB not found: {adb_path}") from exc
    except subprocess.TimeoutExpired as exc:
        raise AdbDiscoveryError("ADB device discovery timed out") from exc

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise AdbDiscoveryError(stderr or "ADB returned a non-zero exit code")

    devices: list[DiscoveredDevice] = []
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices attached"):
            continue

        parts = line.split()
        if len(parts) < 2:
            continue

        serial = parts[0]
        status = parts[1]
        extras: dict[str, str] = {}
        for item in parts[2:]:
            if ":" not in item:
                continue
            key, value = item.split(":", 1)
            extras[key] = value

        devices.append(
            DiscoveredDevice(
                serial=serial,
                status=status,
                model=extras.get("model"),
                device_name=extras.get("device"),
                transport_id=extras.get("transport_id"),
            )
        )

    return devices
