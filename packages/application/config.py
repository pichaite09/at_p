"""Application configuration for the local desktop app."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass
class AppConfig:
    app_env: str
    app_name: str
    project_root: Path
    data_dir: Path
    log_dir: Path
    artifact_dir: Path
    db_path: Path
    adb_path: str

    def apply_overrides(self, values: dict[str, object]) -> None:
        if "app_name" in values and values["app_name"]:
            self.app_name = str(values["app_name"])
        if "app_env" in values and values["app_env"]:
            self.app_env = str(values["app_env"])
        if "adb_path" in values and values["adb_path"]:
            self.adb_path = str(values["adb_path"])
        if "data_dir" in values and values["data_dir"]:
            self.data_dir = self.project_root / str(values["data_dir"])
        if "log_dir" in values and values["log_dir"]:
            self.log_dir = self.project_root / str(values["log_dir"])
        if "artifact_dir" in values and values["artifact_dir"]:
            self.artifact_dir = self.project_root / str(values["artifact_dir"])


def load_config(project_root: Path) -> AppConfig:
    data_dir = project_root / os.getenv("APP_DATA_DIR", "var/data")
    log_dir = project_root / os.getenv("APP_LOG_DIR", "var/logs")
    artifact_dir = project_root / os.getenv("APP_ARTIFACT_DIR", "var/artifacts")
    db_path = project_root / os.getenv(
        "APP_DB_PATH", "var/data/android_automation_pro.sqlite3"
    )

    return AppConfig(
        app_env=os.getenv("APP_ENV", "development"),
        app_name=os.getenv("APP_NAME", "Android Automation Pro"),
        project_root=project_root,
        data_dir=data_dir,
        log_dir=log_dir,
        artifact_dir=artifact_dir,
        db_path=db_path,
        adb_path=os.getenv("ADB_PATH", "adb"),
    )
