"""SQLite-backed application settings service."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSettings

from storage.db import DatabaseRuntime
from storage.models import AppSetting


class SettingsService:
    def __init__(self, db_runtime: DatabaseRuntime) -> None:
        self.db_runtime = db_runtime

    def value(self, key: str, default: Any = None) -> Any:
        with self.db_runtime.session_factory() as session:
            item = session.get(AppSetting, key)
            if item is None:
                return default
            return self._deserialize(item.value_type, item.value_json, default)

    def setValue(self, key: str, value: Any) -> None:
        value_type, value_json = self._serialize(value)
        with self.db_runtime.session_factory() as session:
            item = session.get(AppSetting, key)
            if item is None:
                item = AppSetting(key=key, value_type=value_type, value_json=value_json)
                session.add(item)
            else:
                item.value_type = value_type
                item.value_json = value_json
            session.commit()

    def remove(self, key: str) -> None:
        with self.db_runtime.session_factory() as session:
            item = session.get(AppSetting, key)
            if item is not None:
                session.delete(item)
                session.commit()

    def contains(self, key: str) -> bool:
        with self.db_runtime.session_factory() as session:
            return session.get(AppSetting, key) is not None

    def migrate_from_legacy_qsettings(self) -> bool:
        if self.value("system/migrated_from_qsettings", False):
            return False
        legacy = QSettings("AndroidAutomationPro", "DesktopUI")
        legacy_keys = legacy.allKeys()
        if not legacy_keys:
            self.setValue("system/migrated_from_qsettings", True)
            return False
        for key in legacy_keys:
            if self.contains(key):
                continue
            self.setValue(key, legacy.value(key))
        self.setValue("system/migrated_from_qsettings", True)
        return True

    def export_to_file(self, target_path: str | Path) -> Path:
        payload: dict[str, Any] = {}
        with self.db_runtime.session_factory() as session:
            items = session.query(AppSetting).order_by(AppSetting.key.asc()).all()
            for item in items:
                value = self._deserialize(item.value_type, item.value_json, None)
                payload[item.key] = self._export_friendly_value(value)
        output_path = Path(target_path)
        output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return output_path

    def import_from_file(self, source_path: str | Path) -> dict[str, Any]:
        payload = json.loads(Path(source_path).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Settings import file must contain a JSON object.")
        for key, value in payload.items():
            if isinstance(key, str):
                self.setValue(key, self._import_friendly_value(value))
        return payload

    def _serialize(self, value: Any) -> tuple[str, str]:
        if isinstance(value, (bytes, bytearray)):
            return "bytes", base64.b64encode(bytes(value)).decode("ascii")
        if value.__class__.__name__ == "QByteArray":
            return "bytes", base64.b64encode(bytes(value)).decode("ascii")
        if value is None:
            return "null", "null"
        if isinstance(value, bool):
            return "bool", json.dumps(value)
        if isinstance(value, int):
            return "int", json.dumps(value)
        if isinstance(value, float):
            return "float", json.dumps(value)
        if isinstance(value, str):
            return "str", json.dumps(value, ensure_ascii=False)
        if isinstance(value, (list, dict)):
            return "json", json.dumps(value, ensure_ascii=False)
        return "str", json.dumps(str(value), ensure_ascii=False)

    def _deserialize(self, value_type: str, value_json: str, default: Any) -> Any:
        if value_type == "bytes":
            try:
                return base64.b64decode(value_json.encode("ascii"))
            except Exception:
                return default
        if value_type == "null":
            return None
        try:
            payload = json.loads(value_json)
        except json.JSONDecodeError:
            return default
        return payload

    def _export_friendly_value(self, value: Any) -> Any:
        if isinstance(value, (bytes, bytearray)):
            return {"__type__": "bytes", "base64": base64.b64encode(bytes(value)).decode("ascii")}
        return value

    def _import_friendly_value(self, value: Any) -> Any:
        if isinstance(value, dict) and value.get("__type__") == "bytes" and "base64" in value:
            return base64.b64decode(str(value["base64"]).encode("ascii"))
        return value
