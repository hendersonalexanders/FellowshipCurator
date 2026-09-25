"""Application entry point."""

import logging
import os
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from fellowship_curator import APP_NAME, __version__, db, paths
from fellowship_curator.integrations import discover
from fellowship_curator.repository import Repository
from fellowship_curator.runner import RunService
from fellowship_curator.ui.main_window import MainWindow

SMOKE_TEST_ENV = "FELLOWSHIP_SMOKE_TEST"
SMOKE_TEST_NO_INTEGRATIONS = 3


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # Smoke test (used to check packaged builds): start up against an in-memory DB, then quit.
    smoke_test = os.environ.get(SMOKE_TEST_ENV) == "1"
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)

    conn = db.connect(":memory:" if smoke_test else paths.db_path())
    try:
        repo = Repository(conn)
        registry = discover()
        logging.getLogger(__name__).info(
            "Loaded %d integration(s): %s", len(registry), ", ".join(sorted(registry))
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
