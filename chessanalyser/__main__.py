import logging
import sys
from pathlib import Path

from . import log as applog

applog.setup()  # first, so that even an import error below is logged

from PySide6.QtGui import QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from .config import APP_ID, APP_NAME, DB_FILE, Settings  # noqa: E402
from .db import Database  # noqa: E402
from .mainwindow import MainWindow  # noqa: E402

log = logging.getLogger(__name__)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_ID)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName(APP_ID)  # lets KDE match the window to its .desktop entry/icon
    app.setWindowIcon(QIcon(str(Path(__file__).parent / "assets" / "icon.svg")))
    settings = Settings.load()
    applog.log_startup(settings)
    window = MainWindow(settings, Database(DB_FILE))
    window.show()
    code = app.exec()
    log.info("Chess Analyser closed (exit code %d)", code)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.critical("Chess Analyser failed", exc_info=True)
        raise
