"""Batch analysis queue: deep-analyses queued games one by one, in the background.

- The queue is stored in the database, so it survives restarts and reboots.
- Each account has its own queue; only the active account's queue runs.
- Every analysed position is stored as soon as it is done, so an interrupted game
  (pause, preemption by a newer game, app closed) resumes where it stopped.
- Pauses while "Analyse game" runs or the live engine thinks (resumes by itself),
  or when the user pauses it (remembered across restarts).
"""
from __future__ import annotations

import io

import chess
import chess.engine
import chess.pgn
from PySide6.QtCore import QObject, QTimer, Signal

from . import analysis as an
from .config import Settings
from .db import Database
from .engine import GameAnalysisWorker

USER, MANUAL, LIVE = "user", "manual", "live"


def deep_limit(s: Settings) -> chess.engine.Limit:
    if s.analysis_mode == "time":
        return chess.engine.Limit(time=float(s.analysis_time))
    return chess.engine.Limit(depth=int(s.analysis_depth))


def deep_done(entry: tuple[int, list] | None, s: Settings) -> bool:
    """Is a stored evaluation good enough to count as deep-analysed?"""
    if not entry:
        return False
    if s.analysis_mode == "depth":
        return entry[0] >= s.analysis_depth
    return entry[0] > s.quick_depth  # time mode: anything better than a quick-pass result


def alt_limit(s: Settings) -> chess.engine.Limit:
    """The 2nd-best check is a short search: it only has to tell 'only good move' from 'one of several'."""
    return chess.engine.Limit(depth=min(14, s.analysis_depth) if s.analysis_mode == "depth" else 14)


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


def game_boards(db: Database, g: dict) -> list[chess.Board]:
    pgn = db.get_tree(g["url"]) or g["pgn"]
    game = chess.pgn.read_game(io.StringIO(pgn))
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
        self.worker: GameAnalysisWorker | None = None
        self.current_url: str | None = None
        self.progress = (0, 0)  # positions done, total (for the current game)
        self._stopping: set[GameAnalysisWorker] = set()
        self._closed = False  # set on shutdown: never start a new worker after that
        self._resume_timer = QTimer(self)
        self._resume_timer.setSingleShot(True)
        self._resume_timer.timeout.connect(self._schedule)
        QTimer.singleShot(1500, self._schedule)  # start shortly after the window is up

    # ------------------------------------------------------------------ queue editing
    def urls(self) -> list[str]:
        return [g["url"] for g in self.queue]

    def contains(self, url: str) -> bool:
        return any(g["url"] == url for g in self.queue)

    def add(self, games: list[dict], front: bool = False) -> None:
        if not games:
            return
        self.db.queue_add(self.account, games, front=front)
        self.queue = self.db.queue_list(self.account)
        if front and self.worker is not None and self.queue and self.queue[0]["url"] != self.current_url:
            self._stop_worker()  # newest first: switch now (partial results are already stored)
        self.changed.emit()
        self._schedule()

    def remove(self, urls: list[str]) -> None:
        self.db.queue_remove(self.account, urls)
        self.queue = self.db.queue_list(self.account)
        if self.current_url in urls:
            self._stop_worker()
        self.changed.emit()
        self._schedule()

    def move_to_front(self, urls: list[str]) -> None:
        games = [g for u in urls for g in self.queue if g["url"] == u]
        self.add(games, front=True)

    def clear(self) -> None:
        self.db.queue_clear(self.account)
        self.queue = []
        self._stop_worker()
        self.changed.emit()

    def set_account(self, account: str) -> None:
        """Switch to another account's queue. The other queue keeps its games, and its
        current game resumes where it stopped (finished positions are already stored)."""
        if account.lower() == self.account.lower():
            self.account = account
            return
        self._stop_worker()
        self.account = account
        self.queue = self.db.queue_list(account)
        self.changed.emit()
        self._schedule()

    # ------------------------------------------------------------------ pausing
    def pause(self, reason: str) -> None:
        self._resume_timer.stop()
        if reason not in self.paused:
            self.paused.add(reason)
            if reason == USER:
                self.db.set_meta("batch_paused", "1")
            self._stop_worker()
            self.changed.emit()

    def resume(self, reason: str, delay_ms: int = 0) -> None:
        if reason not in self.paused:
            return
        self.paused.discard(reason)
        if reason == USER:
            self.db.set_meta("batch_paused", "0")
        self.changed.emit()
        # a delay avoids restarting Stockfish for every step while browsing with the live engine
        self._resume_timer.start(delay_ms)

    def apply_settings(self, settings: Settings) -> None:
        self.settings = settings
        if self.worker is not None:
            self._stop_worker()  # restart with the new depth / threads
        self._schedule()

    def status(self) -> str:
        if not self.queue:
            return "Queue empty"
        if USER in self.paused:
            return "Paused"
        if MANUAL in self.paused:
            return "Paused while “Analyse game” runs"
        if LIVE in self.paused:
            return "Paused while the live engine thinks"
        if self.worker is not None:
            return "Analysing"
        return "Waiting…"

    # ------------------------------------------------------------------ running
    def _stop_worker(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            self._stopping.add(self.worker)
            self.worker = None
            self.current_url = None
            self.progress = (0, 0)

    def _schedule(self) -> None:
        if self._closed or self.worker is not None or self.paused or self._stopping:
            return  # a stopping worker re-schedules when it has finished
        s = self.settings
        while self.queue:
            g = self.queue[0]
            boards = game_boards(self.db, g)
            stored = self.db.get_evals([b.epd() for b in boards])
            items, _quick = plan_game(boards, stored, s)
            if not items:  # already done (e.g. analysed manually)
                self._finish_game(g["url"])
                continue
            self._start(g, items, sum(not b.is_game_over() for b in boards))
            return
        self.changed.emit()

    def _start(self, g: dict, items: list[dict], total: int) -> None:
        url = g["url"]
        worker = GameAnalysisWorker(self.settings, [("Batch", deep_limit(self.settings), items)], multipv=1,
                                    alt_limit=alt_limit(self.settings),
                                    low_priority=self.settings.batch_low_priority)
        done_before = max(0, total - len(items))
        state = {"failed": False}

        def stored(epd: str, depth: int, lines: list) -> None:
            if self.db.put_eval(epd, depth, lines):
                self.position_stored.emit(url, epd)

        def progress(_name: str, done: int, _total: int) -> None:
            if worker is self.worker:
                self.progress = (done_before + done, total)
                self.changed.emit()

        def failed(msg: str) -> None:
            state["failed"] = True
            self.failed.emit(msg)

        def finished() -> None:
            worker.wait()  # 'finished' fires just before the thread ends; don't drop it early
            self._stopping.discard(worker)
            if worker is self.worker:
                self.worker = None
                self.current_url = None
                if state["failed"]:
                    self.pause(USER)  # don't loop on a broken engine; user can resume
                    return
                self._finish_game(url)
            self._schedule()

        worker.position_done.connect(stored)
        worker.alt_done.connect(lambda epd, line: self.db.add_alt_line(epd, line)
                                and self.position_stored.emit(url, epd))
        worker.progress.connect(progress)
        worker.failed.connect(failed)
        worker.finished.connect(finished)
        self.worker = worker
        self.current_url = url
        self.progress = (done_before, total)
        worker.start()
        self.changed.emit()

    def _finish_game(self, url: str) -> None:
        self.db.set_analysed(url, describe(self.settings))
        self.db.queue_remove(self.account, [url])
        self.queue = [g for g in self.queue if g["url"] != url]
        self.game_done.emit(url)
        self.changed.emit()

    def shutdown(self) -> None:
        """Stop for good (app closing). Finished positions are already stored."""
        self._closed = True
        self._resume_timer.stop()
        self._stop_worker()
        for w in list(self._stopping):
            w.wait(30000)
