"""Application entry point."""

import logging
import os
import sys
from importlib.resources import files
from logging.handlers import RotatingFileHandler

from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from fellowship_curator import APP_NAME, APP_SLUG, __version__, db, paths
from fellowship_curator.integrations import discover, is_release_build
from fellowship_curator.repository import Repository
from fellowship_curator.runner import RunService
from fellowship_curator.ui.main_window import MainWindow

SMOKE_TEST_ENV = "FELLOWSHIP_SMOKE_TEST"
SMOKE_TEST_NO_INTEGRATIONS = 3


def _configure_logging(to_file: bool) -> None:
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # None under pythonw / the packaged app
        handlers.append(logging.StreamHandler())
    if to_file:
        log_file = paths.log_path()
        handlers.append(
            RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def _app_icon() -> QIcon:
    return QIcon(str(files("fellowship_curator").joinpath("resources/icon.png")))


def _set_windows_app_id() -> None:
    """Give the process its own taskbar identity, so Windows shows our icon (not
    Python's) when running from source, and groups windows under the app."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(f"{APP_SLUG}.app")


def main() -> int:
    # Smoke test (used to check packaged builds): start up against an in-memory DB, then quit.
    smoke_test = os.environ.get(SMOKE_TEST_ENV) == "1"
    _configure_logging(to_file=not smoke_test)
    _set_windows_app_id()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setWindowIcon(_app_icon())

    conn = db.connect(":memory:" if smoke_test else paths.db_path())
    try:
        repo = Repository(conn)
        registry = discover()
        logging.getLogger(__name__).info(
            "%s %s (%s build). Loaded %d integration(s): %s", APP_NAME, __version__,
            "release" if is_release_build() else "development", len(registry),
            ", ".join(sorted(registry)),
        )
        window = MainWindow(repo, RunService(repo, registry))
        window.show()
        QTimer.singleShot(0, window.bring_to_front)  # once the native window exists
        if smoke_test:
            QTimer.singleShot(0, app.quit)
            app.exec()
            return 0 if registry else SMOKE_TEST_NO_INTEGRATIONS
        return app.exec()
    finally:
        conn.close()
