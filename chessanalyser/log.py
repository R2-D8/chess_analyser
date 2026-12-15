"""Logging: everything goes to log.txt in the data folder (Help → Open log folder).

Logging something new from any module:

    import logging
    log = logging.getLogger(__name__)

    log.debug("details: %s", value)  # what happened, step by step
    log.info("Batch paused (%s)", reason)  # things worth knowing when reading a log later
    log.warning("chess.com request failed: %s", e)  # something went wrong, the app copes
    log.exception("Stockfish crashed")  # inside an except block: also writes the traceback

Use %-style arguments rather than f-strings: the text is only built if the line is written.
setup() is called once at startup; nothing else needs configuring. Every level is written to the file
(DEBUG included); a terminal, if there is one, gets INFO and up.

The file is rotated at MAX_BYTES, keeping BACKUPS older ones (log.txt.1 is the previous one). Uncaught
exceptions (also in threads and Qt slots), Qt's own warnings and hard crashes (faulthandler) end up there too.
"""
from __future__ import annotations

import faulthandler
import logging
import logging.handlers
import platform
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .config import DATA_DIR

LOG_FILE = DATA_DIR / "log.txt"
MAX_BYTES = 1_000_000
BACKUPS = 5
FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Libraries that are too chatty at DEBUG: python-chess logs every line Stockfish sends (thousands a second
# while thinking), urllib3 every connection (chesscom.py logs the requests itself).
QUIET = {"chess": logging.INFO, "urllib3": logging.INFO, "asyncio": logging.WARNING, "PIL": logging.INFO}

log = logging.getLogger(__name__)


class _LogFile(logging.handlers.RotatingFileHandler):
    """Rotating log file; a hard crash's traceback (faulthandler) goes into the current file too."""

    def __init__(self, path: Path):
        super().__init__(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8")
        self._crash_dumps()

    def doRollover(self) -> None:
        super().doRollover()
        self._crash_dumps()

    def _crash_dumps(self) -> None:
        if self.stream is not None:
            faulthandler.enable(self.stream, all_threads=True)


class _ToLog:
    """Stands in for stdout/stderr when there is no console (Windows, pythonw): print()s and
    stray error output go to the log instead of nowhere."""

    def __init__(self, logger: logging.Logger, level: int):
        self.logger, self.level = logger, level
        self._busy = threading.local()  # logging's own error output must not loop back here

    def write(self, text: str) -> int:
        if getattr(self._busy, "on", False):
            return len(text)
        self._busy.on = True
        try:
            for line in text.rstrip().splitlines():
                self.logger.log(self.level, line)
        finally:
            self._busy.on = False
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def setup() -> None:
    """Configure logging for the whole app. Call once, first thing at startup."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    formatter = logging.Formatter(FORMAT, DATE_FORMAT)
    try:
        file_handler = _LogFile(LOG_FILE)
    except OSError as e:  # e.g. read-only data folder: keep running, log to the terminal only
        file_handler = None
        print(f"Could not open the log file {LOG_FILE}: {e}", file=sys.__stderr__ or sys.stdout)
    if file_handler is not None:
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.DEBUG)
        root.addHandler(file_handler)

    if sys.stderr is not None:
        terminal = logging.StreamHandler(sys.stderr)
        terminal.setFormatter(formatter)
        terminal.setLevel(logging.INFO)
        root.addHandler(terminal)
    else:  # Windows without a console (pythonw)
        sys.stdout = _ToLog(logging.getLogger("stdout"), logging.INFO)
        sys.stderr = _ToLog(logging.getLogger("stderr"), logging.ERROR)

    for name, level in QUIET.items():
        logging.getLogger(name).setLevel(level)
    logging.captureWarnings(True)  # warnings.warn(...) -> logger "py.warnings"
    _install_hooks()


def _install_hooks() -> None:
    """Uncaught exceptions anywhere, and Qt's own messages, go to the log."""
    crash = logging.getLogger("crash")
    previous = sys.excepthook

    def excepthook(kind, value, tb):
        if issubclass(kind, KeyboardInterrupt):
            previous(kind, value, tb)
            return
        # PySide6 sends exceptions raised in slots here too: the app goes on, but it's a bug
        crash.critical("Uncaught exception", exc_info=(kind, value, tb))

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        crash.critical("Uncaught exception in thread %s", args.thread.name if args.thread else "?",
                       exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = excepthook
    threading.excepthook = thread_hook

    try:
        from PySide6.QtCore import QtMsgType, qInstallMessageHandler
    except ImportError:
        return  # PySide6 missing: the app's own import error says so, in the log
    qt = logging.getLogger("qt")
    levels = {QtMsgType.QtDebugMsg: logging.DEBUG, QtMsgType.QtInfoMsg: logging.INFO,
              QtMsgType.QtWarningMsg: logging.WARNING, QtMsgType.QtCriticalMsg: logging.ERROR,
              QtMsgType.QtFatalMsg: logging.CRITICAL}

    def qt_handler(mode, context, message):
        where = f" ({context.file}:{context.line})" if context.file else ""
        qt.log(levels.get(mode, logging.WARNING), "%s%s", message, where)

    qInstallMessageHandler(qt_handler)


def log_startup(settings) -> None:
    """A header for each session: versions, paths and settings, so a log sent by someone says enough."""
    from dataclasses import asdict

    import chess
    import PySide6
    from PySide6 import QtCore

    log.info("=" * 70)
    log.info("Chess Analyser starting (pid %d)", __import__("os").getpid())
    log.info("Python %s on %s (%s)", sys.version.split()[0], platform.platform(), platform.machine())
    log.info("PySide6 %s (Qt %s), python-chess %s", PySide6.__version__, QtCore.qVersion(), chess.__version__)
    log.info("App folder: %s", Path(__file__).resolve().parent)
    log.info("Data folder: %s", DATA_DIR)
    log.info("Settings: %s", asdict(settings))
    path = Path(settings.stockfish_path) if settings.stockfish_path else None
    if path is None:
        log.warning("No Stockfish path set")
    elif not path.is_file():
        log.warning("Stockfish not found at %s", path)


def name_thread(name: str) -> None:
    """Name the current thread in the log; call first thing in a QThread's run()."""
    threading.current_thread().name = name


@contextmanager
def timed(logger: logging.Logger, what: str, level: int = logging.DEBUG):
    """Log how long a block took, or that it failed (the exception is raised again):

        with timed(log, "Recognising image"):
            ...
    """
    start = time.perf_counter()
    try:
        yield
    except Exception as e:
        logger.warning("%s failed after %.2f s: %s", what, time.perf_counter() - start, e)
        raise
    logger.log(level, "%s took %.2f s", what, time.perf_counter() - start)
