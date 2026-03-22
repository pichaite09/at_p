"""Application bootstrap for the desktop UI."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
PACKAGES_ROOT = PROJECT_ROOT / "packages"
if str(PACKAGES_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGES_ROOT))

from PySide6.QtWidgets import QApplication, QMessageBox

from application.config import AppConfig, load_config
from observability.logging_config import configure_logging
from storage.db import DatabaseRuntime, build_sqlite_runtime, initialize_database
from ui.main_window import MainWindow


logger = logging.getLogger(__name__)


def _ensure_runtime_dirs(config: AppConfig) -> None:
    for path in (config.data_dir, config.log_dir, config.artifact_dir):
        path.mkdir(parents=True, exist_ok=True)


def run() -> int:
    config = load_config(PROJECT_ROOT)
    _ensure_runtime_dirs(config)
    log_file = configure_logging(config.log_dir, config.app_env)
    db_runtime = build_sqlite_runtime(config.db_path)
    initialize_database(db_runtime)

    logger.info("Application bootstrap complete")
    logger.info("Using database at %s", db_runtime.path)
    logger.info("Writing logs to %s", log_file)

    app = QApplication(sys.argv)
    app.setApplicationName(config.app_name)
    app.setOrganizationName("AndroidAutomationPro")

    window = MainWindow(config=config, db_runtime=db_runtime, log_file=log_file)
    window.show()

    try:
        return app.exec()
    except Exception as exc:  # pragma: no cover - defensive UI guard
        logger.exception("Application crashed")
        QMessageBox.critical(None, config.app_name, f"Application crashed: {exc}")
        return 1
