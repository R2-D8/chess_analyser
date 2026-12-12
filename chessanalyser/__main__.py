import sys
from pathlib import Path

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from .config import APP_ID, APP_NAME, DATA_DIR, DB_FILE, Settings
from .db import Database
from .mainwindow import MainWindow


def main() -> int:
    if sys.stderr is None:  # Windows without a console (pythonw): keep error messages in a file
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(DATA_DIR / "log.txt", "w", encoding="utf-8", buffering=1)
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
