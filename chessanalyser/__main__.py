import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from .config import APP_ID, APP_NAME, DB_FILE, Settings
from .db import Database
from .mainwindow import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_ID)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName(APP_ID)  # lets KDE match the window to its .desktop entry/icon
    app.setWindowIcon(QIcon(str(Path(__file__).parent / "assets" / "icon.svg")))
    window = MainWindow(Settings.load(), Database(DB_FILE))
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
