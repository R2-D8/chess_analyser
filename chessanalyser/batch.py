"""Batch analysis queue: deep-analyses queued games one by one, in the background.

- The queue is stored in the database, so it survives restarts and reboots.
- Each account has its own queue. The active account's queue runs first; once it is empty, the other
  accounts' queues run one after the other, in the order of the settings (main account first). A game added
  to the active account interrupts another account's game.
- Every analysed position is stored as soon as it is done, so an interrupted game
  (pause, preemption by a newer game, app closed) resumes where it stopped.
- Pauses while "Analyse game" runs or the live engine thinks (resumes by itself),
  when the user pauses it (remembered across restarts), or after a Stockfish error
  (until Resume, a settings change or the next start).
"""
from __future__ import annotations

import io
import logging
import time

import chess
import chess.engine
import chess.pgn
from PySide6.QtCore import QObject, QTimer, Signal

from . import analysis as an
from .config import Settings
from .db import Database
from .engine import GameAnalysisWorker

USER, MANUAL, LIVE, ERROR = "user", "manual", "live", "error"  # pause reasons

# Longest search of one position, in seconds. Now and then a search to a fixed depth hardly gets anywhere (seen in
# rook endgames, and in the 2nd-best check): one held up the queue for over two hours. What it found so far is kept.
MAX_DEEP_TIME = 120.0
MAX_ALT_TIME = 20.0

log = logging.getLogger(__name__)


def deep_limit(s: Settings) -> chess.engine.Limit:
    if s.analysis_mode == "time":
        return chess.engine.Limit(time=float(s.analysis_time))
    return chess.engine.Limit(depth=int(s.analysis_depth), time=MAX_DEEP_TIME)


def deep_done(entry: tuple[int, list] | None, s: Settings) -> bool:
    """Is a stored evaluation good enough to count as deep-analysed?"""
    if not entry:
        return False
    if s.analysis_mode == "depth":
        return entry[0] >= s.analysis_depth
    return entry[0] > s.quick_depth  # time mode: anything better than a quick-pass result


def alt_limit(s: Settings) -> chess.engine.Limit:
    """The 2nd-best check is a short search: it only has to tell 'only good move' from 'one of several'."""
    return chess.engine.Limit(depth=min(14, s.analysis_depth) if s.analysis_mode == "depth" else 14,
                              time=MAX_ALT_TIME)


def plan_game(boards: list[chess.Board], stored: dict, s: Settings) -> tuple[list[dict], list[str]]:
    """What still has to be analysed in a game's mainline.

    boards: all mainline positions (start included). stored: epd -> (depth, lines).
    Returns (deep items for GameAnalysisWorker, FENs needing the quick pass).
    """
    deep, quick, seen = [], [], set()
    book = True
    for i, b in enumerate(boards):
        if b.is_game_over():
            continue
        nxt = boards[i + 1] if i + 1 < len(boards) else None
        played = None
        if nxt is not None:
            # the boards are built by pushing the moves, so the move played is the last one of the next
            # board; trying every legal move instead made this slow enough to freeze the window
            played = nxt.move_stack[-1] if nxt.move_stack else None
            if played is None or played not in b.legal_moves:
                played = next((m for m in b.legal_moves if _after(b, m) == nxt.epd()), None)
        book = book and nxt is not None and an.in_book(nxt.epd())
        epd = b.epd()
        if epd in seen:
            continue
        seen.add(epd)
        entry = stored.get(epd)
        want_alt = an.STYLE == "chesscom" and played is not None and not book and b.legal_moves.count() > 1
        if not deep_done(entry, s):
            deep.append({"fen": b.fen(), "played": played.uci() if want_alt else None})
            if s.quick_depth and not (entry and entry[0] >= s.quick_depth):
                quick.append(b.fen())
        elif want_alt and an.needs_alt_line(b, played, entry, False):
            deep.append({"fen": b.fen(), "played": played.uci(), "alt_only": True})
    return deep, quick


def _after(board: chess.Board, move: chess.Move) -> str:
    b = board.copy(stack=False)
    b.push(move)
    return b.epd()


def game_boards(g: dict) -> list[chess.Board]:
    game = chess.pgn.read_game(io.StringIO(g["pgn"]))
    if game is None:
        return []
    boards = [game.board()]
    for move in game.mainline_moves():
        b = boards[-1].copy(stack=False)
        b.push(move)
        boards.append(b)
    return boards


def describe(s: Settings) -> str:
    return f"depth {s.analysis_depth}" if s.analysis_mode == "depth" else f"{s.analysis_time}s/position"


class BatchManager(QObject):
    changed = Signal()  # queue, progress or pause state changed
    position_stored = Signal(str, str)  # game url, epd
    game_done = Signal(str)  # url
    failed = Signal(str)

    def __init__(self, db: Database, settings: Settings, parent=None):
        super().__init__(parent)
        self.db = db
        self.settings = settings
        if settings.main_account:
            db.queue_adopt(settings.main_account)
        self.account = settings.username
        self.queue: list[dict] = db.queue_list(self.account)
        self.paused: set[str] = {USER} if db.get_meta("batch_paused") == "1" else set()
        self.error = ""  # why the batch stopped (ERROR pause)
        self.worker: GameAnalysisWorker | None = None
        self.current_url: str | None = None
        self.current_game: dict | None = None
        self.current_account = ""  # whose queue that game is in: not always the active account's
        self.progress = (0, 0)  # positions done, total (for the current game)
        self._stopping: set[GameAnalysisWorker] = set()
        self._closed = False  # set on shutdown: never start a new worker after that
        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        self._resume_timer.timeout.connect(self._schedule)
        QTimer.singleShot(1500, self._schedule)  # start shortly after the window is up
        log.info("Batch queue of %r: %d game(s)%s, at %s, low priority %s", self.account, len(self.queue),
                 ", paused by the user (remembered from an earlier session)" if self.paused else "",
                 describe(settings), settings.batch_low_priority)

    # ------------------------------------------------------------------ queue editing
    def urls(self) -> list[str]:
        return [g["url"] for g in self.queue]

    def contains(self, url: str) -> bool:
        return any(g["url"] == url for g in self.queue)

    def other_accounts(self) -> list[str]:
        """In the order their queues run. The queue of an account removed from the settings is kept, but waits."""
        return [a for a in self.settings.accounts if a.lower() != self.account.lower()]

    def waiting_elsewhere(self) -> int:
        """Games in the other accounts' queues."""
        return sum(self.db.queue_count(a) for a in self.other_accounts())

    def runs_other_account(self) -> bool:
        return self.worker is not None and self.current_account.lower() != self.account.lower()

    def add_for(self, account: str, games: list[dict]) -> None:
        """Put new games at the front of any account's queue. An account that isn't active waits for its turn."""
        if account.lower() == self.account.lower():
            self.add(games, front=True)
            return
        if not games:
            return
        self.db.queue_add(account, games, front=True)
        log.info("Queued %d game(s) at the front for %r (not active), %d in its queue", len(games), account,
                 self.db.queue_count(account))
        log.debug("Queued: %s", [g["url"] for g in games])
        if self.worker is not None and self.current_account.lower() == account.lower() \
                and self.current_url != games[0]["url"]:
            log.info("A game went to the front: switching to it")
            self._stop_worker()
        self.changed.emit()
        self._schedule()

    def add(self, games: list[dict], front: bool = False) -> None:
        if not games:
            return
        self.db.queue_add(self.account, games, front=front)
        self.queue = self.db.queue_list(self.account)
        log.info("Queued %d game(s)%s for %r, %d in the queue", len(games), " at the front" if front else "",
                 self.account, len(self.queue))
        log.debug("Queued: %s", [g["url"] for g in games])
        if self.runs_other_account():
            log.info("%r has games again: interrupting %r's queue", self.account, self.current_account)
            self._stop_worker()
        elif front and self.worker is not None and self.queue and self.queue[0]["url"] != self.current_url:
            log.info("A game went to the front: switching to it")
            self._stop_worker()  # newest first: switch now (partial results are already stored)
        self.changed.emit()
        self._schedule()

    def remove(self, urls: list[str]) -> None:
        self.db.queue_remove(self.account, urls)
        self.queue = self.db.queue_list(self.account)
        log.info("Removed %d game(s) from the queue, %d left", len(urls), len(self.queue))
        if self.current_url in urls and not self.runs_other_account():
            self._stop_worker()
        self.changed.emit()
        self._schedule()

    def move_to_front(self, urls: list[str]) -> None:
        games = [g for u in urls for g in self.queue if g["url"] == u]
        self.add(games, front=True)

    def clear(self) -> None:
        log.info("Queue of %r cleared", self.account)
        self.db.queue_clear(self.account)
        self.queue = []
        if not self.runs_other_account():
            self._stop_worker()
        self.changed.emit()
        self._schedule()  # the other accounts' turn

    def set_account(self, account: str) -> None:
        """Make another account's queue go first. If it has games, a game of another account is interrupted,
        and resumes where it stopped when its turn comes (finished positions are already stored)."""
        if account.lower() == self.account.lower():
            self.account = account
            return
        self.account = account
        self.queue = self.db.queue_list(account)
        if self.queue and self.runs_other_account():
            self._stop_worker()
        log.info("Batch switched to %r's queue: %d game(s)", account, len(self.queue))
        self.changed.emit()
        self._schedule()

    # ------------------------------------------------------------------ pausing
    def pause(self, reason: str, error: str = "") -> None:
        """Pause for `reason` (USER, MANUAL, LIVE or ERROR with its message). The batch runs again
        once every reason is gone."""
        self._resume_timer.stop()
        if reason == ERROR:
            self.error = error
        if reason not in self.paused:
            self.paused.add(reason)
            # the live engine pauses the batch at every move you look at: only worth a debug line
            log.log(logging.DEBUG if reason == LIVE else logging.INFO, "Batch paused (%s)%s; now paused for: %s",
                    reason, f": {error}" if error else "", ", ".join(sorted(self.paused)))
            if reason == USER:
                self.db.set_meta("batch_paused", "1")
            self._stop_worker()
            self.changed.emit()

    def resume(self, reason: str, delay_ms: int = 0) -> None:
        if reason not in self.paused:
            return
        self.paused.discard(reason)
        if reason == ERROR:
            self.error = ""
        log.log(logging.DEBUG if reason == LIVE else logging.INFO, "Batch pause (%s) lifted%s; %s",
                reason, f", restarting in {delay_ms / 1000:g} s" if delay_ms and not self.paused else "",
                f"still paused for: {', '.join(sorted(self.paused))}" if self.paused else "nothing holds it now")
        if reason == USER:
            self.db.set_meta("batch_paused", "0")
        self.changed.emit()
        # a delay avoids restarting Stockfish for every step while browsing with the live engine
        self._resume_timer.start(delay_ms)

    def apply_settings(self, settings: Settings) -> None:
        self.settings = settings
        log.info("Batch settings: %s, threads %d, hash %d MB, low priority %s, Stockfish %s", describe(settings),
                 settings.threads, settings.hash_mb, settings.batch_low_priority, settings.stockfish_path)
        if self.worker is not None:
            self._stop_worker()  # restart with the new depth / threads
        self.resume(ERROR)  # the settings may have fixed it: try again
        self._schedule()

    def status(self) -> str:
        if not self.queue and not self.waiting_elsewhere():
            return "Queue empty"
        if ERROR in self.paused:
            return f"Stopped after an error: {self.error.rstrip('.')}. Press Resume to try again"
        if USER in self.paused:
            return "Paused"
        if MANUAL in self.paused:
            return "Paused while “Analyse game” runs"
        if LIVE in self.paused:
            return "Paused while the live engine thinks"
        if self.worker is not None:
            return f"Analysing {self.current_account}'s queue" if self.runs_other_account() else "Analysing"
        return "Waiting…"

    # ------------------------------------------------------------------ running
    def _stop_worker(self) -> None:
        if self.worker is not None:
            log.debug("Stopping the batch worker (%s)", self.current_url)
            self.worker.cancel()
            self._stopping.add(self.worker)
            self.worker = None
            self._forget_current()
            self.progress = (0, 0)

    def _forget_current(self) -> None:
        self.current_url = self.current_game = None
        self.current_account = ""

    def _schedule(self) -> None:
        if self._closed or self.worker is not None or self.paused or self._stopping:
            # a stopping worker re-schedules when it has finished
            log.debug("Batch not starting a game: %s", "app closing" if self._closed else
                      "already running" if self.worker is not None else
                      f"paused for {', '.join(sorted(self.paused))}" if self.paused else
                      f"waiting for {len(self._stopping)} worker(s) to stop")
            return
        for account in [self.account, *self.other_accounts()]:
            for g in self.db.queue_list(account):
                boards = game_boards(g)
                stored = self.db.get_evals([b.epd() for b in boards])
                items, _quick = plan_game(boards, stored, self.settings)
                if items:
                    self._start(account, g, items, sum(not b.is_game_over() for b in boards))
                    return
                log.info("%s is already analysed", g["url"])  # e.g. manually
                self._finish_game(account, g["url"])
        log.debug("Batch queues are empty")
        self.changed.emit()

    def _start(self, account: str, g: dict, items: list[dict], total: int) -> None:
        url = g["url"]
        worker = GameAnalysisWorker(self.settings, [("Batch", deep_limit(self.settings), items)], multipv=1,
                                    alt_limit=alt_limit(self.settings),
                                    low_priority=self.settings.batch_low_priority, name="batch")
        done_before = max(0, total - len(items))
        state = {"failed": ""}
        started = time.monotonic()
        log.info("Batch: analysing %s (%d of %d positions still to do, %d in the queue of %r)", url, len(items),
                 total, self.db.queue_count(account), account)

        def stored(epd: str, depth: int, lines: list) -> None:
            if self.db.put_eval(epd, depth, lines):
                self.position_stored.emit(url, epd)

        def progress(_name: str, done: int, _total: int) -> None:
            if worker is self.worker:
                self.progress = (done_before + done, total)
                self.changed.emit()

        def failed(msg: str) -> None:
            state["failed"] = msg
            log.error("Batch worker failed on %s: %s", url, msg)
            self.failed.emit(msg)

        def finished() -> None:
            worker.wait()  # 'finished' fires just before the thread ends; don't drop it early
            self._stopping.discard(worker)
            if worker is self.worker:
                self.worker = None
                self._forget_current()
                if state["failed"]:
                    self.pause(ERROR, state["failed"])  # don't loop on a broken engine
                    return
                log.info("Batch: finished %s in %.0f s", url, time.monotonic() - started)
                self._finish_game(account, url)
            else:
                log.debug("Stopped batch worker for %s ended after %.0f s", url, time.monotonic() - started)
            self._schedule()

        worker.position_done.connect(stored)
        worker.alt_done.connect(lambda epd, line: self.db.add_alt_line(epd, line)
                                and self.position_stored.emit(url, epd))
        worker.progress.connect(progress)
        worker.failed.connect(failed)
        worker.finished.connect(finished)
        self.worker = worker
        self.current_url, self.current_game, self.current_account = url, g, account
        self.progress = (done_before, total)
        worker.start()
        self.changed.emit()

    def _finish_game(self, account: str, url: str) -> None:
        self.db.set_analysed(url, describe(self.settings))
        self.db.queue_remove(account, [url])
        if account.lower() == self.account.lower():
            self.queue = [g for g in self.queue if g["url"] != url]
        self.game_done.emit(url)
        self.changed.emit()

    def shutdown(self) -> None:
        """Stop for good (app closing). Finished positions are already stored."""
        if not self._closed:
            log.info("Batch shutting down (%d game(s) left in the queue)", len(self.queue))
        self._closed = True
        self._resume_timer.stop()
        self._stop_worker()
        for w in list(self._stopping):
            if not w.wait(30000):
                log.warning("A batch worker did not stop within 30 s")
