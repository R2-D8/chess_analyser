"""Stockfish workers running in background threads.

GameAnalysisWorker: analyses a list of positions once (precomputed game analysis).
LiveEngine: long-lived thread that analyses whatever position it is asked about,
            stopping at a target depth; the newest request always wins.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import time

import chess
import chess.engine
from PySide6.QtCore import QThread, Signal

from .config import MULTIPV, Settings
from .log import name_thread

log = logging.getLogger(__name__)


class _IgnoreEndedEngines(logging.Filter):
    """A cancelled batch Stockfish is ended on purpose: don't log python-chess's leftover error."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, chess.engine.EngineTerminatedError) and \
            "EngineTerminatedError" not in record.getMessage()


logging.getLogger("asyncio").addFilter(_IgnoreEndedEngines())


def lines_from_infos(infos: list[dict]) -> tuple[int, list[dict]]:
    """Convert engine output into (depth, lines). Scores from White's view."""
    lines = []
    depth = 0
    for info in infos:
        pv = info.get("pv")
        score = info.get("score")
        if not pv or score is None:
            continue
        w = score.white()
        lines.append({
            "move": pv[0].uci(),
            "cp": w.score(),
            "mate": w.mate(),
            "pv": [m.uci() for m in pv[:16]],
        })
        depth = max(depth, info.get("depth", 0))
    return depth, lines


def start_engine(path: str, low_priority: bool = False) -> chess.engine.SimpleEngine:
    """Start a UCI engine. Windows: without a console window, and low_priority means idle priority
    (on Linux set_idle_priority does that once the engine runs)."""
    if sys.platform != "win32":
        return chess.engine.SimpleEngine.popen_uci(path)
    flags = subprocess.CREATE_NO_WINDOW
    if low_priority:
        flags |= subprocess.IDLE_PRIORITY_CLASS
    return chess.engine.SimpleEngine.popen_uci(path, creationflags=flags)


def open_engine(settings: Settings, low_priority: bool = False) -> chess.engine.SimpleEngine:
    start = time.perf_counter()
    try:
        engine = start_engine(settings.stockfish_path, low_priority)
    except OSError as e:  # not there, not executable: the message says it all
        log.error("Could not start Stockfish at %r: %s", settings.stockfish_path, e)
        raise
    except Exception:
        log.exception("Could not start Stockfish at %r", settings.stockfish_path)
        raise
    opts = {}
    if "Threads" in engine.options:
        opts["Threads"] = max(1, int(settings.threads))
    if "Hash" in engine.options:
        opts["Hash"] = max(16, int(settings.hash_mb))
    engine.configure(opts)
    try:
        pid = engine.transport.get_pid()
    except Exception:  # noqa: BLE001
        pid = "?"
    log.info("Started %s (pid %s, %s%s) in %.2f s", engine.id.get("name", "engine"), pid,
             ", ".join(f"{k} {v}" for k, v in opts.items()), ", low priority" if low_priority else "",
             time.perf_counter() - start)
    return engine


def set_idle_priority(engine: chess.engine.SimpleEngine) -> bool:
    """Linux: run every Stockfish thread at idle priority (SCHED_IDLE). Its threads only get CPU time
    no other program wants, so the PC stays responsive. Call after configure (Threads recreates them)."""
    if not hasattr(os, "sched_setscheduler") or not hasattr(os, "SCHED_IDLE"):
        return False
    try:
        pid = engine.transport.get_pid()
        tids = [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except Exception:  # noqa: BLE001
        return False
    ok = True
    for tid in tids:
        try:
            os.sched_setscheduler(tid, os.SCHED_IDLE, os.sched_param(0))
        except OSError as e:
            log.debug("Could not set idle priority on Stockfish thread %d: %s", tid, e)
            ok = False
    return ok


class GameAnalysisWorker(QThread):
    position_done = Signal(str, int, list)  # epd, depth, lines
    alt_done = Signal(str, dict)  # epd, best line when the played (= engine's best) move is excluded
    progress = Signal(str, int, int)  # pass name, done, total
    failed = Signal(str)

    def __init__(self, settings: Settings, passes: list[tuple[str, chess.engine.Limit, list]],
                 multipv: int = 1, alt_limit: chess.engine.Limit | None = None, low_priority: bool = False,
                 name: str = "analysis"):
        """passes: (name, limit, items) run one after another, e.g. a quick pass then a deep one.

        An item is a FEN, or {"fen", "played": uci | None, "alt_only": bool}: when the played move
        turns out to be the engine's best, a short extra search without it finds the 2nd-best move
        (needed to recognise "Great" moves). alt_only: the position is already analysed, only do that.
        name: the thread's name in the log.
        """
        super().__init__()
        self.name = name
        self.settings = settings.copy()
        self.passes = passes
        self.multipv = multipv
        self.alt_limit = alt_limit or chess.engine.Limit(depth=14)
        self.low_priority = low_priority
        self._cancel = False
        self._pid: int | None = None

    def cancel(self) -> None:
        self._cancel = True
        if self.low_priority and self._pid:
            # At idle priority, a busy PC may give Stockfish no CPU time even to obey "stop", so
            # closing or pausing would hang: end it instead. Finished positions are already stored.
            log.debug("%s: ending Stockfish (pid %d)", self.name, self._pid)
            try:
                # Windows has no SIGKILL; there SIGTERM ends the process at once too
                os.kill(self._pid, getattr(signal, "SIGKILL", signal.SIGTERM))
            except OSError as e:
                log.debug("%s: Stockfish (pid %d) already gone: %s", self.name, self._pid, e)

    def run(self) -> None:
        name_thread(self.name)
        s = self.settings
        total = sum(len(items) for _name, _limit, items in self.passes)
        log.info("%s: %d position(s) in %s", self.name, total,
                 ", ".join(f"{n} ({len(items)}, {limit})" for n, limit, items in self.passes))
        started = time.monotonic()
        done = 0
        try:
            engine = open_engine(s, self.low_priority)
        except Exception as e:  # noqa: BLE001 - shown to the user
            self.failed.emit(f"Could not start Stockfish ({s.stockfish_path}): {e}")
            return
        if self.low_priority:
            if not set_idle_priority(engine) and sys.platform != "win32":
                log.info("%s: Stockfish could not be set to idle priority", self.name)
            try:
                self._pid = engine.transport.get_pid()
            except Exception:  # noqa: BLE001
                self._pid = None
            if self._cancel:  # cancelled while starting
                self.cancel()
        try:
            for name, limit, items in self.passes:
                for i, item in enumerate(items):
                    if self._cancel:
                        return
                    if isinstance(item, str):
                        item = {"fen": item}
                    t = time.monotonic()
                    board = chess.Board(item["fen"])
                    played = item.get("played")
                    best = played
                    if not item.get("alt_only"):
                        infos = self._search(engine, board, limit, self.multipv)
                        if infos is None:
                            return
                        depth, lines = lines_from_infos(infos)
                        self.position_done.emit(board.epd(), depth, lines)
                        best = lines[0]["move"] if lines else None
                    if played and best == played and board.legal_moves.count() > 1:
                        others = [m for m in board.legal_moves if m.uci() != played]
                        infos = self._search(engine, board, self.alt_limit, 1, others)
                        if infos is None:
                            return
                        _depth, alt = lines_from_infos(infos)
                        if alt:
                            self.alt_done.emit(board.epd(), alt[0])
                    done += 1
                    log.debug("%s: %s %d/%d done in %.1f s: %s", self.name, name, i + 1, len(items),
                              time.monotonic() - t, item["fen"])
                    self.progress.emit(name, i + 1, len(items))
        except Exception as e:  # noqa: BLE001
            if not self._cancel:  # a cancelled low-priority engine was ended on purpose
                log.exception("%s: Stockfish error", self.name)
                self.failed.emit(f"Stockfish error: {e}")
        finally:
            log.info("%s: %s after %d of %d position(s), %.0f s", self.name,
                     "cancelled" if self._cancel else "ended", done, total, time.monotonic() - started)
            try:
                engine.quit()
            except Exception as e:  # noqa: BLE001
                if not self._cancel:
                    log.debug("%s: Stockfish did not quit cleanly: %s", self.name, e)


    def _search(self, engine, board, limit, multipv, root_moves=None) -> list | None:
        """Streamed search, so cancel (pause) takes effect at once. None if cancelled."""
        started = time.monotonic()
        with engine.analysis(board, limit, multipv=multipv, root_moves=root_moves) as search:
            for _info in search:
                if self._cancel:
                    search.stop()
                    break
            infos = list(search.multipv)
        took = time.monotonic() - started
        if not self._cancel and limit.depth and limit.time and took >= limit.time:
            log.warning("%s: %s search stopped at its %g s limit, depth %s of %d: %s", self.name,
                        "2nd-best" if root_moves else "main", limit.time,
                        infos[0].get("depth") if infos else None, limit.depth, board.fen())
        return None if self._cancel else infos


class LiveEngine(QThread):
    # owner (who asked: "game" or "board"), epd, depth, lines
    update = Signal(str, str, int, list)  # while thinking
    finished_position = Signal(str, str, int, list)  # target depth reached
    busy = Signal(bool)  # thinking started / stopped
    failed = Signal(str)

    def __init__(self, settings: Settings):
        super().__init__()
        self._settings = settings.copy()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._request: tuple[str, int, int, str] | None = None
        self._active: tuple[str, int, int, str] | None = None  # request waiting or being searched
        self._search: chess.engine.SimpleAnalysisResult | None = None  # running search, to interrupt it
        self._quit = False
        self._reconfigure = False

    # --- called from the GUI thread ---------------------------------------
    def analyse(self, fen: str, target_depth: int, multipv: int = MULTIPV, owner: str = "game") -> None:
        request = (fen, target_depth, multipv, owner)
        with self._lock:
            if request == self._active:
                return  # already on it: a screen refresh must not restart the search
            self._request = self._active = request
            self._interrupt()

    def stop_analysis(self) -> None:
        with self._lock:
            self._request = self._active = None
            self._interrupt()

    def apply_settings(self, settings: Settings) -> None:
        with self._lock:
            self._settings = settings.copy()
            self._reconfigure = True
            self._active = None  # this ends the running search, so it may be asked for again
            self._interrupt()

    def shutdown(self) -> None:
        self._quit = True
        with self._lock:
            self._interrupt()
        self.wait(5000)

    def _interrupt(self) -> None:
        """Wake the worker and stop the running search now. Deep in a search Stockfish can stay silent
        for seconds, so waiting for its next output would delay the first result of a new position.

        Call with the lock held, in the same block that sets the request: if the worker could take the
        request before the wake-up, it would mistake that late wake-up for a newer request and drop it."""
        self._wake.set()
        if self._search is not None:
            try:
                self._search.stop()
            except chess.engine.EngineError:
                pass  # the engine just ended: the worker notices by itself

    # --- worker thread ----------------------------------------------------------
    def run(self) -> None:
        name_thread("live-engine")
        engine: chess.engine.SimpleEngine | None = None
        try:
            while not self._quit:
                self._wake.wait()
                with self._lock:
                    self._wake.clear()
                    request = self._request
                    self._request = None
                    reconfigure = self._reconfigure
                    self._reconfigure = False
                    settings = self._settings
                if self._quit:
                    break
                if reconfigure and engine is not None:
                    log.info("Live engine: restarting Stockfish with the new settings")
                    engine.quit()
                    engine = None
                if request is None:
                    self.busy.emit(False)
                    continue
                if engine is None:
                    try:
                        engine = open_engine(settings)
                    except Exception as e:  # noqa: BLE001
                        self.failed.emit(f"Could not start Stockfish ({settings.stockfish_path}): {e}")
                        self._clear_active(request)
                        # it may have said "busy" for the search before: the batch must not wait on it
                        self.busy.emit(False)
                        continue
                self.busy.emit(True)
                ok = self._think(engine, *request)
                self._clear_active(request)
                if not self._wake.is_set():
                    self.busy.emit(False)  # nothing new queued: really idle
                if not ok:
                    log.warning("Live engine: Stockfish broke, it starts again for the next position")
                    try:
                        engine.quit()
                    except Exception:  # noqa: BLE001
                        pass
                    engine = None
        except Exception:
            log.exception("Live engine thread crashed")
            self.busy.emit(False)  # don't leave the batch paused for it
            raise
        finally:
            log.info("Live engine stopped")
            if engine is not None:
                try:
                    engine.quit()
                except Exception:  # noqa: BLE001
                    pass

    def _clear_active(self, request: tuple[str, int, int, str]) -> None:
        """The request ended. "is": an equal request made in the meantime must stay active."""
        with self._lock:
            if self._active is request:
                self._active = None

    def _think(self, engine: chess.engine.SimpleEngine, fen: str, target_depth: int, multipv: int,
               owner: str) -> bool:
        """Analyse until target depth or a new request. Returns False if the engine broke."""
        board = chess.Board(fen)
        if board.is_game_over():
            return True
        epd = board.epd()
        log.debug("Live engine (%s): depth %d, %d line(s): %s", owner, target_depth, multipv, fen)
        start = time.monotonic()
        multipv = max(1, min(MULTIPV, multipv))
        expected = min(multipv, board.legal_moves.count())
        last_emit = 0.0
        last_depth = 0
        try:
            with engine.analysis(board, chess.engine.Limit(depth=target_depth), multipv=multipv) as an:
                with self._lock:
                    self._search = an
                try:
                    # a request that came before _search was set couldn't stop this search: checked here
                    if self._wake.is_set():
                        an.stop()
                    for info in an:
                        if self._wake.is_set():
                            break  # leaving the "with" stops the search
                        if info.get("multipv", 1) != expected or "pv" not in info:
                            continue
                        depth, lines = lines_from_infos(an.multipv)
                        now = time.monotonic()
                        if len(lines) == expected and (depth > last_depth or now - last_emit > 0.5):
                            self.update.emit(owner, epd, depth, lines)
                            last_emit, last_depth = now, depth
                finally:
                    with self._lock:
                        self._search = None
                if not self._wake.is_set():
                    depth, lines = lines_from_infos(an.multipv)
                    log.debug("Live engine: depth %d reached in %.1f s", depth, time.monotonic() - start)
                    if lines:
                        self.finished_position.emit(owner, epd, depth, lines)
                else:
                    log.debug("Live engine: interrupted at depth %d after %.1f s", last_depth,
                              time.monotonic() - start)
        except Exception as e:  # noqa: BLE001
            log.exception("Live engine: Stockfish error on %s", fen)
            self.failed.emit(f"Stockfish error: {e}")
            return False
        return True
