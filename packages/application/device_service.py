"""Application service for local device inventory."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from application.config import AppConfig
from devices.discovery import AdbDiscoveryError, discover_devices
from storage.db import DatabaseRuntime
from storage.models import Device


@dataclass(frozen=True)
class DeviceRefreshResult:
    discovered_count: int
    online_count: int
    offline_count: int
    devices: list[Device]
    error: str | None = None


class DeviceService:
    def __init__(self, config: AppConfig, db_runtime: DatabaseRuntime) -> None:
        self.config = config
        self.db_runtime = db_runtime

    def refresh_devices(self) -> DeviceRefreshResult:
        try:
            discovered = discover_devices(self.config.adb_path)
        except AdbDiscoveryError as exc:
            return DeviceRefreshResult(
                discovered_count=0,
                online_count=0,
                offline_count=0,
                devices=self.list_devices(),
                error=str(exc),
            )

        discovered_by_serial = {item.serial: item for item in discovered}
        now = datetime.now()

        with self.db_runtime.session_factory() as session:
            existing_devices = session.query(Device).all()
            existing_by_serial = {device.serial: device for device in existing_devices}

            for serial, record in discovered_by_serial.items():
                device = existing_by_serial.get(serial)
                if device is None:
                    device = Device(serial=serial, status=self._map_status(record.status))
                    session.add(device)
                    existing_by_serial[serial] = device

                device.name = record.model or record.device_name or serial
                if device.current_execution_id is None or device.status != "busy":
                    device.status = self._map_status(record.status)
                device.last_seen_at = now

            for serial, device in existing_by_serial.items():
                if serial not in discovered_by_serial and device.status != "disabled":
                    device.status = "offline"

            session.commit()
            devices = session.query(Device).order_by(Device.serial.asc()).all()

        online_count = sum(1 for item in devices if item.status != "offline")
        offline_count = sum(1 for item in devices if item.status == "offline")
        return DeviceRefreshResult(
            discovered_count=len(discovered),
            online_count=online_count,
            offline_count=offline_count,
            devices=devices,
        )

    def list_devices(self) -> list[Device]:
        with self.db_runtime.session_factory() as session:
            return session.query(Device).order_by(Device.serial.asc()).all()

    def get_device_by_serial(self, serial: str) -> Device | None:
        with self.db_runtime.session_factory() as session:
            return session.query(Device).filter(Device.serial == serial).one_or_none()

    @staticmethod
    def _map_status(adb_status: str) -> str:
        if adb_status == "device":
            return "idle"
        if adb_status in {"unauthorized", "offline"}:
            return "offline"
        return "error"
